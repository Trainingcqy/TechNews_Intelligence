"""Article-level hybrid lookup and story-level search."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from agent.config import now_utc, user_zone
from agent.trace import trace_span
from agent.types import Article, StoryHit
from common.db import get_conn, put_conn
from common.taxonomy import EVENT_KINDS
from common.urls import url_key

from .embeddings import get_query_embedding
from .hybrid import (
    CANDIDATE_MAX,
    CANDIDATE_MULTIPLIER,
    SIM_FLOOR,
    candidate_from_row,
    clamp_int,
    fetch_hybrid_rows,
)
from .rerank import RERANK_MODE_NONE, rerank_candidates, resolve_rerank_mode
from .stories import fetch_browsed_stories, fetch_story_members, pick_lead, stats_from_members

MAX_ARTICLE_LIMIT = 45
WEAK_MATCH_THRESHOLD = 0.30
PROMOTED_MIN_PUBLISHERS = 2
RELATED_LIMIT = 6


def time_window(days: int, start_date: date | None, end_date: date | None,
                *, now: datetime) -> tuple[datetime, datetime]:
    """Without start_date, days counts calendar days in the user's zone, today included."""
    if start_date is None:
        start_date = now.astimezone(user_zone()).date() - timedelta(days=days - 1)
    start_at = datetime.combine(start_date, time.min, tzinfo=user_zone())
    if end_date is None:
        return start_at, now
    return start_at, datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=user_zone())


def _rows_to_rerank_candidates(rows: list[tuple]) -> list[dict[str, Any]]:
    return [{**candidate_from_row(row), "payload": row} for row in rows]


def _rerank_rows(rows: list[tuple], *, query: str, limit: int, rerank_mode: str) -> list[tuple]:
    if not rows:
        return []
    if rerank_mode == RERANK_MODE_NONE:
        return list(rows)[:limit]
    reranked = rerank_candidates(query, _rows_to_rerank_candidates(rows), mode=rerank_mode, top_k=limit)
    return [item["payload"] for item in reranked]


def _trace_candidate(row: tuple) -> dict[str, Any]:
    candidate = candidate_from_row(row)
    return {"article_id": candidate["article"].article_id,
            **{key: candidate[key] for key in ("score", "text_score", "semantic_score", "exact_score",
                                                "match_score")}}


def fetch_candidates_by_query(
    query: str, *, days: int = 14, start_date: date | None = None, end_date: date | None = None,
    limit: int = 5, rerank_mode: str | None = None,
    topic: str | None = None, kinds: tuple[str, ...] | None = None,
    publisher_kind: str | None = None,
    seen_after: datetime | None = None, exclude_url_keys: Collection[str] = (),
    semantic: bool = True,
) -> list[dict[str, Any]]:
    """Return ranked article candidates in the shape of hybrid.candidate_from_row."""
    query_clean = (query or "").strip()
    if not query_clean:
        return []

    resolved_mode = resolve_rerank_mode(rerank_mode)
    days = clamp_int(days, 1, 365)
    limit = clamp_int(limit, 1, MAX_ARTICLE_LIMIT)
    start_at, end_at = time_window(days, start_date, end_date, now=now_utc())
    if resolved_mode == RERANK_MODE_NONE:
        candidate_pool_limit = limit
    else:
        candidate_pool_limit = min(limit * CANDIDATE_MULTIPLIER, CANDIDATE_MAX)
    query_vec = get_query_embedding(query_clean) if semantic else None

    conn = get_conn()
    try:
        cur = conn.cursor()
        span_input = {"query": query_clean, "start_at": start_at.isoformat(), "end_at": end_at.isoformat(),
                      "topic": topic, "kinds": list(kinds) if kinds else None, "publisher_kind": publisher_kind,
                      "seen_after": seen_after.isoformat() if seen_after else None,
                      "excluded": len(exclude_url_keys)}
        span_attributes = {"pool_limit": candidate_pool_limit, "sim_floor": SIM_FLOOR,
                           "channels": ["lexical", "semantic", "exact"] if query_vec else ["lexical", "exact"]}
        with trace_span("retrieval", input=span_input, attributes=span_attributes) as span:
            rows = fetch_hybrid_rows(
                cur,
                query=query_clean,
                limit=candidate_pool_limit,
                query_vec=query_vec,
                start_at=start_at,
                end_at=end_at,
                topic=topic,
                kinds=kinds,
                publisher_kind=publisher_kind,
                seen_after=seen_after,
                exclude_url_keys=exclude_url_keys,
                matches_any_term=semantic and query_vec is None,
            )
            span.output = {"candidates": [_trace_candidate(row) for row in rows]}
        cur.close()
    finally:
        # Returned before reranking: the pool raises when full, and the rerank is an HTTP call.
        put_conn(conn)
    ranked_rows = _rerank_rows(rows, query=query_clean, limit=limit, rerank_mode=resolved_mode)
    return [candidate_from_row(row) for row in ranked_rows]


@dataclass(frozen=True)
class SearchResult:
    hits: list[StoryHit]
    is_weak_match: bool
    browsed: dict[int, list[int]] = field(default_factory=dict)
    is_cut: bool = False  # more stories matched than limit


