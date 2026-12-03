from __future__ import annotations

from datetime import date

from agent.config import user_zone
from agent.types import Article, Evidence, StoryStats
from common.urls import url_key

_LEVEL_RANK = {"listed": 0, "summary": 1, "fulltext": 2}
PUBLISHER_KIND_LABELS = {
    "official": "official",
    "media": "media",
    "community": "community",
    "code_host": "code and model hosting",
    "paper_host": "paper hosting",
    "social": "social and video platform",
    "personal": "personal blog",
    "unknown": "unclassified",
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def counted(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class EvidenceRegistry:
    def __init__(self) -> None:
        self._items: dict[str, Evidence] = {}
        self._eid_by_key: dict[str, str] = {}
        # url_key to the day of the latest past answer that cites it; empty unless a tool read the past answers.
        self.told: dict[str, date] = {}
        # Written by check_follows: the follows and windows that found each story lead, by evidence id, and the follows
        # it checked without finding new reports.
        self.follows: dict[str, list[str]] = {}
        self.follows_without_news: list[str] = []

    def add_article(self, article: Article, level: str, stats: StoryStats | None = None, *,
                    history: bool = False) -> Evidence:
        key = url_key(article.url)
        eid = self._eid_by_key.get(key)
        if eid is None:
            return self._new(key, article=article, level=level, stats=stats, history=history)
        evidence = self._items[eid]
        evidence.history = evidence.history and history
        if _LEVEL_RANK[level] > _LEVEL_RANK[evidence.level]:
            evidence.level = level
        if stats is not None:
            evidence.stats = stats
        return evidence

    def get(self, eid: str) -> Evidence | None:
        return self._items.get(eid)

    def by_url(self, url: str) -> Evidence | None:
        eid = self._eid_by_key.get(url_key(url))
        return self._items[eid] if eid else None

    def set_fulltext(self, eid: str, text: str, total_chars: int, truncated: bool) -> None:
        evidence = self._items[eid]
        evidence.fulltext = text
        evidence.fulltext_total_chars = total_chars
        evidence.truncated = truncated
        evidence.level = "fulltext"
        evidence.history = False

    def citable_ids(self) -> set[str]:
        return {eid for eid, evidence in self._items.items() if evidence.level != "listed"}

    def items(self) -> list[Evidence]:
        return list(self._items.values())

    def _new(self, key: str, **fields) -> Evidence:
        eid = f"E{len(self._items) + 1}"
        evidence = Evidence(eid=eid, **fields)
        self._items[eid] = evidence
        self._eid_by_key[key] = eid
        return evidence


def render_for_synthesis(registry: EvidenceRegistry, max_chars: int) -> tuple[str, list[str]]:
    """The evidence brief, and the ids left out: the items left out whole, then the reads whose body is left out.

    This turn's evidence comes first. Over max_chars, history items go first, last registered first, then this turn's
    reports that were not read, last registered first, then the bodies of this turn's reads, last read first. A read
    whose body is left out keeps its entry, with a line saying so. The line of the follows checked without new reports
    leads the brief outside max_chars.
    """
    citable = [evidence for evidence in registry.items() if evidence.level != "listed"]
    current = [e for e in citable if not e.history]
    history = [e for e in citable if e.history]
    # Popped from the end: history items, then this turn's reports that were not read.
    removable = [e for e in current if e.level != "fulltext"] + history
    fulltext = [e.eid for e in current if e.level == "fulltext"]
    kept = list(removable)
    with_body = list(fulltext)
    while True:
        whole = {e.eid for e in removable[len(kept):]}
        shown = set(with_body)
        text = "\n\n".join(_render(e, e.eid in shown, registry.told.get(url_key(e.article.url)),
                                   registry.follows.get(e.eid))
                           for e in current + history if e.eid not in whole)
        if len(text) <= max_chars or not (kept or with_body):
            if registry.follows_without_news:
                text = f"Follows without new reports: {', '.join(registry.follows_without_news)}\n\n{text}"
            return text, [e.eid for e in citable if e.eid in whole] + [eid for eid in fulltext if eid not in shown]
        if kept:
            kept.pop()
        else:
            with_body.pop()


def _render(evidence: Evidence, with_body: bool, told_on: date | None, follows: list[str] | None) -> str:
    lines = _render_article(evidence, told_on, follows)
    if with_body:
        text = evidence.fulltext or ""
        if evidence.truncated:
            lines.append(f"Full text, first {len(text)} of {evidence.fulltext_total_chars} characters:")
        else:
            lines.append(f"Full text, {evidence.fulltext_total_chars} characters:")
        lines.append(text)
    elif evidence.level == "fulltext":
        lines.append("Full text not included: it was read, and left out here for length.")
    return "\n".join(lines)


def _render_article(evidence: Evidence, told_on: date | None, follows: list[str] | None) -> list[str]:
    article = evidence.article
    published = article.published_at.astimezone(user_zone())
    # The publisher sits beside the id so that the writer does not take one report's publisher for another's.
    lines = [f"[{evidence.eid}] Publisher: {article.publisher}, {PUBLISHER_KIND_LABELS[article.publisher_kind]} | "
             f"Published: {published:%Y-%m-%d} ({WEEKDAYS[published.weekday()]})",
             f"Title: {article.title}"]
    if article.title_zh:
        lines.append(f"Chinese title: {article.title_zh}")
    meta = []
    if article.topics:
        meta.append("Topics: " + ", ".join(article.topics))
    if article.kind:
        meta.append(f"Type: {article.kind}")
    if meta:
        lines.append(" | ".join(meta))
    if evidence.stats is not None:
        lines.append(_render_stats(evidence.stats))
    if follows:
        lines.append(f"Follow: {'; '.join(follows)}")
    if told_on is not None:
        lines.append(f"Cited in the answer on {told_on}")
    lines.append(f"Summary: {article.summary}")
    if article.body_level != "full":
        lines.append("No full text stored: the summary is based only on the title and an excerpt.")
    return lines


def _render_stats(stats: StoryStats) -> str:
    parts = [counted(stats.report_count, "report", "reports"), counted(stats.publisher_count, "publisher", "publishers")]
    if "official" in stats.publisher_kinds:
        parts.append("including an official publisher")
    parts.append(f"first {stats.first_at.astimezone(user_zone()):%Y-%m-%d}")
    parts.append(f"latest {stats.last_at.astimezone(user_zone()):%Y-%m-%d}")
    return "Coverage: " + ", ".join(parts)
