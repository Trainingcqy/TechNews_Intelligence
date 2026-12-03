"""The support judgment on data that other people labelled.

A dataset is read from files outside the repository. Each item goes to the judge as one first round of support, with
its document as the one report that every sentence cites; the calls are written to external.jsonl of a run directory.
"""

from __future__ import annotations

import hashlib
import re
import threading
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from eval.judge import PROMPTS, SCHEMAS, Reply, Statement, call_judge, check_output, support_request
from eval.parallel import run_all
from eval.records import append_jsonl, read_jsonl
from eval.stats import Estimate, cohen_kappa, estimate

RECORDS_FILE = "external.jsonl"
REPORT_ID = "E1"


@dataclass(frozen=True)
class Item:
    id: str  # the unit first, so that a prefix selects the items of one document
    group: str  # who wrote the sentences: a summarization system, or the reference
    unit: str  # the document; the items of one document are resampled together
    document: str
    sentences: tuple[str, ...]
    labels: tuple[bool, ...]  # True where a person found the sentence consistent with the document


# --- Fact_CLS ---

_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_CJK = r"[⺀-鿿　-〿＀-￯]"
# The sheets hold Chinese text with a space between any two characters.
_TOKEN_SPACE_RE = re.compile(rf"(?<={_CJK}) +| +(?={_CJK})")


def _first_sheet(path: Path) -> list[dict[str, str]]:
    """The rows of the first sheet of an .xlsx file, each a mapping from column letters to the text of the cell."""
    with zipfile.ZipFile(path) as book:
        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            for item in ElementTree.fromstring(book.read("xl/sharedStrings.xml")).findall(f"{_SHEET_NS}si"):
                shared.append("".join(t.text or "" for t in item.iter(f"{_SHEET_NS}t")))
        targets = {rel.get("Id"): rel.get("Target")
                   for rel in ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
        first = ElementTree.fromstring(book.read("xl/workbook.xml")).find(f"{_SHEET_NS}sheets")[0]
        sheet = ElementTree.fromstring(book.read("xl/" + targets[first.get(_REL_ID)].lstrip("/").removeprefix("xl/")))
    rows = []
    for row in sheet.iter(f"{_SHEET_NS}row"):
        cells = {}
        for cell in row.findall(f"{_SHEET_NS}c"):
            value = cell.find(f"{_SHEET_NS}v")
            if value is None:
                text = ""
            else:
                # A cell of type s holds the number of a shared string; a label is a plain number.
                text = shared[int(value.text)] if cell.get("t") == "s" else value.text or ""
            cells[re.match(r"[A-Z]+", cell.get("r"))[0]] = text
        rows.append(cells)
    return rows


def load_fact_cls(folder: str | Path) -> list[Item]:
    """The English-to-Chinese part of Fact_CLS (Gao et al., Findings of ACL 2023): one .xlsx file per summarization
    system, one row per document, the sentences of the summary each followed by a label, 1 for consistent with the
    document. The rows of a document are at the same position in every file; its id is not unique."""
    items = []
    for path in sorted(Path(folder).glob("*.xlsx")):
        header, *rows = _first_sheet(path)
        columns = sorted(header, key=lambda column: (len(column), column))
        # The label of a sentence is in the column after it; a column that holds something else fails the check below.
        pairs = [(a, b) for a, b in zip(columns, columns[1:]) if header[a].startswith("sentence")]
        for position, row in enumerate(rows, 1):
            # A few cells hold a label without a sentence; there is nothing to judge in them.
            judged = [(row[a].strip(), row.get(b, "").strip()) for a, b in pairs if row.get(a, "").strip()]
            wrong = [label for _, label in judged if label not in ("0", "1")]
            if wrong:
                raise ValueError(f"{path.name}, row {position + 1}: labels {wrong}, expected 0 or 1")
            if judged:
                items.append(Item(id=f"{position:03d}-{path.stem}", group=path.stem, unit=f"{position:03d}",
                                  document=row["B"].strip(),
                                  sentences=tuple(_TOKEN_SPACE_RE.sub("", text) for text, _ in judged),
                                  labels=tuple(label == "1" for _, label in judged)))
    if not items:
        raise ValueError(f"no .xlsx file with labelled sentences in {folder}")
    return items


LOADERS: dict[str, Callable[[str | Path], list[Item]]] = {"fact_cls": load_fact_cls}


def file_hashes(folder: str | Path) -> dict[str, str]:
    """The SHA-256 of each file of the dataset folder, to tell later which copy of the data a run read."""
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(folder).iterdir()) if path.is_file()}