def _related(lead: Article, members: list[Article],
             is_in_window: Callable[[Article], bool]) -> tuple[tuple[Article, ...], int]:
    """The other members inside the search's window, at most RELATED_LIMIT, and the number of those outside it."""
    others = [m for m in members if m.article_id != lead.article_id]
    listed = [m for m in others if is_in_window(m)]
    outside = len(others) - len(listed)
    if len(listed) > RELATED_LIMIT:
        # sorted() is stable, so each group keeps its time order.
        kept = sorted(listed, key=lambda m: m.publisher_kind == lead.publisher_kind)[:RELATED_LIMIT]
        listed = sorted(kept, key=lambda m: m.published_at)
    return tuple(listed), outside


def _first_candidate_by_story(candidates: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    first_by_story: dict[int, dict[str, Any]] = {}
    for candidate in candidates:
        first_by_story.setdefault(candidate["article"].story_id, candidate)
    return first_by_story


def _ranked_story_ids(browsed: dict[int, list[int]], candidate_by_story: dict[int, dict[str, Any]],
                      limit: int) -> list[int]:
    """The browsed stories, then the other stories of the candidates, up to limit."""
    candidate_story_ids = [story_id for story_id in candidate_by_story if story_id not in browsed]
    return (list(browsed) + candidate_story_ids)[:limit]


def _story_hit(story_id: int, members: list[Article], candidate: dict[str, Any] | None,
               passing_ids: list[int] | None, is_in_window: Callable[[Article], bool]) -> StoryHit | None:
    """The hit of a story, led by its first candidate or else by the pick of its members that passed the browse; None
    when none of those was loaded."""
    if candidate:
        lead = candidate["article"]
        match_score = candidate["match_score"]
    else:
        passing = [m for m in members if m.article_id in passing_ids]
        if not passing:
            return None
        lead = pick_lead(passing)
        match_score = None
    related, outside_window = _related(lead, members, is_in_window)
    return StoryHit(lead=lead, stats=stats_from_members(story_id, members), related=related,
                    match_score=match_score, outside_window=outside_window)


def _story_hits(story_ids: list[int], members_by_story: dict[int, list[Article]],
                candidate_by_story: dict[int, dict[str, Any]], browsed: dict[int, list[int]],
                is_in_window: Callable[[Article], bool]) -> list[StoryHit]:
    hits = []
    for story_id in story_ids:
        members = members_by_story.get(story_id)
        if not members:
            continue
        hit = _story_hit(story_id, members, candidate_by_story.get(story_id), browsed.get(story_id), is_in_window)
        if hit is not None:
            hits.append(hit)
    return hits


def _is_weak_match(candidates: list[dict[str, Any]], browsed: dict[int, list[int]]) -> bool:
    # Browsed stories match the query literally, however weak the first candidate is.
    return bool(candidates) and not browsed and candidates[0]["match_score"] < WEAK_MATCH_THRESHOLD


def search_stories(
    *, query: str | None, days: int, start_date: date | None, end_date: date | None,
    topic: str | None, kinds: tuple[str, ...] | None,
    publisher_kind: str | None, sort: str, limit: int,
    seen_after: datetime | None = None, exclude_url_keys: Collection[str] = (),
    semantic: bool = True,
) -> SearchResult:
    if start_date is None:
        # The candidate search and the story steps read the clock apart. The start day is fixed before both, so that
        # a search running across midnight keeps one window.
        start_date = time_window(days, None, None, now=now_utc())[0].date()
    candidates: list[dict[str, Any]] = []
    if query:
        candidates = fetch_candidates_by_query(
            query, days=days, start_date=start_date, end_date=end_date, limit=MAX_ARTICLE_LIMIT,
            topic=topic, kinds=kinds, publisher_kind=publisher_kind,
            seen_after=seen_after, exclude_url_keys=exclude_url_keys, semantic=semantic,
        )
    candidate_by_story = _first_candidate_by_story(candidates)
    start_at, end_at = time_window(days, start_date, end_date, now=now_utc())

    def is_in_window(article: Article) -> bool:
        # Topic, kind and publisher kind are left out, so that an official release and its media reports are listed
        # together.
        return (start_at <= article.published_at < end_at
                and (seen_after is None or article.searchable_at > seen_after)
                and url_key(article.url) not in exclude_url_keys)

    browsed: dict[int, list[int]] = {}
    conn = get_conn()
    try:
        cur = conn.cursor()
        if not query or sort == "importance":
            # With a query, only stories about it that several publishers reported are ranked by importance; the
            # relevance order fills the remaining places.
            browsed = fetch_browsed_stories(
                cur, start_at=start_at, end_at=end_at, topic=topic,
                kinds=kinds if kinds is not None else EVENT_KINDS,
                publisher_kind=publisher_kind, sort=sort, limit=limit,
                about=query, min_publishers=PROMOTED_MIN_PUBLISHERS if query else 1,
                seen_after=seen_after, exclude_url_keys=exclude_url_keys,
            )
        story_ids = _ranked_story_ids(browsed, candidate_by_story, limit)
        members_by_story = fetch_story_members(cur, story_ids)
        cur.close()
    finally:
        put_conn(conn)

    hits = _story_hits(story_ids, members_by_story, candidate_by_story, browsed, is_in_window)
    return SearchResult(hits=hits, is_weak_match=_is_weak_match(candidates, browsed), browsed=browsed,
                        is_cut=len(browsed.keys() | candidate_by_story.keys()) > limit)
