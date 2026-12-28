"""The MCP transport rejects unauthenticated requests before any tool logic.

Builds a throwaway FastMCP server through MCC's own `get_provider()` for the
`api_key` backend (the module-level `mcp` is built once at import under the
suite's dev-admin mode, which has no provider) and talks to it over ASGI.
"""

import httpx
import pytest
from fastmcp import FastMCP

from mcc.auth import backend

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


@pytest.fixture
async def api_key_client(monkeypatch):
    # Patch the settings object get_provider() actually reads: test_settings
    # reloads mcc.settings, which leaves mcc.settings.settings a different object.
    monkeypatch.setattr(backend.settings, "AUTH", "api_key")
    server = FastMCP("transport-auth-test", auth=backend.get_provider())
    app = server.http_app(transport="streamable-http")
    # No lifespan: a 401 is returned by the auth layer before the session
    # manager is needed, and entering it in a fixture breaks anyio's task rules.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


class TestMcpEndpointAuth:
    async def test_missing_token_returns_401(self, api_key_client):
        response = await api_key_client.post("/mcp", json=_INITIALIZE, headers=_HEADERS)
        assert response.status_code == 401
        assert response.headers["www-authenticate"].startswith("Bearer")

    async def test_bogus_bearer_token_returns_401(self, api_key_client):
        response = await api_key_client.post(
            "/mcp",
            json=_INITIALIZE,
            headers={**_HEADERS, "Authorization": "Bearer not-a-real-key"},
        )
        assert response.status_code == 401
