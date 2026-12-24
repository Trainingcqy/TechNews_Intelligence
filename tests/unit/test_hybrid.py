"""Tests for the exact leg of hybrid retrieval."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from agent.retrieval import hybrid, literal

NOW = datetime(2026, 11, 24, tzinfo=timezone.utc)


class _CaptureCursor:
    def execute(self, sql: str, params: dict) -> None:
        self.sql, self.params = sql, params

    def fetchall(self) -> list:
        return []


def _captured(query: str, **kwargs) -> tuple[str, dict]:
    cur = _CaptureCursor()
    hybrid.fetch_hybrid_rows(cur, query=query, limit=10, query_vec=kwargs.pop("query_vec", None),
                             start_at=NOW - timedelta(days=14), end_at=NOW, **kwargs)
    return cur.sql, cur.params


SEEN_AFTER = ("AND (%(seen_after)s::timestamptz IS NULL OR EXISTS (SELECT 1 FROM news.story_member sm\n"
              "                   WHERE sm.article_id = a.article_id AND sm.assigned_at > %(seen_after)s))")
EXCLUDED = "AND (%(exclude_url_keys)s::text[] IS NULL OR a.url_key <> ALL(%(exclude_url_keys)s::text[]))"


def test_every_channel_applies_seen_after_and_excluded_urls_before_its_limit() -> None:
    sql, params = _captured("OpenAI", query_vec=[0.1, 0.2], seen_after=NOW - timedelta(days=3),
                            exclude_url_keys={"a.com/1", "b.com/2"})
    channels = {
        "lexical": sql.split("lexical_ranked AS (")[1].split("LIMIT %(lexical_limit)s")[0],
        "semantic": sql.split("semantic AS (")[1].split("LIMIT %(semantic_limit)s")[0],
        "exact": sql.split("exact_source AS (")[1].split("LIMIT %(lexical_limit)s")[0],
    }
    for name, body in channels.items():
        assert SEEN_AFTER in body, name
        assert EXCLUDED in body, name
    assert params["seen_after"] == NOW - timedelta(days=3)
    assert sorted(params["exclude_url_keys"]) == ["a.com/1", "b.com/2"]


@pytest.mark.parametrize("matches_any_term", [False, True])
def test_the_lexical_rank_fed_to_rrf_follows_the_channel_order(matches_any_term) -> None:
    sql, _ = _captured("Jensen Huang resign", matches_any_term=matches_any_term)
    lexical = sql.split("lexical_ranked AS (")[1].split("semantic AS (")[0]
    channel, rrf = (order.replace("a.", "") for order in re.findall(r"ORDER BY ([\w., ]+)", lexical))
    assert channel == rrf
    assert channel.startswith("matched_terms DESC") is matches_any_term


def test_a_stop_word_is_not_a_counted_word_because_only_the_english_half_decides() -> None:
    # The simple configuration keeps "the" as a lexeme that nearly every summary contains.
    sql, params = _captured("Jensen the resign", matches_any_term=True)
    terms = sql.split("terms AS (")[1].split("\n        ),")[0]
    condition = terms.split("WHERE", 1)[1]
    assert "websearch_to_tsquery('english', w.word)" in condition
    assert "'simple'" not in condition
    # A negated word alone would match every article without it.
    assert "querytree(websearch_to_tsquery('english', w.word)) <> 'T'" in condition
    assert params["words"] == ["Jensen", "the", "resign"]


def test_without_conditions_the_filter_parameters_are_null() -> None:
    _, params = _captured("OpenAI")
    assert (params["seen_after"], params["exclude_url_keys"]) == (None, None)


@pytest.mark.parametrize("query", ["GPT 6.3 发布", "GPT-6.3 发布"])
def test_a_name_with_a_number_is_searched_as_written_and_in_both_spellings(query: str) -> None:
    _, params = _captured(query)
    assert set(params["spellings"]) == {query, '"GPT 6.3" 发布', "GPT-6.3 发布"}


def test_ascii_query_uses_the_pattern_and_other_queries_a_substring() -> None:
    sql, params = _captured("OpenAI")
    assert params["exact_pattern"] == literal.exact_pattern("OpenAI")
    assert "a.title ~* %(exact_pattern)s" in sql
    assert "COALESCE(a.summary, '') ~* %(exact_pattern)s" in sql
    assert "ILIKE" not in sql

    sql, params = _captured("英伟达")
    assert params["exact_pattern"] is None
    assert "a.title ILIKE ('%%' || q.raw_query || '%%')" in sql
    assert "COALESCE(a.summary, '') ILIKE ('%%' || q.raw_query || '%%')" in sql
    assert "~*" not in sql
