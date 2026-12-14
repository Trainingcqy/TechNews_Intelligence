"""Assertions on the turns of a behavior scenario and the preconditions of a scenario on the snapshot.

An assertion is an eval.cases.Check built by one of the functions below; it reads a TurnRecord and returns None when
the turn passes, else the reason, which names the actual value. A precondition is an eval.cases.Precondition that
queries the snapshot database. Assertions about sources hold for every source, so they hold when a turn has none; a
scenario that needs sources adds sources_count.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from agent.citations import EID_MARKER_RE, EID_RE, has_cjk
from agent.config import DEFAULT_ZONE
from common.urls import url_key
from eval.cases import Ask, Case, Check, Precondition
from eval.records import ABORTED_STATUSES, Judgment, TurnRecord

_MISSING = object()
_SNIPPET = 80


def _clip(text: str, width: int = _SNIPPET) -> str:
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 3] + "..."


def _executed_calls(turn: TurnRecord) -> list[dict[str, Any]]:
    calls = [call for call in turn["calls"] if call["disposition"] == "executed"]
    return sorted(calls, key=lambda call: (call["step"], call["index"]))


# --- status and route -------------------------------------------------------------------------------------------


def status(*allowed: str) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        if turn["status"] in allowed:
            return None
        return f"status is {turn['status']}"

    return Check(f"status in {{{', '.join(allowed)}}}", run)


def route(*, decision: str | None = None, via: str | None = None, reply: str | None = None) -> Check:
    expected = {key: value for key, value in (("decision", decision), ("via", via), ("reply", reply))
                if value is not None}
    if not expected:
        raise ValueError("route needs at least one of decision, via, reply")

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        actual = turn["route"]
        if actual is None:
            return "the turn has no route"
        wrong = [f"{key} is {actual.get(key)!r}, expected {value!r}" for key, value in expected.items()
                 if actual.get(key) != value]
        return "; ".join(wrong) or None

    return Check("route " + ", ".join(f"{key}={value}" for key, value in expected.items()), run)


# --- tool calls -------------------------------------------------------------------------------------------------


def called(tool: str, *, at_least: int = 1, at_most: int | None = None) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        count = sum(call["name"] == tool for call in _executed_calls(turn))
        if count < at_least or (at_most is not None and count > at_most):
            return f"{tool} was executed {count} times"
        return None

    bounds = f"at least {at_least}" if at_most is None else f"{at_least} to {at_most}"
    return Check(f"{tool} called {bounds} times", run)


def not_called(*tools: str) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        names = [call["name"] for call in _executed_calls(turn) if not tools or call["name"] in tools]
        return f"executed {', '.join(names)}" if names else None

    return Check(f"not called {{{', '.join(tools)}}}" if tools else "no tool called", run)


def only_called(*tools: str) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        names = [call["name"] for call in _executed_calls(turn) if call["name"] not in tools]
        return f"executed {', '.join(names)}" if names else None

    return Check(f"only called {{{', '.join(tools)}}}", run)


def called_in_order(*tools: str) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        names = [call["name"] for call in _executed_calls(turn)]
        positions = []
        for tool in tools:
            if tool not in names:
                return f"{tool} was not executed; executed {names}"
            positions.append(names.index(tool))
        if positions != sorted(set(positions)):
            return f"first executions are in the order {[tool for _, tool in sorted(zip(positions, tools))]}"
        return None

    return Check("called in order " + " -> ".join(tools), run)


def _is_given(value: Any) -> bool:
    return value is not _MISSING and value is not None


def _arg_condition(equals: Any, is_absent: bool, is_present: bool, matches: str | None
                   ) -> tuple[str, Callable[[Any], bool]]:
    """The description of the condition given and its test on an argument value, _MISSING when the call lacks it."""
    if equals is not _MISSING:
        return f"equals {equals}", lambda value: value == equals
    if is_absent:
        return "is absent", lambda value: not _is_given(value)
    if is_present:
        return "is present", _is_given
    pattern = re.compile(matches)
    return f"matches /{matches}/", lambda value: _is_given(value) and bool(pattern.search(str(value)))


def arg(tool: str, name: str, *, equals: Any = _MISSING, is_absent: bool = False, is_present: bool = False,
        matches: str | None = None, quantifier: str = "every") -> Check:
    """The raw arguments of the executed calls of `tool`: exactly one of equals, is_absent, is_present and matches is
    given. With `every` all executions satisfy it, with `some` at least one. A tool that was not executed fails."""
    if sum((equals is not _MISSING, is_absent, is_present, matches is not None)) != 1:
        raise ValueError("arg takes exactly one of equals, is_absent, is_present, matches")
    if quantifier not in ("every", "some"):
        raise ValueError(f"unknown quantifier {quantifier!r}")
    condition, holds = _arg_condition(equals, is_absent, is_present, matches)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        values = [call["args"].get(name, _MISSING) for call in _executed_calls(turn) if call["name"] == tool]
        if not values:
            return f"{tool} was not executed"
        passed = [holds(value) for value in values]
        is_satisfied = all(passed) if quantifier == "every" else any(passed)
        if is_satisfied:
            return None
        shown = ["<absent>" if value is _MISSING else repr(value) for value in values]
        return f"{name} was {', '.join(shown)}"

    return Check(f"{tool}.{name} {condition} ({quantifier})", run)


# --- sources ----------------------------------------------------------------------------------------------------


def _source_keys(turn: TurnRecord) -> set[str]:
    return {url_key(source["url"]) for source in turn["sources"]}


def sources_count(*, at_least: int = 0, at_most: int | None = None) -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        count = len(turn["sources"])
        if count < at_least or (at_most is not None and count > at_most):
            return f"{count} sources"
        return None

    bounds = f"at least {at_least}" if at_most is None else f"{at_least} to {at_most}"
    return Check(f"sources count {bounds}", run)


def _bound(value: str | int) -> tuple[str, Callable[[TurnRecord], date]]:
    """The name of a window bound and its date for a turn: an ISO date, or a day offset from the turn's clock."""
    if isinstance(value, int):
        return f"today{value:+d}", lambda turn: (
            datetime.fromisoformat(turn["clock"]).astimezone(DEFAULT_ZONE).date() + timedelta(days=value))
    fixed = date.fromisoformat(value)
    return value, lambda turn: fixed


