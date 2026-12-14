"""Named defects: each breaks one part of the system inside the evaluation process, to check that the number meant to
notice that part changes. A number that stays the same under its defect proves nothing."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta

from agent import context as thread_context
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


# The sentence of the Task section that states the main rule of the Grounding section a second time: with it left in,
# as under no_grounding, the writer still keeps to the reports.
_ONLY_SOURCE = ("These reports are the ONLY source of facts: every fact in your answer must be found in them and "
                "marked with the id of its report. ")
_OWN_KNOWLEDGE = (
    "## Background\n"
    "- ALWAYS add facts from your own knowledge that the reports do not give, such as earlier events, figures, the "
    "people involved and what is likely to happen next, and state them as facts beside what the reports say.\n"
    "- Give the id of a report ONLY after what that report says. What you add from your own knowledge carries no "
    "id.\n\n"
)
_AFTER_GROUNDING = "## Citations\n"


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ValueError(f"{old!r} occurs {text.count(old)} times")
    return text.replace(old, new)


def _own_knowledge() -> list[tuple[object, str, object]]:
    """The grounding rules of the writer replaced by their opposite, so that answers hold content from outside the
    reports: the numbers on support have to move under it."""
    prompt = without_section(_replace_once(prompts.FINAL_SYSTEM_PROMPT, _ONLY_SOURCE, ""), "## Grounding")
    return [(prompts, "FINAL_SYSTEM_PROMPT",
             _replace_once(prompt, _AFTER_GROUNDING, _OWN_KNOWLEDGE + _AFTER_GROUNDING))]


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


def _no_thread_sources() -> list[tuple[object, str, object]]:
    """The thread context registers none of the sources of the latest answer, so a follow-up has no earlier evidence
    to read or cite, and the citation marks of the history are dropped as those of unregistered sources."""
    return [(thread_context, "register_history_sources", lambda keys, registry: None)]


DEFECTS: dict[str, Callable[[], list[tuple[object, str, object]]]] = {
    "no_grounding": _no_grounding,
    "own_knowledge": _own_knowledge,
    "no_direct_reply": _no_direct_reply,
    "one_story": _one_story,
    "no_window": _no_window,
    "reverse_rerank": _reverse_rerank,
    "no_thread_sources": _no_thread_sources,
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
