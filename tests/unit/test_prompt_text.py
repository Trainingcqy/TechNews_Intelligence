"""config/prompts/*.toml, their loader, and the wording the synthesis prompt shares with the evidence brief."""

from __future__ import annotations

import tomllib
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from agent.evidence import EvidenceRegistry, render_for_synthesis
from agent.prompts import FINAL_SYSTEM_PROMPT
from agent.tools.registry import tool_schemas
from agent.types import Article, StoryStats
from common import prompt_text
from common.urls import url_key


def test_tool_schemas_carry_every_description_of_tools_toml():
    with (prompt_text.PROMPTS_DIR / "tools.toml").open("rb") as file:
        tools = tomllib.load(file)
    assert sorted(schema["function"]["name"] for schema in tool_schemas()) == sorted(tools)
    for schema in tool_schemas():
        function = schema["function"]
        described = {field: spec["description"] for field, spec in function["parameters"]["properties"].items()}
        assert function["description"] == tools[function["name"]]["description"]
        assert described == tools[function["name"]].get("fields", {})


def test_render_does_not_substitute_inside_values():
    assert "{question}" in prompt_text.render("final.user", clock="{question}", language="L", question="Q", brief="B")


def test_render_rejects_missing_and_extra_values():
    with pytest.raises(ValueError):
        prompt_text.render("final.user", clock="c", question="q")
    with pytest.raises(ValueError):
        prompt_text.render("final.user", clock="c", language="l", question="q", brief="b", extra="e")


def test_the_synthesis_prompt_and_the_evidence_block_use_the_same_wording():
    published = datetime(2026, 11, 12, tzinfo=timezone.utc)
    article = Article(article_id=1, url="https://example.com/a", title="t", title_zh="", summary="s", topics=(),
                      kind=None, publisher="OpenAI", publisher_kind="official", lang="en", published_at=published,
                      first_seen_at=published, body_level="excerpt", story_id=1)
    registry = EvidenceRegistry()
    evidence = registry.add_article(article, "summary", StoryStats(1, 1, 1, ("official",), published, published))
    registry.told_on_by_key[url_key(article.url)] = date(2026, 11, 10)
    registry.follows_by_eid[evidence.eid] = ["OpenAI, since 2026-11-01", "Google, last 14 days"]
    registry.follows_without_news.append("Anthropic (last 14 days)")
    read = registry.add_article(replace(article, article_id=2, url="https://example.com/b", body_level="full"), "summary")
    registry.set_fulltext(read.eid, "text", 9, truncated=True)
    block, _ = render_for_synthesis(registry, 60000)
    left_out = EvidenceRegistry()
    left_out.set_fulltext(left_out.add_article(article, "summary").eid, "text", 4, truncated=False)
    block += render_for_synthesis(left_out, 0)[0]
    # What the prompt quotes, and what the block shows for it.
    for quoted, shown in [
        ('"Coverage:"', "Coverage: "),
        ('"No full text stored"', "No full text stored"),
        ('"first N of M characters"', "Full text, first 4 of 9 characters:"),
        ('"Cited in the answer on YYYY-MM-DD"', "Cited in the answer on 2026-11-10"),
        ('"Full text not included"', "Full text not included: "),
        ('"Follow:"', "Follow: OpenAI, since 2026-11-01; Google, last 14 days"),
        ('"Follows without new reports:"', "Follows without new reports: Anthropic (last 14 days)"),
        ('publisher role is "official"', ", official |"),
        ("the one on the first line of the report", "[E1] Publisher: OpenAI, official | "),
    ]:
        assert quoted in FINAL_SYSTEM_PROMPT
        assert shown in block
