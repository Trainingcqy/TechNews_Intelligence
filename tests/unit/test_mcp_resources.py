"""MCP server tool calls, and the corpus overview it serves as a resource."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from agent import trace_store
from agent.config import using_zone
from agent.mcp.server import build_newsdb_server
from agent.retrieval import corpus
from agent.retrieval.search import SearchResult
from agent.tools import read, registry
from agent.trace import request_trace
from agent.types import Article, StoryHit, StoryStats
from common.urls import url_key

ARTICLE = Article(
    article_id=30, url="https://www.techcrunch.com/genie-4/", title="Genie 4 adds audio", title_zh="",
    summary="谷歌发布 Genie 4。", topics=("ai",), kind="release", publisher="TechCrunch", publisher_kind="media",
    lang="en", published_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc),
    first_seen_at=datetime(2026, 11, 11, 16, 30, tzinfo=timezone.utc), body_level="full", story_id=5,
)
SECOND = replace(ARTICLE, article_id=31, url="https://www.theverge.com/genie-4", title="Genie 4 hands-on",
                 publisher="The Verge")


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
        assert corpus.corpus_info() == corpus.UNAVAILABLE
    assert trace.warnings == ["corpus_unavailable"]


def test_corpus_range_is_rendered_in_the_user_zone(monkeypatch):
    # 11-20 00:00 and 11-24 20:00 UTC: 11-20 and 11-25 in Beijing, 11-19 and 11-24 in New York.
    rows = [("media", 3, datetime(2026, 11, 20, tzinfo=timezone.utc), datetime(2026, 11, 24, 20, tzinfo=timezone.utc))]
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), (rows, [])))
    assert "from 2026-11-20 to 2026-11-25" in corpus.corpus_info()
    with using_zone(ZoneInfo("America/New_York")):
        assert "from 2026-11-19 to 2026-11-24" in corpus.corpus_info()


def test_corpus_roles_name_other_publishers_only_when_there_are_some(monkeypatch):
    day = datetime(2026, 11, 20, tzinfo=timezone.utc)
    rows = [("media", 3, day, day), ("official", 2, day, day)]
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), (rows, [])))
    assert "Articles by publisher role: official 2, media 3." in corpus.corpus_info()
    monkeypatch.setattr(corpus, "_cache", (time.monotonic(), ([*rows, ("unknown", 1, day, day)], [])))
    assert "Articles by publisher role: official 2, media 3, other 1." in corpus.corpus_info()


def test_call_tool_reads_library_url_without_user_provided_check(fake_db):
    result = build_newsdb_server().call_tool("read_articles", {"urls": ["https://techcrunch.com/genie-4"]})
    assert result == {
        "status": "ok",
        "text": ('read_articles results:\n[E1] "Genie 4 adds audio" TechCrunch · 2026-11-12 | 4 characters in full; '
                 'added to the evidence\n文章正文'),
        "evidence": [{"eid": "E1", "url": ARTICLE.url, "title": "Genie 4 adds audio",
                      "source": "TechCrunch", "published_at": "2026-11-12"}],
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
    monkeypatch.setattr(registry, f"run_{tool}", lambda args: SearchResult(hits=[hit], weak_match=False))

    result = build_newsdb_server().call_tool(tool, args)

    assert result["status"] == "ok"
    assert result["text"].startswith(header + ": 1 story\n[E1] Genie 4 adds audio")
    assert [(row["eid"], row["source"], row["published_at"]) for row in result["evidence"]] == [
        ("E1", "TechCrunch", "2026-11-12"), ("E2", "Example", "2026-11-10")]


def test_call_tool_errors_have_status_error(fake_db):
    server = build_newsdb_server()
    assert server.call_tool("read_articles", {"urls": ["https://example.com/other"]}) == {
        "status": "error",
        "text": "read_articles results:\n[https://example.com/other] read failed: the link is not in the news database.",
        "evidence": [],
    }
    assert server.call_tool("read_articles", {})["status"] == "error"
    unknown = server.call_tool("compare_sources", {})
    assert (unknown["status"], unknown["text"], unknown["evidence"]) == (
        "error",
        "Unknown tool: compare_sources. "
        "Available tools: search_news, browse_news, read_articles, read_history, check_follows, reply_to_user.", [])


def test_each_call_starts_a_new_registry(fake_db):
    server = build_newsdb_server()
    first = server.call_tool("read_articles", {"urls": [ARTICLE.url]})
    second = server.call_tool("read_articles", {"urls": [SECOND.url]})
    assert [row["eid"] for row in first["evidence"]] == ["E1"]
    assert [row["eid"] for row in second["evidence"]] == ["E1"]
    again = server.call_tool("read_articles", {"urls": [ARTICLE.url]})
    assert again["status"] == "ok"
