"""check_follows: one search per follow of the user for the reports since its last check that were not told before,
run in parallel, and the results grouped by follow."""

from __future__ import annotations

import contextvars
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from agent import memory
from agent.config import local_day, now_utc
from agent.evidence import counted
from agent.memory import Follow
from agent.retrieval.search import SearchResult, search_stories, time_window
from agent.trace import trace_span, warn
from common.urls import url_key

from .search import register_hit, render_hit, search_trace_output
from .types import CheckFollowsArgs, PreparedCall, ToolOutcome

logger = logging.getLogger(__name__)

STORY_LIMIT = 5


@dataclass(frozen=True)
class FollowCheck:
    follow: Follow
    query: str
    days: int
    result: SearchResult | None
    error: str | None


@dataclass(frozen=True)
class FollowsResult:
    checks: list[FollowCheck]
    told: dict[str, date]  # the reports left out of the searches, see agent.memory.told_dates


def run_check_follows(prepared: PreparedCall, *, registry, state) -> FollowsResult:
    follows = memory.list_follows(state.user_key, memory.MAX_FOLLOWS) if state.user_key else []
    if not follows:
        return FollowsResult([], {})
    told = _load_told_dates(state.history_reader)
    # All follows at once: the searches wait on Jina and the database, not on this process.
    with ThreadPoolExecutor(min(len(follows), 8)) as pool:
        # Each search runs in a copy of this context, so its spans land under the check_follows span.
        futures = [pool.submit(contextvars.copy_context().run, _check, follow, told) for follow in follows]
        return FollowsResult([future.result() for future in futures], told)


def _load_told_dates(reader: Callable[[], list[dict]] | None) -> dict[str, date]:
    if reader is None:
        return {}
    try:
        return memory.told_dates(memory.past_answers(reader()))
    except Exception:  # noqa: BLE001
        logger.exception("history read for check_follows failed")
        warn("history_unavailable")
        return {}


def _check(follow: Follow, told: dict[str, date]) -> FollowCheck:
    query = follow.search_query or follow.query
    days = 30 if follow.last_checked_at else 14
    since = follow.last_checked_at.isoformat() if follow.last_checked_at else None
    with trace_span("search", input={"follow": follow.query, "query": query, "days": days, "since": since}) as span:
        try:
            result = search_stories(query=query, days=days, start_date=None, end_date=None, topic=None, kinds=None,
                                    publisher_kind=None, sort="importance", limit=STORY_LIMIT,
                                    seen_after=follow.last_checked_at, exclude_url_keys=told.keys(), semantic=False)
        except Exception as exc:  # noqa: BLE001
            logger.exception("checking follow %r failed", follow.query)
            span.fail(exc)
            return FollowCheck(follow, query, days, None, type(exc).__name__)
        span.output = search_trace_output(result)
    return FollowCheck(follow, query, days, result, None)


def follows_trace_output(result: FollowsResult) -> dict:
    return {
        "follows": [
            {"follow": check.follow.query, "query": check.query,
             "since": check.follow.last_checked_at.isoformat() if check.follow.last_checked_at else None,
             "days": check.days, "error": check.error,
             "stories": [hit.stats.story_id for hit in check.result.hits] if check.result else []}
            for check in result.checks
        ],
        "excluded": len(result.told),
    }


def commit_check_follows(args: CheckFollowsArgs, result: FollowsResult, *, registry) -> ToolOutcome:
    if not result.checks:
        return ToolOutcome(index=0, call_id="", name="check_follows", ok=True,
                           gather_text="check_follows: the user has no follows.")
    registry.told_on_by_key.update(result.told)
    lines = [f"check_follows results: {counted(len(result.checks), 'follow', 'follows')}"]
    for check in result.checks:
        lines.extend(_commit_check(check, registry))
    text = "\n".join(lines)
    ok = any(check.error is None for check in result.checks)
    return ToolOutcome(index=0, call_id="", name="check_follows", ok=ok, gather_text=text,
                       error=None if ok else text)


def _commit_check(check: FollowCheck, registry) -> list[str]:
    """The lines of one follow. Each story lead it found is registered with the follow and window that found it."""
    name = check.follow.query
    scope = _render_scope(check)
    head = f'Follow "{name}", {scope}'
    if check.error is not None:
        return [f"{head}: search failed: {check.error}."]
    hits = check.result.hits
    if not hits:
        registry.follows_without_news.append(f"{name} ({scope})")
        return [f"{head}: no new reports."]
    follow_label = f"{name}, {scope}"
    more = ""
    if check.result.is_cut:
        registry.follows_cut.append(follow_label)
        more = ", more were found and are not returned again"
    lines = [f"{head}, by importance: {counted(len(hits), 'story', 'stories')}{more}"]
    for hit in hits:
        lead_eid, related_eids = register_hit(hit, registry)
        found_by = registry.follows_by_eid.setdefault(lead_eid, [])
        if follow_label not in found_by:
            found_by.append(follow_label)
        lines.extend(render_hit(hit, lead_eid, related_eids, registry.told_on_by_key.get(url_key(hit.lead.url))))
    return lines


def searched_since(check: FollowCheck) -> datetime | None:
    """The last check, when the search reached back to it; None when the window of check.days began later."""
    checked = check.follow.last_checked_at
    if checked is None or checked < time_window(check.days, None, None, now=now_utc())[0]:
        return None
    return checked


def _render_scope(check: FollowCheck) -> str:
    since = searched_since(check)
    if since is None:
        return f"last {counted(check.days, 'day', 'days')}"
    return f"since {local_day(since)}"
