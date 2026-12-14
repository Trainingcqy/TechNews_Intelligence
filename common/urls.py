"""URL normalization shared by the collection pipeline and the agent."""

from __future__ import annotations

import re
from urllib.parse import SplitResult, urlsplit

# Stored article URLs are all ASCII, so a non-ASCII character such as Chinese text
# or full-width punctuation right after a link ends it.
URL_RE = re.compile(r"https?://[^\s<>\])\"'\u0080-\U0010ffff]+")
_TRAILING_PUNCT_RE = re.compile(r"[)\]\}）】》\.,。，;；:：!！?？、]+$")
# f=rss is appended to every link in the 36Kr and Huxiu feeds.
_TRACKING_PARAMS = frozenset({"f", "fbclid", "gclid", "mc_cid", "mc_eid", "ref_src"})
# The FT feed appends syn-<id>=1 to most of its links; a link copied from the browser does not carry it.
_TRACKING_PREFIXES = ("utm_", "syn-")
_DEFAULT_PORT_SUFFIX_BY_SCHEME = {"http": ":80", "https": ":443"}


def _parse(url: str) -> tuple[str, SplitResult | None]:
    cleaned = _TRAILING_PUNCT_RE.sub("", url.strip())
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned, None
    return cleaned, parts if parts.hostname else None


def url_key(url: str) -> str:
    cleaned, parts = _parse(url)
    if parts is None:
        return cleaned.lower()
    host = parts.netloc.rpartition("@")[2].lower().removeprefix("www.")
    host = host.removesuffix(_DEFAULT_PORT_SUFFIX_BY_SCHEME.get(parts.scheme, ""))
    key = host + parts.path.rstrip("/")
    query = _normalized_query(parts.query)
    return f"{key}?{query}" if query else key


def _normalized_query(query: str) -> str:
    """The query parameters other than tracking ones, sorted by name."""
    params = []
    for param in query.split("&"):
        name = param.partition("=")[0]
        if param and not _is_tracking_param(name):
            params.append((name, param))
    params.sort(key=lambda item: item[0])
    return "&".join(param for _, param in params)


def _is_tracking_param(name: str) -> bool:
    return name.startswith(_TRACKING_PREFIXES) or name in _TRACKING_PARAMS


def host_of(url: str) -> str:
    parts = _parse(url)[1]
    return parts.hostname.removeprefix("www.") if parts else ""


def extract_urls(text: str) -> list[str]:
    urls = (_TRAILING_PUNCT_RE.sub("", url) for url in URL_RE.findall(text or ""))
    return list(dict.fromkeys(urls))
