"""The two models' messages, filled from config/prompts/gather.toml and final.toml."""

from __future__ import annotations

from datetime import datetime

from agent.citations import has_cjk
from agent.evidence import EvidenceRegistry, counted, render_for_synthesis
from common import prompt_text

# Read at call time, so that an evaluation run can replace it.
FINAL_SYSTEM_PROMPT = prompt_text.text("final.system")

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _clock(key: str, now: datetime) -> str:
    offset = now.strftime("%z")
    utc = f"UTC{offset[:3]}:{offset[3:]}"
    # A fixed-offset zone, such as the CLI machine's, has no name.
    name = getattr(now.tzinfo, "key", None)
    return prompt_text.render(key, now=f"{now:%Y-%m-%d} {_WEEKDAYS[now.weekday()]} {now:%H:%M}",
                              zone=f"{name}, {utc}" if name else utc)


def gather_clock(now: datetime) -> str:
    return _clock("gather.clock", now)


def final_clock(now: datetime) -> str:
    return _clock("final.clock", now)


def follow_entrance(channel: str) -> str:
    """Where the user manages follows: telegram, or web for every other channel."""
    return "telegram" if channel == "telegram" else "web"


def _question_language(question: str) -> str:
    return "Chinese" if has_cjk(question) else "English"


def render_gather_system(now: datetime, corpus: str, omitted: int, shown: int, channel: str) -> str:
    clock = gather_clock(now)
    if omitted > 0:
        note = prompt_text.render("gather.omitted_turns", omitted=counted(omitted, "earlier turn", "earlier turns"),
                                  shown=counted(shown, "turn", "turns"))
        clock = f"{clock}\n{note}"
    place = prompt_text.text(f"gather.follow_place.{follow_entrance(channel)}")
    return prompt_text.render("gather.system", clock=clock, corpus=corpus, follow_place=place)


def render_gather_user(question: str) -> str:
    # Named next to the question, since the system prompt's rule alone does not keep direct replies to its language.
    return prompt_text.render("gather.user", language=_question_language(question), question=question)


def render_final_user(question: str, registry: EvidenceRegistry, max_chars: int,
                      now: datetime) -> tuple[str, list[str]]:
    """The synthesis user message, and the evidence ids left out of its brief, see render_for_synthesis."""
    brief, left_out = render_for_synthesis(registry, max_chars)
    # Named next to the question, since the system prompt's rule alone does not keep the writer to its language.
    return prompt_text.render("final.user", clock=final_clock(now), language=_question_language(question),
                              question=question, brief=brief), left_out
