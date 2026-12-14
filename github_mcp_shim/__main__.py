from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, TextIO, cast

import httpx
import jwt

log = logging.getLogger("github-mcp-shim")

DEFAULT_REMOTE_MCP_URL = "https://api.githubcopilot.com/mcp"
DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_MAX_CONCURRENCY = 8
TOKEN_REFRESH_MARGIN_SECONDS = 300.0
DEFAULT_TOKEN_TTL_SECONDS = 3600.0
MCP_ACCEPT_HEADER = "application/json, text/event-stream"

_TOKEN_PATTERN = re.compile(r"\bgh[pousr]_[A-Za-z0-9_]+\b")


def _redact_tokens(text: str) -> str:
    return _TOKEN_PATTERN.sub("[REDACTED]", text)


def _parse_iso8601_timestamp(value: str) -> float | None:
    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return None


def _as_list(value: Any) -> list[Any] | None:
    if isinstance(value, list):
        return cast(list[Any], value)
    return None


def _extract_request_id(payload: Any) -> str | int | None:
    obj = _as_dict(payload)
    if obj is not None:
        req_id = obj.get("id")
        if isinstance(req_id, (str, int)) and not isinstance(req_id, bool):
            return req_id
    return None


def _has_any_request_id(payload: Any) -> bool:
    items = _as_list(payload)
    if items is not None:
        return any(_extract_request_id(item) is not None for item in items)
    return _extract_request_id(payload) is not None


def _jsonrpc_error(code: int, message: str, request_id: str | int | None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "error": {"code": code, "message": message},
        "id": request_id,
    }


def _jsonrpc_error_for_payload(
    code: int, message: str, payload: Any
) -> dict[str, Any] | list[dict[str, Any]] | None:
    items = _as_list(payload)
    if items is not None:
        errors = [
            _jsonrpc_error(code, message, req_id)
            for item in items
            if (req_id := _extract_request_id(item)) is not None
        ]
        return errors or None
    req_id = _extract_request_id(payload)
    if req_id is None:
        return None
    return _jsonrpc_error(code, message, req_id)


@dataclass(frozen=True)
class ShimConfig:
    client_id: str
    installation_id: str
    private_key_path: str
    remote_mcp_url: str = DEFAULT_REMOTE_MCP_URL
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    repositories: tuple[str, ...] = ()
    permissions: dict[str, str] | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ShimConfig:
        source = os.environ if env is None else env

        client_id = (source.get("GH_CLIENT_ID") or "").strip()
        if not client_id:
            raise ValueError("GH_CLIENT_ID environment variable is required")

        installation_id = (source.get("GH_INSTALLATION_ID") or "").strip()
        if not installation_id:
            raise ValueError("GH_INSTALLATION_ID environment variable is required")

        private_key_path = (source.get("GH_PRIVATE_KEY_PATH") or "").strip()
        if not private_key_path:
            raise ValueError("GH_PRIVATE_KEY_PATH environment variable is required")

        remote_mcp_url = (source.get("GH_REMOTE_MCP_URL") or DEFAULT_REMOTE_MCP_URL).strip()
        if not remote_mcp_url:
            remote_mcp_url = DEFAULT_REMOTE_MCP_URL

        raw_timeout = (source.get("GH_REQUEST_TIMEOUT") or "").strip()
        if raw_timeout:
            try:
                request_timeout = float(raw_timeout)
            except ValueError as exc:
                raise ValueError(
                    f"GH_REQUEST_TIMEOUT must be a positive number, got {raw_timeout!r}"
                ) from exc
            if request_timeout <= 0:
                raise ValueError(f"GH_REQUEST_TIMEOUT must be > 0, got {request_timeout}")
        else:
            request_timeout = DEFAULT_REQUEST_TIMEOUT

        raw_concurrency = (source.get("GH_MAX_CONCURRENCY") or "").strip()
        if raw_concurrency:
            try:
                max_concurrency = int(raw_concurrency)
            except ValueError as exc:
                raise ValueError(
                    f"GH_MAX_CONCURRENCY must be a positive integer, got {raw_concurrency!r}"
                ) from exc
            if max_concurrency < 1:
                raise ValueError(f"GH_MAX_CONCURRENCY must be >= 1, got {max_concurrency}")
        else:
            max_concurrency = DEFAULT_MAX_CONCURRENCY

        raw_repos = (source.get("GH_REPOSITORIES") or "").strip()
        repositories = tuple(repo.strip() for repo in raw_repos.split(",") if repo.strip())

        permissions: dict[str, str] | None = None
        raw_permissions = (source.get("GH_PERMISSIONS") or "").strip()
        if raw_permissions:
            try:
                parsed_permissions = _as_dict(json.loads(raw_permissions))
            except json.JSONDecodeError as exc:
                raise ValueError(f"GH_PERMISSIONS must be valid JSON object: {exc}") from exc
            if parsed_permissions is None or not all(
                isinstance(v, str) for v in parsed_permissions.values()
            ):
                raise ValueError(
                    "GH_PERMISSIONS must be a JSON object mapping permission names to access levels"
                )
            permissions = {k: str(v) for k, v in parsed_permissions.items()}

        return cls(
            client_id=client_id,
            installation_id=installation_id,
            private_key_path=private_key_path,
            remote_mcp_url=remote_mcp_url,
            request_timeout=request_timeout,
            max_concurrency=max_concurrency,
            repositories=repositories,
            permissions=permissions,
        )


