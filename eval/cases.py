"""The data model of an evaluation case: a scripted conversation, the checks on its turns and what it needs from the
snapshot. eval/checks.py builds the checks and preconditions; eval/harness.py runs the cases."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from eval.records import TurnRecord


@dataclass(frozen=True)
class Check:
    """An assertion on one turn. `run` gets the turn and the earlier turns of the same repetition, oldest first, and
    returns None when the turn passes, else the reason it fails. A check with `rubric` has no `run`: the judge answers
    the yes-or-no question, and yes passes."""

    name: str
    run: Callable[[TurnRecord, Sequence[TurnRecord]], str | None] | None = None
    rubric: str | None = None


@dataclass(frozen=True)
class Precondition:
    """What a case needs from the snapshot. `holds` gets a cursor on the snapshot database and the snapshot moment,
    and returns None when the condition holds, else what it found instead."""

    name: str
    holds: Callable[[Any, Any], str | None]


@dataclass(frozen=True)
class Ask:
    text: str
    checks: tuple[Check, ...] = ()
    conv: str = "main"  # asks with the same name share a conversation
    clock: timedelta = timedelta(0)  # offset from the snapshot moment, such as timedelta(days=-1)


@dataclass(frozen=True)
class Follow:
    """Adds a follow for the user of the repetition before the next ask."""

    query: str


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    steps: tuple[Ask | Follow, ...]
    requires: tuple[Precondition, ...] = ()
    skip_global: tuple[str, ...] = ()  # names of the global checks that do not apply to this case
