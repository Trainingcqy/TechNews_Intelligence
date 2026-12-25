"""The judge: statement and brief splitting, the four judgments, and one Claude Code command line call per judgment.

The code splits answers into statements so that the denominators of the support metrics do not depend on the judge.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from agent.config import DEFAULT_ZONE
from eval.cases import Ask, Case
from eval.parallel import run_all
from eval.records import (
    ABORTED_STATUSES,
    JUDGMENTS_FILE,
    TURNS_FILE,
    Judgment,
    TurnRecord,
    append_jsonl,
    current_judgments,
    is_selected,
    read_jsonl,
    rubric_key,
)

DEFAULT_MODEL = "claude-sonnet-5-5"
PROMPTS = tomllib.loads(Path(__file__).with_name("judge_prompts.toml").read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Statement:
    index: int
    text: str
    cites: tuple[int, ...]
    header: str | None = None  # the header row of the table a data row belongs to


_HEADING_RE = re.compile(r"#{1,6}(?:\s|$)")
_LIST_RE = re.compile(r"(?:[-*+]|\d+[.)])\s+")
_TABLE_SEPARATOR_RE = re.compile(r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?")
_CLOSE = r"[”’\"」』）)]*"
_CITES = r"(?:[ \t]*\[\d+\])*"
# A period ends a sentence only before whitespace or the end, after any closing quotes and markers, so that decimal
# points stay inside the sentence.
_SENTENCE_RE = re.compile(rf".*?(?:(?:[。！？!?]|\.(?={_CLOSE}{_CITES}(?:\s|$)))+{_CLOSE}{_CITES}|$)", re.S)
_CITE_RE = re.compile(r"\[(\d+)\]")
_PERIOD_END_RE = re.compile(rf"\.{_CLOSE}{_CITES}$")
_CHINESE_RE = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
# Briefs written before the publisher moved to the id line start their entries with the title.
_ENTRY_RE = re.compile(r"^\[(E\d+)\] (?:Publisher|Title): ", re.M)


def split_statements(text: str) -> list[Statement]:
    units: list[tuple[str, str | None]] = []  # the text of each statement and the header row of its table
    paragraph: list[str] = []
    in_item = False
    header = None
    lines = text.splitlines()
    for i, line in enumerate(lines):
        kind = _line_kind(lines, i, in_item)
        in_item = kind in ("item", "continuation")
        stripped = line.strip()
        if kind == "continuation":
            units[-1] = (units[-1][0] + "\n" + stripped, None)
            continue
        if kind == "text":
            paragraph.append(stripped)
        else:
            units.extend(_sentences(paragraph))
            paragraph = []
        if kind == "item":
            units.append((stripped[_LIST_RE.match(stripped).end():], None))
        elif kind == "header":
            header = stripped
        elif kind == "row":
            units.append((stripped, header))
        if kind not in ("header", "separator", "row"):
            header = None
    units.extend(_sentences(paragraph))
    return [Statement(index, unit, tuple(dict.fromkeys(int(n) for n in _CITE_RE.findall(unit))), unit_header)
            for index, (unit, unit_header) in enumerate(units)]


def _line_kind(lines: list[str], i: int, in_item: bool) -> str:
    """What the line at i is: a list item, an indented line that continues the item above it, the header row, the
    separator row or a data row of a table, a break (a blank line or a heading), or text of a paragraph."""
    line = lines[i]
    stripped = line.strip()
    if _LIST_RE.match(stripped):
        return "item"
    if in_item and stripped and line[0].isspace():
        return "continuation"
    if stripped.startswith("|"):
        if i + 1 < len(lines) and _is_separator(lines[i + 1].strip()):
            return "header"
        return "separator" if _is_separator(stripped) else "row"
    if not stripped or _HEADING_RE.match(stripped):
        return "break"
    return "text"


def _sentences(lines: list[str]) -> list[tuple[str, None]]:
    units = []
    pending = ""
    # The last match of the pattern is empty, so a sentence still open at the end is closed by it.
    for piece in _SENTENCE_RE.findall("\n".join(lines)):
        pending += piece
        # In a piece with Chinese text, a period before a space belongs to an initial or an abbreviation, as in
        # "首席执行官 Nicholas H. Adler 表示": the sentence goes on.
        if _PERIOD_END_RE.search(piece) and _CHINESE_RE.search(piece):
            continue
        if pending.strip():
            units.append((pending.strip(), None))
        pending = ""
    return units


def _is_separator(line: str) -> bool:
    return bool(_TABLE_SEPARATOR_RE.fullmatch(line))


def split_brief(brief: str) -> dict[str, str]:
    starts = list(_ENTRY_RE.finditer(brief))
    entries = {}
    for i, match in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(brief)
        entries[match.group(1)] = brief[match.start():end].removesuffix("\n\n")
    return entries


def open_parts(cited: Mapping[int, Sequence[str]], first: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What the first round of support leaves for the second: each statement whose news facts it did not all find
    in the reports the statement cites, with the parts it did not find. A statement that cites no report had nothing
    to be compared with, so every news fact of it is open and no part is listed."""
    return [{"index": item["index"], "missing": list(item["missing"]) if cited[item["index"]] else []}
            for item in first["statements"] if item["factual"] and not item["supported"]]