class GitHubAppAuth:
    def __init__(self, config: ShimConfig) -> None:
        self.config = config
        self._token: str | None = None
        self._expiry: float = 0.0
        self._lock = asyncio.Lock()

        if not os.path.exists(config.private_key_path):
            raise ValueError(f"Private key not found at: {config.private_key_path}")
        with open(config.private_key_path, encoding="utf-8") as f:
            self.private_key = f.read()

    def _has_fresh_token(self) -> bool:
        return self._token is not None and (
            time.time() < self._expiry - TOKEN_REFRESH_MARGIN_SECONDS
        )

    def _build_token_request_body(self) -> dict[str, Any] | None:
        body: dict[str, Any] = {}
        if self.config.repositories:
            body["repositories"] = list(self.config.repositories)
        if self.config.permissions:
            body["permissions"] = dict(self.config.permissions)
        return body or None

    async def invalidate(self, bad_token: str) -> None:
        async with self._lock:
            if self._token == bad_token:
                self._token = None
                self._expiry = 0.0
                log.info("invalidated cached installation access token")

    async def get_token(self, client: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
        if not force_refresh and self._has_fresh_token():
            assert self._token is not None
            return self._token

        async with self._lock:
            if not force_refresh and self._has_fresh_token():
                assert self._token is not None
                return self._token

            # 1. Generate JWT (valid for 10 minutes, backdated 60s for clock skew)
            now = int(time.time())
            payload = {"iat": now - 60, "exp": now + 600, "iss": self.config.client_id}
            encoded_jwt = jwt.encode(payload, self.private_key, algorithm="RS256")
            log.debug("generated JWT for client_id=%s", self.config.client_id)

            # 2. Exchange JWT for an Installation Access Token
            url = (
                f"https://api.github.com/app/installations/"
                f"{self.config.installation_id}/access_tokens"
            )
            request_body = self._build_token_request_body()
            resp = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {encoded_jwt}",
                    "Accept": "application/vnd.github+json",
                },
                json=request_body,
            )
            if resp.status_code >= 400:
                log.debug(
                    "token exchange failed: status=%d body=%s",
                    resp.status_code,
                    _redact_tokens(resp.text[:200]),
                )
                resp.raise_for_status()

            data = _as_dict(resp.json())
            raw_token = data.get("token") if data is not None else None
            if data is None or not isinstance(raw_token, str):
                raise ValueError("GitHub token exchange response missing token field")

            token: str = raw_token
            expires_at_raw = data.get("expires_at")
            expires_at_str = expires_at_raw if isinstance(expires_at_raw, str) else None
            parsed_expiry = (
                _parse_iso8601_timestamp(expires_at_str) if expires_at_str is not None else None
            )
            self._token = token
            self._expiry = (
                parsed_expiry
                if parsed_expiry is not None
                else time.time() + DEFAULT_TOKEN_TTL_SECONDS
            )
            log.info(
                "obtained installation access token (expires_at=%s, scoped_repos=%d, scoped_perms=%d)",
                expires_at_str or "unknown",
                len(self.config.repositories),
                len(self.config.permissions or {}),
            )
            return token


