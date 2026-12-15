"""The MCP endpoint of the Web API: access-token check, request limits, and tool calls over Streamable HTTP."""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx2
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from agent.mcp import server as mcp_server

BASE_URL = "http://localhost:8000"
TOKENS = {"token-a": 1, "token-b": 2}
# Noon in Shanghai: twelve hours to the next day.
NOON = datetime(2026, 12, 10, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()


@pytest.fixture()
def api(agent_dependency_stubs, monkeypatch):  # noqa: ANN001
    monkeypatch.delitem(sys.modules, "app.api", raising=False)
    api_mod = importlib.import_module("app.api")

    def verify(token):  # noqa: ANN001
        if token not in TOKENS:
            raise HTTPException(status_code=401, detail="invalid")
        return {"id": TOKENS[token], "email": f"{token}@example.com"}

    monkeypatch.setattr(api_mod.mcp_http.access_token_service, "verify_token", verify)
    return api_mod


@pytest.fixture()
def calls(api, monkeypatch):  # noqa: ANN001
    recorded = []

    def call_tool(name, arguments, *, transport="stdio", token_id=None):  # noqa: ANN001
        recorded.append((name, arguments, transport, token_id))
        return {"status": "error", "text": "no stories"}

    monkeypatch.setattr(mcp_server, "call_tool", call_tool)
    monkeypatch.setattr(mcp_server, "load_collection_start", lambda: None)
    return recorded


@pytest.fixture()
def clock(api):  # noqa: ANN001
    now = [NOON]
    api.mcp_endpoint.counter = api.mcp_http.RequestCounter(clock=lambda: now[0])
    return now


@pytest.fixture()
def client(api, calls):  # noqa: ANN001
    with TestClient(api.app, base_url=BASE_URL, follow_redirects=False) as test_client:
        yield test_client


def _call(client, token=None, host=None):  # noqa: ANN001
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if host is not None:
        headers["Host"] = host
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_news", "arguments": {"query": "Genie 4"}}}
    return client.post("/mcp", json=body, headers=headers)


def test_requests_without_a_valid_token_get_401_and_run_nothing(client, calls):  # noqa: ANN001
    for response in (_call(client), _call(client, "unknown")):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert calls == []


def test_other_routes_are_unchanged(client):  # noqa: ANN001
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/missing").status_code == 404


def test_only_post_is_served(client, calls):  # noqa: ANN001
    # Without a token: were the method not checked first, this would be a 401, and with a token the transport would
    # hold the request open.
    response = client.get("/mcp", headers={"Accept": "text/event-stream"})
    assert (response.status_code, response.headers["Allow"]) == (405, "POST")


def test_the_public_host_is_served_and_an_unlisted_host_is_not(api, client, calls):  # noqa: ANN001
    public = urlsplit(api.mcp_http.security.API_BASE_URL).netloc
    assert _call(client, "token-a", host=public).status_code == 200
    assert 400 <= _call(client, "token-a", host="unlisted.example").status_code < 500
    assert len(calls) == 1


def test_per_minute_limit_is_per_token_and_slides(api, client, calls, clock, monkeypatch):  # noqa: ANN001
    monkeypatch.setattr(api.mcp_http, "MCP_RATE_LIMIT", 2)
    monkeypatch.setattr(api.mcp_http, "MCP_DAILY_LIMIT", 3)
    assert _call(client, "token-a").status_code == 200
    clock[0] += 10
    assert _call(client, "token-a").status_code == 200
    clock[0] += 10
    limited = _call(client, "token-a")
    assert (limited.status_code, limited.headers["Retry-After"]) == (429, "40")
    assert "per minute" in limited.json()["detail"]
    assert _call(client, "token-b").status_code == 200
    # The rejected request took no room in the window or the day, so a third request fits both.
    clock[0] += 40
    assert _call(client, "token-a").status_code == 200
    assert [token_id for *_, token_id in calls] == [1, 1, 2, 1]


def test_daily_limits_per_token_and_in_total_restart_next_day(api, client, calls, clock, monkeypatch):  # noqa: ANN001
    monkeypatch.setattr(api.mcp_http, "MCP_DAILY_LIMIT", 2)
    monkeypatch.setattr(api.mcp_http, "MCP_DAILY_LIMIT_TOTAL", 3)
    assert [_call(client, "token-a").status_code for _ in range(2)] == [200, 200]
    per_token = _call(client, "token-a")
    assert (per_token.status_code, per_token.headers["Retry-After"]) == (429, "43200")
    assert per_token.json()["detail"].startswith("Daily limit") and "this token" in per_token.json()["detail"]
    # The rejected request did not count toward the total either.
    assert _call(client, "token-b").status_code == 200
    total = _call(client, "token-b")
    assert (total.status_code, total.headers["Retry-After"]) == (429, "43200")
    assert "all tokens" in total.json()["detail"]
    assert len(calls) == 3

    clock[0] += 12 * 3600
    assert [_call(client, token).status_code for token in ("token-a", "token-a", "token-b")] == [200, 200, 200]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_tool_call_over_streamable_http_carries_the_token_id(api, calls, mode):  # noqa: ANN001
    async def session():
        async with api.app.router.lifespan_context(api.app):
            transport = httpx2.ASGITransport(app=api.app)
            async with httpx2.AsyncClient(transport=transport, base_url=BASE_URL,
                                          headers={"Authorization": "Bearer token-b"}) as http:
                async with Client(streamable_http_client(f"{BASE_URL}/mcp", http_client=http), mode=mode) as mcp:
                    listed = await mcp.list_tools()
                    called = await mcp.call_tool("search_news", {"query": "Genie 4"})
        return listed, called

    listed, called = asyncio.run(session())

    assert [tool.name for tool in listed.tools] == ["search_news", "browse_news", "read_articles"]
    assert calls == [("search_news", {"query": "Genie 4"}, "http", 2)]
    assert ([block.text for block in called.content], called.structured_content, called.is_error) == (
        ["no stories"], None, True)
