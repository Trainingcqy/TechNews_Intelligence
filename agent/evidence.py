from __future__ import annotations

from datetime import date

from agent.config import local_day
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


def counted(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


class EvidenceRegistry:
    def __init__(self) -> None:
        self._items: dict[str, Evidence] = {}
        self._eid_by_key: dict[str, str] = {}
        # url_key to the day of the latest past answer that cites it; empty unless a tool read the past answers.
        self.told_on_by_key: dict[str, date] = {}
        # Written by check_follows: the follows and windows that found each story lead, by evidence id, and the follows
        # it checked without finding new reports.
        self.follows_by_eid: dict[str, list[str]] = {}
        self.follows_without_news: list[str] = []
        self.follows_cut: list[str] = []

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
        # A second read with a smaller max_chars must not cut the text already there.
        if len(text) >= len(evidence.fulltext or ""):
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
    reports that were not read, last registered first, then the bodies of this turn's reads, last registered first. A read
    whose body is left out keeps its entry, with a line saying so. The line of the follows checked without new reports
    leads the brief outside max_chars.
    """
    citable = [evidence for evidence in registry.items() if evidence.level != "listed"]
    current = [evidence for evidence in citable if not evidence.history]
    history = [evidence for evidence in citable if evidence.history]
    # Popped from the end: history items, then this turn's reports that were not read.
    removable = [evidence for evidence in current if evidence.level != "fulltext"] + history
    read_eids = [evidence.eid for evidence in current if evidence.level == "fulltext"]
    kept = list(removable)
    with_body = list(read_eids)
    while True:
        left_out_whole = {evidence.eid for evidence in removable[len(kept):]}
        text = "\n\n".join(_render(evidence, evidence.eid in with_body, registry)
                           for evidence in current + history if evidence.eid not in left_out_whole)
        if len(text) <= max_chars or not (kept or with_body):
            break
        if kept:
            kept.pop()
        else:
            with_body.pop()
    if registry.follows_cut:
        text = f"Follows with more new reports than those given here: {', '.join(registry.follows_cut)}\n\n{text}"
    if registry.follows_without_news:
        text = f"Follows without new reports: {', '.join(registry.follows_without_news)}\n\n{text}"
    bodies_left_out = [eid for eid in read_eids if eid not in with_body]
    return text, [evidence.eid for evidence in citable if evidence.eid in left_out_whole] + bodies_left_out


def _render(evidence: Evidence, with_body: bool, registry: EvidenceRegistry) -> str:
    told_on = registry.told_on_by_key.get(url_key(evidence.article.url))
    lines = _render_article(evidence, told_on, registry.follows_by_eid.get(evidence.eid))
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
    # The publisher sits beside the id so that the writer does not take one report's publisher for another's.
    lines = [f"[{evidence.eid}] Publisher: {article.publisher}, {PUBLISHER_KIND_LABELS[article.publisher_kind]} | "
             f"Date: {local_day(article.published_at)}",
             f"Title: {article.title}"]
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
    parts.append(f"first {local_day(stats.first_at)}")
    parts.append(f"latest {local_day(stats.last_at)}")
    return "Coverage: " + ", ".join(parts)
