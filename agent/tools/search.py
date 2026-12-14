"""search_news and browse_news: story-level search and browsing, their registration and text for the gather model."""

from __future__ import annotations

from datetime import date, timedelta

from agent.config import local_day, now_utc, user_zone
from agent.evidence import PUBLISHER_KIND_LABELS, counted
from agent.retrieval.search import SearchResult, search_stories
from agent.types import Article, StoryHit, StoryStats
from common import prompt_text
from common.urls import url_key

from .types import BrowseNewsArgs, SearchNewsArgs, ToolOutcome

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
    return _commit("search_news", f'query="{args.query}", ' + _render_scope(args), args, result, registry)


def commit_browse_news(args: BrowseNewsArgs, result: SearchResult, *, registry) -> ToolOutcome:
    return _commit("browse_news", _render_scope(args), args, result, registry)


def _commit(name: str, scope: str, args: SearchNewsArgs | BrowseNewsArgs, result: SearchResult,
            registry) -> ToolOutcome:
    if not result.hits:
        text = f"{name} found no results, {scope}. " + prompt_text.text(f"tools.{name}.no_result_hint")
        return ToolOutcome(index=0, call_id="", name=name, ok=True, gather_text=text)

    stories = counted(len(result.hits), "story", "stories")
    lines = [f"{name} results, {scope}, {SORT_LABELS[args.sort]}: {stories}"]
    for hit in result.hits:
        lead_eid, related_eids = register_hit(hit, registry)
        lines.extend(render_hit(hit, lead_eid, related_eids, registry.told_on_by_key.get(url_key(hit.lead.url))))
    if result.is_weak_match:
        lines.append("Note: the top result is a weak match and may be off topic.")
    return ToolOutcome(index=0, call_id="", name=name, ok=True, gather_text="\n".join(lines))


def register_hit(hit: StoryHit, registry) -> tuple[str, list[str]]:
    """Register the lead of a story as a summary and its other reports as listed; return their evidence ids."""
    lead = registry.add_article(hit.lead, "summary", hit.stats)
    related = [registry.add_article(article, "listed") for article in hit.related]
    return lead.eid, [evidence.eid for evidence in related]


def _render_scope(args: SearchNewsArgs | BrowseNewsArgs) -> str:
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
    coverage = _render_stats(hit.stats)
    if told_on is not None:
        coverage += f"; cited in the answer on {told_on}"
    lines.append(INDENT + _render_lead_meta(lead) + " | " + coverage)
    lines.append(f"{INDENT}Summary: {lead.summary}")
    if hit.related:
        lines.append(f"{INDENT}Other reports in the story: " + _render_related(related_eids, hit.related))
    if hit.outside_window:
        lines.append(f"{INDENT}Not listed, outside this search's window: "
                     f"{counted(hit.outside_window, 'other report', 'other reports')} in the story.")
    return lines


def _render_lead_meta(lead: Article) -> str:
    parts = [lead.publisher, PUBLISHER_KIND_LABELS[lead.publisher_kind], local_day(lead.published_at)]
    if lead.topics:
        parts.append(", ".join(lead.topics))
    if lead.kind:
        parts.append(lead.kind)
    if lead.body_level != "full":
        parts.append(NO_FULL_TEXT)
    return " · ".join(parts)


def _render_related(eids: list[str], articles: tuple[Article, ...]) -> str:
    entries = []
    for eid, article in zip(eids, articles):
        parts = [article.publisher, PUBLISHER_KIND_LABELS[article.publisher_kind],
                 f"{article.published_at.astimezone(user_zone()):%m-%d}"]
        if article.body_level != "full":
            parts.append(NO_FULL_TEXT)
        entries.append(f'[{eid}] {" · ".join(parts)} "{article.title}"')
    return "; ".join(entries)


def _render_stats(stats: StoryStats) -> str:
    text = (f"Coverage: {counted(stats.report_count, 'report', 'reports')}, "
            f"{counted(stats.publisher_count, 'publisher', 'publishers')}")
    if "official" in stats.publisher_kinds:
        text += ", including an official publisher"
    return text