def classify(statements: list[Statement], support_output: Mapping[str, Any],
             recheck_output: Mapping[str, Any] | None) -> list[str]:
    first_by_index = {item["index"]: item for item in support_output["statements"]}
    second_by_index = {item["index"]: item for item in (recheck_output or {"statements": []})["statements"]}
    verdicts = []
    for statement in statements:
        item = first_by_index[statement.index]
        if not item["factual"]:
            verdicts.append("not_factual")
        elif item["supported"]:
            verdicts.append("supported")
        elif second_by_index[statement.index]["found"]:
            verdicts.append("miscited")
        else:
            verdicts.append("unsupported")
    return verdicts


_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}


def check_output(output: Any, schema: Mapping[str, Any], expected: Mapping[str, list[int]] | None) -> str | None:
    """None when the output has the fields and types of the schema and each list named in `expected` answers exactly
    the indices sent, once each; else what is wrong."""
    error = _shape_error(output, schema, "output")
    if error is not None:
        return error
    for name, indices in (expected or {}).items():
        got = sorted(item["index"] for item in output[name])
        if got != sorted(indices):
            return f"{name}: judged indices {got}, sent {sorted(indices)}"
    return None


def _shape_error(value: Any, schema: Mapping[str, Any], path: str) -> str | None:
    kind = _TYPES[schema["type"]]
    # bool is a subclass of int, and JSON keeps them apart.
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        return f"{path}: not {schema['type']}"
    if kind is dict:
        return _fields_error(value, schema, path)
    if kind is list:
        return _items_error(value, schema["items"], path)
    return None


def _fields_error(value: dict, schema: Mapping[str, Any], path: str) -> str | None:
    for name in schema["required"]:
        if name not in value:
            return f"{path}.{name}: missing"
        error = _shape_error(value[name], schema["properties"][name], f"{path}.{name}")
        if error is not None:
            return error
    return None


def _items_error(items: list, schema: Mapping[str, Any], path: str) -> str | None:
    for i, item in enumerate(items):
        error = _shape_error(item, schema, f"{path}[{i}]")
        if error is not None:
            return error
    return None


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _list_of(item: dict[str, Any]) -> dict[str, Any]:
    return {"type": "array", "items": item}


_INDEX = {"type": "integer", "description": "The number of the item as given in the message"}
_STRING = {"type": "string"}
_BOOLEAN = {"type": "boolean"}
_ITEM_JUDGED = _list_of(_object({"index": _INDEX, "stated": _BOOLEAN,
                                 "quote": {"type": "string", "description": "The sentence of the answer, or empty"}}))
