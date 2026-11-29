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

# Every prompt and the placeholders the code fills in it.
PLACEHOLDERS = {
    "gather.system": {"clock", "corpus", "follow_place"},
    "gather.clock": {"now", "zone"},
    "gather.omitted_turns": {"omitted", "shown"},
    "gather.follow_place.web": set(),
    "gather.follow_place.telegram": set(),
    "gather.budget": {"step", "max_steps", "steps_left", "max_calls", "reads_left"},
    "gather.last_step": set(),
    "gather.text_returned": set(),
    "final.system": set(),
    "final.user": {"clock", "question", "brief"},
    "final.clock": {"now", "zone"},
    "tools.search_news.description": set(),
    "tools.search_news.no_result_hint": set(),
    "tools.search_news.fields.query": set(),
    "tools.search_news.fields.days": set(),
    "tools.search_news.fields.start_date": set(),
    "tools.search_news.fields.end_date": set(),
    "tools.search_news.fields.topic": set(),
    "tools.search_news.fields.kind": set(),
    "tools.search_news.fields.publisher_kind": set(),
    "tools.search_news.fields.sort": set(),
    "tools.search_news.fields.limit": set(),
    "tools.browse_news.description": set(),
    "tools.browse_news.no_result_hint": set(),
    "tools.browse_news.fields.days": set(),
    "tools.browse_news.fields.start_date": set(),
    "tools.browse_news.fields.end_date": set(),
    "tools.browse_news.fields.topic": set(),
    "tools.browse_news.fields.kind": set(),
    "tools.browse_news.fields.publisher_kind": set(),
    "tools.browse_news.fields.sort": set(),
    "tools.browse_news.fields.limit": set(),
    "tools.read_articles.description": set(),
    "tools.read_articles.fields.ids": set(),
    "tools.read_articles.fields.urls": set(),
    "tools.read_articles.fields.max_chars": set(),
    "tools.read_history.description": set(),
    "tools.read_history.no_result_hint": set(),
    "tools.read_history.fields.keywords": set(),
    "tools.read_history.fields.limit": set(),
    "tools.check_follows.description": set(),
    "tools.reply_to_user.description": set(),
    "tools.reply_to_user.fields.text": set(),
    "follow.system": set(),
    "analyze.system": set(),
    "analyze.user": {"body_note", "topic_table", "kind_table", "title", "publisher", "body"},
    "analyze.no_body_note": set(),
    "analyze.retry_note": {"error"},
}


def _keys(table: dict, prefix: str) -> list[str]:
    keys = []
    for name, value in table.items():
        key = f"{prefix}.{name}"
        keys.extend(_keys(value, key) if isinstance(value, dict) else [key])
    return keys


def test_every_prompt_takes_exactly_its_placeholders():
    found = []
    for path in prompt_text.PROMPTS_DIR.glob("*.toml"):
        with path.open("rb") as file:
            found += _keys(tomllib.load(file), path.stem)
    assert sorted(found) == sorted(PLACEHOLDERS)
    for key, names in PLACEHOLDERS.items():
        prompt_text.render(key, **{name: "x" for name in names})


def test_tool_schemas_carry_every_description_of_tools_toml():
    names = [schema["function"]["name"] for schema in tool_schemas()]
    assert sorted(names) == sorted({key.split(".")[1] for key in PLACEHOLDERS if key.startswith("tools.")})
    for schema in tool_schemas():
        name = schema["function"]["name"]
        assert schema["function"]["description"] == prompt_text.text(f"tools.{name}.description")
        properties = schema["function"]["parameters"]["properties"]
        described = {field: spec["description"] for field, spec in properties.items()}
        prefix = f"tools.{name}.fields."
        assert described == {key.removeprefix(prefix): prompt_text.text(key)
                             for key in PLACEHOLDERS if key.startswith(prefix)}


def test_render_does_not_substitute_inside_values():
    assert "{question}" in prompt_text.render("final.user", clock="{question}", question="Q", brief="B")


def test_render_rejects_missing_and_extra_values():
    with pytest.raises(ValueError):
        prompt_text.render("final.user", clock="c", question="q")
    with pytest.raises(ValueError):
        prompt_text.render("final.user", clock="c", question="q", brief="b", extra="e")


def test_the_synthesis_prompt_and_the_evidence_block_use_the_same_wording():
    published = datetime(2026, 11, 12, tzinfo=timezone.utc)
    article = Article(article_id=1, url="https://example.com/a", title="t", title_zh="", summary="s", topics=(),
                      kind=None, publisher="OpenAI", publisher_kind="official", lang="en", published_at=published,
                      first_seen_at=published, body_level="excerpt", story_id=1)
    registry = EvidenceRegistry()
    evidence = registry.add_article(article, "summary", StoryStats(1, 1, 1, ("official",), published, published))
    registry.told[url_key(article.url)] = date(2026, 11, 10)
    registry.follows[evidence.eid] = ["OpenAI, since 2026-11-01", "Google, last 14 days"]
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
    ]:
        assert quoted in FINAL_SYSTEM_PROMPT
        assert shown in block
