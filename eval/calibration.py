"""Calibration of the support judgment: perturbations it must detect, a repeat of the same judgments, and a sheet
on which a person labels statements blind.

See dev/docs/评测重设计方案.md section 8.4. Everything reads the records of a run directory; the judge calls are
written to calibration.jsonl, the blind sheet to blind.md, blind/ and blind_key.json.
"""

from __future__ import annotations

import json
import random
import re
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval import sheets
from eval.judge import (
    PROMPTS,
    SCHEMAS,
    Reply,
    Request,
    Statement,
    call_judge,
    check_output,
    cited_reports,
    current,
    evidence_ids,
    split_brief,
    split_statements,
    support_request,
    support_rounds,
)
from eval.metrics import verdicts
from eval.parallel import run_all
from eval.records import CalibrationJudgment, TurnRecord, append_jsonl, read_jsonl
from eval.stats import cohen_kappa

SEED = 0
KINDS = ("number", "citation")
PER_KIND = 100
PER_TURN = 2  # perturbations of one kind from one turn
REPEAT_TURNS = 50
BLIND = 80
BLIND_FLAGGED = 40
FLAGGED = ("unsupported", "miscited")
CALIBRATION_FILE = "calibration.jsonl"
SHEET_FILE = "blind.md"
KEY_FILE = "blind_key.json"
REPORTS_DIR = "blind"
LABEL = "有依据"

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CITE_RE = re.compile(r"\[\d+\]")
_CITE_GROUP_RE = re.compile(r"\[\d+\](?:[ \t]*\[\d+\])*")


# --- perturbations ---


def change_number(text: str, reports: str) -> str | None:
    """The text with one number changed: the first number outside the [n] markers that occurs as a whole number in
    the reports gets another first digit, such that the new number does not; None when no number qualifies."""
    whole = set(_NUMBER_RE.findall(reports))
    markers = [m.span() for m in _CITE_RE.finditer(text)]
    for match in _NUMBER_RE.finditer(text):
        number = match.group()
        if any(start <= match.start() < end for start, end in markers) or number not in whole:
            continue
        first = int(number[0])
        for digit in [*range(first + 1, 10), *range(1, first)]:
            changed = f"{digit}{number[1:]}"
            if changed not in whole:
                return text[:match.start()] + changed + text[match.end():]
    return None


def change_citation(statement: Statement, sources: Sequence[Mapping[str, Any]], ids: Mapping[int, str],
                    entries: Mapping[str, str]) -> tuple[str, int] | None:
    """The text with every group of [n] markers replaced by the marker of the first source, in order of n, whose
    story differs from those of all the cited sources and which has a brief entry; None when none qualifies."""
    stories = {source["n"]: source["story_id"] for source in sources}
    cited = {stories.get(n) for n in statement.cites}
    if not cited or None in cited:
        return None
    for n in sorted(stories):
        if stories[n] is not None and stories[n] not in cited and ids.get(n) in entries:
            return _CITE_GROUP_RE.sub(f"[{n}]", statement.text), n
    return None


@dataclass(frozen=True)
class Perturbation:
    kind: str
    turn: TurnRecord
    index: int  # of the statement
    input: dict[str, Any]
    request: Request


def _perturbations(turn: TurnRecord, first: Mapping[str, Any]) -> list[Perturbation]:
    statements = split_statements(turn["text"])
    entries = split_brief(turn["brief"])
    ids = evidence_ids(turn)
    items = {item["index"]: item for item in first["statements"]}
    found = []
    for statement in statements:
        if not (items[statement.index]["factual"] and items[statement.index]["supported"]):
            continue
        cited = [ids[n] for n in statement.cites if n in ids]
        number = change_number(statement.text, "\n\n".join(entries[eid] for eid in cited if eid in entries))
        citation = change_citation(statement, turn["sources"], ids, entries)
        changes = {"number": None if number is None else (number, statement.cites, cited),
                   "citation": None if citation is None else (citation[0], (citation[1],), [ids[citation[1]]])}
        for kind in KINDS:
            if changes[kind] is None:
                continue
            text, cites, reports = changes[kind]
            changed = Statement(statement.index, text, cites, statement.header)
            found.append(Perturbation(kind, turn, statement.index,
                                      {"original": statement.text, "changed": text, "reports": reports},
                                      support_request([changed], {statement.index: reports}, entries)))
    return found


