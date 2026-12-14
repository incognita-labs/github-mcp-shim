from __future__ import annotations

import asyncio
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from github_mcp_shim.__main__ import (
    GitHubAppAuth,
    MCPSession,
    MCPShim,
    ShimConfig,
    SSEParser,
    parse_sse_messages,
)


@pytest.fixture()
def rsa_keypair(tmp_path: Path) -> tuple[Path, bytes]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_private = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pem_public = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    key_path = tmp_path / "test-app.pem"
    key_path.write_bytes(pem_private)
    return key_path, pem_public


def _make_config(key_path: Path, **overrides: Any) -> ShimConfig:
    defaults: dict[str, Any] = {
        "client_id": "Iv23liTEST123",
        "installation_id": "99887766",
        "private_key_path": str(key_path),
        "remote_mcp_url": "https://api.githubcopilot.com/mcp",
    }
    defaults.update(overrides)
    return ShimConfig(**defaults)


def _future_iso(minutes: int = 60) -> str:
    dt = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Configuration validation ---


def test_config_from_env_validates_required_vars(tmp_path: Path) -> None:
    key_path = tmp_path / "key.pem"
    key_path.write_text("dummy", encoding="utf-8")

    with pytest.raises(ValueError, match="GH_CLIENT_ID"):
        ShimConfig.from_env({"GH_INSTALLATION_ID": "123", "GH_PRIVATE_KEY_PATH": str(key_path)})

    with pytest.raises(ValueError, match="GH_INSTALLATION_ID"):
        ShimConfig.from_env({"GH_CLIENT_ID": "Iv1", "GH_PRIVATE_KEY_PATH": str(key_path)})

    with pytest.raises(ValueError, match="GH_PRIVATE_KEY_PATH"):
        ShimConfig.from_env({"GH_CLIENT_ID": "Iv1", "GH_INSTALLATION_ID": "123"})


def test_config_from_env_parses_optional_scoping_and_tuning(tmp_path: Path) -> None:
    key_path = tmp_path / "key.pem"
    key_path.write_text("dummy", encoding="utf-8")

    cfg = ShimConfig.from_env(
        {
            "GH_CLIENT_ID": "Iv23liABC",
            "GH_INSTALLATION_ID": "42",
            "GH_PRIVATE_KEY_PATH": str(key_path),
            "GH_REQUEST_TIMEOUT": "45.5",
            "GH_MAX_CONCURRENCY": "4",
            "GH_REPOSITORIES": "propel, github-mcp-shim , ",
            "GH_PERMISSIONS": '{"contents": "write", "pull_requests": "write"}',
        }
    )
    assert cfg.request_timeout == 45.5
    assert cfg.max_concurrency == 4
    assert cfg.repositories == ("propel", "github-mcp-shim")
    assert cfg.permissions == {"contents": "write", "pull_requests": "write"}


def test_config_from_env_rejects_invalid_tuning_and_permissions(
    tmp_path: Path,
) -> None:
    key_path = tmp_path / "key.pem"
    key_path.write_text("dummy", encoding="utf-8")
    base = {
        "GH_CLIENT_ID": "Iv1",
        "GH_INSTALLATION_ID": "123",
        "GH_PRIVATE_KEY_PATH": str(key_path),
    }

    with pytest.raises(ValueError, match="GH_REQUEST_TIMEOUT"):
        ShimConfig.from_env({**base, "GH_REQUEST_TIMEOUT": "-5"})

    with pytest.raises(ValueError, match="GH_MAX_CONCURRENCY"):
        ShimConfig.from_env({**base, "GH_MAX_CONCURRENCY": "0"})

    with pytest.raises(ValueError, match="GH_PERMISSIONS"):
        ShimConfig.from_env({**base, "GH_PERMISSIONS": '["not-a-dict"]'})


# --- Authentication, token redaction, expiry parsing, concurrency lock ---