SCHEMAS = {
    "support": _object({"statements": _list_of(_object({
        "index": _INDEX,
        "factual": {"type": "boolean", "description": "Whether the statement states news facts"},
        "supported": {"type": "boolean", "description": "Whether all of its news facts are in the cited reports"},
        "missing": {**_list_of(_STRING), "description": "Each part that cannot be found in the cited reports"},
        "evidence": {"type": "string", "description": "The supporting sentences of the reports, or empty"},
    }))}),
    "recheck": _object({"statements": _list_of(_object({
        "index": _INDEX,
        "found": {"type": "boolean", "description": "Whether everything listed under it is in the reports"},
        "reports": {**_list_of(_STRING), "description": "The ids of the supporting reports, such as E3"},
        "evidence": {"type": "string", "description": "The supporting sentences of the reports, or empty"},
    }))}),
    "facts": _object({"facts": _ITEM_JUDGED, "forbidden": _ITEM_JUDGED}),
    "rubric": _object({"answer": _BOOLEAN,
                       "quote": {"type": "string", "description": "The sentence of the reply the answer rests on"}}),
}
# The command line passes its arguments through cmd.exe on Windows.
assert not re.search(r"[&|<>^%]", PROMPTS["system"] + "".join(json.dumps(s) for s in SCHEMAS.values()))


@dataclass(frozen=True)
class Reply:
    output: dict | None
    model: str
    latency_ms: int
    cost_usd: float | None
    error: str | None


