from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from langchain_core.messages import AIMessage, HumanMessage

from agent import context, trace_store
from agent.config import AgentConfig
from agent.evidence import EvidenceRegistry
from agent.trace import request_trace
from agent.types import Article
from common.urls import url_key

BASE = Article(
    article_id=0, url="", title="t", title_zh="", summary="", topics=(), kind=None,
    publisher="TechCrunch", publisher_kind="media", lang="en",
    published_at=datetime(2026, 11, 12, tzinfo=timezone.utc), first_seen_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
    body_level="full", story_id=1,
)


class _Conn:
    def cursor(self):
        return self

    def close(self):
        pass


def _patch(monkeypatch, urls=(), fail=False):
    stored = {url_key(url): replace(BASE, article_id=i, url=url) for i, url in enumerate(urls, 1)}
    lookups = []

    def fetch(cur, keys):
        lookups.append(list(keys))
        if fail:
            raise RuntimeError("db down")
        return [stored[key] for key in keys if key in stored]

    monkeypatch.setattr(context, "get_conn", _Conn)
    monkeypatch.setattr(context, "put_conn", lambda conn: None)
    monkeypatch.setattr(context, "fetch_articles_by_url_keys", fetch)
    return lookups


def _user(text):
    return {"role": "user", "parts": [{"text": text}]}


def _model(text, **fields):
    return {"role": "model", "parts": [{"text": text}], **fields}


def _pairs(ctx):
    return [(type(m), m.content) for m in ctx.messages]


def test_keeps_last_turns_but_collects_user_url_keys_from_all_history(monkeypatch):
    lookups = _patch(monkeypatch, urls=["https://a.com/old", "https://a.com/new"])
    history = [
        _user("q1 https://u.com/1"), _model("a1[1]", citation_urls=["https://a.com/old"]),
        _user("q2"), _model("a2"),
        _user("q3"), _model("a3[1]", citation_urls=["https://a.com/new"]),
    ]
    registry = EvidenceRegistry()

    ctx = context.build_context(history, registry, AgentConfig(history_turns=2))

    assert _pairs(ctx) == [(HumanMessage, "q2"), (AIMessage, "a2"), (HumanMessage, "q3"), (AIMessage, "a3[E1]")]
    assert lookups == [["a.com/new"]]
    assert ctx.user_url_keys == {"u.com/1"}
    assert (ctx.history_turns, ctx.turns_used) == (3, 2)


def test_only_the_latest_answer_with_sources_becomes_history_evidence(monkeypatch):
    lookups = _patch(monkeypatch, urls=["https://a.com/1", "https://a.com/2"])
    history = [
        _user("q1"), _model("x[1]", citation_urls=["https://a.com/1"]),
        _user("q2"), _model("y[1]", citation_urls=["https://a.com/2"]),
        _user("q3"), _model("不客气"),
    ]
    registry = EvidenceRegistry()

    ctx = context.build_context(history, registry, AgentConfig())

    assert lookups == [["a.com/2"]]
    assert [(e.eid, e.article.url, e.history) for e in registry.items()] == [("E1", "https://a.com/2", True)]
    assert [m.content for m in ctx.messages[1::2]] == ["x", "y[E1]", "不客气"]


def test_new_format_registers_the_sources_found_in_the_library(monkeypatch):
    lookups = _patch(monkeypatch, urls=["https://a.com/1"])
    sources = [
        {"n": 1, "url": "https://www.a.com/1?utm_source=x", "source": "TechCrunch"},
        {"n": 2, "url": "https://gone.com/x", "source": "Wired"},
    ]
    history = [_user("q"), _model("甲[1]乙[2]丙[3]丁\n\n来源：\n[1] https://a.com/1", status="answered", sources=sources)]
    registry = EvidenceRegistry()

    ctx = context.build_context(history, registry, AgentConfig(history_answer_chars=7))

    assert lookups == [["a.com/1", "gone.com/x"]]
    assert [(e.eid, e.article.url, e.level) for e in registry.items()] == [("E1", "https://a.com/1", "summary")]
    assert ctx.messages[1].content == "甲[E1]乙丙"


def test_old_format_citation_urls_and_messages_without_sources(monkeypatch):
    _patch(monkeypatch, urls=["https://a.com/1", "https://a.com/2"])
    history = [
        _user("q1"), _model("x[2]y[1]z[3]", citation_urls=["https://a.com/1", "https://a.com/2"]),
        _user("q2"), _model("m[1]n\nSources:\n[1] https://a.com/1"),
    ]

    ctx = context.build_context(history, EvidenceRegistry(), AgentConfig())

    assert [m.content for m in ctx.messages[1::2]] == ["x[E2]y[E1]z", "mn"]


def test_lookup_failure_still_returns_messages(monkeypatch):
    lookups = _patch(monkeypatch, urls=["https://a.com/1"], fail=True)
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)
    history = [_user("q"), _model("a[1]", sources=[{"n": 1, "url": "https://a.com/1", "source": "TechCrunch"}])]
    registry = EvidenceRegistry()

    with request_trace(question="q", channel="web") as trace:
        ctx = context.build_context(history, registry, AgentConfig())

    assert lookups == [["a.com/1"]]
    assert registry.items() == []
    assert _pairs(ctx) == [(HumanMessage, "q"), (AIMessage, "a")]
    assert trace.warnings == ["history_sources_unavailable"]