def test_auth_generates_valid_jwt_parses_expiry_and_never_logs_token(
    rsa_keypair: tuple[Path, bytes], caplog: pytest.LogCaptureFixture
) -> None:
    key_path, pem_public = rsa_keypair
    secret_token = "ghs_SUPERSECRETTOKENVALUE1234567890"
    seen_jwt: list[str] = []
    seen_bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth_header = request.headers["Authorization"]
        assert auth_header.startswith("Bearer ")
        seen_jwt.append(auth_header[len("Bearer ") :])
        seen_bodies.append(request.content)
        return httpx.Response(
            201,
            json={"token": secret_token, "expires_at": _future_iso(60)},
        )

    async def run() -> None:
        cfg = _make_config(
            key_path,
            repositories=("propel",),
            permissions={"pull_requests": "write"},
        )
        auth = GitHubAppAuth(cfg)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with caplog.at_level(logging.DEBUG, logger="github-mcp-shim"):
                tok1 = await auth.get_token(client)
                tok2 = await auth.get_token(client)

        assert tok1 == secret_token
        assert tok2 == secret_token
        assert len(seen_jwt) == 1

        decoded: dict[str, Any] = jwt.decode(seen_jwt[0], pem_public, algorithms=["RS256"])
        assert decoded["iss"] == "Iv23liTEST123"
        assert decoded["exp"] - decoded["iat"] == 660

        assert json.loads(seen_bodies[0]) == {
            "repositories": ["propel"],
            "permissions": {"pull_requests": "write"},
        }
        assert secret_token not in caplog.text

    asyncio.run(run())


def test_auth_unscoped_sends_empty_body_and_deduplicates_concurrent_refresh(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair
    exchange_count = 0
    seen_bodies: list[bytes] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchange_count
        exchange_count += 1
        seen_bodies.append(request.content)
        await asyncio.sleep(0.03)
        return httpx.Response(
            201,
            json={"token": f"ghs_tok_{exchange_count}", "expires_at": _future_iso(60)},
        )

    async def run() -> None:
        auth = GitHubAppAuth(_make_config(key_path))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            tokens = await asyncio.gather(*(auth.get_token(client) for _ in range(6)))

        assert exchange_count == 1
        assert seen_bodies == [b""]
        assert tokens == ["ghs_tok_1"] * 6

    asyncio.run(run())


def test_auth_refreshes_when_expires_at_within_margin(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair
    exchange_count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal exchange_count
        exchange_count += 1
        # First token expires in 2 minutes (< 5m refresh margin)
        ttl_mins = 2 if exchange_count == 1 else 60
        return httpx.Response(
            201,
            json={"token": f"ghs_tok_{exchange_count}", "expires_at": _future_iso(ttl_mins)},
        )

    async def run() -> None:
        auth = GitHubAppAuth(_make_config(key_path))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            t1 = await auth.get_token(client)
            t2 = await auth.get_token(client)
            t3 = await auth.get_token(client)
        assert (t1, t2, t3) == ("ghs_tok_1", "ghs_tok_2", "ghs_tok_2")
        assert exchange_count == 2

    asyncio.run(run())


# --- SSE parser ---


def test_sse_parser_handles_spaced_unspaced_comments_and_multiline() -> None:
    raw = (
        ": keepalive comment\n"
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":1}\n'
        "\n"
        'data:{"jsonrpc":"2.0","id":2}\n'
        "\n"
        "data: line1\n"
        "data: line2\n"
    )
    assert parse_sse_messages(raw) == [
        '{"jsonrpc":"2.0","id":1}',
        '{"jsonrpc":"2.0","id":2}',
        "line1\nline2",
    ]

    parser = SSEParser()
    assert parser.feed_line('data:{"a":1}\r\n') is None
    assert parser.feed_line("\r\n") == '{"a":1}'
    assert parser.flush() is None


# --- End-to-end shim protocol, concurrency, malformed input, and 401/404 recovery ---


def test_shim_malformed_json_and_notification_errors_never_crash_or_leak_ids(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_tok", "expires_at": _future_iso(60)})
        body = json.loads(request.content)
        if body.get("method") == "notifications/fail":
            return httpx.Response(500, text="internal boom")
        if body.get("method") == "notifications/ok":
            return httpx.Response(202, content=b"")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
        )

    stdin_lines = "\n".join(
        [
            "{not valid json on line 1",
            "   ",
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}),
            "{broken json after valid request",
            "42",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/ok"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/fail"}),
            "",
        ]
    )
    stdout = io.StringIO()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            shim = MCPShim(
                _make_config(key_path),
                client=client,
                input_stream=io.StringIO(stdin_lines),
                output_stream=stdout,
            )
            await shim.run()

    asyncio.run(run())

    outputs = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    # Expected outputs:
    # 1. parse error (-32700, id=None) for line 1
    # 2. ping result (id=10)
    # 3. parse error (-32700, id=None — MUST NOT leak id=10!)
    # 4. invalid request (-32600, id=None) for "42"
    # Notifications (202 empty and 500 error) MUST NOT produce any stdout reply!
    assert len(outputs) == 4
    parse_errors = [o for o in outputs if o.get("error", {}).get("code") == -32700]
    invalid_errors = [o for o in outputs if o.get("error", {}).get("code") == -32600]
    results = [o for o in outputs if "result" in o]
    assert len(parse_errors) == 2
    assert all(o["id"] is None for o in parse_errors)
    assert len(invalid_errors) == 1
    assert invalid_errors[0]["id"] is None
    assert results == [{"jsonrpc": "2.0", "id": 10, "result": {"ok": True}}]