class MCPSession:
    def __init__(self) -> None:
        self.session_id: str | None = None
        self.protocol_version: str | None = None
        self._initialize_payload: dict[str, Any] | None = None
        self._initialized_notification: dict[str, Any] | None = None
        self._recovery_lock = asyncio.Lock()

    def build_headers(self, token: str, *, include_session: bool = True) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": MCP_ACCEPT_HEADER,
        }
        if include_session and self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    async def wait_if_recovering(self) -> None:
        if self._recovery_lock.locked():
            async with self._recovery_lock:
                pass

    def record_outgoing(self, payload: Any) -> None:
        obj = _as_dict(payload)
        if obj is None:
            return
        method = obj.get("method")
        if method == "initialize":
            self._initialize_payload = dict(obj)
            params = _as_dict(obj.get("params"))
            if params is not None:
                pv = params.get("protocolVersion")
                if isinstance(pv, str) and pv and self.protocol_version is None:
                    self.protocol_version = pv
        elif method == "notifications/initialized":
            self._initialized_notification = dict(obj)

    def update_from_response(self, response: httpx.Response) -> None:
        session_id = response.headers.get("mcp-session-id")
        if session_id and session_id != self.session_id:
            self.session_id = session_id
            log.info("using MCP session_id=%s", session_id)

    def update_protocol_version_from_message(self, message: Any) -> None:
        obj = _as_dict(message)
        if obj is None:
            return
        result = _as_dict(obj.get("result"))
        if result is not None:
            pv = result.get("protocolVersion")
            if isinstance(pv, str) and pv and pv != self.protocol_version:
                self.protocol_version = pv
                log.debug("negotiated MCP-Protocol-Version=%s", pv)

    async def recover_expired_session(
        self,
        *,
        stale_session_id: str | None,
        client: httpx.AsyncClient,
        auth: GitHubAppAuth,
        remote_mcp_url: str,
    ) -> bool:
        """Clear a server-rejected session ID and transparently re-initialize if possible."""
        async with self._recovery_lock:
            # Another concurrent coroutine already re-established a fresh session.
            if self.session_id is not None and self.session_id != stale_session_id:
                return True

            if self._initialize_payload is None:
                self.session_id = None
                log.warning(
                    "cleared expired MCP session %s; no cached initialize payload to replay",
                    stale_session_id,
                )
                return False

            log.warning(
                "MCP session %s expired (404); re-initializing session",
                stale_session_id,
            )
            token = await auth.get_token(client)
            init_resp = await client.post(
                remote_mcp_url,
                json=self._initialize_payload,
                headers=self.build_headers(token, include_session=False),
            )
            if init_resp.status_code == 401:
                await auth.invalidate(token)
                token = await auth.get_token(client, force_refresh=True)
                init_resp = await client.post(
                    remote_mcp_url,
                    json=self._initialize_payload,
                    headers=self.build_headers(token, include_session=False),
                )
            if init_resp.status_code >= 400:
                self.session_id = None
                log.error(
                    "MCP session re-initialization failed: status=%d",
                    init_resp.status_code,
                )
                return False

            new_session_id = init_resp.headers.get("mcp-session-id")
            self.session_id = new_session_id
            if new_session_id:
                log.info("using MCP session_id=%s", new_session_id)

            content_type = init_resp.headers.get("content-type", "")
            if "text/event-stream" in content_type:
                for raw in parse_sse_messages(init_resp.text):
                    try:
                        self.update_protocol_version_from_message(json.loads(raw))
                    except json.JSONDecodeError:
                        pass
            elif init_resp.content:
                try:
                    self.update_protocol_version_from_message(init_resp.json())
                except json.JSONDecodeError:
                    pass

            if self._initialized_notification is not None:
                notif_resp = await client.post(
                    remote_mcp_url,
                    json=self._initialized_notification,
                    headers=self.build_headers(token),
                )
                self.update_from_response(notif_resp)

            return True


