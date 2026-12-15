"""MCP server tool calls, their request traces, and the corpus overview it serves as a resource."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from mcp.client import Client

from agent import trace_store
from agent.config import using_zone
from agent.mcp import server as mcp_server
from agent.mcp.server import build_newsdb_server, call_tool
from agent.retrieval import corpus
from agent.retrieval.search import SearchResult
from agent.tools import read, registry
from agent.trace import request_trace
from agent.types import Article, StoryHit, StoryStats
from common import prompt_text
from common.urls import url_key

ARTICLE = Article(
    article_id=30, url="https://www.techcrunch.com/genie-4/", title="Genie 4 adds audio",
    summary="谷歌发布 Genie 4。", topics=("ai",), kind="release", publisher="TechCrunch", publisher_kind="media",
    lang="en", published_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc),
    first_seen_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc), body_level="full", story_id=5,
)
SECOND = replace(ARTICLE, article_id=31, url="https://www.theverge.com/genie-4", title="Genie 4 hands-on",
                 publisher="The Verge")


@pytest.fixture(autouse=True)
def persisted(monkeypatch):
    traces = []
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)
    monkeypatch.setattr(trace_store, "persist", traces.append)
    return traces


@pytest.fixture()
def fake_db(monkeypatch):
    class Conn:
        def cursor(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(read, "get_conn", Conn)
    monkeypatch.setattr(read, "put_conn", lambda conn: None)
    monkeypatch.setattr(read, "fetch_articles_by_url_keys",
                        lambda cur, keys: [a for a in (ARTICLE, SECOND) if url_key(a.url) in keys])
    monkeypatch.setattr(read, "fetch_bodies", lambda cur, ids: {i: "文章正文" for i in ids})


def test_corpus_lookup_failure_returns_the_unavailable_text_and_warns(monkeypatch):
    def broken():
        raise RuntimeError("db down")

    monkeypatch.setattr(corpus, "_cache", None)
    monkeypatch.setattr(corpus, "get_conn", broken)
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)
    with request_trace(question="q", channel="web") as trace:
        assert corpus.load_corpus_overview() == corpus.UNAVAILABLE_TEXT
    assert trace.warnings == ["corpus_unavailable"]


def test_corpus_range_is_rendered_in_the_user_zone(monkeypatch):
    # 11-20 00:00 and 11-24 20:00 UTC: 11-20 and 11-25 in Beijing, 11-19 and 11-24 in New York.
    first = datetime(2026, 11, 20, tzinfo=timezone.utc)
    rows = [("media", 3, first, datetime(2026, 11, 24, 20, tzinfo=timezone.utc), first)]
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), (rows, [])))
    assert "from 2026-11-20 to 2026-11-25" in corpus.load_corpus_overview()
    with using_zone(ZoneInfo("America/New_York")):
        assert "from 2026-11-19 to 2026-11-24" in corpus.load_corpus_overview()


def test_corpus_roles_name_other_publishers_only_when_there_are_some(monkeypatch):
    day = datetime(2026, 11, 20, tzinfo=timezone.utc)
    rows = [("media", 3, day, day, day), ("official", 2, day, day, day)]
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), (rows, [])))
    assert "Articles by publisher role: official 2, media 3." in corpus.load_corpus_overview()
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), ([*rows, ("unknown", 1, day, day, day)], [])))
    assert "Articles by publisher role: official 2, media 3, other 1." in corpus.load_corpus_overview()


def test_corpus_range_says_when_collection_began_only_when_reports_are_dated_earlier(monkeypatch):
    earlier = datetime(2026, 11, 20, tzinfo=timezone.utc)
    collected = datetime(2026, 11, 24, tzinfo=timezone.utc)
    note = corpus.format_collection_start(date(2026, 11, 24))
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), ([("media", 3, earlier, collected, collected)], [])))
    assert note in corpus.load_corpus_overview()
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), ([("media", 3, collected, collected, collected)], [])))
    assert note not in corpus.load_corpus_overview()


def test_call_tool_reads_library_url_without_user_provided_check(fake_db):
    result = call_tool("read_articles", {"urls": ["https://techcrunch.com/genie-4"]})
    assert result == {
        "status": "ok",
        "text": ('read_articles results:\n[E1] "Genie 4 adds audio" TechCrunch · 2026-11-12 | 4 characters in full; '
                 f'added to the evidence\n文章正文\n\nLinks:\n[E1] {ARTICLE.url}'),
    }


@pytest.mark.parametrize("tool, args, header", [
    ("search_news", {"query": "Genie 4"}, 'search_news results, query="Genie 4", last 14 days, by relevance'),
    ("browse_news", {"topic": "ai"}, "browse_news results, topic=ai, last 14 days, by importance"),
])
def test_call_tool_search_and_browse_list_every_registered_evidence(monkeypatch, tool, args, header):
    related = replace(ARTICLE, article_id=31, url="https://example.com/other", title="Other report",
                      publisher="Example", published_at=datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc))
    stats = StoryStats(story_id=5, report_count=2, publisher_count=2, publisher_kinds=("media",),
                       first_at=related.published_at, last_at=ARTICLE.published_at)
    hit = StoryHit(lead=ARTICLE, stats=stats, related=(related,), match_score=None)
    monkeypatch.setattr(registry, f"run_{tool}", lambda args: SearchResult(hits=[hit], is_weak_match=False))

    result = call_tool(tool, args)

    assert result["status"] == "ok"
    assert result["text"].startswith(header + ": 1 story\n[E1] Genie 4 adds audio")
    assert result["text"].endswith(f"Links:\n[E1] {ARTICLE.url}\n[E2] {related.url}")


def test_call_tool_errors_have_status_error(fake_db, persisted):
    assert call_tool("read_articles", {"urls": ["https://example.com/other"]}) == {
        "status": "error",
        "text": "read_articles results:\n[https://example.com/other] read failed: the link is not in the news database.",
    }
    assert persisted[0].error_code == mcp_server.READ_FAILED
    assert call_tool("read_articles", {})["status"] == "error"
    unknown = call_tool("compare_sources", {})
    assert (unknown["status"], unknown["text"]) == (
        "error", "Unknown tool: compare_sources. Available tools: search_news, browse_news, read_articles.")


def test_read_by_evidence_id_is_turned_away_toward_links(fake_db, persisted):
    result = call_tool("read_articles", {"ids": ["E1"], "urls": [ARTICLE.url]})
    assert result == {"status": "error", "text": prompt_text.text("mcp.read_articles.ids_rejected")}
    assert persisted[0].error_code == mcp_server.IDS_NOT_ACCEPTED


def test_each_call_starts_a_new_registry(fake_db):
    first = call_tool("read_articles", {"urls": [ARTICLE.url]})
    second = call_tool("read_articles", {"urls": [SECOND.url]})
    assert first["text"].endswith(f"Links:\n[E1] {ARTICLE.url}")
    assert second["text"].endswith(f"Links:\n[E1] {SECOND.url}")
    again = call_tool("read_articles", {"urls": [ARTICLE.url]})
    assert again["status"] == "ok"


@pytest.mark.parametrize("tool", ["check_follows", "read_history"])
def test_tools_not_offered_are_rejected_without_running(monkeypatch, persisted, tool):
    def prepare(*args, **kwargs):
        raise AssertionError("prepare_call must not be reached")

    monkeypatch.setattr(mcp_server, "prepare_call", prepare)
    result = call_tool(tool, {})
    assert (result["status"], result["text"]) == (
        "error", f"Unknown tool: {tool}. Available tools: search_news, browse_news, read_articles.")
    assert (persisted[0].status, persisted[0].error_code) == ("error", "unknown_tool")


def test_each_call_writes_an_mcp_request_trace(fake_db, persisted):
    result = call_tool("read_articles", {"urls": ["https://techcrunch.com/genie-4"]})
    call_tool("read_articles", {})

    ok, failed = persisted
    assert (ok.channel, ok.question, ok.status) == (
        "mcp", 'read_articles {"urls":["https://techcrunch.com/genie-4"]}', "ok")
    assert ok.output == {
        "caller": {"transport": "stdio", "token_id": None},
        "evidence": [{"eid": "E1", "level": "fulltext", "article_id": 30, "story_id": 5}],
    }
    assert [(span.kind, span.name, span.output["text"]) for span in ok.spans] == [
        ("tool", "read_articles", result["text"])]
    assert (failed.status, failed.error_code) == ("error", "invalid_args")


def test_an_unexpected_failure_ends_the_trace_as_an_error(fake_db, persisted, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("render failed")

    monkeypatch.setattr(mcp_server, "commit_call", broken)
    result = call_tool("read_articles", {"urls": [ARTICLE.url]})
    assert (result["status"], result["text"]) == ("error", "Tool failed: RuntimeError")
    (trace,) = persisted
    assert (trace.status, trace.error_code) == ("error", "runtime_runtimeerror")


def test_tools_and_corpus_are_served_over_the_protocol(fake_db, monkeypatch):
    earlier = datetime(2026, 11, 20, tzinfo=timezone.utc)
    collected = datetime(2026, 11, 24, tzinfo=timezone.utc)
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), ([("media", 3, earlier, collected, collected)], [])))

    async def session():
        async with Client(build_newsdb_server(), mode="legacy") as client:
            listed = await client.list_tools()
            called = await client.call_tool("read_articles", {"urls": ["https://example.com/other"]})
            overview = await client.read_resource("news://corpus")
        return listed, called, overview

    listed, called, overview = asyncio.run(session())

    tools = {tool.name: tool for tool in listed.tools}
    assert list(tools) == ["search_news", "browse_news", "read_articles"]
    note = corpus.format_collection_start(date(2026, 11, 24))
    assert [note in tools[name].description for name in ("search_news", "browse_news")] == [True, True]
    read_schema = tools["read_articles"].input_schema
    assert ("ids" in read_schema["properties"], read_schema["required"]) == (False, ["urls"])
    expected = call_tool("read_articles", {"urls": ["https://example.com/other"]})
    assert ([block.text for block in called.content], called.structured_content, called.is_error) == (
        [expected["text"]], None, True)
    assert [content.text for content in overview.contents] == [corpus.load_corpus_overview()]
