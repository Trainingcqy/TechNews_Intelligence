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

from .embeddings import get_query_embedding as _get_query_embedding
from .hybrid import (
    CANDIDATE_MAX,
    CANDIDATE_MULTIPLIER,
    SIM_FLOOR,
    _clamp_int,
    candidate_from_row,
    fetch_hybrid_rows,
)
from .rerank import RERANK_MODE_NONE, rerank_candidates, resolve_rerank_mode
from .stories import RELATED_LIMIT, browse_stories, fetch_story_members, pick_lead, stats_from_members

MAX_ARTICLE_LIMIT = 45
WEAK_MATCH_THRESHOLD = 0.30
PROMOTED_MIN_PUBLISHERS = 2


def time_window(days: int, start_date: date | None, end_date: date | None,
                *, now: datetime) -> tuple[datetime, datetime]:
    if start_date is None:
        return now - timedelta(days=days), now
    start_at = datetime.combine(start_date, time.min, tzinfo=user_zone())
    if end_date is None:
        return start_at, now
    return start_at, datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=user_zone())


def _rows_to_rerank_candidates(rows: list[tuple]) -> list[dict[str, Any]]:
    return [{**candidate_from_row(row), "payload": row} for row in rows]


def _finalize_candidate_rows(rows: list[tuple], *, query: str, limit: int, rerank_mode: str) -> list[tuple]:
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


def lookup_candidates_by_query(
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
    days = _clamp_int(days, 1, 365)
    limit = _clamp_int(limit, 1, MAX_ARTICLE_LIMIT)
    start_at, end_at = time_window(days, start_date, end_date, now=now_utc())
    if resolved_mode == RERANK_MODE_NONE:
        candidate_pool_limit = limit
    else:
        candidate_pool_limit = min(limit * CANDIDATE_MULTIPLIER, CANDIDATE_MAX)
    query_vec = _get_query_embedding(query_clean) if semantic else None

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
                any_term=semantic and query_vec is None,
            )
            span.output = {"candidates": [_trace_candidate(row) for row in rows]}
        cur.close()
        ranked_rows = _finalize_candidate_rows(rows, query=query_clean, limit=limit, rerank_mode=resolved_mode)
        return [candidate_from_row(row) for row in ranked_rows]
    finally:
        put_conn(conn)


@dataclass(frozen=True)
class SearchResult:
    hits: list[StoryHit]
    weak_match: bool
    browsed: dict[int, list[int]] = field(default_factory=dict)


def _related(lead: Article, members: list[Article],
             in_window: Callable[[Article], bool]) -> tuple[tuple[Article, ...], int]:
    """The other members inside the search's window, at most RELATED_LIMIT, and the number of those outside it."""
    others = [m for m in members if m.article_id != lead.article_id]
    listed = [m for m in others if in_window(m)]
    outside = len(others) - len(listed)
    if len(listed) > RELATED_LIMIT:
        # sorted() is stable, so each group keeps its time order.
        kept = sorted(listed, key=lambda m: m.publisher_kind == lead.publisher_kind)[:RELATED_LIMIT]
        listed = sorted(kept, key=lambda m: m.published_at)
    return tuple(listed), outside


def search_stories(
    *, query: str | None, days: int, start_date: date | None, end_date: date | None,
    topic: str | None, kinds: tuple[str, ...] | None,
    publisher_kind: str | None, sort: str, limit: int,
    seen_after: datetime | None = None, exclude_url_keys: Collection[str] = (),
    semantic: bool = True,
) -> SearchResult:
    candidates: list[dict[str, Any]] = []
    leads: dict[int, dict[str, Any]] = {}
    if query:
        candidates = lookup_candidates_by_query(
            query, days=days, start_date=start_date, end_date=end_date, limit=MAX_ARTICLE_LIMIT,
            topic=topic, kinds=kinds, publisher_kind=publisher_kind,
            seen_after=seen_after, exclude_url_keys=exclude_url_keys, semantic=semantic,
        )
        for candidate in candidates:
            leads.setdefault(candidate["article"].story_id, candidate)

    start_at, end_at = time_window(days, start_date, end_date, now=now_utc())

    def in_window(article: Article) -> bool:
        # Topic, kind and publisher kind are left out, so that an official release and its media reports are listed
        # together.
        return (start_at <= article.published_at < end_at
                and (seen_after is None or article.first_seen_at > seen_after)
                and url_key(article.url) not in exclude_url_keys)

    browsed: dict[int, list[int]] = {}
    conn = get_conn()
    try:
        cur = conn.cursor()
        if not query or sort == "importance":
            # With a query, only stories about it that several publishers reported are ranked by importance; the
            # relevance order fills the remaining places.
            browsed = browse_stories(
                cur, start_at=start_at, end_at=end_at, topic=topic,
                kinds=kinds if kinds is not None else EVENT_KINDS,
                publisher_kind=publisher_kind, sort=sort, limit=limit,
                about=query, min_publishers=PROMOTED_MIN_PUBLISHERS if query else 1,
                seen_after=seen_after, exclude_url_keys=exclude_url_keys,
            )
        story_ids = (list(browsed) + [story_id for story_id in leads if story_id not in browsed])[:limit]
        members = fetch_story_members(cur, story_ids)
        stories = [
            (story_id, members[story_id], stats_from_members(story_id, members[story_id]))
            for story_id in story_ids
            if members.get(story_id)
        ]
        cur.close()
    finally:
        put_conn(conn)

    hits: list[StoryHit] = []
    for story_id, group, stats in stories:
        candidate = leads.get(story_id)
        if candidate:
            lead = candidate["article"]
        else:
            eligible = [m for m in group if m.article_id in browsed[story_id]]
            if not eligible:
                continue
            lead = pick_lead(eligible)
        related, outside_window = _related(lead, group, in_window)
        hits.append(StoryHit(
            lead=lead,
            stats=stats,
            related=related,
            match_score=candidate["match_score"] if candidate else None,
            outside_window=outside_window,
        ))
    if query and sort == "time":
        hits.sort(key=lambda hit: hit.lead.published_at, reverse=True)
    # Browsed stories match the query literally, however weak the first candidate is.
    weak_match = bool(candidates) and not browsed and candidates[0]["match_score"] < WEAK_MATCH_THRESHOLD
    return SearchResult(hits=hits, weak_match=weak_match, browsed=browsed)
