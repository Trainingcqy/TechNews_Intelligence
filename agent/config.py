from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The zone of the user's clock: the current time given to the models, date filters and the dates shown to users are in
# it. A web request names it; Telegram, the evaluation and a missing or unknown name use DEFAULT_ZONE. The database
# session is UTC.
DEFAULT_ZONE = ZoneInfo("Asia/Shanghai")
_USER_ZONE: ContextVar[tzinfo] = ContextVar("agent_user_zone", default=DEFAULT_ZONE)


def zone_named(name: str | None) -> tzinfo:
    if not name:
        return DEFAULT_ZONE
    try:
        return ZoneInfo(name)
    # A name such as "America" is a directory of the zone database and raises an OSError.
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return DEFAULT_ZONE


def user_zone() -> tzinfo:
    return _USER_ZONE.get()


def local_day(moment: datetime) -> str:
    return f"{moment.astimezone(user_zone()):%Y-%m-%d}"


@contextmanager
def using_zone(zone: tzinfo) -> Iterator[None]:
    token = _USER_ZONE.set(zone)
    try:
        yield
    finally:
        _USER_ZONE.reset(token)


# The clock of a turn. Nothing sets it in production, so the time is the system's; the evaluation fixes it at the
# moment of its database snapshot.
_CLOCK: ContextVar[datetime | None] = ContextVar("agent_clock", default=None)


def now_utc() -> datetime:
    return _CLOCK.get() or datetime.now(timezone.utc)


@contextmanager
def using_clock(now: datetime | None) -> Iterator[None]:
    """Fix now_utc() at `now` inside the block; None leaves the clock as it is."""
    if now is None:
        yield
        return
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    token = _CLOCK.set(now)
    try:
        yield
    finally:
        _CLOCK.reset(token)


@dataclass(frozen=True)
class AgentConfig:
    max_steps: int = 5  # AGENT_MAX_STEPS, 1 to 6
    max_calls_per_step: int = 5
    max_read_articles: int = 10  # per request
    history_turns: int = 4  # AGENT_HISTORY_TURNS
    history_answer_chars: int = 6000
    synthesis_evidence_chars: int = 120000


def load_config() -> AgentConfig:
    overrides: dict[str, int] = {}
    max_steps_text = os.environ.get("AGENT_MAX_STEPS", "").strip()
    if max_steps_text:
        max_steps = int(max_steps_text)
        if not 1 <= max_steps <= 6:
            raise ValueError(f"AGENT_MAX_STEPS must be between 1 and 6, got {max_steps_text!r}")
        overrides["max_steps"] = max_steps
    history_turns_text = os.environ.get("AGENT_HISTORY_TURNS", "").strip()
    if history_turns_text:
        overrides["history_turns"] = int(history_turns_text)
    return AgentConfig(**overrides)
