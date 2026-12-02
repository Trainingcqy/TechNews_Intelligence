from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from agent import prompts
from agent.retrieval import search as retrieval_search
from agent.retrieval.search import SearchResult
from agent.tools import search as tool_search
from eval import defects

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _gather_system() -> str:
    return prompts.render_gather_system(NOW, "corpus", 0, 0, "eval")


def test_without_section_removes_one_section_and_keeps_its_neighbours():
    text = "# Rules\n\n## A\na1\na2\n\n## B\nb1\n\n# Output\nend\n"

    assert defects.without_section(text, "## A") == "# Rules\n\n## B\nb1\n\n# Output\nend\n"
    assert defects.without_section(text, "## B") == "# Rules\n\n## A\na1\na2\n\n# Output\nend\n"
    # A deeper heading belongs to the section.
    assert defects.without_section("## A\na\n### A1\nx\n## B\nb\n", "## A") == "## B\nb\n"
    with pytest.raises(ValueError):
        defects.without_section(text, "## C")


def test_prompt_defects_drop_their_section_only_inside_the_block():
    # The headings are named in defects.py; a renamed heading must fail here, not pass as a defect that changes nothing.
    assert "## Grounding" in prompts.FINAL_SYSTEM_PROMPT and "## Replying to the user directly" in _gather_system()

    with defects.injected("no_grounding"):
        assert "## Grounding" not in prompts.FINAL_SYSTEM_PROMPT
        assert "## Citations" in prompts.FINAL_SYSTEM_PROMPT
    with defects.injected("no_direct_reply"):
        assert "## Replying to the user directly" not in _gather_system()
        assert "## Searching" in _gather_system()
    # own_knowledge also takes the sentence of the Task section that repeats the rule, and puts the opposite rule
    # where the Grounding section was.
    with defects.injected("own_knowledge"):
        changed = prompts.FINAL_SYSTEM_PROMPT
        assert "ONLY source of facts" not in changed and "## Grounding" not in changed
        assert "in the user message. NEVER call tools.\n" in changed
        assert "# Rules\n\n## Background\n- ALWAYS add facts from your own knowledge" in changed
        assert "carries no id.\n\n## Citations\n" in changed

    assert "## Grounding" in prompts.FINAL_SYSTEM_PROMPT and "## Replying to the user directly" in _gather_system()
    assert "ONLY source of facts" in prompts.FINAL_SYSTEM_PROMPT


def test_search_defects_change_the_result_and_are_undone_after_an_exception(monkeypatch):
    monkeypatch.setattr(tool_search, "search_stories",
                        lambda **kwargs: SearchResult(hits=["a", "b", "c"], weak_match=False, browsed={1: [2]}))
    monkeypatch.setattr(retrieval_search, "rerank_candidates", lambda query, candidates, **kwargs: [1, 2, 3])
    window = retrieval_search.time_window

    with defects.injected("one_story"):
        result = tool_search.search_stories(query="q")
        assert (result.hits, result.browsed) == (["a"], {1: [2]})
    with defects.injected("reverse_rerank"):
        assert retrieval_search.rerank_candidates("q", []) == [3, 2, 1]
    with pytest.raises(RuntimeError), defects.injected("no_window"):
        assert retrieval_search.time_window(1, date(2026, 12, 1), date(2026, 12, 1), now=NOW) == (
            NOW - timedelta(days=365), NOW)
        raise RuntimeError

    assert len(tool_search.search_stories(query="q").hits) == 3
    assert retrieval_search.rerank_candidates("q", []) == [1, 2, 3]
    assert retrieval_search.time_window is window


def test_an_unknown_defect_is_rejected_and_none_changes_nothing():
    with pytest.raises(ValueError), defects.injected("no_such_defect"):
        pass
    with defects.injected(None):
        assert "## Grounding" in prompts.FINAL_SYSTEM_PROMPT
