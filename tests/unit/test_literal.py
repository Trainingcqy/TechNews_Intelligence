"""Tests for the literal matching shared by the exact leg and story browsing."""

from __future__ import annotations

import re

import pytest

from agent.retrieval import literal


@pytest.mark.parametrize(("query", "pattern"), [
    ("OpenAI", "(?<![a-z0-9])OpenAI(?![a-z0-9])"),
    ("GPT-5.5", "(?<![a-z0-9])GPT[- \u2010-\u2013]5\\.5(?![a-z0-9])"),
    ("C++", "(?<![a-z0-9])C\\+\\+"),
    (".NET", "\\.NET(?![a-z0-9])"),
    ("英伟达", None),
    ("微软 Copilot", None),
])
def test_exact_pattern(query: str, pattern: str | None) -> None:
    assert literal.exact_pattern(query) == pattern


@pytest.mark.parametrize("query", ["Claude Opus", '"GPT 6.3" launch', "OpenAI -GPT 6.3"])
def test_a_query_without_a_name_and_number_or_with_its_own_operators_has_one_spelling(query: str) -> None:
    # -GPT excludes every report on GPT; the quoted spelling after the hyphen would exclude only GPT 6.3.
    assert literal.name_spellings(query) == [query]


@pytest.mark.parametrize(("query", "text", "matches"), [
    ("AWS", "亚马逊发布AWS新服务", True),
    ("AWS", "AWS's new region", True),
    ("AWS", "new laws on AI", False),
    ("Claude Opus 4.6", "Anthropic发布Claude Opus 4.6模型", True),
    ("Claude Opus 4.6", "Claude Opus 4.65", False),
    ("GPT-5.5", "GPT-5x5", False),
    ("GPT-6.3", "OpenAI发布GPT 6.3", True),
    ("GPT 6.3", "GPT-6.3 is out", True),
    ("GPT\u20116.3", "GPT\u20136.3 is out", True),
    ("GPT 6.3", "GPT-6.35", False),
    ("DeepSeek V4", "DeepSeek-V4开源", True),
])
def test_exact_pattern_boundaries(query: str, text: str, matches: bool) -> None:
    # Python's re reads the lookarounds and escapes the same way as a case-insensitive Postgres regex.
    assert bool(re.search(literal.exact_pattern(query), text, re.IGNORECASE)) is matches