def test_shim_concurrent_requests_headers_and_sse_streaming(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair
    active_calls = 0
    max_observed_concurrency = 0
    seen_headers: list[dict[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_calls, max_observed_concurrency
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_live", "expires_at": _future_iso(60)})

        body = json.loads(request.content)
        method = body.get("method")
        seen_headers.append(dict(request.headers))

        if method == "initialize":
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "mcp-session-id": "sess-abc",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18"},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202, content=b"")

        active_calls += 1
        max_observed_concurrency = max(max_observed_concurrency, active_calls)
        try:
            await asyncio.sleep(0.05)
        finally:
            active_calls -= 1

        # Return SSE without space after data: on odd ids, JSON on even ids
        req_id = body["id"]
        if req_id % 2 == 1:
            sse_body = (
                f"data:{json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'n': req_id}})}\n\n"
            )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=sse_body.encode("utf-8"),
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"jsonrpc": "2.0", "id": req_id, "result": {"n": req_id}},
        )

    stdin_lines = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            *[
                json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {}})
                for i in range(1, 5)
            ],
            "",
        ]
    )
    stdout = io.StringIO()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            shim = MCPShim(
                _make_config(key_path, max_concurrency=4),
                client=client,
                input_stream=io.StringIO(stdin_lines),
                output_stream=stdout,
            )
            await shim.run()

    asyncio.run(run())

    # Verify requests actually ran concurrently!
    assert max_observed_concurrency >= 2

    # Verify Accept, Mcp-Session-Id, and negotiated MCP-Protocol-Version headers
    init_headers = seen_headers[0]
    assert init_headers["accept"] == "application/json, text/event-stream"
    assert init_headers["mcp-protocol-version"] == "2025-03-26"

    tool_headers = seen_headers[2:]
    assert len(tool_headers) == 4
    for hdrs in tool_headers:
        assert hdrs["accept"] == "application/json, text/event-stream"
        assert hdrs["mcp-session-id"] == "sess-abc"
        assert hdrs["mcp-protocol-version"] == "2025-06-18"

    outputs = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    by_id = {o["id"]: o["result"] for o in outputs}
    assert by_id[0] == {"protocolVersion": "2025-06-18"}
    assert {by_id[i]["n"] for i in range(1, 5)} == {1, 2, 3, 4}


