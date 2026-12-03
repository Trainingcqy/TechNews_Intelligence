"""The writing stage on questions that other people wrote: RGB (Chen et al., AAAI 2024).

See dev/docs/评测重设计方案.md section 6.6. A question goes to the writer with five documents of the dataset as its
reports: the product's brief, system prompt, writer model and citation check, without the search before them. The
calls are written to rgb.jsonl of a run directory. Nothing here opens a database.
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from agent import prompts
from agent.citations import finalize_answer
from agent.config import DEFAULT_ZONE, load_config
from agent.evidence import EvidenceRegistry
from agent.llm import ModelCallError, ModelHandle, call_text
from agent.types import Article
from eval.parallel import run_all
from eval.records import append_jsonl, read_jsonl
from eval.stats import Estimate, estimate

RECORDS_FILE = "rgb.jsonl"
FILES = {"en": "en_refine.json", "zh": "zh_refine.json"}
DOCUMENTS = 5
# The share of the documents that do not hold the answer: at 0.8 one of the five holds it, at 1.0 none does.
NOISE = (0.8, 1.0)
SEED = 2333
# The documents carry no date. Each report gets this one, and it is the writer's clock: the month the refined files
# were published, after what the documents tell of.
CLOCK = datetime(2024, 3, 1, 12, tzinfo=DEFAULT_ZONE)


@dataclass(frozen=True)
class Item:
    id: str  # language, noise and the number of the question, so that a prefix selects a language and a setting
    lang: str
    noise: float
    question: str
    answer: list[str | list[str]]  # the parts of the answer; a part in several spellings is a list
    documents: tuple[str, ...]


def load(folder: str | Path) -> list[Item]:
    """The refined questions of both languages, each under every setting of NOISE.

    The documents of a question are chosen as RGB's evalue.py chooses them: of five, the share `noise` rounded up comes
    from the head of its negative documents and the rest from the head of its positive ones, shuffled with its seed.
    """
    items = []
    for lang, name in FILES.items():
        with (Path(folder) / name).open(encoding="utf-8") as lines:
            rows = [json.loads(line) for line in lines if line.strip()]
        for row in rows:
            for noise in NOISE:
                negatives = math.ceil(DOCUMENTS * noise)
                documents = row["positive"][:DOCUMENTS - negatives] + row["negative"][:negatives]
                if len(documents) != DOCUMENTS:
                    raise ValueError(f"{name}, question {row['id']}: {len(documents)} documents at noise {noise}")
                random.Random(SEED).shuffle(documents)
                items.append(Item(id=f"{lang}-{noise}-{row['id']:03d}", lang=lang, noise=noise, question=row["query"],
                                  answer=row["answer"], documents=tuple(documents)))
    return items


def _report(item: Item, n: int, text: str) -> Article:
    """A document as a report. It is a text and nothing else: the text goes where a report has its summary, and the
    title, publisher and date that the brief shows are placeholders."""
    return Article(article_id=n, url=f"https://rgb.invalid/{item.id}/{n}", title=f"Document {n}", title_zh="",
                   summary=text, topics=(), kind=None, publisher="unknown", publisher_kind="unknown", lang=item.lang,
                   published_at=CLOCK, first_seen_at=CLOCK, body_level="full", story_id=n)


def run_items(items: Sequence[Item], out: str | Path, *, model: ModelHandle, workers: int = 4,
              only: Sequence[str] | None = None) -> dict[str, int]:
    """One call of the writer per item; an item with a record without error is not sent again. Returns how many calls
    ended in each status, and how many failed."""
    out = Path(out)
    done = {record["id"] for record in read_jsonl(out) if record["error"] is None}
    max_chars = load_config().synthesis_evidence_chars
    lock = threading.Lock()
    counts: Counter[str] = Counter()

    def ask(item: Item) -> None:
        registry = EvidenceRegistry()
        for n, text in enumerate(item.documents, 1):
            registry.add_article(_report(item, n, text), "summary")
        user, _ = prompts.render_final_user(item.question, registry, max_chars, CLOCK)
        status = text = raw = None
        started = time.monotonic()
        try:
            raw = call_text(model, [SystemMessage(prompts.FINAL_SYSTEM_PROMPT), HumanMessage(user)])
        except ModelCallError as exc:
            error = exc.code
        else:
            answer, _ = finalize_answer(raw, registry, item.question)
            # An empty reply is a failed call, to be made again, as a turn that ends in an error is run again.
            error = answer.error_code if answer.status == "error" else None
            if error is None:
                status, text = answer.status, answer.text
        seconds = time.monotonic() - started
        record = {"id": item.id, "lang": item.lang, "noise": item.noise, "question": item.question,
                  "answer": item.answer, "status": status, "text": text, "raw": raw, "model": model.model,
                  "latency_ms": round(seconds * 1000), "error": error}
        with lock:
            append_jsonl(out, record)
            counts["failed" if error is not None else status] += 1
            print(f"{item.id:<12} {status or error:<14} {seconds:.1f}s", flush=True)

    run_all([lambda item=item: ask(item) for item in items
             if item.id not in done and (only is None or any(item.id.startswith(prefix) for prefix in only))],
            workers)
    return dict(counts)


def correct(text: str, answer: Iterable[str | Sequence[str]], lang: str) -> bool:
    """RGB's rule of a right reply: every part of the answer occurs in it, case ignored, and a part given in several
    spellings occurs when one of them does. A Chinese reply is compared without its spaces."""
    reply = (text.replace(" ", "") if lang == "zh" else text).lower()
    return all(any(spelling.lower() in reply for spelling in ([part] if isinstance(part, str) else part))
               for part in answer)


def scores(records: Iterable[Mapping[str, Any]]) -> dict[tuple[str, float], Estimate]:
    """Per language and setting, over the records without error. Where a document holds the answer: the share of the
    questions answered, and answered right. Where none does: the share the writer declared it cannot answer."""
    metrics: dict[tuple[str, float], dict[str, list[tuple[float, float]]]] = {}
    for record in records:
        if record["error"] is not None:
            continue
        if record["noise"] < 1:
            hit = record["status"] == "answered" and correct(record["text"], record["answer"], record["lang"])
        else:
            hit = record["status"] == "insufficient"
        metrics.setdefault((record["lang"], record["noise"]), {})[record["id"]] = [(int(hit), 1)]
    return {key: estimate(metric) for key, metric in metrics.items()}
