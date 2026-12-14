"""Calibration of the support judgment: perturbations it must detect, a repeat of the same judgments, a sheet on
which a person labels statements blind, and a second sheet on which the person reviews the labels that differ from
the judge's with the judge's reasons at hand.

Everything reads the records of a run directory; the judge calls are written to calibration.jsonl, the blind sheet
to blind.md, blind/ and blind_key.json, the review sheet to blind_review.md.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from eval import sheets
from eval.judge import (
    DEFAULT_MODEL,
    Reply,
    Request,
    Statement,
    call_judge,
    cited_reports,
    current,
    evidence_ids,
    recording_judge,
    run_support_rounds,
    split_brief,
    split_statements,
    support_request,
)
from eval.metrics import verdicts
from eval.parallel import run_all
from eval.records import JUDGMENTS_FILE, TURNS_FILE, CalibrationJudgment, TurnRecord, read_jsonl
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
NOTE_LABEL = "备注"
REVIEW_FILE = "blind_review.md"
REVIEW_LABEL = "同意判官"

_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_CITE_RE = re.compile(r"\[\d+\]")
_CITE_GROUP_RE = re.compile(r"\[\d+\](?:[ \t]*\[\d+\])*")


# --- perturbations ---


def change_number(text: str, reports: str) -> str | None:
    """The text with one number changed: the first number outside the [n] markers that occurs as a whole number in
    the reports gets another first digit, such that the new number does not; None when no number qualifies."""
    report_numbers = set(_NUMBER_RE.findall(reports))
    marker_spans = [m.span() for m in _CITE_RE.finditer(text)]
    for match in _NUMBER_RE.finditer(text):
        in_marker = any(start <= match.start() < end for start, end in marker_spans)
        if in_marker or match.group() not in report_numbers:
            continue
        changed = _with_other_first_digit(match.group(), report_numbers)
        if changed is not None:
            return text[:match.start()] + changed + text[match.end():]
    return None


def _with_other_first_digit(number: str, report_numbers: set[str]) -> str | None:
    """The number with the first digit after its own, going on from 9 to 1, that makes a number the reports do not
    hold; None when every digit makes one they hold."""
    first = int(number[0])
    for digit in [*range(first + 1, 10), *range(1, first)]:
        changed = f"{digit}{number[1:]}"
        if changed not in report_numbers:
            return changed
    return None


def change_citation(statement: Statement, sources: Sequence[Mapping[str, Any]], ids: Mapping[int, str],
                    entries: Mapping[str, str]) -> tuple[str, int] | None:
    """The text with every group of [n] markers replaced by the marker of the first source, in order of n, whose
    story differs from those of all the cited sources and which has a brief entry; None when none qualifies."""
    story_by_n = {source["n"]: source["story_id"] for source in sources}
    cited_stories = {story_by_n.get(n) for n in statement.cites}
    if not cited_stories or None in cited_stories:
        return None
    for n in sorted(story_by_n):
        if story_by_n[n] is not None and story_by_n[n] not in cited_stories and ids.get(n) in entries:
            return _CITE_GROUP_RE.sub(f"[{n}]", statement.text), n
    return None


@dataclass(frozen=True)
class Perturbation:
    kind: str
    turn: TurnRecord
    index: int  # of the statement
    # A first round of support on the changed statement; its input is what the calibration record keeps: the original
    # text, the changed text and the evidence ids it now cites.
    request: Request


def _perturbations(turn: TurnRecord, first: Mapping[str, Any]) -> list[Perturbation]:
    statements = split_statements(turn["text"])
    entries = split_brief(turn["brief"])
    ids = evidence_ids(turn)
    item_by_index = {item["index"]: item for item in first["statements"]}
    perturbations = []
    for statement in statements:
        item = item_by_index[statement.index]
        if not (item["factual"] and item["supported"]):
            continue
        for kind, changed, reports in _changes(statement, turn["sources"], ids, entries):
            judged = {"original": statement.text, "changed": changed.text, "reports": reports}
            request = support_request([changed], {statement.index: reports}, entries)
            perturbations.append(Perturbation(kind, turn, statement.index, replace(request, input=judged)))
    return perturbations


def _changes(statement: Statement, sources: Sequence[Mapping[str, Any]], ids: Mapping[int, str],
             entries: Mapping[str, str]) -> list[tuple[str, Statement, list[str]]]:
    """Each kind of perturbation that applies to a statement, with the changed statement and the evidence ids it
    cites."""
    changes = []
    cited = [ids[n] for n in statement.cites if n in ids]
    number = change_number(statement.text, "\n\n".join(entries[eid] for eid in cited if eid in entries))
    if number is not None:
        changes.append(("number", replace(statement, text=number), cited))
    citation = change_citation(statement, sources, ids, entries)
    if citation is not None:
        text, n = citation
        changes.append(("citation", Statement(statement.index, text, (n,), statement.header), [ids[n]]))
    return changes


def _first_rounds(judgments: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    return {j["request_id"]: j["output"] for j in judgments if j["key"] == "support" and j["error"] is None}


def sample_perturbations(turns: Sequence[TurnRecord], judgments: Sequence[Mapping[str, Any]]) -> list[Perturbation]:
    first_by_request = _first_rounds(judgments)
    perturbations = [p for turn in turns if turn["request_id"] in first_by_request
                     for p in _perturbations(turn, first_by_request[turn["request_id"]])]
    random.Random(SEED).shuffle(perturbations)
    taken: Counter = Counter()
    chosen = []
    for p in perturbations:
        if taken[p.kind] < PER_KIND and taken[p.kind, p.turn["request_id"]] < PER_TURN:
            taken[p.kind] += 1
            taken[p.kind, p.turn["request_id"]] += 1
            chosen.append(p)
    return chosen


def detection(records: Sequence[Mapping[str, Any]]) -> dict[str, tuple[int, int]]:
    """(detected, judged) per kind of perturbation; failed calls are in neither."""
    counts_by_kind = dict.fromkeys(KINDS, (0, 0))
    for record in records:
        if record["kind"] in KINDS and record["error"] is None:
            (item,) = record["output"]["statements"]
            detected, judged = counts_by_kind[record["kind"]]
            counts_by_kind[record["kind"]] = (detected + int(item["factual"] and not item["supported"]), judged + 1)
    return counts_by_kind


# --- repeat ---


def repeat_turns(turns: Sequence[TurnRecord], judgments: Sequence[Mapping[str, Any]]) -> list[TurnRecord]:
    first_by_request = _first_rounds(judgments)
    judged = [turn for turn in turns if turn["request_id"] in first_by_request]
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


def _load_run(run_dir: Path) -> tuple[list[TurnRecord], list[dict[str, Any]]]:
    turns = list(read_jsonl(run_dir / TURNS_FILE))
    return turns, current(read_jsonl(run_dir / JUDGMENTS_FILE), turns)


def records(run_dir: str | Path, turns: Sequence[TurnRecord]) -> list[dict[str, Any]]:
    """The calibration records in force for the turns given, selected as the judgments are."""
    return current(read_jsonl(Path(run_dir) / CALIBRATION_FILE), turns)


def _done_calls(run_dir: Path, turns: Sequence[TurnRecord]) -> dict[tuple[str, str], dict[str, Any]]:
    """The calibration records in force that ended without error, by request id and key."""
    return {(r["request_id"], r["key"]): r for r in records(run_dir, turns) if r["error"] is None}


def perturb_run(run_dir: str | Path, *, model: str = DEFAULT_MODEL, effort: str = "high", workers: int = 4,
                call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    turns, judgments = _load_run(run_dir)
    done = _done_calls(run_dir, turns)
    counts = {"ok": 0, "failed": 0}
    judge = recording_judge(run_dir / CALIBRATION_FILE, counts, call, model=model, effort=effort,
                            record_type=CalibrationJudgment)
    tasks = []
    for p in sample_perturbations(turns, judgments):
        key = f"{p.kind}:{p.index}"
        if (p.turn["request_id"], key) not in done:
            tasks.append(lambda p=p, key=key: judge(p.kind, p.turn, key, "support", p.request))
    run_all(tasks, workers)
    return counts


def repeat_run(run_dir: str | Path, *, model: str = DEFAULT_MODEL, effort: str = "high", workers: int = 4,
               call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    run_dir = Path(run_dir)
    turns, judgments = _load_run(run_dir)
    done = _done_calls(run_dir, turns)
    counts = {"ok": 0, "failed": 0}
    judge = recording_judge(run_dir / CALIBRATION_FILE, counts, call, model=model, effort=effort,
                            record_type=CalibrationJudgment)
    run_all([lambda turn=turn: run_support_rounds(turn, done, judge, "repeat")
             for turn in repeat_turns(turns, judgments)], workers)
    return counts


# --- the blind sheet ---


def blind_statements(turns: Sequence[TurnRecord],
                     judgments: Sequence[Mapping[str, Any]]) -> list[tuple[TurnRecord, Statement, str]]:
    """The statements of the blind sheet. Each cites a report: one that cites none leaves the person nothing to check
    it against, and it is flagged whenever the judge takes it to state news facts."""
    flagged = []
    supported = []
    for turn, statement, verdict in _citing_statements(turns, judgments):
        if verdict in FLAGGED:
            flagged.append((turn, statement, verdict))
        elif verdict == "supported":
            supported.append((turn, statement, verdict))
    rng = random.Random(SEED)
    if len(flagged) > BLIND_FLAGGED:
        flagged = rng.sample(flagged, BLIND_FLAGGED)
    chosen = flagged + rng.sample(supported, min(BLIND - len(flagged), len(supported)))
    rng.shuffle(chosen)
    return chosen


def _citing_statements(turns: Sequence[TurnRecord],
                       judgments: Sequence[Mapping[str, Any]]) -> list[tuple[TurnRecord, Statement, str]]:
    """Each statement that cites a report, with its turn and the class the judge gave it, of the turns whose classes
    are complete."""
    citing = []
    for turn in turns:
        statements = split_statements(turn["text"])
        cited = cited_reports(turn, statements)
        citing += [(turn, statement, verdict) for statement, verdict in zip(statements, verdicts(turn, judgments) or [])
                   if cited[statement.index]]
    return citing


SHEET_HEAD = [
    "# 盲标：陈述是否有依据",
    "",
    f"每个条目下面的 `{LABEL}: [ ]` 待填：陈述里的每项新闻事实都能在所列文件的报道里找到，填 y；有任何一处找不到，"
    "填 n。不含新闻事实的陈述填 y。说明写在备注的方括号里。以 `>` 开头的行是供核对的内容，报道全文在所列的文件里，"
    "文件路径相对于这份标注表。",
    "",
]


def _format_quoted(label: str, text: str) -> str:
    return f"> {label}：" + text.replace("\n", "\n> ")


def _filled(fields_by_entry: Mapping[str, Mapping[str, str]], entry_id: str, name: str) -> str:
    """What the person filled into a field of an entry of a parsed sheet, in lower case; parse strips the spaces."""
    return fields_by_entry.get(entry_id, {}).get(name, "").lower()


def write_sheet(run_dir: str | Path) -> Path:
    """Writes blind.md, the report files under blind/ and blind_key.json, overwriting them."""
    run_dir = Path(run_dir)
    turns, judgments = _load_run(run_dir)
    lines = list(SHEET_HEAD)
    key = {}
    (run_dir / REPORTS_DIR).mkdir(exist_ok=True)
    for number, (turn, statement, verdict) in enumerate(blind_statements(turns, judgments), 1):
        entry_id = f"s{number}"
        name = f"{REPORTS_DIR}/{entry_id}.md"
        entries = split_brief(turn["brief"])
        ids = evidence_ids(turn)
        cited = [entries[ids[n]] for n in statement.cites if ids.get(n) in entries]
        lines += [f"## {number}. {entry_id}", _format_quoted("问题", turn["question"]),
                  _format_quoted("陈述", statement.text),
                  *(_format_quoted("报道", entry.splitlines()[0]) for entry in cited), _format_quoted("报道全文", name),
                  sheets.field(LABEL), sheets.field(NOTE_LABEL), ""]
        head = [f"# {entry_id}", "", f"陈述：{statement.text}"]
        if statement.header is not None:
            head.append(f"表头：{statement.header}")
        (run_dir / name).write_text("\n\n".join(["\n".join(head), *cited]) + "\n", encoding="utf-8", newline="\n")
        key[entry_id] = {"request_id": turn["request_id"], "statement": statement.index, "class": verdict}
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
        label = _filled(labels, entry_id, LABEL)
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


# --- the review of the blind sheet ---

REVIEW_HEAD = [
    "# 盲标复核：标注与判官不一致的条目",
    "",
    "盲标表里标注与判官的结论不一致的条目列在下面，各带判官写下的理由和它引的原文。对照报道全文看判官说的那一处是否属实，"
    f"再填 `{REVIEW_LABEL}: [ ]`：",
    "",
    "- y：判官的结论成立。",
    "- n：判官说的不属实，或者你仍认为原来的标注对；在备注里写出是哪一处。",
    "- s：判官说的属实，但你认为这点出入不该算作没有依据。",
    "",
    "当时标 n 的原因不是找不到依据时，例如认为这句话与问题无关，填 y 并在备注里写当时的原因。"
    "以 `>` 开头的行是供核对的内容，报道全文的路径相对于这份表。",
    "",
]
_CLASS_LABELS = {"supported": "有依据", "unsupported": "找不到依据", "miscited": "所引的报道里找不到，别的报道里有"}


def _is_disputed(label: str, verdict: str) -> bool:
    """Whether a label of the blind sheet, y or n, goes against the class the judge gave the statement."""
    return (label == "n") != (verdict in FLAGGED)


def write_review(run_dir: str | Path) -> Path:
    """Writes blind_review.md from the filled blind sheet: its entries on which the person and the judge differ, each
    with what the two rounds of the judge wrote about the statement."""
    run_dir = Path(run_dir)
    turns, judgments = _load_run(run_dir)
    turn_by_request = {turn["request_id"]: turn for turn in turns}
    outputs = {(j["request_id"], j["key"]): j["output"] for j in judgments if j["error"] is None}
    key = json.loads((run_dir / KEY_FILE).read_text(encoding="utf-8"))
    labels = sheets.parse((run_dir / SHEET_FILE).read_text(encoding="utf-8"))
    lines = list(REVIEW_HEAD)
    number = 0
    for entry_id, entry in key.items():
        label = _filled(labels, entry_id, LABEL)
        if label not in ("y", "n") or not _is_disputed(label, entry["class"]):
            continue
        number += 1
        turn = turn_by_request[entry["request_id"]]
        statement = split_statements(turn["text"])[entry["statement"]]
        reasons = _render_judge_reasons(outputs, turn["request_id"], statement.index)
        note = labels[entry_id].get(NOTE_LABEL, "")
        lines += [f"## {number}. {entry_id}",
                  _format_quoted("你的标注", ("有依据" if label == "y" else "没有依据") + (f"，备注：{note}" if note else "")),
                  _format_quoted("判官的结论", _CLASS_LABELS[entry["class"]]),
                  _format_quoted("问题", turn["question"]), _format_quoted("陈述", statement.text)]
        if statement.header is not None:
            lines.append(_format_quoted("表头", statement.header))
        lines += [*reasons, _format_quoted("所引报道的全文", f"{REPORTS_DIR}/{entry_id}.md"), sheets.field(REVIEW_LABEL),
                  sheets.field(NOTE_LABEL), ""]
    path = run_dir / REVIEW_FILE
    path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    return path


def _render_judge_reasons(outputs: Mapping[tuple[str, str], Any], request_id: str, index: int) -> list[str]:
    """What the two rounds of the judge wrote about a statement, as lines of the review sheet."""
    first = next(item for item in outputs[request_id, "support"]["statements"] if item["index"] == index)
    recheck = outputs.get((request_id, "recheck")) or {"statements": []}
    second = next((item for item in recheck["statements"] if item["index"] == index), None)
    lines = [_format_quoted("判官认为所引报道里找不到的内容", part) for part in first["missing"]]
    if first["evidence"]:
        lines.append(_format_quoted("判官在所引报道里对照的原文", first["evidence"]))
    if second is not None and second["evidence"]:
        lines.append(_format_quoted(f"判官第二轮在全部报道里核对的结果，涉及 {'、'.join(second['reports'])}",
                             second["evidence"]))
    return lines


@dataclass(frozen=True)
class ReviewScores:
    """The judge after the person has seen its reasons. Not a blind comparison."""

    answered: int  # entries of the review sheet answered with y, n or s
    unanswered: int
    real: tuple[int, int]  # (statements whose fault the person confirms, statements the judge flagged)
    counted: tuple[int, int]  # (statements the person too counts as unsupported, statements the judge flagged)
    missed: tuple[int, int]  # (statements the person still finds unsupported, statements the judge supports)


def review_scores(sheet: str, review: str, key: Mapping[str, Mapping[str, Any]]) -> ReviewScores:
    """A label of the blind sheet that agrees with the judge stands. One that differs is replaced by the answer of
    the review: y takes the judge's side, n keeps the person's, and s grants that the fault the judge names is real
    but does not count the statement as unsupported. An entry that differs and has no answer is left out."""
    labels = sheets.parse(sheet)
    answers = sheets.parse(review)
    standing = []  # (whether the judge flagged the statement, the answer that stands) per entry counted
    answered = 0
    unanswered = 0
    for entry_id, entry in key.items():
        label = _filled(labels, entry_id, LABEL)
        if label not in ("y", "n"):
            continue
        answer = "y"
        if _is_disputed(label, entry["class"]):
            answer = _filled(answers, entry_id, REVIEW_LABEL)
            if answer not in ("y", "n", "s"):
                unanswered += 1
                continue
            answered += 1
        standing.append((entry["class"] in FLAGGED, answer))
    flagged = [answer for is_flagged, answer in standing if is_flagged]
    supported = [answer for is_flagged, answer in standing if not is_flagged]
    real = sum(answer in ("y", "s") for answer in flagged)
    return ReviewScores(answered, unanswered, real=(real, len(flagged)), counted=(flagged.count("y"), len(flagged)),
                        missed=(supported.count("n"), len(supported)))


def read_review(run_dir: str | Path) -> ReviewScores | None:
    """The scores of the filled review sheet; None when it, the blind sheet or the key is missing."""
    paths = [Path(run_dir) / name for name in (SHEET_FILE, REVIEW_FILE, KEY_FILE)]
    if not all(path.exists() for path in paths):
        return None
    sheet, review, key = (path.read_text(encoding="utf-8") for path in paths)
    return review_scores(sheet, review, json.loads(key))
