# GitHub MCP App Shim

A lightweight **stdio-to-Streamable-HTTP** relay that enables the [GitHub MCP Server](https://github.com/github/github-mcp-server) to authenticate using a **GitHub App** instead of a Personal Access Token (PAT).

## Why use this?

The official GitHub MCP server typically requires a static PAT. This shim allows your AI agent to use a **GitHub App's** fine-grained permissions, distinct bot identity (for author/reviewer separation), and short-lived installation access tokens.

## Features

- **Auto-Refresh & Recovery**: Parses `expires_at` from GitHub's token response, refreshes proactively 5 minutes before expiry (~55 minutes on 1-hour tokens) behind an async lock, and retries once automatically on `401 Unauthorized`.
- **Optional Least-Privilege Scoping**: Optionally narrow installation tokens to specific repositories (`GH_REPOSITORIES`) and permissions (`GH_PERMISSIONS`).
- **Streamable HTTP Bridge**: Forwards `Accept: application/json, text/event-stream`, tracks `Mcp-Session-Id` and `MCP-Protocol-Version`, streams SSE responses incrementally, and transparently re-initializes expired sessions on `404`.
- **Concurrent & Persistent Transport**: Reuses a single `httpx.AsyncClient` connection pool and dispatches non-handshake JSON-RPC requests concurrently (bounded by `GH_MAX_CONCURRENCY`).
- **Safe Logging**: Logs exclusively to `stderr` and never prints installation tokens even at `LOG_LEVEL=DEBUG`.

## Prerequisites

- **Python 3.9+** (or Nix flakes)
- A **GitHub App** registered in your organization with the necessary permissions (e.g., `Contents: Read/Write`, `Pull requests: Read/Write`, `Metadata: Read-only`).
- The App must be **installed** on the target organization or repositories.

## Installation

### With pip

```bash
git clone https://github.com/incognita-labs/github-mcp-shim.git
cd github-mcp-shim
pip install .
```

### With Nix

```bash
nix build github:incognita-labs/github-mcp-shim
# or run directly:
nix run github:incognita-labs/github-mcp-shim
```

Or add it as a flake input + overlay in a project's `flake.nix`:

```nix
inputs.github-mcp-shim = {
  url = "github:incognita-labs/github-mcp-shim";
  inputs.nixpkgs.follows = "nixpkgs";
};
# Add `inputs.github-mcp-shim.overlays.default` to `overlays`,
# then include `github-mcp-shim` in your devShell `packages`.
```

## Finding Your Credentials

| Identifier          | Where to find it                                                                                                                                                                               |
| :------------------ | :--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Client ID**       | Found on the **General** settings page of your GitHub App (e.g., `Iv23liABC123`).                                                                                                              |
| **Private Key**     | Generate and download the `.pem` file from the **General** settings page.                                                                                                                      |
| **Installation ID** | Navigate to your Org Settings > **Installed GitHub Apps** > Click **Configure** next to your app. The ID is the **numeric string at the end of the URL** (e.g., `.../installations/12345678`). |

## Configuration

### Environment Variables

| Variable              | Required | Default                             | Description                                                                                             |
| :-------------------- | :------- | :---------------------------------- | :------------------------------------------------------------------------------------------------------ |
| `GH_CLIENT_ID`        | Yes      | —                                   | GitHub App Client ID (`iss` claim for JWT signing).                                                     |
| `GH_INSTALLATION_ID`  | Yes      | —                                   | Target GitHub App installation ID.                                                                      |
| `GH_PRIVATE_KEY_PATH` | Yes      | —                                   | Absolute path to the GitHub App `.pem` private key file.                                                |
| `GH_REMOTE_MCP_URL`   | No       | `https://api.githubcopilot.com/mcp` | Remote MCP Streamable HTTP endpoint.                                                                    |
| `GH_REQUEST_TIMEOUT`  | No       | `60.0`                              | Upstream HTTP request timeout in seconds.                                                               |
| `GH_MAX_CONCURRENCY`  | No       | `8`                                 | Maximum concurrent in-flight MCP requests.                                                              |
| `GH_REPOSITORIES`     | No       | _(all installed)_                   | Comma-separated repository names to scope minted tokens to.                                             |
| `GH_PERMISSIONS`      | No       | _(all granted)_                     | JSON object of GitHub App permission overrides (e.g., `'{"contents":"read","pull_requests":"write"}'`). |
| `LOG_LEVEL`           | No       | `INFO`                              | Stderr logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`).                                             |

### MCP Client Example (Claude Desktop / CLI)

```json
{
  "mcpServers": {
    "github-app-agent": {
      "command": "github-mcp-shim",
      "env": {
        "GH_CLIENT_ID": "YOUR_CLIENT_ID",
        "GH_INSTALLATION_ID": "YOUR_INSTALL_ID",
        "GH_PRIVATE_KEY_PATH": "/absolute/path/to/your-app.private-key.pem",
        "GH_REMOTE_MCP_URL": "https://api.githubcopilot.com/mcp"
      }
    }
  }
}
```

### Security Note

Keep your `.pem` private key file secure. Anyone with access to this file and your Client ID can impersonate your app installation within its granted (or configured) scope.
