"""Chat orchestration shared by regular and SSE HTTP endpoints."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from dataclasses import asdict, dataclass, field
from typing import AsyncIterator, Callable

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from agent import Answer, Progress, memory, run_turn
from agent.config import zone_named
from agent.context import model_history_item, process_dict, user_history_item
from app import streaming
from app.schemas import ChatRequest, ChatResponse, ProcessRecord, SourceItem
from app import quota_service
from app.conversations import (
    ConversationThreadNotFoundError,
    append_message_for_token,
    create_thread,
    delete_thread_for_token,
    list_threads_for_token,
    load_history_for_token,
    load_last_turn_for_token,
    load_messages_for_token,
    replace_last_turn_for_token,
)

logger = logging.getLogger(__name__)

HISTORY_LOAD_LIMIT = 40
HISTORY_READER_LIMIT = 400
WEB_HISTORY_DISPLAY_LIMIT = 200
WEB_THREAD_LIST_LIMIT = 100
THREAD_NOT_FOUND_DETAIL = "conversation_thread_not_found"
SERVICE_UNAVAILABLE_DETAIL = "服务暂时不可用，请稍后重试"


@dataclass(frozen=True)
class ChatTurn:
    body: ChatRequest
    token_info: dict
    request_id: str
    thread_id: str
    history: list[dict]
    user_key: str
    reservation: dict
    replace_ids: tuple[int, int] | None = None  # user and model message ids of the last turn this one replaces
    stop: threading.Event = field(default_factory=threading.Event)


# Streamed turns running in this process: the owning token id and the turn's stop event.
_running_turn_by_request_id: dict[str, tuple[int, threading.Event]] = {}


def stop_turn(request_id: str, *, token_id: int) -> bool:
    """Set the stop event of a streamed turn the token owns; False when no such turn is running."""
    entry = _running_turn_by_request_id.get(request_id)
    if entry is None or entry[0] != token_id:
        return False
    entry[1].set()
    return True


def normalize_request_thread_id(thread_id: str | None) -> str | None:
    value = str(thread_id or "").strip()
    return value or None


def load_thread_history_or_404(
    thread_id: str, *, token_id: int, limit: int | None = None
) -> list[dict]:
    try:
        return load_history_for_token(
            thread_id,
            token_id,
            limit=limit if limit is not None else HISTORY_LOAD_LIMIT,
        )
    except ConversationThreadNotFoundError:
        raise HTTPException(status_code=404, detail=THREAD_NOT_FOUND_DETAIL) from None


def list_threads(*, token_id: int) -> list[dict]:
    return list_threads_for_token(token_id, limit=WEB_THREAD_LIST_LIMIT)


def delete_thread_or_404(thread_id: str, *, token_id: int) -> None:
    try:
        delete_thread_for_token(thread_id, token_id)
    except ConversationThreadNotFoundError:
        raise HTTPException(status_code=404, detail=THREAD_NOT_FOUND_DETAIL) from None


def load_last_turn_or_error(thread_id: str | None, *, token_id: int) -> tuple[int, int]:
    if thread_id is None:
        raise HTTPException(status_code=422, detail="replace_last_requires_thread")
    try:
        turn_ids = load_last_turn_for_token(thread_id, token_id)
    except ConversationThreadNotFoundError:
        raise HTTPException(status_code=404, detail=THREAD_NOT_FOUND_DETAIL) from None
    if turn_ids is None:
        raise HTTPException(status_code=409, detail="last_turn_not_replaceable")
    return turn_ids


def user_key(token_info: dict) -> str:
    return "email:" + token_info["email"]


def thread_subject(message: str) -> str | None:
    return str(message or "").strip()[:80] or None


def create_thread_for_request(body: ChatRequest, token_info: dict) -> str:
    subject = thread_subject(body.message)
    metadata = {
        "channel": "web",
        "email": str(token_info.get("email", "") or ""),
        "token_id": token_info.get("id"),
    }
    row = create_thread(channel="web", subject=subject, metadata=metadata)
    thread_id = str(row.get("thread_id", "")).strip()
    if not thread_id:
        raise RuntimeError("conversation thread creation returned empty thread_id")
    return thread_id


def persist_conversation_turn(
    *,
    thread_id: str,
    token_id: int,
    user_message: str,
    answer: Answer,
    request_id: str,
    replace_ids: tuple[int, int] | None = None,
    check_times: dict[int, str | None] | None = None,
) -> None:
    metadata = {"request_id": request_id, **({"check_times": check_times} if check_times else {})}
    messages = [user_history_item(user_message), model_history_item(answer)]
    if replace_ids is not None:
        replace_last_turn_for_token(
            thread_id, token_id, replace_ids, messages, subject=thread_subject(user_message), metadata=metadata
        )
        return
    for message in messages:
        append_message_for_token(thread_id, token_id, message, metadata=metadata)


def _load_turn_history(
    thread_id: str | None, token_id: int, replace_ids: tuple[int, int] | None, replace_question: str | None
) -> list[dict]:
    """The history the model sees: none for a new thread, and without the turn being replaced."""
    if replace_ids is not None:
        # The turn being replaced is the last two messages.
        messages = load_thread_history_or_404(thread_id, token_id=token_id, limit=HISTORY_LOAD_LIMIT + 2)
        if replace_question is not None and messages[-2]["parts"][0]["text"].strip() != replace_question.strip():
            raise HTTPException(status_code=409, detail="last_turn_not_replaceable")
        return messages[:-2]
    return load_thread_history_or_404(thread_id, token_id=token_id) if thread_id else []


def prepare_chat_turn(body: ChatRequest, token_info: dict, request_id: str, *, is_streamed: bool = False) -> ChatTurn:
    thread_id = normalize_request_thread_id(body.thread_id)
    token_id = int(token_info["id"])
    replace_ids = load_last_turn_or_error(thread_id, token_id=token_id) if body.replace_last else None
    history = _load_turn_history(thread_id, token_id, replace_ids, body.replace_question)
    is_turn_running = any(owner == token_id for owner, _ in list(_running_turn_by_request_id.values()))
    reservation = quota_service.reserve_quota_or_notify_403(token_info, is_turn_running=is_turn_running)
    logger.info(
        "[%s] %s: request_id=%s message=%s...",
        token_info["email"],
        "对话(流式)" if is_streamed else "对话",
        request_id,
        body.message[:50],
    )
    if thread_id is None:
        try:
            thread_id = create_thread_for_request(body, token_info)
        except Exception:
            quota_service.refund_reserved_quota(token_info)
            raise

    return ChatTurn(
        body=body,
        token_info=token_info,
        request_id=request_id,
        thread_id=thread_id,
        history=history,
        user_key=user_key(token_info),
        reservation=reservation,
        replace_ids=replace_ids,
    )


def run_agent_turn(turn: ChatTurn, *, on_event: Callable[[Progress], None] | None = None) -> Answer:
    token_id = int(turn.token_info["id"])
    # The turn being replaced is left out, as it is from the history the model sees.
    replaced_ids = set(turn.replace_ids or ())
    if turn.replace_ids:
        memory.restore_check_times(turn.user_key, turn.replace_ids[1])
    answer = run_turn(
        turn.body.message,
        turn.history,
        channel="web",
        thread_id=turn.thread_id,
        request_id=turn.request_id,
        user_key=turn.user_key,
        zone=zone_named(turn.body.timezone),
        on_event=on_event,
        stop=turn.stop,
        history_reader=lambda: [message for message in load_messages_for_token(token_id, limit=HISTORY_READER_LIMIT)
                                if message["id"] not in replaced_ids],
    )
    # An error turn is not kept: its text would reach later turns as a model message. Telegram and the CLI
    # leave it out of their history too. A stopped turn has no answer to keep.
    if answer.status not in ("error", "stopped"):
        persist_conversation_turn(
            thread_id=turn.thread_id,
            token_id=token_id,
            user_message=turn.body.message,
            answer=answer,
            request_id=turn.request_id,
            replace_ids=turn.replace_ids,
            check_times=memory.check_times(turn.user_key) if answer.followed_queries else None,
        )
    if answer.status == "answered":
        memory.record_turn(turn.user_key, answer)
    return answer


def chat_response(turn: ChatTurn, answer: Answer) -> ChatResponse:
    if answer.status == "answered":
        remaining = max(int(turn.reservation["remaining"]), 0)
        status = quota_service.status_from_reservation(turn.reservation)
    else:
        remaining = quota_service.remaining_after_refund(turn.reservation)
        status = "active"
    return ChatResponse(
        reply=answer.text,
        thread_id=turn.thread_id,
        kind=answer.status,
        sources=[SourceItem(**asdict(source)) for source in answer.sources],
        process=None if answer.process is None else ProcessRecord(**process_dict(answer.process)),
        remaining=remaining,
        quota=int(turn.reservation["quota"]),
        unlimited=bool(turn.reservation.get("unlimited", False)),
        status=status,
    )


async def _refund_quota(token_info: dict) -> None:
    # Shielded: a request cancelled while the refund waits for a worker thread would otherwise cancel the refund.
    await asyncio.shield(asyncio.to_thread(quota_service.refund_reserved_quota, token_info))


async def handle_chat_request(body: ChatRequest, token_info: dict, request_id: str) -> ChatResponse:
    turn = await asyncio.to_thread(prepare_chat_turn, body, token_info, request_id)
    try:
        answer = await asyncio.to_thread(run_agent_turn, turn)
    except (HTTPException, asyncio.CancelledError):
        # Synchronous: in a cancelled request another await can be cancelled before the refund runs.
        quota_service.refund_reserved_quota(token_info)
        raise
    except Exception as e:
        await _refund_quota(token_info)
        logger.error(
            "[%s] 处理失败: request_id=%s error=%s",
            token_info["email"],
            request_id,
            e,
        )
        raise HTTPException(status_code=500, detail=SERVICE_UNAVAILABLE_DETAIL)

    if answer.status == "answered":
        await asyncio.to_thread(quota_service.mark_quota_exhausted_and_notify, token_info, turn.reservation)
    else:
        await _refund_quota(token_info)
    if answer.status == "error":
        raise HTTPException(status_code=503, detail=answer.text)
    return chat_response(turn, answer)


def _run_turn_and_settle_quota(turn: ChatTurn, on_event: Callable[[Progress], None]) -> Answer | None:
    """Run the turn and keep its quota unit only when it is answered; None when the turn failed."""
    try:
        answer = run_agent_turn(turn, on_event=on_event)
    except Exception as exc:
        quota_service.refund_reserved_quota(turn.token_info)
        logger.error(
            "[%s] 处理失败: request_id=%s error=%s",
            turn.token_info["email"],
            turn.request_id,
            exc,
        )
        return None
    if answer.status != "answered":
        quota_service.refund_reserved_quota(turn.token_info)
    return answer


def _run_streamed_turn(turn: ChatTurn, loop: asyncio.AbstractEventLoop, item_queue: asyncio.Queue) -> None:
    """Run the turn and settle its quota, queueing each progress event and then the end of the turn.

    The end of the turn is the Answer, or None when the turn failed. It is queued after the turn is persisted and
    its quota settled, and also when settling raises, so the stream always ends.
    """
    def queue_item(item: Progress | Answer | None) -> None:
        loop.call_soon_threadsafe(item_queue.put_nowait, item)

    answer = None
    try:
        answer = _run_turn_and_settle_quota(turn, queue_item)
    except Exception:
        logger.exception("[%s] 处理失败: request_id=%s", turn.token_info["email"], turn.request_id)
    finally:
        _running_turn_by_request_id.pop(turn.request_id, None)
        queue_item(answer)
    # After the answer is on its way: the mails take seconds.
    if answer is not None and answer.status == "answered":
        quota_service.mark_quota_exhausted_and_notify(turn.token_info, turn.reservation)


async def _relay_turn_events(turn: ChatTurn, item_queue: asyncio.Queue) -> AsyncIterator[str]:
    yield streaming.format_sse_event("start", {"request_id": turn.request_id})
    while isinstance(item := await item_queue.get(), Progress):
        yield streaming.format_progress_event(item)
    if item is None:
        yield streaming.format_sse_event("error", {"detail": SERVICE_UNAVAILABLE_DETAIL, "status_code": 500})
        return
    yield streaming.format_sse_event("final", chat_response(turn, item).model_dump())


class TurnStreamResponse(StreamingResponse):
    """The SSE response of a streamed turn.

    The worker thread running the turn is submitted when the response is built, so it runs and settles the quota
    even when the page goes away before the response starts. The response ending stops the turn.
    """

    def __init__(self, turn: ChatTurn) -> None:
        self._stop = turn.stop
        loop = asyncio.get_running_loop()
        item_queue: asyncio.Queue = asyncio.Queue()
        _running_turn_by_request_id[turn.request_id] = (int(turn.token_info["id"]), turn.stop)
        # The future is never awaited or cancelled: a queued executor job that is cancelled never runs.
        loop.run_in_executor(None, contextvars.copy_context().run, _run_streamed_turn, turn, loop, item_queue)
        super().__init__(
            _relay_turn_events(turn, item_queue),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A page that goes away before the final event stops the turn, as the stop button does. After the final
            # event the worker is done and nothing reads the flag.
            self._stop.set()
