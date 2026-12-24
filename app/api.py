"""Web API entrypoint: FastAPI routes and response adapters."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import uuid
from contextlib import asynccontextmanager

from common.script_env import load_env

load_env()

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from agent import memory
from app import rate_limit, security
from app.schemas import (
    AccessRequest,
    ChatRequest,
    ChatResponse,
    FollowRequest,
    QuotaResponse,
)
from app import access_token_service, chat_service, mcp_http
from common.db import close_db_pool, init_db_pool

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # A turn holds a worker thread until its model call returns; the default of cpu count + 4 threads is soon used up.
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(32))
    init_db_pool()
    logger.info("数据库连接池已初始化")
    try:
        async with mcp_endpoint.run():
            yield
    finally:
        close_db_pool()
        logger.info("数据库连接池已关闭")


app = FastAPI(title="TechNews Agent API", docs_url=None, redoc_url=None, lifespan=lifespan)

# Inside CORSMiddleware, so that the page can read the 413.
app.add_middleware(RequestBodyLimitMiddleware, max_body_size=65536)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv("CORS_ORIGINS", "*").split(","),
    allow_methods=["POST", "GET", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

mcp_endpoint = mcp_http.McpEndpoint()
app.add_route("/mcp", mcp_endpoint)

_bearer_scheme = HTTPBearer()


def _verify_token(credentials: HTTPAuthorizationCredentials = Depends(_bearer_scheme)) -> dict:
    return access_token_service.verify_token(credentials.credentials)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/request-access")
def request_access(body: AccessRequest):
    rate_limit.check_access_mail_limit(str(body.email))
    return access_token_service.request_access_token(str(body.email))


@app.get("/quota", response_model=QuotaResponse)
def get_quota(token_info: dict = Depends(_verify_token)):
    return access_token_service.get_quota(token_info["token"])


@app.get("/approve/{record_id}", response_class=HTMLResponse)
def approve_page(
    record_id: int,
    tier: int | None = Query(default=None),
    exp: int | None = Query(default=None),
    sig: str | None = Query(default=None),
):
    """管理员打开审批页：仅展示确认按钮，不执行状态变更。"""
    if not security.APPROVE_LINK_SECRET.strip():
        logger.error("APPROVE_LINK_SECRET 未配置，拒绝审批请求")
        return HTMLResponse("<h2>服务配置错误</h2><p>审批密钥未配置。</p>", status_code=503)
    if not security.is_valid_approve_signature(record_id, tier, exp, sig):
        return HTMLResponse("<h2>审批链接无效或已过期</h2>", status_code=403)
    return HTMLResponse(security.render_approve_confirmation_page(record_id, int(tier), int(exp), str(sig)))


@app.post("/approve/{record_id}", response_class=HTMLResponse)
def approve(
    record_id: int,
    tier: int | None = Query(default=None),
    exp: int | None = Query(default=None),
    sig: str | None = Query(default=None),
):
    """管理员确认后执行审批：提升用户额度。"""
    if not security.APPROVE_LINK_SECRET.strip():
        logger.error("APPROVE_LINK_SECRET 未配置，拒绝审批请求")
        return HTMLResponse("<h2>服务配置错误</h2><p>审批密钥未配置。</p>", status_code=503)
    if not security.is_valid_approve_signature(record_id, tier, exp, sig):
        return HTMLResponse("<h2>审批链接无效或已过期</h2>", status_code=403)

    html, status_code = access_token_service.approve_access_request(record_id, int(tier))
    return HTMLResponse(html, status_code=status_code)


@app.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest, token_info: dict = Depends(_verify_token)):
    rate_limit.check_rate_limit(int(token_info["id"]))
    request_id = uuid.uuid4().hex
    return await chat_service.handle_chat_request(body, token_info, request_id)


@app.post("/chat-stream")
async def chat_stream(body: ChatRequest, token_info: dict = Depends(_verify_token)):
    """SSE chat endpoint: emits status updates then final payload."""
    rate_limit.check_rate_limit(int(token_info["id"]))
    request_id = uuid.uuid4().hex
    # Preparing a turn queries the database and may send the quota mail, so it runs off the event loop.
    turn = await asyncio.to_thread(chat_service.prepare_chat_turn, body, token_info, request_id, is_streamed=True)
    return chat_service.TurnStreamResponse(turn)


@app.post("/chat-stream/{request_id}/stop")
def stop_chat_stream(request_id: str, token_info: dict = Depends(_verify_token)):
    if not chat_service.stop_turn(request_id, token_id=int(token_info["id"])):
        raise HTTPException(status_code=404, detail="chat_turn_not_running")
    return {"status": "stopping", "request_id": request_id}


@app.get("/threads")
def get_threads(token_info: dict = Depends(_verify_token)):
    return {"threads": chat_service.list_threads(token_id=int(token_info["id"]))}


@app.get("/history/{thread_id}")
def get_history(thread_id: str, token_info: dict = Depends(_verify_token)):
    messages = chat_service.load_thread_history_or_404(
        thread_id,
        token_id=int(token_info["id"]),
        limit=chat_service.WEB_HISTORY_DISPLAY_LIMIT,
    )
    return {"thread_id": thread_id, "messages": messages}


@app.delete("/history/{thread_id}")
def delete_history(thread_id: str, token_info: dict = Depends(_verify_token)):
    chat_service.delete_thread_or_404(thread_id, token_id=int(token_info["id"]))
    return {"status": "deleted", "thread_id": thread_id}


@app.get("/follows")
def get_follows(token_info: dict = Depends(_verify_token)):
    follows = memory.list_follows(chat_service.user_key(token_info), memory.MAX_FOLLOWS)
    return {"follows": [
        {"follow_id": follow.follow_id, "query": follow.query, "last_checked_at": follow.last_checked_at}
        for follow in follows
    ]}


@app.post("/follows")
def add_follow(body: FollowRequest, token_info: dict = Depends(_verify_token)):
    try:
        follow = memory.add_follow(chat_service.user_key(token_info), body.query)
    except memory.FollowLimitError:
        raise HTTPException(status_code=409, detail="follow_limit_reached") from None
    except memory.FollowQueryError:
        raise HTTPException(status_code=503, detail="follow_query_unavailable") from None
    except ValueError:
        raise HTTPException(status_code=422, detail="follow_query_invalid") from None
    return {"follow_id": follow.follow_id, "query": follow.query, "last_checked_at": follow.last_checked_at}


@app.delete("/follows/{follow_id}")
def delete_follow(follow_id: int, token_info: dict = Depends(_verify_token)):
    if not memory.remove_follow(chat_service.user_key(token_info), follow_id):
        raise HTTPException(status_code=404, detail="follow_not_found")
    return {"status": "deleted", "follow_id": follow_id}