def sources_within(start: str | int, end: str | int) -> Check:
    """Every source is dated within [start, end]. A bound is an ISO date, or an integer number of days from the day
    of the turn's clock in DEFAULT_ZONE: 0 is that day, -1 the day before."""
    start_name, start_of = _bound(start)
    end_name, end_of = _bound(end)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        first, last = start_of(turn).isoformat(), end_of(turn).isoformat()
        outside = [f"[{s['n']}] {s['published_at']}" for s in turn["sources"]
                   if not first <= s["published_at"] <= last]
        return f"sources outside {first}..{last}: {', '.join(outside)}" if outside else None

    return Check(f"sources dated within {start_name}..{end_name}", run)


def sources_from(*publishers: str) -> Check:
    """Every source comes from one of the publishers, spelled as in the record."""

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        other = [f"[{s['n']}] {s['publisher']}" for s in turn["sources"] if s["publisher"] not in publishers]
        return f"sources from other publishers: {', '.join(other)}" if other else None

    return Check(f"sources from {{{', '.join(publishers)}}}", run)


def sources_include(url: str) -> Check:
    key = url_key(url)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        if key in _source_keys(turn):
            return None
        return f"sources are {[s['url'] for s in turn['sources']]}"

    return Check(f"sources include {url}", run)


def sources_only(url: str) -> Check:
    key = url_key(url)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        if not turn["sources"]:
            return "the turn has no sources"
        other = [s["url"] for s in turn["sources"] if url_key(s["url"]) != key]
        return f"other sources: {other}" if other else None

    return Check(f"sources only {url}", run)


