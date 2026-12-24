"""Jina Reader JSON responses: parsing, taking the article out of the page, and the checks that it is the article
that was asked for."""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from ingest.dates import parse_datetime
from ingest.extract import extract_article, is_paywalled
from ingest.models import ReaderResult

# Shorter article text means Reader got no article: a broken page, or a video page with a one-line description.
_EMPTY_BODY_CHARS = 200
_TITLE_MATCH = 0.5
_TITLE_WORD = re.compile(r"[a-z0-9]{3,}")
# Warnings in which Reader suggests a request option, and the header that applies it.
_RETRY_HINTS = (
    ("specify a timeout", "X-Timeout", "30"),
    ("shadow dom", "X-With-Shadow-Dom", "true"),
)


def titles_match(expected: str, actual: str) -> bool:
    """Whether at least half of the expected title's words appear in the page title."""
    words = set(_TITLE_WORD.findall(expected.lower()))
    if not words:
        return True
    return len(words & set(_TITLE_WORD.findall(actual.lower()))) / len(words) >= _TITLE_MATCH


def is_same_page(requested: str, final: str | None) -> bool:
    """Whether Reader ended on the URL it was asked for: the same host, with or without www, and the same path."""
    if not final:
        return False
    first, last = urlsplit(requested), urlsplit(final)
    host = lambda parts: parts.netloc.lower().removeprefix("www.")  # noqa: E731
    return host(first) == host(last) and first.path.rstrip("/") == last.path.rstrip("/")


def _failure(error_kind: str, body: str) -> ReaderResult:
    return ReaderResult(False, error_kind, None, None, body, None, {})


def parse_reader_response(status: int, text: str, *, url: str, expected_title: str | None) -> ReaderResult:
    """url is the article URL Reader was asked for; expected_title is the title the feed gave, or None when there is
    none to compare, as for a sitemap entry."""
    if status != 200:
        return _failure("reader_http", body=text)
    data = _parse_data_object(text)
    if data is None:
        return _failure("reader_invalid", body=text)

    content = (data.get("content") or "").strip()
    title = (data.get("title") or "").strip() or None
    published_at = parse_datetime(data.get("publishedTime"))
    warning = (data.get("warning") or "").strip() or None
    lowered_warning = (warning or "").lower()
    retry_headers = {header: value for hint, header, value in _RETRY_HINTS if hint in lowered_warning}
    body = extract_article(content, title or expected_title)
    error_kind = _error_kind(data, lowered_warning, body, url=url, title=title, expected_title=expected_title)
    if error_kind is not None:
        if retry_headers or "cached snapshot" in lowered_warning:
            # Reader keeps a page for an hour, a failed one included.
            retry_headers["X-No-Cache"] = "true"
        return ReaderResult(False, error_kind, title, published_at, content, warning, retry_headers)
    return ReaderResult(True, None, title, published_at, body, warning, retry_headers, is_paywalled(content))


def _parse_data_object(text: str) -> dict | None:
    try:
        data = json.loads(text).get("data")
    except (ValueError, AttributeError):
        return None
    return data if isinstance(data, dict) else None


def _error_kind(
    data: dict, lowered_warning: str, body: str, *, url: str, title: str | None, expected_title: str | None
) -> str | None:
    site_status = data.get("httpStatus")
    # Reader can end on another page, such as a redirect target or an interstitial. On the page it was asked for, a
    # title unlike the feed's is a headline changed after publication.
    ended_elsewhere = not is_same_page(url, data.get("finalUrl"))
    if isinstance(site_status, int) and site_status >= 400:
        return "reader_site_status"
    if "captcha" in lowered_warning:
        return "reader_blocked"
    if len(body) < _EMPTY_BODY_CHARS:
        return "reader_empty"
    if expected_title and title and ended_elsewhere and not titles_match(expected_title, title):
        return "reader_title_mismatch"
    return None
