"""Named defects: each breaks one part of the system inside the evaluation process, to check that the number meant to
notice that part changes. A number that stays the same under its defect proves nothing."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

from agent import prompts
from agent.retrieval import search as retrieval_search
from agent.tools import search as tool_search


def without_section(text: str, heading: str) -> str:
    """`text` without the Markdown section under `heading`, up to the next heading of the same or a higher level."""
    level = len(heading) - len(heading.lstrip("#"))
    pattern = re.compile(rf"^{re.escape(heading)}[ \t]*\n.*?(?=^#{{1,{level}}} |\Z)", re.M | re.S)
    result, count = pattern.subn("", text)
    if count != 1:
        raise ValueError(f"section {heading!r} occurs {count} times")
    return result


def _no_grounding() -> list[tuple[object, str, object]]:
    return [(prompts, "FINAL_SYSTEM_PROMPT", without_section(prompts.FINAL_SYSTEM_PROMPT, "## Grounding"))]


def _no_direct_reply() -> list[tuple[object, str, object]]:
    render = prompts.render_gather_system

    def render_without(*args, **kwargs) -> str:
        return without_section(render(*args, **kwargs), "## Replying to the user directly")

    return [(prompts, "render_gather_system", render_without)]


def _one_story() -> list[tuple[object, str, object]]:
    search = tool_search.search_stories

    def first_story(**kwargs):
        result = search(**kwargs)
        return replace(result, hits=result.hits[:1])

    return [(tool_search, "search_stories", first_story)]


def _no_window() -> list[tuple[object, str, object]]:
    def last_year(days, start_date, end_date, *, now):
        return now - timedelta(days=365), now

    return [(retrieval_search, "time_window", last_year)]


def _reverse_rerank() -> list[tuple[object, str, object]]:
    rerank = retrieval_search.rerank_candidates

    def reversed_order(*args, **kwargs):
        return list(reversed(rerank(*args, **kwargs)))

    return [(retrieval_search, "rerank_candidates", reversed_order)]


DEFECTS: dict[str, Callable[[], list[tuple[object, str, object]]]] = {
    "no_grounding": _no_grounding,
    "no_direct_reply": _no_direct_reply,
    "one_story": _one_story,
    "no_window": _no_window,
    "reverse_rerank": _reverse_rerank,
}


@contextmanager
def injected(name: str | None) -> Iterator[None]:
    """Run the block with the named defect in place; None runs it unchanged."""
    if name is None:
        yield
        return
    if name not in DEFECTS:
        raise ValueError(f"unknown defect {name!r}; known: {', '.join(DEFECTS)}")
    replacements = DEFECTS[name]()
    originals = [(owner, attr, getattr(owner, attr)) for owner, attr, _ in replacements]
    for owner, attr, value in replacements:
        setattr(owner, attr, value)
    try:
        yield
    finally:
        for owner, attr, value in originals:
            setattr(owner, attr, value)
