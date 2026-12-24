"""Literal matching of a query in text columns, shared by the exact leg of hybrid retrieval and story browsing."""

from __future__ import annotations

import re

_REGEX_SPECIAL = re.compile(r"[\\.^$|?*+()\[\]{}]")
# A name followed by a number, which reports write with a hyphen, a typographic one, or a space: GPT-6.3, GPT 6.3.
_NAME_NUMBER = re.compile("(?<![\\w-])([A-Za-z][A-Za-z.]*)[- \u2010-\u2013]([A-Za-z]?[0-9][\\w.-]*)")


def name_spellings(query: str) -> list[str]:
    """The query, and when it has a name followed by a number, the query with that name in its two spellings."""
    if '"' in query or not _NAME_NUMBER.search(query):
        return [query]
    return [query, _NAME_NUMBER.sub(r"\1-\2", query), _NAME_NUMBER.sub(r'"\1 \2"', query)]


def exact_pattern(query: str) -> str | None:
    """The regex for an ASCII query, which must not touch an ASCII letter or digit on either side; None for any
    other query, which is matched as a substring."""
    # Postgres regexes treat CJK characters as word characters, so \m and \M would miss an English name
    # written directly against Chinese text.
    query = _NAME_NUMBER.sub("\\1\0\\2", query)
    if not query.isascii():
        return None
    pattern = _REGEX_SPECIAL.sub(lambda m: "\\" + m.group(0), query).replace("\0", "[- \u2010-\u2013]")
    if query[0].isalnum():
        pattern = "(?<![a-z0-9])" + pattern
    if query[-1].isalnum():
        pattern += "(?![a-z0-9])"
    return pattern


def literal_match(column: str, pattern: str | None, raw_query: str) -> str:
    """SQL matching the query in column: the parameter exact_pattern when there is a pattern, otherwise the SQL
    expression raw_query as a substring."""
    if pattern is None:
        return f"{column} ILIKE ('%%' || {raw_query} || '%%')"
    return f"{column} ~* %(exact_pattern)s"
