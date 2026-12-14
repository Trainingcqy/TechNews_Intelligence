"""The NewsDB MCP server over Streamable HTTP: access-token check and request limits in front of the SDK transport."""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from datetime import time as day_start
from threading import Lock
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import anyio
from fastapi import HTTPException
from fastapi.security.utils import get_authorization_scheme_param
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from agent.mcp import build_newsdb_server
from agent.mcp.server import TOKEN_ID_STATE_KEY
from app import access_token_service, security

MCP_RATE_LIMIT = int(os.getenv("MCP_RATE_LIMIT", "30"))
MCP_DAILY_LIMIT = int(os.getenv("MCP_DAILY_LIMIT", "300"))
MCP_DAILY_LIMIT_TOTAL = int(os.getenv("MCP_DAILY_LIMIT_TOTAL", "2000"))
RATE_WINDOW = 60
DAY_ZONE = ZoneInfo("Asia/Shanghai")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

# In stateless mode the transport logs the end of a session at INFO after every request.
logging.getLogger("mcp.server.streamable_http").setLevel(logging.WARNING)


class RequestCounter:
    """Per-token and total request counts in process memory; daily counts restart each Shanghai calendar day."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = Lock()
        self._day: date | None = None
        self._recent_times_by_token: dict[int, list[float]] = {}
        self._daily_count_by_token: dict[int, int] = {}
        self._total = 0

    def admit(self, token_id: int) -> tuple[str, int] | None:
        """Count the request, or return the exceeded limit and its Retry-After seconds without counting it."""
        now = self._clock()
        day = datetime.fromtimestamp(now, DAY_ZONE).date()
        with self._lock:
            if day != self._day:
                self._day = day
                self._daily_count_by_token.clear()
                self._total = 0
                self._recent_times_by_token = {
                    key: times for key, times in self._recent_times_by_token.items() if now - times[-1] < RATE_WINDOW
                }
            # The daily limits come first: once one is reached, waiting out the minute window does not help.
            tomorrow = datetime.combine(day + timedelta(days=1), day_start(), DAY_ZONE)
            until_tomorrow = _seconds(tomorrow.timestamp() - now)
            if self._daily_count_by_token.get(token_id, 0) >= MCP_DAILY_LIMIT:
                return f"Daily limit of {MCP_DAILY_LIMIT} requests for this token reached.", until_tomorrow
            if self._total >= MCP_DAILY_LIMIT_TOTAL:
                return f"Daily limit of {MCP_DAILY_LIMIT_TOTAL} requests across all tokens reached.", until_tomorrow
            recent_times = [t for t in self._recent_times_by_token.get(token_id, []) if now - t < RATE_WINDOW]
            if len(recent_times) >= MCP_RATE_LIMIT:
                return (f"Limit of {MCP_RATE_LIMIT} requests per minute for this token reached.",
                        _seconds(recent_times[0] + RATE_WINDOW - now))
            self._recent_times_by_token[token_id] = [*recent_times, now]
            self._daily_count_by_token[token_id] = self._daily_count_by_token.get(token_id, 0) + 1
            self._total += 1
            return None


def _seconds(delay: float) -> int:
    return max(1, math.ceil(delay))


def _transport_security() -> TransportSecuritySettings:
    public = urlsplit(security.API_BASE_URL)
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[public.netloc, *(f"{host}:*" for host in _LOCAL_HOSTS)],
        allowed_origins=[f"{public.scheme}://{public.netloc}", *(f"http://{host}:*" for host in _LOCAL_HOSTS)],
    )


class McpEndpoint:
    """ASGI endpoint for /mcp: checks the bearer token and the limits, then hands the request to the SDK transport."""

    def __init__(self) -> None:
        self.counter = RequestCounter()
        self._session_manager: StreamableHTTPSessionManager | None = None

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        # A session manager runs only once, while the app's lifespan can be entered again in the same process.
        manager = StreamableHTTPSessionManager(build_newsdb_server(), json_response=True, stateless=True,
                                               security_settings=_transport_security())
        async with manager.run():
            self._session_manager = manager
            try:
                yield
            finally:
                self._session_manager = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Stateless: there is no stream to open with GET and no session to end with DELETE, and the transport would
        # hold a GET open until the client leaves.
        if scope["method"] != "POST":
            response = JSONResponse({"detail": "Method not allowed."}, status_code=405, headers={"Allow": "POST"})
            await response(scope, receive, send)
            return
        scheme, token = get_authorization_scheme_param(Headers(scope=scope).get("authorization"))
        if scheme.lower() != "bearer" or not token:
            await _unauthorized("Missing bearer access token.")(scope, receive, send)
            return
        try:
            token_info = await anyio.to_thread.run_sync(access_token_service.verify_token, token)
        except HTTPException:
            await _unauthorized("Invalid access token.")(scope, receive, send)
            return
        token_id = int(token_info["id"])
        exceeded = self.counter.admit(token_id)
        if exceeded is not None:
            detail, retry_after = exceeded
            response = JSONResponse({"detail": detail}, status_code=429, headers={"Retry-After": str(retry_after)})
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})[TOKEN_ID_STATE_KEY] = token_id
        await self._session_manager.handle_request(scope, receive, send)


def _unauthorized(detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
