"""Corpus overview text for the model and the MCP resource."""

from __future__ import annotations

import logging
import time
from datetime import date, datetime

from agent.config import user_zone
from agent.evidence import counted
from agent.trace import warn
from common.db import get_conn, put_conn
from common.taxonomy import KINDS, TOPIC_SCOPES, format_scopes

logger = logging.getLogger(__name__)

CACHE_SECONDS = 600
UNAVAILABLE_TEXT = "The news database overview is temporarily unavailable."

# The query rows, not the text: the dates are rendered in each user's zone.
_cache: tuple[float, tuple[list[tuple], list[tuple]]] | None = None


def format_collection_start(start: date) -> str:
    return f"Collection began on {start.isoformat()}, so earlier dates are covered only partly."


def _local_day(moment: datetime) -> date:
    return moment.astimezone(user_zone()).date()


def _render(kind_rows: list[tuple], publisher_rows: list[tuple]) -> str:
    count_by_kind = {row[0]: row[1] for row in kind_rows}
    total = sum(count_by_kind.values())
    first = _local_day(min(row[2] for row in kind_rows))
    last = _local_day(max(row[3] for row in kind_rows))
    start = _local_day(min(row[4] for row in kind_rows))
    span =f"Range: {counted(total, 'article', 'articles')} from {first.isoformat()} to {last.isoformat()}."
    # Feeds and sitemaps also list reports published before the first poll, so the earliest dates are sparse.
    if first < start:
        span += " " + format_collection_start(start)
    official = count_by_kind.get("official", 0)
    media = count_by_kind.get("media", 0)
    roles = f"Articles by publisher role: official {official}, media {media}"
    if total - official - media:
        roles += f", other {total - official - media}"
    return "\n".join([
        span,
        roles + ".",
        "Main publishers: " + ", ".join(name for name, _ in publisher_rows) + ".",
        "Topics:",
        format_scopes(TOPIC_SCOPES),
        "Article types: " + ", ".join(KINDS) + ".",
    ])


def _load_rows() -> tuple[list[tuple], list[tuple]]:
    global _cache
    if _cache is not None and time.monotonic() - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT p.kind, COUNT(*), MIN(a.event_at), MAX(a.event_at), MIN(a.first_seen_at)
            FROM news.article a
            JOIN news.publisher p ON p.publisher_id = a.publisher_id
            WHERE a.status = 'ready'
            GROUP BY 1
            ORDER BY 2 DESC
            """
        )
        kind_rows = cur.fetchall()
        cur.execute(
            """
            SELECT p.name, COUNT(*)
            FROM news.article a
            JOIN news.publisher p ON p.publisher_id = a.publisher_id
            WHERE a.status = 'ready'
            GROUP BY 1
            ORDER BY 2 DESC, 1
            LIMIT 12
            """
        )
        publisher_rows = cur.fetchall()
        cur.close()
    finally:
        put_conn(conn)
    _cache = (time.monotonic(), (kind_rows, publisher_rows))
    return _cache[1]


def load_corpus_overview() -> str:
    try:
        return _render(*_load_rows())
    except Exception:
        logger.exception("load_corpus_overview failed")
        warn("corpus_unavailable")
        return UNAVAILABLE_TEXT


def load_collection_start() -> date | None:
    """The day the first ready article was collected, or None when the database cannot be read."""
    try:
        kind_rows, _ = _load_rows()
        return _local_day(min(row[4] for row in kind_rows))
    except Exception:
        logger.exception("load_collection_start failed")
        return None
