"""search_news and browse_news: story-level search and browsing, their registration and text for the gather model."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from agent.config import now_utc, user_zone
from agent.evidence import PUBLISHER_KIND_LABELS, counted
from agent.retrieval.search import SearchResult, search_stories
from agent.types import StoryHit, StoryStats
from common import prompt_text
from common.urls import url_key

if TYPE_CHECKING:
    from .registry import BrowseNewsArgs, SearchNewsArgs, ToolOutcome

INDENT = "     "
NO_FULL_TEXT = "no full text"
SORT_LABELS = {"relevance": "by relevance", "importance": "by importance", "time": "by time"}


def run_search_news(args: SearchNewsArgs) -> SearchResult:
    return _search(args, args.query)


def run_browse_news(args: BrowseNewsArgs) -> SearchResult:
    return _search(args, None)


def _search(args: SearchNewsArgs | BrowseNewsArgs, query: str | None) -> SearchResult:
    start_date = args.start_date
    if start_date is None:
        # days counts calendar days in the user's zone, today included.
        start_date = now_utc().astimezone(user_zone()).date() - timedelta(days=args.days - 1)
    return search_stories(
        query=query, days=args.days, start_date=start_date, end_date=args.end_date,
        topic=args.topic, kinds=(args.kind,) if args.kind else None,
        publisher_kind=args.publisher_kind, sort=args.sort, limit=args.limit,
    )


def search_trace_output(result: SearchResult) -> dict:
    return {"stories": [
        {
            "story_id": hit.stats.story_id,
            "lead": hit.lead.article_id,
            "related": [article.article_id for article in hit.related],
            "reports": hit.stats.report_count,
            "publishers": hit.stats.publisher_count,
            "match_score": hit.match_score,
            "browsed": hit.stats.story_id in result.browsed,
            "eligible": len(result.browsed[hit.stats.story_id]) if hit.stats.story_id in result.browsed else None,
        }
        for hit in result.hits
    ]}


def commit_search_news(args: SearchNewsArgs, result: SearchResult, *, registry) -> ToolOutcome:
    return _commit("search_news", f'query="{args.query}", ' + _scope(args), args, result, registry)


def commit_browse_news(args: BrowseNewsArgs, result: SearchResult, *, registry) -> ToolOutcome:
    return _commit("browse_news", _scope(args), args, result, registry)


def _commit(name: str, scope: str, args: SearchNewsArgs | BrowseNewsArgs, result: SearchResult,
            registry) -> ToolOutcome:
    # registry.py imports this module, so the import is deferred to call time.
    from .registry import ToolOutcome

    if not result.hits:
        text = f"{name} found no results, {scope}. " + prompt_text.text(f"tools.{name}.no_result_hint")
        return ToolOutcome(index=0, call_id="", name=name, ok=True, gather_text=text)

    stories = counted(len(result.hits), "story", "stories")
    lines = [f"{name} results, {scope}, {SORT_LABELS[args.sort]}: {stories}"]
    for hit in result.hits:
        lead = registry.add_article(hit.lead, "summary", hit.stats)
        related = [registry.add_article(article, "listed") for article in hit.related]
        lines.extend(render_hit(hit, lead.eid, [e.eid for e in related], registry.told.get(url_key(hit.lead.url))))
    if result.weak_match:
        lines.append("Note: the top result is a weak match and may be off topic.")
    return ToolOutcome(index=0, call_id="", name=name, ok=True, gather_text="\n".join(lines))


def _scope(args: SearchNewsArgs | BrowseNewsArgs) -> str:
    parts = []
    for name in ("topic", "kind", "publisher_kind"):
        value = getattr(args, name)
        if value is not None:
            parts.append(f"{name}={value}")
    if args.start_date is None:
        parts.append("today" if args.days == 1 else f"last {counted(args.days, 'day', 'days')}")
    elif args.end_date is None:
        parts.append(f"{args.start_date} to today")
    else:
        parts.append(f"{args.start_date} to {args.end_date}")
    return ", ".join(parts)


def render_hit(hit: StoryHit, lead_eid: str, related_eids: list[str], told_on: date | None) -> list[str]:
    lead = hit.lead
    lines = [f"[{lead_eid}] {lead.title}"]
    if lead.title_zh:
        lines.append(INDENT + lead.title_zh)
    meta = [lead.publisher, PUBLISHER_KIND_LABELS[lead.publisher_kind],
            f"{lead.published_at.astimezone(user_zone()):%Y-%m-%d}"]
    if lead.topics:
        meta.append(", ".join(lead.topics))
    if lead.kind:
        meta.append(lead.kind)
    if lead.body_level != "full":
        meta.append(NO_FULL_TEXT)
    stats = _render_stats(hit.stats)
    if told_on is not None:
        stats += f"; cited in the answer on {told_on}"
    lines.append(INDENT + " · ".join(meta) + " | " + stats)
    lines.append(f"{INDENT}Summary: {lead.summary}")
    if hit.related:
        others = []
        for eid, a in zip(related_eids, hit.related):
            head = [a.publisher, PUBLISHER_KIND_LABELS[a.publisher_kind],
                    f"{a.published_at.astimezone(user_zone()):%m-%d}"]
            if a.body_level != "full":
                head.append(NO_FULL_TEXT)
            others.append(f'[{eid}] {" · ".join(head)} "{a.title}"')
        lines.append(f"{INDENT}Other reports in the story: " + "; ".join(others))
    if hit.outside_window:
        lines.append(f"{INDENT}Not listed, outside this search's window: "
                     f"{counted(hit.outside_window, 'other report', 'other reports')} in the story.")
    return lines


def _render_stats(stats: StoryStats) -> str:
    text = (f"Coverage: {counted(stats.report_count, 'report', 'reports')}, "
            f"{counted(stats.publisher_count, 'publisher', 'publishers')}")
    if "official" in stats.publisher_kinds:
        text += ", including an official publisher"
    return text