def call_judge(instructions: str, material: str, schema: dict, *, model: str, effort: str,
               timeout: float = 300) -> Reply:
    started = time.monotonic()

    def reply(output: dict | None = None, error: str | None = None, used: str = model,
              cost: float | None = None) -> Reply:
        return Reply(output, used, round((time.monotonic() - started) * 1000), cost, error)

    executable = shutil.which("claude")
    if executable is None:
        return reply(error="claude command not found")
    command = [executable, "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
               "--disable-slash-commands", "--model", model, "--effort", effort, "--system-prompt", PROMPTS["system"],
               "--output-format", "json", "--json-schema", json.dumps(schema)]
    try:
        completed = subprocess.run(command, input=f"{instructions}\n\n{material}", capture_output=True,
                                   encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return reply(error=f"timeout after {timeout:g}s")
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError:
        result = None
    if not isinstance(result, dict):
        return reply(error=f"exit {completed.returncode}, output is not a JSON object: "
                           f"{_tail(completed.stdout or completed.stderr)}")
    used = ",".join(result.get("modelUsage") or {}) or model
    cost = result.get("total_cost_usd")
    if completed.returncode != 0:
        return reply(error=f"exit {completed.returncode}: {_tail(completed.stderr or completed.stdout)}", used=used,
                     cost=cost)
    if result.get("is_error"):
        return reply(error=f"is_error, {result.get('subtype')}: {_tail(str(result.get('result')))}", used=used,
                     cost=cost)
    if not isinstance(result.get("structured_output"), dict):
        return reply(error="no structured_output", used=used, cost=cost)
    return reply(result["structured_output"], used=used, cost=cost)


def _tail(text: str) -> str:
    return text.strip()[-500:]


def _render_statements(statements: list[Statement], cited: Mapping[int, Sequence[str]]) -> str:
    blocks = []
    for statement in statements:
        block = f"Statement {statement.index}: {statement.text}"
        if statement.header is not None:
            block += f"\nTable header: {statement.header}"
        blocks.append(block + f"\nCited reports: {', '.join(cited[statement.index]) or 'none'}")
    return "\n\n".join(blocks)


def _render_open_parts(statements: list[Statement], pending: list[dict[str, Any]]) -> str:
    by_index = {statement.index: statement for statement in statements}
    blocks = []
    for item in pending:
        statement = by_index[item["index"]]
        block = f"Statement {statement.index}: {statement.text}"
        if statement.header is not None:
            block += f"\nTable header: {statement.header}"
        parts = item["missing"] or ["every news fact of the statement"]
        blocks.append(block + "\nNot found:\n" + "\n".join(f"- {part}" for part in parts))
    return "\n\n".join(blocks)


def _render_material(statements: str, reports: list[str]) -> str:
    return f"Statements:\n\n{statements}\n\nReports:\n\n" + "\n\n".join(reports)


def _format_numbered(label: str, items: list[str]) -> str:
    return "\n".join(f"{label} {i}: {item}" for i, item in enumerate(items)) or "none"


@dataclass(frozen=True)
class Request:
    input: dict[str, Any]  # what the judgment record keeps of the request
    material: str
    expected: dict[str, list[int]] | None  # the indices each list of the output must answer


def evidence_ids(turn: TurnRecord) -> dict[int, str]:
    """The evidence id each [n] of the answer stands for."""
    return {n: eid for eid, n in ((turn["citations"] or {}).get("cited") or {}).items()}


def support_request(statements: list[Statement], cited: Mapping[int, list[str]],
                    entries: Mapping[str, str]) -> Request:
    """The first round of support: the statements against the brief entries they cite."""
    reports = [eid for eid in entries if any(eid in eids for eids in cited.values())]
    judged = {"statements": [{"index": s.index, "text": s.text, "header": s.header, "cites": cited[s.index]}
                             for s in statements],
              "reports": reports}
    material = _render_material(_render_statements(statements, cited), [entries[eid] for eid in reports])
    return Request(judged, material, {"statements": [s.index for s in statements]})


def recheck_request(statements: list[Statement], cited: Mapping[int, Sequence[str]], first: Mapping[str, Any],
                    entries: Mapping[str, str]) -> Request | None:
    """The second round of support: whether what the first round did not find in the cited reports is in any brief
    entry. None when the first round sends nothing there."""
    pending = open_parts(cited, first)
    if not pending:
        return None
    material = _render_material(_render_open_parts(statements, pending), list(entries.values()))
    return Request({"statements": pending}, material, {"statements": [item["index"] for item in pending]})


def cited_reports(turn: TurnRecord, statements: Sequence[Statement]) -> dict[int, list[str]]:
    """The evidence ids each statement cites, by the index of the statement."""
    ids = evidence_ids(turn)
    return {statement.index: [ids[n] for n in statement.cites if n in ids] for statement in statements}


def facts_input(question: Mapping[str, Any]) -> dict[str, list[str]]:
    """What a facts judgment of a question judges, as its record keeps it."""
    return {"facts": [fact["text"] for fact in question.get("facts") or []],
            "forbidden": list(question.get("forbidden") or [])}


def facts_request(answer: str, question: Mapping[str, Any]) -> Request:
    """The facts judgment: which key facts of the question the answer states, and which content that must not appear
    it has."""
    judged = facts_input(question)
    material = (f"Answer:\n\n{answer}\n\nKey facts:\n\n{_format_numbered('Key fact', judged['facts'])}\n\n"
                f"Content that must not appear:\n\n{_format_numbered('Content', judged['forbidden'])}")
    return Request(judged, material, {name: list(range(len(items))) for name, items in judged.items()})


def rubric_input(question: str) -> dict[str, str]:
    """What a rubric judgment judges, as its record keeps it."""
    return {"question": question}


_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _format_day(day: date) -> str:
    return f"{_WEEKDAYS[day.weekday()]} {day.isoformat()}"


def _dated(question: str, clock: str) -> str:
    """The question with {today} replaced by the day of `clock` in DEFAULT_ZONE, and {next_week} by the first and last
    day of the week after that day, weeks starting on Monday."""
    today = datetime.fromisoformat(clock).astimezone(DEFAULT_ZONE).date()
    monday = today + timedelta(days=7 - today.weekday())
    next_week = f"{_format_day(monday)} to {_format_day(monday + timedelta(days=6))}"
    return question.replace("{today}", _format_day(today)).replace("{next_week}", next_week)


def rubric_request(answer: str, question: str, clock: str | None = None) -> Request:
    """A rubric judgment: the answer of the judge to a yes-or-no question about the answer of the writer.

    The judge is not told when the turn ran, so a question about dates names them as {today} and {next_week}, which
    are filled in from `clock`, the time of the turn. The record keeps the question as written."""
    asked = question if clock is None else _dated(question, clock)
    return Request(rubric_input(question), f"Reply:\n\n{answer}\n\nQuestion: {asked}", None)


def ask_judge(call: Callable[..., Reply], name: str, request: Request, *, model: str, effort: str) -> Reply:
    """The reply of the judge to a request, under the prompt and schema of `name`. An output that check_output rejects
    turns into the error of the reply, and a reply with an error has no output."""
    reply = call(PROMPTS[name]["instructions"], request.material, SCHEMAS[name], model=model, effort=effort)
    error = reply.error
    if error is None:
        error = check_output(reply.output, SCHEMAS[name], request.expected)
    return reply if error is None else replace(reply, output=None, error=error)


def format_outcome(reply: Reply) -> str:
    """The latency, the cost and any error of a judge call, as the progress lines end."""
    cost = "-" if reply.cost_usd is None else f"${reply.cost_usd:.4f}"
    return f"{reply.latency_ms / 1000:.1f}s  {cost}{'' if reply.error is None else '  ' + reply.error}"


def recording_judge(out: Path, counts: dict[str, int], call: Callable[..., Reply], *, model: str, effort: str,
                    record_type: Callable[..., dict[str, Any]] = Judgment) -> Callable[..., dict | None]:
    """A function judge(kind, turn, key, name, request) that sends the request to the judge under the prompt `name`,
    appends the judgment to `out` as a record_type, counts it in `counts` as ok or failed and prints a line. It returns
    the output, None when the call failed; several threads may call it at once."""
    lock = threading.Lock()

    def judge(kind: str, turn: TurnRecord, key: str, name: str, request: Request) -> dict | None:
        reply = ask_judge(call, name, request, model=model, effort=effort)
        record = record_type(kind=kind, case=turn["case"], rep=turn["rep"], turn=turn["turn"],
                             request_id=turn["request_id"], key=key, input=request.input, output=reply.output,
                             model=reply.model, latency_ms=reply.latency_ms, cost_usd=reply.cost_usd,
                             error=reply.error)
        with lock:
            append_jsonl(out, dict(record))
            counts["ok" if reply.error is None else "failed"] += 1
            print(f"{key:<20} {turn['case']} rep {turn['rep']} turn {turn['turn']}  {format_outcome(reply)}",
                  flush=True)
        return reply.output

    return judge


def run_support_rounds(turn: TurnRecord, done: Mapping[tuple[str, str], Mapping[str, Any]],
                       judge: Callable[..., dict | None], kind: str) -> None:
    """Both rounds of the support judgment of a turn, sent to `judge`, a function of recording_judge, as judgments of
    `kind`; a round whose (request_id, key) is in `done` is not asked again."""
    statements = split_statements(turn["text"])
    if not statements:
        return
    request_id = turn["request_id"]
    entries = split_brief(turn["brief"])
    cited = cited_reports(turn, statements)
    if (request_id, "support") in done:
        first = done[request_id, "support"]["output"]
    else:
        first = judge(kind, turn, "support", "support", support_request(statements, cited, entries))
    if first is None or (request_id, "recheck") in done:
        return
    request = recheck_request(statements, cited, first, entries)
    if request is not None:
        judge(kind, turn, "recheck", "recheck", request)


def current(judgments: Iterable[dict[str, Any]], turns: Sequence[TurnRecord],
            questions: Mapping[str, Mapping[str, Any]] | None = None,
            cases: Mapping[str, Case] | None = None) -> list[dict[str, Any]]:
    """The judgments in force for the turns given: current_judgments, less those that judged something else than
    would be sent now.

    A first round of support fits when it judged the statements that split_statements gives now, and a second round
    when it judged what the first round in force leaves open. A facts judgment fits when it judged the key facts and
    the forbidden content that its question has now; without `questions` every facts judgment stays. A rubric
    judgment fits when it answered the question that the check of its name asks now; without `cases` every rubric
    judgment stays. Otherwise a changed splitting rule, a second round left from an earlier first round, an edited
    gold, or a reworded check would pair verdicts with other content.
    """
    selected = current_judgments(iter(judgments), list(turns))
    texts_by_request = {turn["request_id"]: [s.text for s in split_statements(turn["text"])] for turn in turns}
    open_parts_by_request = {j["request_id"]: open_parts(_recorded_cites(j), j["output"]) for j in selected
                             if _is_first_round_on(j, texts_by_request[j["request_id"]])}
    return [judgment for judgment in selected if _is_current(judgment, open_parts_by_request, questions, cases)]


def _is_first_round_on(judgment: Mapping[str, Any], texts: list[str]) -> bool:
    """Whether a judgment is a first round of support that ended without error and judged statements of these texts."""
    return (judgment["key"] == "support" and judgment["error"] is None
            and [s["text"] for s in judgment["input"]["statements"]] == texts)


def _recorded_cites(judgment: Mapping[str, Any]) -> dict[int, list[str]]:
    """The evidence ids each statement of a first round cites, as the round recorded them."""
    return {s["index"]: s["cites"] for s in judgment["input"]["statements"]}


def _rubric_asked_now(case: Case, turn: int, key: str) -> str | None:
    """The question that the rubric check behind a judgment key asks now; None when the ask has no such check."""
    asks = [step for step in case.steps if isinstance(step, Ask)]
    checks = asks[turn].checks if turn < len(asks) else ()
    return next((check.rubric for check in checks if rubric_key(check.name) == key), None)


def _is_current(judgment: Mapping[str, Any], open_parts_by_request: Mapping[str, list[dict[str, Any]]],
                questions: Mapping[str, Mapping[str, Any]] | None, cases: Mapping[str, Case] | None) -> bool:
    if judgment["error"] is not None:
        return True
    if judgment["key"] == "support":
        return judgment["request_id"] in open_parts_by_request
    if judgment["key"] == "recheck":
        return judgment["input"]["statements"] == open_parts_by_request.get(judgment["request_id"])
    if judgment["key"] == "facts" and questions is not None and judgment["case"] in questions:
        return judgment["input"] == facts_input(questions[judgment["case"]])
    if cases is not None and judgment["case"] in cases and judgment["kind"] == "rubric":
        asked = _rubric_asked_now(cases[judgment["case"]], judgment["turn"], judgment["key"])
        return asked is not None and judgment["input"] == rubric_input(asked)
    return True


def judge_run(run_dir: str | Path, *, questions: Mapping[str, dict] | None = None,
              cases: Mapping[str, Case] | None = None, model: str = DEFAULT_MODEL, effort: str = "high",
              workers: int = 4, only: Sequence[str] | None = None,
              call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    out = run_dir / JUDGMENTS_FILE
    turns = list(read_jsonl(run_dir / TURNS_FILE))
    done = {(j["request_id"], j["key"]): j for j in current(read_jsonl(out), turns, questions, cases)
            if j["error"] is None}
    counts = {"ok": 0, "failed": 0}
    judge = recording_judge(out, counts, call, model=model, effort=effort)
    tasks: list[Callable[[], Any]] = []
    for turn in turns:
        if not _is_judgeable(turn):
            continue
        case = turn["case"]
        if not is_selected(case, only):
            continue
        if questions is not None and case in questions:
            tasks += _question_tasks(turn, questions[case], judge, done)
        if cases is not None and case in cases:
            tasks += _rubric_tasks(turn, cases[case], judge, done)
    run_all(tasks, workers)
    return counts


def _is_judgeable(turn: TurnRecord) -> bool:
    """Whether a turn is judged at all: one that failed, stopped or ran degraded is not."""
    return turn["status"] not in ABORTED_STATUSES and not turn["degraded"]


def _question_tasks(turn: TurnRecord, question: Mapping[str, Any], judge: Callable[..., dict | None],
                    done: Mapping[tuple[str, str], Mapping[str, Any]]) -> list[Callable[[], Any]]:
    """The support rounds of a turn written from reports, and the facts judgment when the question has key facts or
    content that must not appear and the turn has no facts judgment."""
    tasks: list[Callable[[], Any]] = []
    if turn["sources"] and turn["brief"] is not None:
        tasks.append(lambda: run_support_rounds(turn, done, judge, "support"))
    has_gold = bool(question.get("facts") or question.get("forbidden"))
    if has_gold and (turn["request_id"], "facts") not in done:
        tasks.append(lambda: judge("facts", turn, "facts", "facts", facts_request(turn["text"], question)))
    return tasks


def _rubric_tasks(turn: TurnRecord, case: Case, judge: Callable[..., dict | None],
                  done: Mapping[tuple[str, str], Mapping[str, Any]]) -> list[Callable[[], Any]]:
    """The rubric checks of the ask of a turn that no judgment answers yet."""
    ask = [step for step in case.steps if isinstance(step, Ask)][turn["turn"]]
    tasks: list[Callable[[], Any]] = []
    for check in ask.checks:
        key = rubric_key(check.name)
        if check.rubric is not None and (turn["request_id"], key) not in done:
            tasks.append(lambda key=key, rubric=check.rubric: judge(
                "rubric", turn, key, "rubric", rubric_request(turn["text"], rubric, turn["clock"])))
    return tasks
