"""Unit tests for rerank integration on search/retrieval paths."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest
import requests

from agent import trace_store
from agent.config import using_clock
from agent.retrieval import embeddings as embeddings_mod
from agent.retrieval import jina as jina_mod
from agent.retrieval import rerank as rerank_mod
from agent.retrieval import search as retrieval_mod
from agent.trace import request_trace


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, _sql, _params=()):
        return None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        return None


class _FakeConn:
    def __init__(self, rows):
        self._rows = rows

    def cursor(self):
        return _FakeCursor(self._rows)

    def rollback(self):
        return None


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return dict(self._payload)


def _row(article_id: int, title: str, publisher: str, *, score: float, match_score: float = 0.5) -> tuple:
    return (
        article_id, f"https://{article_id}.com", title, f"Summary {article_id}", ["ai"], "news",
        publisher, "media", datetime(2026, 4, 10, 10, 0, 0), datetime(2026, 4, 10, 11, 0, 0), "full",
        100 + article_id,
        score, 0.1, 0.2, 0.0, match_score,
    )


ROWS = [
    _row(1, "Headline A", "TechCrunch", score=1.11),
    _row(2, "Headline B", "The Verge", score=1.01),
]


@pytest.fixture
def traced(monkeypatch):
    """Run a call inside a request trace and return its result and spans."""
    monkeypatch.setattr(trace_store, "insert_running", lambda trace: None)

    def run(fn):
        with request_trace(question="q", channel="eval") as trace:
            result = fn()
        return result, {span.kind: span for span in trace.spans}

    return run


def test_resolve_rerank_mode_prefers_explicit_then_env(monkeypatch) -> None:
    monkeypatch.delenv("NEWS_RERANK_MODE", raising=False)
    assert rerank_mod.resolve_rerank_mode() == rerank_mod.RERANK_MODE_JINA
    assert rerank_mod.resolve_rerank_mode("none") == rerank_mod.RERANK_MODE_NONE

    monkeypatch.setenv("NEWS_RERANK_MODE", "none")
    assert rerank_mod.resolve_rerank_mode() == rerank_mod.RERANK_MODE_NONE
    assert rerank_mod.resolve_rerank_mode("llm_rerank") == rerank_mod.RERANK_MODE_JINA


def test_fetch_candidates_by_query_rerank_off_keeps_recall_order(monkeypatch, traced) -> None:
    fake_conn = _FakeConn(ROWS)

    monkeypatch.setenv("NEWS_RERANK_MODE", "none")
    with (
        patch.object(retrieval_mod, "get_conn", lambda: fake_conn),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
    ):
        candidates, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI",
            days=14,
            limit=2,
        ))

    assert [item["url"] for item in candidates] == ["https://1.com", "https://2.com"]
    assert set(spans) == {"retrieval"}
    retrieval = spans["retrieval"]
    assert (retrieval.input["query"], retrieval.attributes["channels"], retrieval.attributes["pool_limit"]) == (
        "OpenAI", ["lexical", "exact"], 2)
    assert (retrieval.input["seen_after"], retrieval.input["excluded"]) == (None, 0)
    assert retrieval.output["candidates"][0] == {"article_id": 1, "score": 1.11, "text_score": 0.1,
                                                 "semantic_score": 0.2, "exact_score": 0.0, "match_score": 0.5}


def test_fetch_candidates_by_query_passes_filters_and_records_them(monkeypatch, traced) -> None:
    monkeypatch.setenv("NEWS_RERANK_MODE", "none")
    seen_after = datetime(2026, 4, 1, 8, 0, tzinfo=timezone.utc)
    clock = datetime(2026, 4, 9, 8, 0, tzinfo=timezone.utc)
    received = {}

    def fetch(cur, **kwargs):
        received.update(kwargs)
        return ROWS

    with (
        patch.object(retrieval_mod, "get_conn", lambda: _FakeConn(ROWS)),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
        patch.object(retrieval_mod, "fetch_hybrid_rows", fetch),
        using_clock(clock),
    ):
        _, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI", days=3, limit=2, seen_after=seen_after,
            exclude_url_keys={"a.com/1", "b.com/2"},
        ))

    assert (received["seen_after"], received["exclude_url_keys"]) == (seen_after, {"a.com/1", "b.com/2"})
    assert (received["start_at"], received["end_at"]) == (datetime(2026, 4, 6, 16, 0, tzinfo=timezone.utc), clock)
    assert (spans["retrieval"].input["seen_after"], spans["retrieval"].input["excluded"]) == (
        "2026-04-01T08:00:00+00:00", 2)


@pytest.mark.parametrize(("kwargs", "returned", "requested", "vector", "channels", "matches_any_term"), [
    ({}, [0.1, 0.2], ["OpenAI"], [0.1, 0.2], ["lexical", "semantic", "exact"], False),
    ({}, None, ["OpenAI"], None, ["lexical", "exact"], True),
    # check_follows reports a follow without news only while every word has to match.
    ({"semantic": False}, [0.1, 0.2], [], None, ["lexical", "exact"], False),
])
def test_fetch_candidates_by_query_requests_the_vector_with_semantic_recall_and_matches_any_word_if_it_fails(
        monkeypatch, traced, kwargs, returned, requested, vector, channels, matches_any_term) -> None:
    monkeypatch.setenv("NEWS_RERANK_MODE", "none")
    embedded, received = [], {}

    def embed(query):
        embedded.append(query)
        return returned

    def fetch(cur, **fetch_kwargs):
        received.update(fetch_kwargs)
        return ROWS

    with (
        patch.object(retrieval_mod, "get_conn", lambda: _FakeConn(ROWS)),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", embed),
        patch.object(retrieval_mod, "fetch_hybrid_rows", fetch),
    ):
        candidates, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI", limit=2, **kwargs))

    assert [item["url"] for item in candidates] == ["https://1.com", "https://2.com"]
    assert (embedded, received["query_vec"], received["matches_any_term"]) == (requested, vector, matches_any_term)
    assert (spans["retrieval"].attributes["channels"], spans["retrieval"].warnings) == (channels, [])


@pytest.mark.parametrize(("kwargs", "warned"), [({}, ["semantic_skipped"]), ({"semantic": False}, None)])
def test_fetch_candidates_by_query_without_semantic_recall_never_warns_of_a_skipped_embedding(
        monkeypatch, traced, kwargs, warned) -> None:
    monkeypatch.setenv("JINA_API_KEY", "")
    monkeypatch.setenv("NEWS_RERANK_MODE", "none")

    with (
        patch.object(retrieval_mod, "get_conn", lambda: _FakeConn(ROWS)),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
    ):
        _, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI", limit=2, **kwargs))

    assert (spans["retrieval"].attributes["channels"], spans["retrieval"].warnings) == (["lexical", "exact"], [])
    assert (spans["embedding"].warnings if "embedding" in spans else None) == warned


def test_fetch_candidates_by_query_keeps_sql_order_and_maps_columns(monkeypatch) -> None:
    monkeypatch.setenv("NEWS_RERANK_MODE", "none")
    rows = [
        _row(1, "Headline A", "TechCrunch", score=2.0, match_score=0.3),
        _row(2, "Headline B", "The Verge", score=1.5, match_score=0.9),
    ]
    fake_conn = _FakeConn(rows)

    with (
        patch.object(retrieval_mod, "get_conn", lambda: fake_conn),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
    ):
        candidates = retrieval_mod.fetch_candidates_by_query(
            query="OpenAI",
            days=14,
            limit=2,
        )

    assert [item["url"] for item in candidates] == ["https://1.com", "https://2.com"]
    assert [item["score"] for item in candidates] == [2.0, 1.5]
    assert [item["match_score"] for item in candidates] == [0.3, 0.9]
    assert [item["title"] for item in candidates] == ["Headline A", "Headline B"]
    assert [item["source_type"] for item in candidates] == ["TechCrunch", "The Verge"]
    assert candidates[0]["article"].story_id == 101
    assert (candidates[0]["article"].published_at, candidates[0]["article"].searchable_at) == (
        datetime(2026, 4, 10, 10, 0, 0), datetime(2026, 4, 10, 11, 0, 0))


def test_fetch_candidates_by_query_empty_query_returns_nothing(monkeypatch, traced) -> None:
    monkeypatch.setenv("NEWS_RERANK_MODE", "llm_rerank")
    candidates, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(query="   "))
    assert (candidates, spans) == ([], {})


def test_fetch_candidates_by_query_rerank_on_uses_reranker_order(monkeypatch, traced) -> None:
    fake_conn = _FakeConn(ROWS)

    def _fake_post(_url, *, headers=None, json=None, timeout=None):
        assert headers is not None
        assert json is not None
        assert json["query"] == "OpenAI"
        assert json["documents"] == [
            "Title: Headline A\nSummary: Summary 1\nSource: TechCrunch\nURL: https://1.com",
            "Title: Headline B\nSummary: Summary 2\nSource: The Verge\nURL: https://2.com",
        ]
        assert timeout is not None
        return _FakeResponse(
            {
                "model": json["model"],
                "results": [
                    {"index": 1, "relevance_score": 0.95},
                    {"index": 0, "relevance_score": 0.12},
                ],
            }
        )

    monkeypatch.setenv("JINA_API_KEY", "fake-key")
    monkeypatch.setenv("NEWS_RERANK_MODE", "llm_rerank")
    with (
        patch.object(retrieval_mod, "get_conn", lambda: fake_conn),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
        patch.object(jina_mod.session, "post", _fake_post),
    ):
        candidates, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI",
            days=14,
            limit=2,
        ))

    assert candidates[0]["url"] == "https://2.com"
    assert candidates[1]["url"] == "https://1.com"
    rerank = spans["rerank"]
    assert (rerank.status, rerank.input, rerank.attributes["top_k"]) == ("ok", {"candidates": 2}, 2)
    assert rerank.output == {"ranked": [{"article_id": 2, "score": 0.95}, {"article_id": 1, "score": 0.12}]}


def test_fetch_candidates_by_query_returns_the_connection_before_reranking(monkeypatch) -> None:
    monkeypatch.setenv("NEWS_RERANK_MODE", "llm_rerank")
    returned = []

    def _rerank(_query, candidates, **_kwargs):
        assert returned, "the connection is still checked out during the rerank call"
        return candidates

    with (
        patch.object(retrieval_mod, "get_conn", lambda: _FakeConn(ROWS)),
        patch.object(retrieval_mod, "put_conn", returned.append),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
        patch.object(retrieval_mod, "rerank_candidates", _rerank),
    ):
        retrieval_mod.fetch_candidates_by_query(query="OpenAI", days=14, limit=2)


def test_fetch_candidates_by_query_rerank_failure_fallbacks_to_recall_order(monkeypatch, traced) -> None:
    fake_conn = _FakeConn(ROWS)

    def _raise_timeout(*_args, **_kwargs):
        raise requests.Timeout("rerank timeout")

    monkeypatch.setenv("JINA_API_KEY", "fake-key")
    monkeypatch.setenv("NEWS_RERANK_MODE", "llm_rerank")
    with (
        patch.object(retrieval_mod, "get_conn", lambda: fake_conn),
        patch.object(retrieval_mod, "put_conn", lambda _conn: None),
        patch.object(retrieval_mod, "get_query_embedding", lambda _q: None),
        patch.object(jina_mod.session, "post", _raise_timeout),
    ):
        candidates, spans = traced(lambda: retrieval_mod.fetch_candidates_by_query(
            query="OpenAI",
            days=14,
            limit=2,
        ))

    assert [item["url"] for item in candidates] == ["https://1.com", "https://2.com"]
    rerank = spans["rerank"]
    assert (rerank.status, rerank.error_code, rerank.warnings, rerank.output) == (
        "error", "rerank_timeout", ["rerank_fallback"], {})


@pytest.mark.parametrize("key, post, code", [
    ("", None, "embedding_no_api_key"),
    ("fake-key", requests.ConnectionError("down"), "embedding_connectionerror"),
])
def test_query_embedding_failure_skips_semantic_recall(monkeypatch, traced, key, post, code) -> None:
    monkeypatch.setenv("JINA_API_KEY", key)

    def _post(*_args, **_kwargs):
        raise post

    monkeypatch.setattr(jina_mod.session, "post", _post)
    vector, spans = traced(lambda: embeddings_mod.get_query_embedding("OpenAI"))

    assert vector is None
    embedding = spans["embedding"]
    assert (embedding.status, embedding.error_code, embedding.warnings) == ("error", code, ["semantic_skipped"])


def test_retrieval_session_sends_a_post_again_when_no_answer_came() -> None:
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            posts.append(self.path)
            if len(posts) == 1:
                self.close_connection = True  # the first connection ends without an answer
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        response = jina_mod.session.post(f"http://127.0.0.1:{server.server_port}/embeddings", json={"input": ["q"]},
                                         timeout=5, proxies={"http": None, "https": None})
    finally:
        server.shutdown()
        server.server_close()

    assert (response.status_code, posts) == (200, ["/embeddings", "/embeddings"])
