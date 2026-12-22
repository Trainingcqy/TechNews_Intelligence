"""Tests for agent.retrieval.stories."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from agent.retrieval import literal, stories
from agent.retrieval.stories import pick_lead, stats_from_members
from agent.types import Article


def _at(day: int) -> datetime:
    return datetime(2026, 11, day, tzinfo=timezone.utc)


BASE = Article(
    article_id=1, url="https://example.com/1", title="t", summary="", topics=("ai",),
    kind="news", publisher="TechCrunch", publisher_kind="media", lang="en", published_at=_at(10),
    searchable_at=_at(10), body_level="excerpt", story_id=7,
)


def test_stats_from_members_dedupes_publishers_keeps_role_order_and_takes_extremes():
    members = [
        replace(BASE, article_id=1, publisher="TechCrunch", publisher_kind="media", published_at=_at(10)),
        replace(BASE, article_id=2, publisher="OpenAI", publisher_kind="official", published_at=_at(11)),
        replace(BASE, article_id=3, publisher="TechCrunch", publisher_kind="media", published_at=_at(13)),
    ]
    stats = stats_from_members(7, members)
    assert stats.story_id == 7
    assert stats.report_count == 3
    assert stats.publisher_count == 2
    assert stats.publisher_kinds == ("media", "official")
    assert (stats.first_at, stats.last_at) == (_at(10), _at(13))


@pytest.mark.parametrize(
    ("loser", "winner"),
    [
        (dict(publisher_kind="media", body_level="full", published_at=_at(1)),
         dict(publisher_kind="official", body_level="none", published_at=_at(9))),
        (dict(body_level="excerpt", published_at=_at(1)),
         dict(body_level="full", published_at=_at(9))),
        (dict(published_at=_at(9)),
         dict(published_at=_at(1))),
    ],
    ids=["official", "full_body", "earlier"],
)
def test_pick_lead_orders_by_role_body_then_time(loser, winner):
    lose = replace(BASE, article_id=1, **loser)
    win = replace(BASE, article_id=2, **winner)
    assert pick_lead([lose, win]).article_id == 2
    assert pick_lead([win, lose]).article_id == 2


class _CaptureCursor:
    def __init__(self, rows: tuple) -> None:
        self.rows = list(rows)

    def execute(self, sql: str, params: dict) -> None:
        self.sql, self.params = sql, params

    def fetchall(self) -> list:
        return self.rows


def _browse(rows: tuple = (), **kwargs) -> tuple[str, dict, dict]:
    cur = _CaptureCursor(rows)
    result = stories.fetch_browsed_stories(cur, start_at=_at(1), end_at=_at(1) + timedelta(days=14), topic=None,
                                    kinds=None, publisher_kind=None, sort="importance", limit=8, **kwargs)
    return cur.sql, cur.params, result


def test_browse_without_about_keeps_every_story():
    sql, params, _ = _browse()
    assert "~*" not in sql and "ILIKE" not in sql
    assert "WHERE publisher_count >= %(min_publishers)s" in sql
    assert params["min_publishers"] == 1


SEEN_AFTER = "AND (%(seen_after)s::timestamptz IS NULL OR m.assigned_at > %(seen_after)s)"
EXCLUDED = "AND (%(exclude_url_keys)s::text[] IS NULL OR a.url_key <> ALL(%(exclude_url_keys)s::text[]))"


def test_browse_returns_the_members_passing_every_condition_and_counts_all_members():
    sql, params, result = _browse(((9, [3, 1]), (4, [2])), about="Nvidia", seen_after=_at(5),
                                  exclude_url_keys=["a.com/1"])
    win, stats = sql.split("WITH win AS (")[1].split("stats AS (")
    assert "SELECT m.story_id, array_agg(a.article_id) AS article_ids" in win and "GROUP BY m.story_id" in win
    assert SEEN_AFTER in win and EXCLUDED in win and "a.title ~* %(exact_pattern)s" in win
    assert "seen_after" not in stats and "exclude_url_keys" not in stats
    assert "SELECT stats.story_id, win.article_ids" in stats and "JOIN win ON win.story_id = stats.story_id" in stats
    assert (params["seen_after"], params["exclude_url_keys"]) == (_at(5), ["a.com/1"])
    assert list(result.items()) == [(9, [3, 1]), (4, [2])]

    _, params, _ = _browse()
    assert (params["seen_after"], params["exclude_url_keys"]) == (None, None)


def test_members_are_read_with_the_time_they_became_searchable():
    cur = _CaptureCursor(())
    stories.fetch_story_members(cur, [9])
    assert "m.assigned_at" in cur.sql


def test_browse_about_matches_titles_and_the_official_publisher_of_that_name():
    sql, params, _ = _browse(about="Nvidia", min_publishers=2)
    assert "AND (a.title ~* %(exact_pattern)s OR (p.kind = 'official' AND p.name ~* %(exact_pattern)s))" in sql
    assert (params["exact_pattern"], params["min_publishers"]) == (literal.exact_pattern("Nvidia"), 2)

    sql, params, _ = _browse(about="英伟达")
    assert ("AND (a.title ILIKE ('%%' || %(about)s || '%%')"
            " OR (p.kind = 'official' AND p.name ILIKE ('%%' || %(about)s || '%%')))") in sql
    assert (params["about"], params["exact_pattern"]) == ("英伟达", None)