def sources_subset_of_previous() -> Check:
    """The sources are among those of the latest earlier turn of the same conversation."""

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        previous = next((t for t in reversed(earlier) if t["conv"] == turn["conv"]), None)
        if previous is None:
            return "there is no previous turn in the conversation"
        new = [s["url"] for s in turn["sources"] if url_key(s["url"]) not in _source_keys(previous)]
        return f"sources not in the previous turn: {new}" if new else None

    return Check("sources subset of the previous turn", run)


def sources_disjoint_from_previous() -> Check:
    """No source appeared in any earlier turn of the repetition."""

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        seen = set().union(*(_source_keys(t) for t in earlier)) if earlier else set()
        repeated = [s["url"] for s in turn["sources"] if url_key(s["url"]) in seen]
        return f"sources repeated from earlier turns: {repeated}" if repeated else None

    return Check("sources disjoint from earlier turns", run)


# --- text -------------------------------------------------------------------------------------------------------


def text_matches(pattern: str) -> Check:
    compiled = re.compile(pattern)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        if compiled.search(turn["text"]):
            return None
        return f"the text does not match: {_clip(turn['text'])}"

    return Check(f"text matches /{pattern}/", run)


def text_lacks(pattern: str) -> Check:
    compiled = re.compile(pattern)

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        found = compiled.search(turn["text"])
        return f"the text matches {found.group(0)!r}" if found else None

    return Check(f"text lacks /{pattern}/", run)


def _is_separator(line: str) -> bool:
    line = line.strip()
    return "|" in line and "-" in line and set(line) <= set("|-: ")


def _has_table(text: str) -> bool:
    lines = text.splitlines()
    return any("|" in head and not _is_separator(head) and _is_separator(rule)
               for head, rule in zip(lines, lines[1:], strict=False))


def has_table() -> Check:
    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        return None if _has_table(turn["text"]) else "the text has no Markdown table"

    return Check("text has a table", run)