# --- running the judge ---


def judge_items(items: Sequence[Item], out: str | Path, *, model: str = "claude-sonnet-5-5", effort: str = "high",
                workers: int = 4, only: Sequence[str] | None = None,
                call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    """One first round of support per item; an item with a record without error is not sent again."""
    out = Path(out)
    done = {record["id"] for record in read_jsonl(out) if record["error"] is None}
    lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}

    def judge(item: Item) -> None:
        statements = [Statement(i, text, (1,)) for i, text in enumerate(item.sentences)]
        request = support_request(statements, {s.index: [REPORT_ID] for s in statements},
                                  {REPORT_ID: f"[{REPORT_ID}] Title: Source document\n{item.document}"})
        reply = call(PROMPTS["support"]["instructions"], request.material, SCHEMAS["support"], model=model,
                     effort=effort)
        error = reply.error
        if error is None:
            error = check_output(reply.output, SCHEMAS["support"], request.expected)
        record = {"id": item.id, "group": item.group, "unit": item.unit, "labels": list(item.labels),
                  "input": request.input, "output": reply.output if error is None else None, "model": reply.model,
                  "latency_ms": reply.latency_ms, "cost_usd": reply.cost_usd, "error": error}
        cost = "-" if reply.cost_usd is None else f"${reply.cost_usd:.4f}"
        with lock:
            append_jsonl(out, record)
            counts["ok" if error is None else "failed"] += 1
            print(f"{item.id:<24} {len(item.sentences)} sentences  {reply.latency_ms / 1000:.1f}s  "
                  f"{cost}{'' if error is None else '  ' + error}", flush=True)

    run_all([lambda item=item: judge(item) for item in items
             if item.id not in done and (only is None or any(item.id.startswith(prefix) for prefix in only))],
            workers)
    return counts


# --- scores ---


def current_records(records: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The record in force of each item: its last one without error, else its last one."""
    latest: dict[str, Mapping[str, Any]] = {}
    for record in records:
        if record["error"] is None or record["id"] not in latest or latest[record["id"]]["error"] is not None:
            latest[record["id"]] = record
    return list(latest.values())


@dataclass(frozen=True)
class Scores:
    """The judge against the person. A positive is a flagged sentence: the person found it not consistent with the
    document, the judge found news facts in it that the document does not hold."""

    sentences: int
    by_person: int
    by_judge: int
    not_factual: int  # sentences the judge took to state no news facts; they count as not flagged
    precision: Estimate  # resampled by document
    recall: Estimate
    balanced_accuracy: float | None
    kappa: float | None


def scores(records: Iterable[Mapping[str, Any]], group: str | None = None, *, factual: bool = False) -> Scores:
    """Over the records without error, of one group or of all; with `factual`, only over the sentences the judge took
    to state news facts."""
    pairs: list[tuple[bool, bool]] = []
    precision: dict[str, list[tuple[float, float]]] = {}
    recall: dict[str, list[tuple[float, float]]] = {}
    not_factual = 0
    for record in records:
        if record["error"] is not None or (group is not None and record["group"] != group):
            continue
        judged = {item["index"]: item for item in record["output"]["statements"]}
        kept = [(judged[i], consistent) for i, consistent in enumerate(record["labels"])
                if judged[i]["factual"] or not factual]
        found = [(item["factual"] and not item["supported"], not consistent) for item, consistent in kept]
        not_factual += sum(not item["factual"] for item, _ in kept)
        both = sum(judge and person for judge, person in found)
        precision.setdefault(record["unit"], []).append((both, sum(judge for judge, _ in found)))
        recall.setdefault(record["unit"], []).append((both, sum(person for _, person in found)))
        pairs += found
    by_person = sum(person for _, person in pairs)
    clean = len(pairs) - by_person
    rates = [sum(judge for judge, person in pairs if person) / by_person if by_person else None,
             sum(not judge for judge, person in pairs if not person) / clean if clean else None]
    return Scores(sentences=len(pairs), by_person=by_person, by_judge=sum(judge for judge, _ in pairs),
                  not_factual=not_factual, precision=estimate(precision), recall=estimate(recall),
                  balanced_accuracy=None if None in rates else sum(rates) / 2, kappa=cohen_kappa(pairs))
