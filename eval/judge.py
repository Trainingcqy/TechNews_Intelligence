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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.cases import Ask, Case
from eval.parallel import run_all
from eval.records import Judgment, TurnRecord, append_jsonl, current_judgments, read_jsonl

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
    units: list[tuple[str, str | None]] = []
    paragraph: list[str] = []
    in_item = False
    header = None
    lines = text.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        marker = _LIST_RE.match(stripped)
        if in_item and stripped and line[0].isspace() and not marker:
            units[-1] = (units[-1][0] + "\n" + stripped, None)
            continue
        in_item = False
        heading = _HEADING_RE.match(stripped)
        table = stripped.startswith("|")
        if not table:
            header = None
        if not stripped or heading or marker or table:
            units.extend(_sentences(paragraph))
            paragraph = []
        if marker:
            units.append((stripped[marker.end():], None))
            in_item = True
        elif table:
            if i + 1 < len(lines) and _is_separator(lines[i + 1].strip()):
                header = stripped
            elif not _is_separator(stripped):
                units.append((stripped, header))
        elif stripped and not heading:
            paragraph.append(stripped)
    units.extend(_sentences(paragraph))
    return [Statement(index, unit, tuple(dict.fromkeys(int(n) for n in _CITE_RE.findall(unit))), header)
            for index, (unit, header) in enumerate(units)]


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
    first = {item["index"]: item for item in support_output["statements"]}
    second = {item["index"]: item for item in (recheck_output or {"statements": []})["statements"]}
    verdicts = []
    for statement in statements:
        item = first[statement.index]
        if not item["factual"]:
            verdicts.append("not_factual")
        elif item["supported"]:
            verdicts.append("supported")
        elif second[statement.index]["found"]:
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
        for name in schema["required"]:
            if name not in value:
                return f"{path}.{name}: missing"
            error = _shape_error(value[name], schema["properties"][name], f"{path}.{name}")
            if error is not None:
                return error
    if kind is list:
        for i, item in enumerate(value):
            error = _shape_error(item, schema["items"], f"{path}[{i}]")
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
        done = subprocess.run(command, input=f"{instructions}\n\n{material}", capture_output=True, encoding="utf-8",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return reply(error=f"timeout after {timeout:g}s")
    try:
        result = json.loads(done.stdout)
    except json.JSONDecodeError:
        result = None
    if not isinstance(result, dict):
        return reply(error=f"exit {done.returncode}, output is not a JSON object: {_tail(done.stdout or done.stderr)}")
    used = ",".join(result.get("modelUsage") or {}) or model
    cost = result.get("total_cost_usd")
    if done.returncode != 0:
        return reply(error=f"exit {done.returncode}: {_tail(done.stderr or done.stdout)}", used=used, cost=cost)
    if result.get("is_error"):
        return reply(error=f"is_error, {result.get('subtype')}: {_tail(str(result.get('result')))}", used=used,
                     cost=cost)
    if not isinstance(result.get("structured_output"), dict):
        return reply(error="no structured_output", used=used, cost=cost)
    return reply(result["structured_output"], used=used, cost=cost)


def _tail(text: str) -> str:
    return text.strip()[-500:]


def _statement_lines(statements: list[Statement], cited: Mapping[int, Sequence[str]]) -> str:
    blocks = []
    for statement in statements:
        block = f"Statement {statement.index}: {statement.text}"
        if statement.header is not None:
            block += f"\nTable header: {statement.header}"
        blocks.append(block + f"\nCited reports: {', '.join(cited[statement.index]) or 'none'}")
    return "\n\n".join(blocks)


def _open_lines(statements: list[Statement], pending: list[dict[str, Any]]) -> str:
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


def _material(statements: str, reports: list[str]) -> str:
    return f"Statements:\n\n{statements}\n\nReports:\n\n" + "\n\n".join(reports)


def _numbered(label: str, items: list[str]) -> str:
    return "\n".join(f"{label} {i}: {item}" for i, item in enumerate(items)) or "none"


@dataclass(frozen=True)
class Request:
    input: dict[str, Any]  # what the judgment record keeps of the request
    material: str
    expected: dict[str, list[int]]  # the indices each list of the output must answer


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
    material = _material(_statement_lines(statements, cited), [entries[eid] for eid in reports])
    return Request(judged, material, {"statements": [s.index for s in statements]})


def recheck_request(statements: list[Statement], cited: Mapping[int, Sequence[str]], first: Mapping[str, Any],
                    entries: Mapping[str, str]) -> Request | None:
    """The second round of support: whether what the first round did not find in the cited reports is in any brief
    entry. None when the first round sends nothing there."""
    pending = open_parts(cited, first)
    if not pending:
        return None
    material = _material(_open_lines(statements, pending), list(entries.values()))
    return Request({"statements": pending}, material, {"statements": [item["index"] for item in pending]})


def cited_reports(turn: TurnRecord, statements: Sequence[Statement]) -> dict[int, list[str]]:
    """The evidence ids each statement cites, by the index of the statement."""
    ids = evidence_ids(turn)
    return {statement.index: [ids[n] for n in statement.cites if n in ids] for statement in statements}


def facts_input(question: Mapping[str, Any]) -> dict[str, list[str]]:
    """What a facts judgment of a question judges, as its record keeps it."""
    return {"facts": [fact["text"] for fact in question.get("facts") or []],
            "forbidden": list(question.get("forbidden") or [])}


def rubric_material(reply: str, question: str) -> str:
    return f"Reply:\n\n{reply}\n\nQuestion: {question}"


def support_rounds(turn: TurnRecord, done: Mapping[tuple[str, str], Mapping[str, Any]],
                   judge: Callable[[str, Request], dict | None]) -> None:
    """Both rounds of the support judgment of a turn. `judge` takes the key, support or recheck, and the request,
    and returns the output or None when the call failed; a round whose (request_id, key) is in `done` is not
    asked again."""
    statements = split_statements(turn["text"])
    if not statements:
        return
    request_id = turn["request_id"]
    entries = split_brief(turn["brief"])
    cited = cited_reports(turn, statements)
    if (request_id, "support") in done:
        first = done[request_id, "support"]["output"]
    else:
        first = judge("support", support_request(statements, cited, entries))
    if first is None or (request_id, "recheck") in done:
        return
    request = recheck_request(statements, cited, first, entries)
    if request is not None:
        judge("recheck", request)


def current(judgments: Iterable[dict[str, Any]], turns: Sequence[TurnRecord],
            questions: Mapping[str, Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The judgments in force for the turns given: current_judgments, less those that judged something else than
    would be sent now.

    A first round of support fits when it judged the statements that split_statements gives now, and a second round
    when it judged what the first round in force leaves open. A facts judgment fits when it judged the key facts and
    the forbidden content that its question has now; without `questions` every facts judgment stays. Otherwise a
    changed splitting rule, a second round left from an earlier first round, or an edited gold would pair verdicts
    with other content.
    """
    selected = current_judgments(iter(judgments), list(turns))
    texts = {turn["request_id"]: [s.text for s in split_statements(turn["text"])] for turn in turns}
    pending = {j["request_id"]: open_parts({s["index"]: s["cites"] for s in j["input"]["statements"]}, j["output"])
               for j in selected if j["key"] == "support" and j["error"] is None
               and [s["text"] for s in j["input"]["statements"]] == texts[j["request_id"]]}

    def fits(judgment: dict[str, Any]) -> bool:
        if judgment["error"] is not None:
            return True
        if judgment["key"] == "support":
            return judgment["request_id"] in pending
        if judgment["key"] == "recheck":
            return judgment["input"]["statements"] == pending.get(judgment["request_id"])
        if judgment["key"] == "facts" and questions is not None and judgment["case"] in questions:
            return judgment["input"] == facts_input(questions[judgment["case"]])
        return True

    return [judgment for judgment in selected if fits(judgment)]


def judge_run(run_dir: str | Path, *, questions: Mapping[str, dict] | None = None,
              cases: Mapping[str, Case] | None = None, model: str = "claude-sonnet-5-5", effort: str = "high",
              workers: int = 4, only: Sequence[str] | None = None,
              call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    out = run_dir / "judgments.jsonl"
    turns = list(read_jsonl(run_dir / "turns.jsonl"))
    done = {(j["request_id"], j["key"]): j for j in current(read_jsonl(out), turns, questions)
            if j["error"] is None}
    lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}

    def judge(kind: str, turn: TurnRecord, key: str, judged: dict[str, Any], material: str,
              expected: Mapping[str, list[int]] | None = None) -> dict | None:
        name = key.split(":")[0]
        reply = call(PROMPTS[name]["instructions"], material, SCHEMAS[name], model=model, effort=effort)
        error = reply.error
        if error is None:
            error = check_output(reply.output, SCHEMAS[name], expected)
        record = Judgment(kind=kind, case=turn["case"], rep=turn["rep"], turn=turn["turn"],
                          request_id=turn["request_id"], key=key, input=judged,
                          output=reply.output if error is None else None, model=reply.model,
                          latency_ms=reply.latency_ms, cost_usd=reply.cost_usd, error=error)
        cost = "-" if reply.cost_usd is None else f"${reply.cost_usd:.4f}"
        with lock:
            append_jsonl(out, dict(record))
            counts["ok" if error is None else "failed"] += 1
            print(f"{key:<20} {turn['case']} rep {turn['rep']} turn {turn['turn']}  {reply.latency_ms / 1000:.1f}s  "
                  f"{cost}{'' if error is None else '  ' + error}", flush=True)
        return record["output"]

    def support(turn: TurnRecord) -> None:
        support_rounds(turn, done, lambda key, request: judge("support", turn, key, request.input, request.material,
                                                              request.expected))

    def facts(turn: TurnRecord, question: dict) -> None:
        judged = facts_input(question)
        material = (f"Answer:\n\n{turn['text']}\n\nKey facts:\n\n{_numbered('Key fact', judged['facts'])}\n\n"
                    f"Content that must not appear:\n\n{_numbered('Content', judged['forbidden'])}")
        judge("facts", turn, "facts", judged, material,
              {name: list(range(len(items))) for name, items in judged.items()})

    def rubric(turn: TurnRecord, name: str, question: str) -> None:
        judge("rubric", turn, f"rubric:{name}", {"question": question}, rubric_material(turn["text"], question))

    tasks: list[Callable[[], None]] = []
    for turn in turns:
        if turn["status"] in ("error", "stopped") or turn["degraded"]:
            continue
        case = turn["case"]
        if only is not None and not any(case.startswith(prefix) for prefix in only):
            continue
        request_id = turn["request_id"]
        if questions is not None and case in questions:
            if turn["sources"] and turn["brief"] is not None:
                tasks.append(lambda turn=turn: support(turn))
            question = questions[case]
            if (question.get("facts") or question.get("forbidden")) and (request_id, "facts") not in done:
                tasks.append(lambda turn=turn, question=question: facts(turn, question))
        if cases is not None and case in cases:
            ask = [step for step in cases[case].steps if isinstance(step, Ask)][turn["turn"]]
            for check in ask.checks:
                if check.rubric is not None and (request_id, f"rubric:{check.name}") not in done:
                    tasks.append(lambda turn=turn, check=check: rubric(turn, check.name, check.rubric))

    run_all(tasks, workers)
    return counts