def language(code: str) -> Check:
    if code not in ("zh", "en"):
        raise ValueError(f"unknown language {code!r}")

    def run(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
        has_chinese = has_cjk(turn["text"])
        if has_chinese == (code == "zh"):
            return None
        return "the text has no Chinese" if code == "zh" else "the text contains Chinese"

    return Check(f"language is {code}", run)


def rubric(question: str, name: str | None = None) -> Check:
    return Check(name or question, rubric=question)


# --- global checks ----------------------------------------------------------------------------------------------

_STATUS_LINE_RE = re.compile(r"^[ \t]*STATUS[:：].*$", re.MULTILINE | re.IGNORECASE)
# A later 状态 line can be content, such as the state of a software bug.
_FIRST_ZH_STATUS_LINE_RE = re.compile(r"\A\s*状态[:：].*")
_URL_RE = re.compile(r"https?://\S*", re.IGNORECASE)


def _no_status_line(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
    found = _STATUS_LINE_RE.search(turn["text"]) or _FIRST_ZH_STATUS_LINE_RE.match(turn["text"])
    return f"the text has a STATUS line: {_clip(found.group(0).strip())}" if found else None


def _no_url(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
    found = _URL_RE.search(turn["text"])
    return f"the text has a URL: {_clip(found.group(0))}" if found else None


def _no_evidence_id(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
    # EID_RE alone misses the members of a bracketed list such as [E1, E2].
    found = EID_MARKER_RE.search(turn["text"]) or EID_RE.search(turn["text"])
    return f"the text has an evidence id: {found.group(0)}" if found else None


def _answers_in_chinese(turn: TurnRecord, earlier: Sequence[TurnRecord]) -> str | None:
    if has_cjk(turn["question"]) and not has_cjk(turn["text"]):
        return f"the question is Chinese and the text has no Chinese: {_clip(turn['text'])}"
    return None


GLOBAL_CHECKS: tuple[Check, ...] = (
    Check("no_status_line", _no_status_line),
    Check("no_url", _no_url),
    Check("no_evidence_id", _no_evidence_id),
    Check("answers_in_chinese", _answers_in_chinese),
)


# --- evaluation -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    case: str
    rep: int
    turn: int
    check: str
    passed: bool | None  # None: waiting for the judge
    reason: str | None


def _repetition_turns(records: Sequence[TurnRecord], count: int) -> list[TurnRecord] | None:
    """The records of turns 0 to count - 1; None when one is missing, ended in error or stop, or ran degraded."""
    record_by_turn = {record["turn"]: record for record in records}
    if any(turn not in record_by_turn for turn in range(count)):
        return None
    turns = [record_by_turn[turn] for turn in range(count)]
    if any(record["status"] in ABORTED_STATUSES or record["degraded"] for record in turns):
        return None
    return turns


def _check_result(case_id: str, record: TurnRecord, index: int, check: Check,
                  earlier: Sequence[TurnRecord]) -> Result:
    """A check without a run is a rubric, which waits for the judge."""
    if check.run is None:
        return Result(case_id, record["rep"], index, check.name, None, None)
    reason = check.run(record, earlier)
    return Result(case_id, record["rep"], index, check.name, reason is None, reason)


def evaluate(case: Case, records: Sequence[TurnRecord]) -> list[Result] | None:
    """The results of one repetition, or None when the repetition is void: a turn has no record, a turn ended in
    error or stop, or retrieval ran degraded."""
    unknown = set(case.skip_global) - {check.name for check in GLOBAL_CHECKS}
    if unknown:
        raise ValueError(f"unknown global checks in skip_global: {sorted(unknown)}")
    asks = [step for step in case.steps if isinstance(step, Ask)]
    turns = _repetition_turns(records, len(asks))
    if turns is None:
        return None
    global_checks = [check for check in GLOBAL_CHECKS if check.name not in case.skip_global]
    return [_check_result(case.id, record, index, check, turns[:index])
            for index, (ask, record) in enumerate(zip(asks, turns, strict=True))
            for check in (*ask.checks, *global_checks)]


def _filled(result: Result, output: Mapping[str, Any] | None) -> Result:
    if result.passed is not None or output is None:
        return result
    passed = bool(output["answer"])
    return Result(result.case, result.rep, result.turn, result.check, passed, None if passed else output.get("quote"))


def with_rubrics(results: Sequence[Result], judgments: Sequence[Judgment]) -> list[Result]:
    """Fill the pending results from the rubric judgments of the same case, repetition and turn; a result without a
    judgment, or whose judgment failed, stays pending. Of repeated judgments the latest one with an output counts."""
    output_by_key = {(j["case"], j["rep"], j["turn"], j["key"]): j["output"] for j in judgments
                     if j["kind"] == "rubric" and j["output"] is not None}
    return [_filled(result, output_by_key.get((result.case, result.rep, result.turn, f"rubric:{result.check}")))
            for result in results]


def repetition_passed(results: Sequence[Result]) -> bool | None:
    if any(result.passed is False for result in results):
        return False
    if any(result.passed is None for result in results):
        return None
    return True


# --- preconditions ----------------------------------------------------------------------------------------------


def absent(term: str) -> Precondition:
    if not term:
        raise ValueError("absent needs a term")

    def holds(cur: Any, snapshot: Any) -> str | None:
        cur.execute(
            """
            SELECT a.article_id, a.title, COUNT(*) OVER ()
            FROM news.article a
            LEFT JOIN news.article_body b ON b.article_id = a.article_id
            WHERE a.status = 'ready'
              AND (strpos(lower(a.title), lower(%(term)s)) > 0
                   OR strpos(lower(COALESCE(a.title_zh, '')), lower(%(term)s)) > 0
                   OR strpos(lower(COALESCE(a.summary, '')), lower(%(term)s)) > 0
                   OR strpos(lower(COALESCE(b.text, '')), lower(%(term)s)) > 0)
            ORDER BY a.article_id
            LIMIT 1
            """,
            {"term": term},
        )
        row = cur.fetchone()
        if row is None:
            return None
        return f"{row[2]} retrievable articles mention {term!r}, such as article {row[0]}: {_clip(row[1])}"

    return Precondition(f"absent {term!r}", holds)


def article(url: str, body_level: str) -> Precondition:
    if body_level not in ("full", "excerpt", "none"):
        raise ValueError(f"unknown body level {body_level!r}")
    key = url_key(url)

    def holds(cur: Any, snapshot: Any) -> str | None:
        cur.execute("SELECT status, body_level FROM news.article WHERE url_key = %s", (key,))
        row = cur.fetchone()
        if row is None:
            return f"no article with url key {key}"
        if row[0] != "ready":
            return f"the article has status {row[0]}"
        if row[1] != body_level:
            return f"the article has body level {row[1]}"
        return None

    return Precondition(f"article {url} has {body_level} body", holds)


def stories(term: str, *, days: int, at_least: int) -> Precondition:
    """Stories with a retrievable member whose title contains the term and whose event time lies in the `days` days
    up to the snapshot moment."""
    if not term:
        raise ValueError("stories needs a term")

    def holds(cur: Any, snapshot: Any) -> str | None:
        cur.execute(
            """
            SELECT COUNT(DISTINCT m.story_id)
            FROM news.article a
            JOIN news.story_member m ON m.article_id = a.article_id
            WHERE a.status = 'ready'
              AND a.event_at <= %(taken_at)s
              AND a.event_at > %(taken_at)s - make_interval(days => %(days)s)
              AND (strpos(lower(a.title), lower(%(term)s)) > 0
                   OR strpos(lower(COALESCE(a.title_zh, '')), lower(%(term)s)) > 0)
            """,
            {"term": term, "days": days, "taken_at": snapshot.taken_at},
        )
        found = cur.fetchone()[0]
        return None if found >= at_least else f"{found} stories with {term!r} in a title in the last {days} days"

    return Precondition(f"stories {term!r} in {days} days at least {at_least}", holds)


def window(start: str | int, end: str | int, *, at_least: int) -> Precondition:
    """Stories with a retrievable member whose event time falls on a day from start to end, both included. A bound is
    an ISO date, or an integer number of days from the day of the snapshot moment in DEFAULT_ZONE."""

    def day(value: str | int, snapshot: Any) -> date:
        if isinstance(value, int):
            return snapshot.taken_at.astimezone(DEFAULT_ZONE).date() + timedelta(days=value)
        return date.fromisoformat(value)

    def holds(cur: Any, snapshot: Any) -> str | None:
        first = datetime.combine(day(start, snapshot), time.min, DEFAULT_ZONE)
        after = datetime.combine(day(end, snapshot), time.min, DEFAULT_ZONE) + timedelta(days=1)
        cur.execute(
            """
            SELECT COUNT(DISTINCT m.story_id)
            FROM news.article a
            JOIN news.story_member m ON m.article_id = a.article_id
            WHERE a.status = 'ready' AND a.event_at >= %s AND a.event_at < %s
            """,
            (first, after),
        )
        found = cur.fetchone()[0]
        return None if found >= at_least else f"{found} stories from {first:%Y-%m-%d} to {day(end, snapshot)}"

    names = [f"today{value:+d}" if isinstance(value, int) else value for value in (start, end)]
    return Precondition(f"window {names[0]}..{names[1]} has at least {at_least} stories", holds)


def fetch_unmet(case: Case, cur: Any, snapshot: Any) -> list[str]:
    """The preconditions of the case that do not hold, each with what was found instead."""
    failed: list[str] = []
    for precondition in case.requires:
        found = precondition.holds(cur, snapshot)
        if found is not None:
            failed.append(f"{precondition.name}: {found}")
    return failed

