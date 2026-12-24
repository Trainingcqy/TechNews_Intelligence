"""read_articles: article bodies, their registration and text for the gather model."""

from __future__ import annotations

from dataclasses import dataclass

from agent.config import local_day
from agent.retrieval.stories import fetch_articles_by_url_keys, fetch_bodies
from agent.trace import warn
from agent.types import Article, Evidence
from common.db import get_conn, put_conn
from common.urls import url_key

from .types import PreparedCall, ReadArticlesArgs, ToolOutcome

OVER_QUOTA = "over the read limit of this request"
NO_FULL_TEXT_STORED = "no full text stored"

# (target, article, error): the article a target names, or why it names none.
_ResolvedTarget = tuple[str, Article | None, str | None]


@dataclass(frozen=True)
class ReadItem:
    target: str  # 证据编号或地址
    article: Article | None
    text: str | None
    total_chars: int
    error: str | None


@dataclass(frozen=True)
class ReadResult:
    items: list[ReadItem]


def run_read_articles(prepared: PreparedCall, *, registry, state) -> ReadResult:
    args = prepared.args
    # In request order: ids first, then urls.
    resolved = [_resolve_id(eid, registry) for eid in args.ids]
    conn = get_conn()
    try:
        cur = conn.cursor()
        resolved += _resolve_urls(cur, args.urls, state)
        bodies = fetch_bodies(cur, [article.article_id for _, article, _ in resolved
                                    if article and article.body_level == "full"])
        cur.close()
    finally:
        put_conn(conn)

    items = [_read_item(target, article, error, bodies, args.max_chars) for target, article, error in resolved]
    if prepared.dropped:
        warn("read_targets_dropped")
        items.extend(ReadItem(target, None, None, 0, OVER_QUOTA) for target in prepared.dropped)
    return ReadResult(items=items)


def _resolve_id(eid: str, registry) -> _ResolvedTarget:
    evidence = registry.get(eid)
    if evidence is None:
        return eid, None, "unknown id"
    return eid, evidence.article, None


def _resolve_urls(cur, urls: list[str], state) -> list[_ResolvedTarget]:
    """Each url once, in request order."""
    key_by_url = {url: url_key(url) for url in urls}
    allowed_key_by_url = {url: key for url, key in key_by_url.items()
                          if state.allow_any_library_url or key in state.user_url_keys}
    # A shared link carries the site's own parameters, such as NYT's smid, which the stored url does not.
    keys = [*allowed_key_by_url.values(), *(key.partition("?")[0] for key in allowed_key_by_url.values())]
    article_by_key = {url_key(article.url): article for article in fetch_articles_by_url_keys(cur, keys)}
    resolved = []
    for url, key in key_by_url.items():
        if url not in allowed_key_by_url:
            resolved.append((url, None, "the link was not provided by the user"))
        elif article := article_by_key.get(key) or article_by_key.get(key.partition("?")[0]):
            resolved.append((url, article, None))
        else:
            resolved.append((url, None, "the link is not in the news database"))
    return resolved


def _read_item(target: str, article: Article | None, error: str | None, bodies: dict[int, str],
               max_chars: int) -> ReadItem:
    if error is not None:
        return ReadItem(target, article, None, 0, error)
    body = bodies.get(article.article_id)
    if body is None:
        return ReadItem(target, article, None, 0, NO_FULL_TEXT_STORED)
    return ReadItem(target, article, body[:max_chars], len(body), None)


def read_trace_output(result: ReadResult) -> dict:
    return {"items": [
        {
            "target": item.target,
            "article_id": item.article.article_id if item.article else None,
            "chars": len(item.text) if item.text is not None else 0,
            "total_chars": item.total_chars,
            "error": item.error,
        }
        for item in result.items
    ]}


def commit_read_articles(args: ReadArticlesArgs, result: ReadResult, *, registry) -> ToolOutcome:
    lines = ["read_articles results:"]
    for item in result.items:
        lines.extend(_commit_item(item, registry))
    text = "\n".join(lines)
    # A report without stored full text still gives its title and summary.
    ok = any(item.error in (None, NO_FULL_TEXT_STORED) for item in result.items)
    return ToolOutcome(index=0, call_id="", name="read_articles", ok=ok, gather_text=text,
                       error=None if ok else text)


def _commit_item(item: ReadItem, registry) -> list[str]:
    evidence = registry.get(item.target)
    if evidence is None and item.article is not None:
        evidence = registry.add_article(item.article, "summary")
    label = evidence.eid if evidence else item.target
    if item.error is None:
        return _commit_full_text(item, evidence, label, registry)
    if item.error == NO_FULL_TEXT_STORED:
        return _commit_summary_only(item.article, label, registry)
    return [f"[{label}] read failed: {item.error}."]


def _commit_full_text(item: ReadItem, evidence: Evidence, label: str, registry) -> list[str]:
    truncated = item.total_chars > len(item.text)
    registry.set_fulltext(evidence.eid, item.text, item.total_chars, truncated)
    size = f"{item.total_chars} characters in full"
    if truncated:
        size += f", first {len(item.text)} read"
    return [f"{_render_head(label, item.article)} | {size}; added to the evidence", item.text]


def _commit_summary_only(article: Article, label: str, registry) -> list[str]:
    # A listed report, read by its id, is in the brief only once raised to summary.
    registry.add_article(article, "summary")
    return [f"{_render_head(label, article)} | {NO_FULL_TEXT_STORED}; its title and summary are in the evidence",
            f"Summary: {article.summary}"]


def _render_head(label: str, article: Article) -> str:
    return f'[{label}] "{article.title}" {article.publisher} · {local_day(article.published_at)}'