def _first_rounds(judgments: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {j["request_id"]: j["output"] for j in judgments if j["key"] == "support" and j["error"] is None}


def sample_perturbations(turns: Sequence[TurnRecord], judgments: Sequence[Mapping[str, Any]]) -> list[Perturbation]:
    first = _first_rounds(judgments)
    found = [p for turn in turns if turn["request_id"] in first
             for p in _perturbations(turn, first[turn["request_id"]])]
    random.Random(SEED).shuffle(found)
    taken: Counter = Counter()
    chosen = []
    for p in found:
        if taken[p.kind] < PER_KIND and taken[p.kind, p.turn["request_id"]] < PER_TURN:
            taken[p.kind] += 1
            taken[p.kind, p.turn["request_id"]] += 1
            chosen.append(p)
    return chosen


def detection(records: Sequence[Mapping[str, Any]]) -> dict[str, tuple[int, int]]:
    """(detected, judged) per kind of perturbation; failed calls are in neither."""
    found = dict.fromkeys(KINDS, (0, 0))
    for record in records:
        if record["kind"] in KINDS and record["error"] is None:
            (item,) = record["output"]["statements"]
            detected, judged = found[record["kind"]]
            found[record["kind"]] = (detected + int(item["factual"] and not item["supported"]), judged + 1)
    return found


# --- repeat ---


def repeat_turns(turns: Sequence[TurnRecord], judgments: Sequence[Mapping[str, Any]]) -> list[TurnRecord]:
    first = _first_rounds(judgments)
    judged = [turn for turn in turns if turn["request_id"] in first]
    return random.Random(SEED).sample(judged, min(REPEAT_TURNS, len(judged)))


def agreement(turns: Sequence[TurnRecord], judgments: Sequence[Mapping[str, Any]],
              records: Sequence[Mapping[str, Any]]) -> tuple[int, int, int]:
    """(statements of the same class, statements, turns) over the turns whose original and repeated classes are both
    complete."""
    judged = {record["request_id"] for record in records}
    same = statements = compared = 0
    for turn in turns:
        if turn["request_id"] not in judged:
            continue
        before, after = verdicts(turn, judgments), verdicts(turn, records)
        if before is None or after is None:
            continue
        same += sum(a == b for a, b in zip(before, after))
        statements += len(before)
        compared += 1
    return same, statements, compared


def failed_calls(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys((*KINDS, "repeat"), 0)
    for record in records:
        if record["error"] is not None:
            counts[record["kind"]] += 1
    return counts


# --- running the judge ---


def _load(run_dir: Path) -> tuple[list[TurnRecord], list[dict[str, Any]]]:
    turns = list(read_jsonl(run_dir / "turns.jsonl"))
    return turns, current(read_jsonl(run_dir / "judgments.jsonl"), turns)


def records(run_dir: str | Path, turns: Sequence[TurnRecord]) -> list[dict[str, Any]]:
    """The calibration records in force for the turns given, selected as the judgments are."""
    return current(read_jsonl(Path(run_dir) / CALIBRATION_FILE), turns)


def _calls(run_dir: Path, turns: Sequence[TurnRecord], call: Callable[..., Reply], model: str, effort: str):
    out = run_dir / CALIBRATION_FILE
    done = {(r["request_id"], r["key"]): r for r in records(run_dir, turns) if r["error"] is None}
    lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}

    def judge(kind: str, turn: TurnRecord, key: str, name: str, request: Request,
              judged: dict[str, Any]) -> dict | None:
        reply = call(PROMPTS[name]["instructions"], request.material, SCHEMAS[name], model=model, effort=effort)
        error = reply.error
        if error is None:
            error = check_output(reply.output, SCHEMAS[name], request.expected)
        record = CalibrationJudgment(kind=kind, case=turn["case"], rep=turn["rep"], turn=turn["turn"],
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

    return judge, done, counts


def perturb_run(run_dir: str | Path, *, model: str = "claude-sonnet-5-5", effort: str = "high", workers: int = 4,
                call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    turns, judgments = _load(run_dir)
    judge, done, counts = _calls(run_dir, turns, call, model, effort)
    tasks = []
    for p in sample_perturbations(turns, judgments):
        key = f"{p.kind}:{p.index}"
        if (p.turn["request_id"], key) not in done:
            tasks.append(lambda p=p, key=key: judge(p.kind, p.turn, key, "support", p.request, p.input))
    run_all(tasks, workers)
    return counts


def repeat_run(run_dir: str | Path, *, model: str = "claude-sonnet-5-5", effort: str = "high", workers: int = 4,
               call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    turns, judgments = _load(run_dir)
    judge, done, counts = _calls(run_dir, turns, call, model, effort)

    def repeat(turn: TurnRecord) -> None:
        support_rounds(turn, done, lambda key, request: judge("repeat", turn, key, key, request, request.input))

    run_all([lambda turn=turn: repeat(turn) for turn in repeat_turns(turns, judgments)], workers)
    return counts


# --- the blind sheet ---


def blind_statements(turns: Sequence[TurnRecord],
                     judgments: Sequence[Mapping[str, Any]]) -> list[tuple[TurnRecord, Statement, str]]:
    """The statements of the blind sheet. Each cites a report: one that cites none leaves the person nothing to check
    it against, and it is flagged whenever the judge takes it to state news facts."""
    flagged, supported = [], []
    for turn in turns:
        statements = split_statements(turn["text"])
        cited = cited_reports(turn, statements)
        for statement, found in zip(statements, verdicts(turn, judgments) or []):
            if not cited[statement.index]:
                continue
            if found in FLAGGED:
                flagged.append((turn, statement, found))
            elif found == "supported":
                supported.append((turn, statement, found))
    rng = random.Random(SEED)
    if len(flagged) > BLIND_FLAGGED:
        flagged = rng.sample(flagged, BLIND_FLAGGED)
    chosen = flagged + rng.sample(supported, min(BLIND - len(flagged), len(supported)))
    rng.shuffle(chosen)
    return chosen


SHEET_HEAD = [
    "# 盲标：陈述是否有依据",
    "",
    f"每个条目下面的 `{LABEL}: [ ]` 待填：陈述里的每项新闻事实都能在所列文件的报道里找到，填 y；有任何一处找不到，"
    "填 n。不含新闻事实的陈述填 y。说明写在备注的方括号里。以 `>` 开头的行是供核对的内容，报道全文在所列的文件里，"
    "文件路径相对于这份标注表。",
    "",
]


def _quoted(label: str, text: str) -> str:
    return f"> {label}：" + text.replace("\n", "\n> ")


def write_sheet(run_dir: str | Path) -> Path:
    """Writes blind.md, the report files under blind/ and blind_key.json, overwriting them."""
    run_dir = Path(run_dir)
    turns, judgments = _load(run_dir)
    lines = list(SHEET_HEAD)
    key = {}
    (run_dir / REPORTS_DIR).mkdir(exist_ok=True)
    for number, (turn, statement, found) in enumerate(blind_statements(turns, judgments), 1):
        entry_id = f"s{number}"
        name = f"{REPORTS_DIR}/{entry_id}.md"
        entries = split_brief(turn["brief"])
        ids = evidence_ids(turn)
        cited = [entries[ids[n]] for n in statement.cites if ids.get(n) in entries]
        lines += [f"## {number}. {entry_id}", _quoted("问题", turn["question"]), _quoted("陈述", statement.text),
                  *(_quoted("报道", entry.splitlines()[0]) for entry in cited), _quoted("报道全文", name),
                  sheets.field(LABEL), sheets.field("备注"), ""]
        head = [f"# {entry_id}", "", f"陈述：{statement.text}"]
        if statement.header is not None:
            head.append(f"表头：{statement.header}")
        (run_dir / name).write_text("\n\n".join(["\n".join(head), *cited]) + "\n", encoding="utf-8", newline="\n")
        key[entry_id] = {"request_id": turn["request_id"], "statement": statement.index, "class": found}
    path = run_dir / SHEET_FILE
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    (run_dir / KEY_FILE).write_text(json.dumps(key, ensure_ascii=False, indent=1) + "\n", encoding="utf-8",
                                    newline="\n")
    return path


@dataclass(frozen=True)
class BlindScores:
    labelled: int
    unlabelled: int
    precision: tuple[int, int]  # (true positives, the judge's positives)
    recall: tuple[int, int]  # (true positives, the person's positives)
    kappa: float | None


def blind_scores(sheet: str, key: Mapping[str, Mapping[str, Any]]) -> BlindScores:
    """The judge against the person: the judge's positive is a flagged class, the person's an n."""
    labels = sheets.parse(sheet)
    pairs = []
    for entry_id, entry in key.items():
        label = labels.get(entry_id, {}).get(LABEL, "").lower()  # parse strips the spaces
        if label in ("y", "n"):
            pairs.append((entry["class"] in FLAGGED, label == "n"))
    hits = sum(judge and person for judge, person in pairs)
    return BlindScores(labelled=len(pairs), unlabelled=len(key) - len(pairs),
                       precision=(hits, sum(judge for judge, _ in pairs)),
                       recall=(hits, sum(person for _, person in pairs)), kappa=cohen_kappa(pairs))


def read_blind(run_dir: str | Path) -> BlindScores | None:
    """The scores of the filled sheet; None when the sheet or its key is missing."""
    sheet, key = Path(run_dir) / SHEET_FILE, Path(run_dir) / KEY_FILE
    if not sheet.exists() or not key.exists():
        return None
    return blind_scores(sheet.read_text(encoding="utf-8"), json.loads(key.read_text(encoding="utf-8")))