class SSEParser:
    """Incremental WHATWG Server-Sent Events parser yielding data payloads."""

    def __init__(self) -> None:
        self._data_lines: list[str] = []

    def feed_line(self, raw_line: str) -> str | None:
        line = raw_line.rstrip("\r\n")
        if line == "":
            return self.flush()
        if line.startswith(":"):
            return None
        if line.startswith("data:"):
            value = line[5:]
            if value.startswith(" "):
                value = value[1:]
            self._data_lines.append(value)
        return None

    def flush(self) -> str | None:
        if not self._data_lines:
            return None
        payload = "\n".join(self._data_lines)
        self._data_lines = []
        return payload


def parse_sse_messages(text: str) -> list[str]:
    """Parse complete SSE text into a list of event data strings."""
    parser = SSEParser()
    messages: list[str] = []
    for line in text.splitlines():
        msg = parser.feed_line(line)
        if msg is not None:
            messages.append(msg)
    trailing = parser.flush()
    if trailing is not None:
        messages.append(trailing)
    return messages


class MCPShim:
    def __init__(
        self,
        config: ShimConfig,
        *,
        auth: GitHubAppAuth | None = None,
        session: MCPSession | None = None,
        client: httpx.AsyncClient | None = None,
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
    ) -> None:
        self.config = config
        self.auth = auth if auth is not None else GitHubAppAuth(config)
        self.session = session if session is not None else MCPSession()
        self._external_client = client
        self._input = sys.stdin if input_stream is None else input_stream
        self._output = sys.stdout if output_stream is None else output_stream
        self._stdout_lock = asyncio.Lock()
        self._semaphore = asyncio.Semaphore(config.max_concurrency)

    async def _write_line(self, text: str) -> None:
        async with self._stdout_lock:
            self._output.write(text + "\n")
            self._output.flush()

    async def _write_json(self, obj: Any) -> None:
        await self._write_line(json.dumps(obj))

    async def _write_error_for_payload(self, code: int, message: str, payload: Any) -> None:
        err = _jsonrpc_error_for_payload(code, message, payload)
        if err is not None:
            await self._write_json(err)

    async def handle_message(self, client: httpx.AsyncClient, request_json: Any) -> None:
        obj = _as_dict(request_json)
        is_initialize = obj is not None and obj.get("method") == "initialize"
        self.session.record_outgoing(request_json)

        async with self._semaphore:
            try:
                await self._dispatch_with_retries(
                    client=client,
                    request_json=request_json,
                    is_initialize=is_initialize,
                )
            except Exception as exc:
                log.error("%s: %s", type(exc).__name__, _redact_tokens(str(exc)))
                await self._write_error_for_payload(-32603, _redact_tokens(str(exc)), request_json)

    async def _dispatch_with_retries(
        self,
        *,
        client: httpx.AsyncClient,
        request_json: Any,
        is_initialize: bool,
    ) -> None:
        retried_auth = False
        retried_session = False

        while True:
            if not is_initialize:
                await self.session.wait_if_recovering()
            token = await self.auth.get_token(client)
            sent_session_id = self.session.session_id
            headers = self.session.build_headers(token)

            async with client.stream(
                "POST",
                self.config.remote_mcp_url,
                json=request_json,
                headers=headers,
            ) as response:
                content_type = response.headers.get("content-type", "")
                log.debug(
                    "response: status=%d content-type=%s",
                    response.status_code,
                    content_type,
                )

                if response.status_code == 401 and not retried_auth:
                    await response.aread()
                    retried_auth = True
                    log.warning("upstream returned 401; refreshing token and retrying")
                    await self.auth.invalidate(token)
                    continue

                if (
                    response.status_code == 404
                    and sent_session_id is not None
                    and not is_initialize
                    and not retried_session
                ):
                    await response.aread()
                    retried_session = True
                    recovered = await self.session.recover_expired_session(
                        stale_session_id=sent_session_id,
                        client=client,
                        auth=self.auth,
                        remote_mcp_url=self.config.remote_mcp_url,
                    )
                    if recovered:
                        continue
                    await self._write_error_for_payload(
                        -32603,
                        "MCP session expired (404) and could not be re-initialized",
                        request_json,
                    )
                    return

                self.session.update_from_response(response)

                if response.status_code >= 400:
                    raw_body = (await response.aread()).decode("utf-8", errors="replace")
                    safe_body = _redact_tokens(raw_body)
                    log.warning(
                        "upstream error: status=%d body=%s",
                        response.status_code,
                        safe_body[:200],
                    )
                    await self._write_error_for_payload(
                        -32603,
                        f"MCP upstream error {response.status_code}: {safe_body}",
                        request_json,
                    )
                    return

                if "text/event-stream" in content_type:
                    parser = SSEParser()
                    emitted = False
                    async for raw_line in response.aiter_lines():
                        data = parser.feed_line(raw_line)
                        if data is not None:
                            emitted = True
                            await self._emit_sse_data(data, is_initialize=is_initialize)
                    trailing = parser.flush()
                    if trailing is not None:
                        emitted = True
                        await self._emit_sse_data(trailing, is_initialize=is_initialize)
                    if not emitted and _has_any_request_id(request_json):
                        await self._write_error_for_payload(
                            -32603,
                            "MCP upstream returned empty SSE stream",
                            request_json,
                        )
                    return

                body = await response.aread()
                if body:
                    parsed = json.loads(body)
                    if is_initialize:
                        self.session.update_protocol_version_from_message(parsed)
                    await self._write_json(parsed)
                elif _has_any_request_id(request_json):
                    await self._write_error_for_payload(
                        -32603,
                        "MCP upstream returned empty body",
                        request_json,
                    )
                return

    async def _emit_sse_data(self, data: str, *, is_initialize: bool) -> None:
        log.debug("SSE data: %s", data[:200])
        if is_initialize:
            try:
                self.session.update_protocol_version_from_message(json.loads(data))
            except json.JSONDecodeError:
                pass
        await self._write_line(data)

    async def run(self) -> None:
        log.info(
            "started: client_id=%s installation_id=%s mcp_url=%s timeout=%.1fs max_concurrency=%d",
            self.config.client_id,
            self.config.installation_id,
            self.config.remote_mcp_url,
            self.config.request_timeout,
            self.config.max_concurrency,
        )

        owns_client = self._external_client is None
        client = (
            httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.request_timeout, connect=DEFAULT_CONNECT_TIMEOUT)
            )
            if owns_client
            else self._external_client
        )
        assert client is not None

        in_flight: set[asyncio.Task[None]] = set()
        loop = asyncio.get_running_loop()

        try:
            while True:
                line = await loop.run_in_executor(None, self._input.readline)
                if not line:
                    break
                if not line.strip():
                    continue

                try:
                    request_json: Any = json.loads(line)
                except json.JSONDecodeError as exc:
                    log.error("JSON parse error: %s", exc)
                    await self._write_json(_jsonrpc_error(-32700, f"Parse error: {exc}", None))
                    continue

                req_dict = _as_dict(request_json)
                req_list = _as_list(request_json)
                if req_dict is None and (req_list is None or len(req_list) == 0):
                    log.error("Invalid JSON-RPC payload type: %s", type(request_json).__name__)
                    await self._write_json(_jsonrpc_error(-32600, "Invalid Request", None))
                    continue

                log.debug("request: %s", json.dumps(request_json)[:200])

                # Run session lifecycle handshake messages inline so session_id and
                # MCP-Protocol-Version are established before concurrent tool calls.
                method = req_dict.get("method") if req_dict is not None else None
                if method in ("initialize", "notifications/initialized"):
                    if in_flight:
                        await asyncio.gather(*in_flight, return_exceptions=True)
                    await self.handle_message(client, request_json)
                else:
                    task = asyncio.create_task(self.handle_message(client, request_json))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)

            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
        finally:
            if owns_client:
                await client.aclose()


async def main() -> None:
    config = ShimConfig.from_env()
    shim = MCPShim(config)
    await shim.run()


def main_entry() -> None:
    """Sync entry point for the console script."""
    logging.basicConfig(
        stream=sys.stderr,
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except ValueError as exc:
        log.error("Configuration error: %s", exc)
        sys.exit(2)
