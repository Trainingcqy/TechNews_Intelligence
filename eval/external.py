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

from eval.judge import DEFAULT_MODEL, Reply, Request, Statement, ask_judge, call_judge, format_outcome, support_request
from eval.parallel import run_all
from eval.records import append_jsonl, is_selected, read_jsonl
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
        shared = _shared_strings(book)
        sheet = ElementTree.fromstring(book.read(_first_sheet_path(book)))
    rows = []
    for row in sheet.iter(f"{_SHEET_NS}row"):
        cells = {}
        for cell in row.findall(f"{_SHEET_NS}c"):
            cells[re.match(r"[A-Z]+", cell.get("r"))[0]] = _cell_text(cell, shared)
        rows.append(cells)
    return rows


def _shared_strings(book: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in book.namelist():
        return []
    items = ElementTree.fromstring(book.read("xl/sharedStrings.xml")).findall(f"{_SHEET_NS}si")
    return ["".join(t.text or "" for t in item.iter(f"{_SHEET_NS}t")) for item in items]


def _first_sheet_path(book: zipfile.ZipFile) -> str:
    """The path in the archive of the first sheet of the workbook, through the relationship that names its file."""
    target_by_id = {rel.get("Id"): rel.get("Target")
                    for rel in ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
    first_sheet = ElementTree.fromstring(book.read("xl/workbook.xml")).find(f"{_SHEET_NS}sheets")[0]
    return "xl/" + target_by_id[first_sheet.get(_REL_ID)].lstrip("/").removeprefix("xl/")


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    value = cell.find(f"{_SHEET_NS}v")
    if value is None:
        return ""
    # A cell of type s holds the number of a shared string; a label is a plain number.
    return shared[int(value.text)] if cell.get("t") == "s" else value.text or ""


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


def judge_items(items: Sequence[Item], out: str | Path, *, model: str = DEFAULT_MODEL, effort: str = "high",
                workers: int = 4, only: Sequence[str] | None = None,
                call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    """One first round of support per item; an item with a record without error is not sent again."""
    out = Path(out)
    done = {record["id"] for record in read_jsonl(out) if record["error"] is None}
    lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}

    def judge(item: Item) -> None:
        request = _support_request(item)
        reply = ask_judge(call, "support", request, model=model, effort=effort)
        record = {"id": item.id, "group": item.group, "unit": item.unit, "labels": list(item.labels),
                  "input": request.input, "output": reply.output, "model": reply.model,
                  "latency_ms": reply.latency_ms, "cost_usd": reply.cost_usd, "error": reply.error}
        with lock:
            append_jsonl(out, record)
            counts["ok" if reply.error is None else "failed"] += 1
            print(f"{item.id:<24} {len(item.sentences)} sentences  {format_outcome(reply)}", flush=True)

    run_all([lambda item=item: judge(item) for item in items if item.id not in done and is_selected(item.id, only)],
            workers)
    return counts


def _support_request(item: Item) -> Request:
    """A first round of support on the sentences of an item, each citing the document as the one report."""
    statements = [Statement(i, text, (1,)) for i, text in enumerate(item.sentences)]
    return support_request(statements, {s.index: [REPORT_ID] for s in statements},
                           {REPORT_ID: f"[{REPORT_ID}] Title: Source document\n{item.document}"})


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


def scores(records: Iterable[Mapping[str, Any]], group: str | None = None, *, factual_only: bool = False) -> Scores:
    """Over the records without error, of one group or of all; with `factual_only`, only over the sentences the judge
    took to state news facts."""
    pairs: list[tuple[bool, bool]] = []
    precision: dict[str, list[tuple[float, float]]] = {}
    recall: dict[str, list[tuple[float, float]]] = {}
    not_factual = 0
    for record in records:
        if record["error"] is not None or (group is not None and record["group"] != group):
            continue
        sentences = _scored_sentences(record, factual_only)
        flags = [(item["factual"] and not item["supported"], not consistent) for item, consistent in sentences]
        not_factual += sum(not item["factual"] for item, _ in sentences)
        flagged_by_both = sum(judge and person for judge, person in flags)
        precision.setdefault(record["unit"], []).append((flagged_by_both, sum(judge for judge, _ in flags)))
        recall.setdefault(record["unit"], []).append((flagged_by_both, sum(person for _, person in flags)))
        pairs += flags
    return Scores(sentences=len(pairs), by_person=sum(person for _, person in pairs),
                  by_judge=sum(judge for judge, _ in pairs), not_factual=not_factual, precision=estimate(precision),
                  recall=estimate(recall), balanced_accuracy=_balanced_accuracy(pairs), kappa=cohen_kappa(pairs))


def _scored_sentences(record: Mapping[str, Any], factual_only: bool) -> list[tuple[dict[str, Any], bool]]:
    """Each sentence of a record that is scored, as the judge's item about it and whether the person found it
    consistent; with `factual_only`, only the sentences the judge took to state news facts are."""
    item_by_index = {item["index"]: item for item in record["output"]["statements"]}
    return [(item_by_index[i], consistent) for i, consistent in enumerate(record["labels"])
            if item_by_index[i]["factual"] or not factual_only]


def _balanced_accuracy(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    """The mean of the judge's rate on the sentences the person flagged and on the others, flagging the first and not
    the second; None when the person flagged every sentence or none."""
    by_person = [judge for judge, person in pairs if person]
    not_by_person = [judge for judge, person in pairs if not person]
    if not by_person or not not_by_person:
        return None
    return (sum(by_person) / len(by_person) + sum(not judge for judge in not_by_person) / len(not_by_person)) / 2
