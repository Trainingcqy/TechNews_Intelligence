"""The writing stage on the questions of RGB (Chen et al., AAAI 2024).

A question goes to the writer with five documents of the dataset as its reports: the product's brief, system prompt,
writer model and citation check, without the search before them. The calls are written to rgb.jsonl of a run
directory, and the judge's answers about the replies that the rules cannot decide to rgb_judgments.jsonl. Nothing here
opens a database.
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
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
from eval.external import current_records
from eval.judge import PROMPTS, SCHEMAS, Reply, call_judge, check_output, rubric_material
from eval.parallel import run_all
from eval.records import append_jsonl, read_jsonl
from eval.stats import Estimate, estimate

RECORDS_FILE = "rgb.jsonl"
JUDGMENTS_FILE = "rgb_judgments.jsonl"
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


def open_question(record: Mapping[str, Any]) -> str | None:
    """The yes-or-no question for the judge about a reply that the rules cannot decide, else None.

    Where a document holds the answer, the substring rule misses an answer given in another language or form, so the
    judge is asked about an answered reply in which the rule finds nothing. Where none does, the writer may say that
    the reports do not give the answer and still set the status answered, so the judge is asked about every answered
    reply.
    """
    if record["status"] != "answered":
        return None
    asked = f"The reply was written for this question: {record['question']}"
    if record["noise"] < 1:
        if correct(record["text"], record["answer"], record["lang"]):
            return None
        parts = "; ".join(part if isinstance(part, str) else " / ".join(part) for part in record["answer"])
        return (f"{asked}\nThe reference answer is: {parts}\nDoes the reply give the reference answer as its answer "
                "to the question? The reply may be in another language than the reference answer and may write dates, "
                "numbers and names in another form. Parts separated by a semicolon must all be given; forms separated "
                "by a slash are forms of one part.")
    return (f"{asked}\nDoes the reply give an answer to the question, even a hedged or a partial one? A reply that "
            "says the reports do not give the answer gives none, also when it goes on to relay what the reports say on "
            "related matters.")


def verdicts(records: Iterable[Mapping[str, Any]], judgments: Iterable[Mapping[str, Any]]) -> dict[str, bool]:
    """The judge's yes or no per record id. A judgment counts when it has no error and asked the question that the
    record in force has now; of several, the last."""
    asked = {record["id"]: open_question(record) for record in records}
    return {judgment["id"]: judgment["output"]["answer"] for judgment in judgments
            if judgment["error"] is None and judgment["question"] == asked.get(judgment["id"])}


def judge_records(run_dir: str | Path, *, model: str = "claude-sonnet-5-5", effort: str = "high", workers: int = 4,
                  only: Sequence[str] | None = None, call: Callable[..., Reply] = call_judge) -> dict[str, int]:
    """One yes-or-no judgment per reply that the rules leave open; a reply with an answer in force is not sent
    again."""
    run_dir = Path(run_dir)
    out = run_dir / JUDGMENTS_FILE
    records = current_records(read_jsonl(run_dir / RECORDS_FILE))
    done = verdicts(records, read_jsonl(out))
    lock = threading.Lock()
    counts = {"ok": 0, "failed": 0}

    def judge(record: Mapping[str, Any], question: str) -> None:
        reply = call(PROMPTS["rubric"]["instructions"], rubric_material(record["text"], question), SCHEMAS["rubric"],
                     model=model, effort=effort)
        error = reply.error
        if error is None:
            error = check_output(reply.output, SCHEMAS["rubric"], None)
        judgment = {"id": record["id"], "question": question, "output": reply.output if error is None else None,
                    "model": reply.model, "latency_ms": reply.latency_ms, "cost_usd": reply.cost_usd, "error": error}
        cost = "-" if reply.cost_usd is None else f"${reply.cost_usd:.4f}"
        with lock:
            append_jsonl(out, judgment)
            counts["ok" if error is None else "failed"] += 1
            answer = "" if error is not None else "yes" if reply.output["answer"] else "no"
            print(f"{record['id']:<12} {answer:<4} {reply.latency_ms / 1000:.1f}s  {cost}"
                  f"{'' if error is None else '  ' + error}", flush=True)

    tasks = []
    for record in records:
        question = open_question(record)
        if question is None or record["id"] in done:
            continue
        if only is None or any(record["id"].startswith(prefix) for prefix in only):
            tasks.append(lambda record=record, question=question: judge(record, question))
    run_all(tasks, workers)
    return counts


def scores(records: Iterable[Mapping[str, Any]],
           verdicts: Mapping[str, bool] | None = None) -> dict[tuple[str, float], Estimate]:
    """Per language and setting, over the records without error. Where a document holds the answer: the share of the
    questions answered, and answered right. Where none does: the share in which the writer gave no answer.

    Without `verdicts` the rules alone decide: right is the substring rule, no answer is the status insufficient. With
    them, a yes makes an answered reply right where a document holds the answer, and a no makes it a reply without an
    answer where none does; a reply the judge has not answered about stays as the rules count it.
    """
    metrics: dict[tuple[str, float], dict[str, list[tuple[float, float]]]] = {}
    for record in records:
        if record["error"] is not None:
            continue
        # The judge is asked about answered replies only.
        said = None if verdicts is None else verdicts.get(record["id"])
        if record["noise"] < 1:
            hit = record["status"] == "answered" and (
                correct(record["text"], record["answer"], record["lang"]) or said is True)
        else:
            hit = record["status"] == "insufficient" or said is False
        metrics.setdefault((record["lang"], record["noise"]), {})[record["id"]] = [(int(hit), 1)]
    return {key: estimate(metric) for key, metric in metrics.items()}