def test_shim_recovers_from_401_and_stale_404_session(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair
    token_seq = 0
    session_seq = 0
    rejected_401_once = False
    rejected_404_once = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_seq, session_seq, rejected_401_once, rejected_404_once
        if request.url.path.endswith("/access_tokens"):
            token_seq += 1
            return httpx.Response(
                201,
                json={"token": f"ghs_tok_{token_seq}", "expires_at": _future_iso(60)},
            )

        body = json.loads(request.content)
        method = body.get("method")
        auth_hdr = request.headers.get("authorization", "")
        sess_hdr = request.headers.get("mcp-session-id")

        if method == "initialize":
            session_seq += 1
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "mcp-session-id": f"sess-{session_seq}",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18"},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202, content=b"")

        if method == "tools/call":
            if body["id"] == 1 and not rejected_401_once:
                rejected_401_once = True
                assert auth_hdr == "Bearer ghs_tok_1"
                return httpx.Response(401, text="token revoked")
            if body["id"] == 2 and not rejected_404_once:
                rejected_404_once = True
                assert sess_hdr == "sess-1"
                return httpx.Response(404, text="session not found")
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"token": auth_hdr, "session": sess_hdr},
                },
            )

        return httpx.Response(400, text="unexpected")

    stdin_lines = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call"}),
            "",
        ]
    )
    stdout = io.StringIO()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            shim = MCPShim(
                _make_config(key_path, max_concurrency=1),
                client=client,
                input_stream=io.StringIO(stdin_lines),
                output_stream=stdout,
            )
            await shim.run()

    asyncio.run(run())

    outputs = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    by_id = {o["id"]: o["result"] for o in outputs}
    # Request 1 recovered from 401 by refreshing token to ghs_tok_2
    assert by_id[1] == {"token": "Bearer ghs_tok_2", "session": "sess-1"}
    # Request 2 recovered from 404 by re-initializing session to sess-2
    assert by_id[2] == {"token": "Bearer ghs_tok_2", "session": "sess-2"}
    assert token_seq == 2
    assert session_seq == 2


def test_session_headers_omit_unset_optional_fields() -> None:
    session = MCPSession()
    headers = session.build_headers("ghs_abc")
    assert headers == {
        "Authorization": "Bearer ghs_abc",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def test_shim_deduplicates_concurrent_404_session_recovery(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair
    init_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal init_count
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_tok", "expires_at": _future_iso(60)})
        body = json.loads(request.content)
        method = body.get("method")
        if method == "initialize":
            init_count += 1
            await asyncio.sleep(0.02)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "mcp-session-id": f"sess-{init_count}",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18"},
                },
            )
        if method == "notifications/initialized":
            return httpx.Response(202, content=b"")
        if request.headers.get("mcp-session-id") == "sess-1":
            return httpx.Response(404, text="expired")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"session": request.headers.get("mcp-session-id")},
            },
        )

    stdin_lines = "\n".join(
        [
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            ),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            *[json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call"}) for i in range(1, 5)],
            "",
        ]
    )
    stdout = io.StringIO()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            shim = MCPShim(
                _make_config(key_path, max_concurrency=4),
                client=client,
                input_stream=io.StringIO(stdin_lines),
                output_stream=stdout,
            )
            await shim.run()

    asyncio.run(run())

    # Initial handshake (1) + single deduplicated recovery (1) = 2 total initializations
    assert init_count == 2
    outputs = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    by_id = {o["id"]: o["result"] for o in outputs}
    for i in range(1, 5):
        assert by_id[i] == {"session": "sess-2"}


def test_shim_empty_body_and_batch_error_handling(
    rsa_keypair: tuple[Path, bytes],
) -> None:
    key_path, _ = rsa_keypair

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_tok", "expires_at": _future_iso(60)})
        body = json.loads(request.content)
        if isinstance(body, list):
            return httpx.Response(502, text="bad gateway")
        if body.get("method") == "empty_sse":
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=b": ping\n\n"
            )
        return httpx.Response(200, headers={"content-type": "application/json"}, content=b"")

    stdin_lines = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "empty_json"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "empty_sse"}),
            json.dumps(
                [
                    {"jsonrpc": "2.0", "id": 3, "method": "a"},
                    {"jsonrpc": "2.0", "method": "notif"},
                ]
            ),
            "",
        ]
    )
    stdout = io.StringIO()

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            shim = MCPShim(
                _make_config(key_path, max_concurrency=1),
                client=client,
                input_stream=io.StringIO(stdin_lines),
                output_stream=stdout,
            )
            await shim.run()

    asyncio.run(run())

    outputs: list[Any] = [json.loads(line) for line in stdout.getvalue().splitlines() if line]
    assert len(outputs) == 3
    assert outputs[0]["id"] == 1 and outputs[0]["error"]["code"] == -32603
    assert outputs[1]["id"] == 2 and outputs[1]["error"]["code"] == -32603
    # Batch 502 emits error only for batch element with an id (id=3), skipping notification
    assert isinstance(outputs[2], list)
    batch_out = cast(list[dict[str, Any]], outputs[2])
    assert len(batch_out) == 1
    assert batch_out[0]["id"] == 3 and batch_out[0]["error"]["code"] == -32603
