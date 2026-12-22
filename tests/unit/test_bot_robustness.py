"""Unit tests for Telegram bot transport-layer robustness."""

from __future__ import annotations

import asyncio
import importlib
import os
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture()
def bot_mod(
    agent_dependency_stubs,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delitem(sys.modules, "app.bot", raising=False)
    return importlib.import_module("app.bot")


@pytest.fixture(autouse=True)
def reset_bot_runtime_state(bot_mod):  # noqa: ANN001
    env = os.environ.copy()
    bot_mod.request_times_by_chat.clear()
    yield
    os.environ.clear()
    os.environ.update(env)
    bot_mod.request_times_by_chat.clear()
    bot_mod.history_by_chat.clear()
    bot_mod.history_limit_by_chat.clear()


class _FakeMessage:
    def __init__(self, fail_html: bool = False, fail_count: int = 0):
        self.fail_html = fail_html
        self.fail_count = fail_count
        self.calls: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.calls.append((text, kwargs))
        if self.fail_count > 0:
            self.fail_count -= 1
            raise RuntimeError("transient")
        if self.fail_html and kwargs.get("parse_mode") == "HTML":
            raise ValueError("bad html")
        return types.SimpleNamespace(message_id=len(self.calls))


class _ThinkingMessage:
    def __init__(self):
        self.edits: list[str] = []

    async def delete(self):
        return None

    async def edit_text(self, text: str):
        self.edits.append(text)
        return None


def _source(n: int, url: str, title: str):
    from agent.types import Source

    return Source(n=n, url=url, title=title, source="Pub", published_at="2026-11-12")


def _answer(status: str = "answered", text: str = "", sources=()):
    from agent.types import Answer

    return Answer(status=status, text=text, sources=tuple(sources))


def test_reply_text_with_retry_succeeds_after_transient_failures(bot_mod) -> None:  # noqa: ANN001
    os.environ["BOT_SEND_RETRY_ATTEMPTS"] = "3"
    os.environ["BOT_SEND_RETRY_BASE_SEC"] = "0.1"
    msg = _FakeMessage(fail_count=2)
    with patch.object(bot_mod.asyncio, "sleep", new=AsyncMock()):
        asyncio.run(bot_mod._reply_text_with_retry(msg, "hello"))  # pylint: disable=protected-access
    assert len(msg.calls) == 3


def test_reply_text_with_retry_raises_after_max_attempts(bot_mod) -> None:  # noqa: ANN001
    os.environ["BOT_SEND_RETRY_ATTEMPTS"] = "1"
    os.environ["BOT_SEND_RETRY_BASE_SEC"] = "0.1"
    msg = _FakeMessage(fail_count=5)
    with patch.object(bot_mod.asyncio, "sleep", new=AsyncMock()):
        with pytest.raises(RuntimeError):
            asyncio.run(bot_mod._reply_text_with_retry(msg, "hello"))  # pylint: disable=protected-access
    assert len(msg.calls) == 2


def test_reply_text_with_retry_does_not_resend_a_message_telegram_rejects(bot_mod) -> None:  # noqa: ANN001
    from telegram.error import BadRequest

    class _RejectedMessage(_FakeMessage):
        async def reply_text(self, text: str, **kwargs):
            self.calls.append((text, kwargs))
            raise BadRequest("Can't parse entities")

    os.environ["BOT_SEND_RETRY_ATTEMPTS"] = "3"
    msg = _RejectedMessage()
    with patch.object(bot_mod.asyncio, "sleep", new=AsyncMock()) as sleep:
        with pytest.raises(BadRequest):
            asyncio.run(bot_mod._reply_text_with_retry(msg, "<b>hello", parse_mode="HTML"))  # pylint: disable=protected-access
    assert (len(msg.calls), sleep.await_count) == (1, 0)


def test_send_reply_uses_answer_and_html_fallback(bot_mod) -> None:  # noqa: ANN001
    os.environ["BOT_SEND_RETRY_ATTEMPTS"] = "0"
    msg = _FakeMessage(fail_html=True)
    answer = _answer(text="结论 [1]", sources=[_source(1, "https://a.com/n1", "Title A")])

    with patch.object(bot_mod, "get_conn", side_effect=AssertionError("bot should not query DB when sending")):
        asyncio.run(bot_mod._send_reply(msg, answer))  # pylint: disable=protected-access

    assert len(msg.calls) == 2
    first_text, first_kwargs = msg.calls[0]
    assert first_kwargs.get("parse_mode") == "HTML"
    assert '<a href="https://a.com/n1">Title A</a>' in first_text

    second_text, second_kwargs = msg.calls[-1]
    assert second_kwargs.get("parse_mode") is None
    assert "<a" not in second_text
    assert "- [1] Title A" in second_text


def test_rate_limit_blocks_with_retry_after(bot_mod) -> None:  # noqa: ANN001
    os.environ["BOT_RATE_LIMIT"] = "2"
    os.environ["BOT_RATE_WINDOW_SEC"] = "10"
    with patch.object(bot_mod.time, "time", return_value=1000.0):
        assert bot_mod._consume_chat_rate_token(1) == (True, 0)  # pylint: disable=protected-access
        assert bot_mod._consume_chat_rate_token(1) == (True, 0)  # pylint: disable=protected-access
        allowed, retry_after = bot_mod._consume_chat_rate_token(1)  # pylint: disable=protected-access

    assert not allowed
    assert retry_after >= 1


def _handle(bot_mod, chat_id: int, text: str, fake_run_turn, thinking, send_reply=None):  # noqa: ANN001
    update = types.SimpleNamespace(
        effective_chat=types.SimpleNamespace(id=chat_id),
        message=types.SimpleNamespace(text=text),
    )

    async def _to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    with (
        patch.object(bot_mod, "_consume_chat_rate_token", return_value=(True, 0)),
        patch.object(bot_mod, "_reply_text_with_retry", new=AsyncMock(return_value=thinking)),
        patch.object(bot_mod, "_send_reply", new=send_reply or AsyncMock()),
        patch.object(bot_mod.asyncio, "to_thread", new=AsyncMock(side_effect=_to_thread)),
        patch.object(bot_mod, "run_turn", side_effect=fake_run_turn),
        patch.object(bot_mod.memory, "record_turn") as record_turn,
    ):
        asyncio.run(bot_mod.handle_message(update, types.SimpleNamespace(bot=None)))
    return record_turn


def test_handle_message_error_answer_not_pollute_history(bot_mod) -> None:  # noqa: ANN001
    thinking = _ThinkingMessage()
    send_reply = AsyncMock()

    record_turn = _handle(
        bot_mod,
        999,
        "analyze AI trend in recent 10 days",
        lambda *_a, **_k: _answer(status="error", text="抱歉，当前模型服务暂时不可用。"),
        thinking,
        send_reply,
    )

    assert bot_mod.history_by_chat.get(999, []) == []
    assert thinking.edits == ["抱歉，当前模型服务暂时不可用。"]
    send_reply.assert_not_awaited()
    record_turn.assert_not_called()


def test_handle_message_appends_model_message_format_and_passes_history(bot_mod) -> None:  # noqa: ANN001
    chat_id = 1001
    calls: list[tuple[str, list[dict], dict]] = []
    sources = [_source(1, "https://a.com/n1", "Title A")]
    answers = [
        _answer(text="第一轮 [1]", sources=sources),
        _answer(status="insufficient", text="第二轮"),
    ]

    def _fake_run_turn(question, history, **kwargs):  # noqa: ANN001
        calls.append((question, [dict(item) for item in history], kwargs))
        return answers[len(calls) - 1]

    send_reply = AsyncMock()
    first = _handle(bot_mod, chat_id, "问题一", _fake_run_turn, _ThinkingMessage(), send_reply)
    second = _handle(bot_mod, chat_id, "问题二", _fake_run_turn, _ThinkingMessage(), send_reply)

    first_model = {
        "role": "model",
        "parts": [{"text": "第一轮 [1]"}],
        "status": "answered",
        "sources": [
            {"n": 1, "url": "https://a.com/n1", "title": "Title A", "source": "Pub", "published_at": "2026-11-12"}
        ],
    }
    assert calls[0][1] == []
    assert calls[1][1] == [{"role": "user", "parts": [{"text": "问题一"}]}, first_model]
    assert calls[0][2] == calls[1][2] == {"channel": "telegram", "user_key": "tg:1001"}

    history = bot_mod.history_by_chat[chat_id]
    assert [item["role"] for item in history] == ["user", "model", "user", "model"]
    assert history[3] == {"role": "model", "parts": [{"text": "第二轮"}], "status": "insufficient", "sources": []}
    assert [call.args[1] for call in send_reply.await_args_list] == answers
    first.assert_called_once_with("tg:1001", answers[0])
    second.assert_not_called()


def _command(bot_mod, handler, text: str):  # noqa: ANN001
    message = _FakeMessage()
    message.text = text
    update = types.SimpleNamespace(effective_chat=types.SimpleNamespace(id=42), message=message)

    async def _to_thread(func, *args, **kwargs):
        return func(*args, **kwargs)

    with patch.object(bot_mod.asyncio, "to_thread", new=AsyncMock(side_effect=_to_thread)):
        asyncio.run(handler(update, types.SimpleNamespace(bot=None)))
    return [reply for reply, _ in message.calls]


def _follow(follow_id: int, query: str):
    from agent.memory import Follow

    return Follow(follow_id=follow_id, query=query, last_checked_at=None, search_query=query)


def test_follow_command_adds_follow_for_chat(bot_mod) -> None:  # noqa: ANN001
    with patch.object(bot_mod.memory, "add_follow", return_value=_follow(3, "Anthropic 上市")) as add:
        replies = _command(bot_mod, bot_mod.follow_cmd, "/follow  Anthropic 上市 ")

    add.assert_called_once_with("tg:42", "Anthropic 上市")
    assert replies == ["已关注：Anthropic 上市"]


def test_follow_command_replies_with_a_failure_when_the_search_query_cannot_be_generated(bot_mod) -> None:  # noqa: ANN001
    error = bot_mod.memory.FollowQueryError("model down")
    with patch.object(bot_mod.memory, "add_follow", side_effect=error):
        assert _command(bot_mod, bot_mod.follow_cmd, "/follow 谷歌的新动态") == ["添加关注项失败，请稍后重试。"]


def test_follow_list_failure_is_reported_not_shown_as_empty(bot_mod) -> None:  # noqa: ANN001
    with (
        patch.object(bot_mod.memory, "list_follows", side_effect=RuntimeError("database unavailable")),
        patch.object(bot_mod.memory, "remove_follow") as remove,
    ):
        assert _command(bot_mod, bot_mod.follows_cmd, "/follows") == ["读取关注项失败，请稍后重试。"]
        assert _command(bot_mod, bot_mod.unfollow_cmd, "/unfollow 1") == ["读取关注项失败，请稍后重试。"]
        remove.assert_not_called()


def test_unfollow_command_removes_by_ordinal(bot_mod) -> None:  # noqa: ANN001
    follows = [_follow(7, "Anthropic 上市"), _follow(9, "具身智能")]
    with (
        patch.object(bot_mod.memory, "list_follows", return_value=follows),
        patch.object(bot_mod.memory, "remove_follow", return_value=True) as remove,
    ):
        assert _command(bot_mod, bot_mod.unfollow_cmd, "/unfollow 2") == ["已取消关注：具身智能"]
        remove.assert_called_once_with("tg:42", 9)
        remove.reset_mock()
        for text in ("/unfollow 3", "/unfollow 0"):
            assert _command(bot_mod, bot_mod.unfollow_cmd, text) == [
                "序号不存在。\n关注项：\n1. Anthropic 上市\n2. 具身智能"
            ]
        assert _command(bot_mod, bot_mod.unfollow_cmd, "/unfollow x") == ["用法：/unfollow <序号>，序号见 /follows"]
        remove.assert_not_called()
