"""Runs evaluation cases through run_turn and writes one turn record per ask to <run_dir>/turns.jsonl.

The harness does what the web entry does around a turn: it carries the history of each conversation, answers
read_history from all conversations of the user, keeps follows and records which follows a turn checked. The
conversations live in memory only; follows and request records go to the snapshot database.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent import memory, run_turn
from agent.config import DEFAULT_ZONE, using_clock, using_zone
from agent.llm import coerce_to_text
from agent.types import Answer
from app.chat_service import model_history_item, user_history_item
from common import prompt_text
from common.db import db_cursor
from eval.cases import Ask, Case, Follow
from eval.parallel import run_all
from eval.records import DEGRADED_WARNINGS, FollowRecord, TurnRecord, append_jsonl, read_jsonl
from eval.snapshot import Snapshot

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TURNS_FILE = "turns.jsonl"
SEARCH_TOOLS = ("search_news", "browse_news")
_HISTORY_ONLY_KEYS = ("id", "thread_id", "created_at")


@dataclass(frozen=True)
class TraceRows:
    run: dict  # the agent_runs row: status, error_code, latency_ms, token_usage, warnings, output
    spans: list[dict]  # the agent_trace_spans rows, ordered by start
    model_io: dict[str, dict]  # span_id -> {input_messages, output}


_NO_TRACE = TraceRows(run={}, spans=[], model_io={})


def build_turn_record(*, case: Case, rep: int, turn: int, ask: Ask, clock: datetime, follows: list[FollowRecord],
                      answer: Answer, trace: TraceRows, stories: dict[int, int]) -> TurnRecord:
    """`stories` maps the article ids of the retrieval pools to their story ids."""
    output = trace.run.get("output") or {}
    evidence = output.get("evidence") or []
    cited_rows = {row["cited"]: row for row in evidence if "cited" in row}
    sources = []
    for source in answer.sources:
        row = cited_rows.get(source.n, {})
        sources.append({"n": source.n, "url": source.url, "title": source.title, "publisher": source.source,
                        "published_at": source.published_at, "article_id": row.get("article_id"),
                        "story_id": row.get("story_id")})

    steps = [span for span in trace.spans if span["kind"] == "step"]
    step_of = {span["span_id"]: span["attributes"]["step"] for span in steps}
    calls = sorted(({"step": span["attributes"]["step"], "index": call["index"], "name": call["name"],
                     "args": call["args"], "disposition": call["disposition"], "reason": call.get("reason")}
                    for span in steps for call in (span["output"] or {}).get("calls", [])),
                   key=lambda call: (call["step"], call["index"]))
    # Only the step that ends the gathering carries a reply.
    gather_reply = next((span["output"]["reply"] for span in steps if "reply" in (span["output"] or {})), None)

    tool_spans = sorted((span for span in trace.spans if span["kind"] == "tool"),
                        key=lambda span: (step_of[span["parent_span_id"]], span["attributes"]["index"]))
    tools = [{"step": step_of[span["parent_span_id"]], "index": span["attributes"]["index"], "name": span["name"],
              "input": span["input"], "output": {k: v for k, v in (span["output"] or {}).items() if k != "text"},
              "ok": span["status"] == "ok"}
             for span in tool_spans]
    searches = [_search_record(span, step_of[span["parent_span_id"]], trace.spans, stories)
                for span in tool_spans if span["name"] in SEARCH_TOOLS]

    models: dict[str, list[str]] = {}
    final_span = None
    for span in trace.spans:
        if span["kind"] != "llm":
            continue
        if span["name"] == "final":
            final_span = span
        model = span["attributes"].get("response_model")
        if model and model not in models.get(span["name"], []):
            models.setdefault(span["name"], []).append(model)

    warnings = list(trace.run.get("warnings") or [])
    return {
        "case": case.id,
        "rep": rep,
        "turn": turn,
        "conv": ask.conv,
        "question": ask.text,
        "clock": clock.isoformat(),
        "follows": list(follows),
        "request_id": answer.request_id,
        "status": answer.status,
        "error_code": answer.error_code,
        "text": answer.text,
        "sources": sources,
        "followed_queries": list(answer.followed_queries),
        "calls": calls,
        "gather_reply": gather_reply,
        "tools": tools,
        "searches": searches,
        "route": output.get("route"),
        "citations": output.get("citations"),
        "evidence": evidence,
        "brief": None if final_span is None else _brief(trace.model_io.get(final_span["span_id"])),
        "warnings": warnings,
        "latency_ms": trace.run.get("latency_ms"),
        "token_usage": trace.run.get("token_usage"),
        "models": models,
        "degraded": bool(DEGRADED_WARNINGS.intersection(warnings)),
    }


def _search_record(tool: dict, step: int, spans: list[dict], stories: dict[int, int]) -> dict:
    children = [span for span in spans if span["parent_span_id"] == tool["span_id"]]
    retrieval = next((span for span in children if span["kind"] == "retrieval"), None)
    rerank = next((span for span in children if span["kind"] == "rerank"), None)
    pool = None
    if retrieval is not None:
        pool = [{"article_id": item["article_id"], "story_id": stories.get(item["article_id"]),
                 "text_score": item["text_score"], "semantic_score": item["semantic_score"],
                 "exact_score": item["exact_score"]}
                for item in (retrieval["output"] or {}).get("candidates", [])]
    reranked = None
    if rerank is not None and rerank["status"] == "ok":
        reranked = [item["article_id"] for item in rerank["output"]["ranked"]]
    return {"step": step, "index": tool["attributes"]["index"], "name": tool["name"], "args": tool["input"],
            "stories": [story["story_id"] for story in (tool["output"] or {}).get("stories", [])],
            "pool": pool, "reranked": reranked}


def _brief(io: dict | None) -> str | None:
    """The {brief} part of the writer's user message, located by the literal text of the final.user template."""
    if not io or not io.get("input_messages"):
        return None
    text = coerce_to_text(io["input_messages"][-1].get("content"))
    parts = prompt_text._PLACEHOLDER_RE.split(prompt_text.text("final.user"))
    # split() alternates literal text and placeholder names. The other placeholders are matched lazily, so text
    # in the brief that repeats a later literal of the template does not end the earlier placeholders there.
    pattern = "".join(re.escape(part) if i % 2 == 0 else "(?P<brief>.*)" if part == "brief" else ".*?"
                      for i, part in enumerate(parts))
    match = re.fullmatch(pattern, text, flags=re.DOTALL)
    return match.group("brief") if match else None


def fetch_trace(request_id: str) -> TraceRows | None:
    """The request record of a turn; None when it is missing or its final write did not happen."""
    with db_cursor() as (_, cur):
        cur.execute(
            """
            SELECT status, error_code, latency_ms, token_usage, warnings, output
            FROM public.agent_runs WHERE request_id = %s
            """,
            (request_id,),
        )
        row = cur.fetchone()
        if row is None or row[0] == "running":
            return None
        run = dict(zip(("status", "error_code", "latency_ms", "token_usage", "warnings", "output"), row))
        span_columns = ("span_id", "parent_span_id", "kind", "name", "status", "started_at_ms", "finished_at_ms",
                        "input", "output", "attributes", "warnings", "error_code")
        cur.execute(
            f"""
            SELECT {", ".join(span_columns)}
            FROM public.agent_trace_spans WHERE request_id = %s
            ORDER BY started_at_ms, span_id
            """,
            (request_id,),
        )
        spans = [dict(zip(span_columns, span)) for span in cur.fetchall()]
        cur.execute("SELECT span_id, input_messages, output FROM public.agent_model_io WHERE request_id = %s",
                    (request_id,))
        model_io = {span_id: {"input_messages": messages, "output": out} for span_id, messages, out in cur.fetchall()}
    return TraceRows(run=run, spans=spans, model_io=model_io)


def fetch_story_ids(article_ids: Iterable[int]) -> dict[int, int]:
    ids = list(article_ids)
    if not ids:
        return {}
    with db_cursor() as (_, cur):
        cur.execute("SELECT article_id, story_id FROM news.story_member WHERE article_id = ANY(%s)", (ids,))
        return {int(article_id): int(story_id) for article_id, story_id in cur.fetchall()}


def _pool_article_ids(trace: TraceRows) -> set[int]:
    return {item["article_id"] for span in trace.spans if span["kind"] == "retrieval"
            for item in (span["output"] or {}).get("candidates", [])}


def unit_done(records: Sequence[dict], asks: int) -> bool:
    """Whether the records of one repetition cover each of its asks and none of them failed or ran degraded."""
    return ({record["turn"] for record in records} == set(range(asks))
            and not any(record["status"] == "error" or record["degraded"] for record in records))


def run_cases(cases: Sequence[Case], *, snapshot: Snapshot, run_dir: Path, reps: int, workers: int = 4,
              only: Sequence[str] | None = None, models=None,
              fetch: Callable[[str], TraceRows | None] = fetch_trace,
              story_ids: Callable[[Iterable[int]], dict[int, int]] = fetch_story_ids) -> dict[str, int]:
    """Run each repetition of each case not yet done in run_dir; return how many turns ended in each status."""
    if only:
        cases = [case for case in cases if any(case.id.startswith(prefix) for prefix in only)]
    path = Path(run_dir) / TURNS_FILE
    existing = list(read_jsonl(path))
    by_unit: dict[tuple[str, int], list[dict]] = {}
    for record in existing:
        by_unit.setdefault((record["case"], record["rep"]), []).append(record)
    units = [(case, rep) for case in cases for rep in range(reps)
             if not unit_done(by_unit.get((case.id, rep), []), _asks(case))]
    rerun = {(case.id, rep) for case, rep in units}
    if any((record["case"], record["rep"]) in rerun for record in existing):
        _rewrite(path, [record for record in existing if (record["case"], record["rep"]) not in rerun])

    lock = threading.Lock()
    counts: Counter[str] = Counter()

    def write(record: TurnRecord, tools: Sequence[str], seconds: float) -> None:
        with lock:
            append_jsonl(path, record)
            counts[record["status"]] += 1
            print(f"{record['case']} rep={record['rep']} turn={record['turn']} {record['status']} "
                  f"tools=[{', '.join(tools)}] {seconds:.1f}s", flush=True)

    def run_unit(case: Case, rep: int) -> None:
        _run_unit(case, rep, snapshot=snapshot, models=models, fetch=fetch, story_ids=story_ids, write=write)

    path.parent.mkdir(parents=True, exist_ok=True)
    run_all([lambda case=case, rep=rep: run_unit(case, rep) for case, rep in units], workers)
    return dict(counts)


def _asks(case: Case) -> int:
    return sum(isinstance(step, Ask) for step in case.steps)


def _rewrite(path: Path, records: list[dict]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    for record in records:
        append_jsonl(temporary, record)
    temporary.touch()
    os.replace(temporary, path)


def _run_unit(case: Case, rep: int, *, snapshot: Snapshot, models, fetch, story_ids, write) -> None:
    user_key = f"eval:{uuid.uuid4().hex}"
    messages: list[dict] = []  # every conversation of the repetition, oldest first, as load_messages_for_token
    follows: list[FollowRecord] = []
    asks = [step for step in case.steps if isinstance(step, Ask)]
    turn = 0

    def reader() -> list[dict]:
        return copy.deepcopy(messages)

    try:
        for step in case.steps:
            if isinstance(step, Follow):
                with using_clock(snapshot.taken_at), using_zone(DEFAULT_ZONE):
                    follow = memory.add_follow(user_key, step.query)
                follows.append({"query": follow.query, "search_query": follow.search_query})
                continue
            clock = (snapshot.taken_at + step.clock).astimezone(DEFAULT_ZONE)
            thread_id = f"{user_key}:{step.conv}"
            history = [{key: value for key, value in message.items() if key not in _HISTORY_ONLY_KEYS}
                       for message in reader() if message["thread_id"] == thread_id]
            started = time.monotonic()
            answer = run_turn(step.text, history, channel="eval", thread_id=thread_id, user_key=user_key,
                              zone=DEFAULT_ZONE, now=clock, models=models, history_reader=reader)
            seconds = time.monotonic() - started
            # As the web entry: an error turn would reach later turns as a model message, a stopped one has no answer.
            if answer.status not in ("error", "stopped"):
                for item in (user_history_item(step.text), model_history_item(answer)):
                    messages.append({**item, "id": len(messages) + 1, "thread_id": thread_id, "created_at": clock})
            if answer.status == "answered":
                with using_clock(clock), using_zone(DEFAULT_ZONE):
                    memory.record_turn(user_key, answer)
            trace = fetch(answer.request_id)
            if trace is None:
                trace = _NO_TRACE
                answer = replace(answer, status="error", error_code="trace_missing")
            record = build_turn_record(case=case, rep=rep, turn=turn, ask=step, clock=clock, follows=follows,
                                       answer=answer, trace=trace, stories=story_ids(_pool_article_ids(trace)))
            write(record, answer.tool_calls, seconds)
            turn += 1
    except Exception as exc:  # noqa: BLE001
        # The repetition stops here; the turn that failed, or the ask after a failed follow, is recorded as an error.
        if turn < len(asks):
            ask = asks[turn]
            clock = (snapshot.taken_at + ask.clock).astimezone(DEFAULT_ZONE)
            answer = Answer(status="error", text="", error_code=f"harness_{type(exc).__name__.lower()}")
            record = build_turn_record(case=case, rep=rep, turn=turn, ask=ask, clock=clock, follows=follows,
                                       answer=answer, trace=_NO_TRACE, stories={})
            write(record, (), 0.0)
        print(f"{case.id} rep={rep} stopped: {type(exc).__name__}: {exc}", flush=True)


def write_run_meta(run_dir: Path, *, suite: str, snapshot: Snapshot, reps: int, workers: int,
                   defect: str | None) -> None:
    """Write run.json with the conditions of the run, unless a resumed run already wrote it."""
    path = Path(run_dir) / "run.json"
    if path.exists():
        return
    meta = {
        "suite": suite,
        **code_state(),
        "snapshot": snapshot.name,
        "taken_at": snapshot.taken_at.isoformat(),
        "timezone": DEFAULT_ZONE.key,
        "config_sha256": config_hashes(),
        "reps": reps,
        "workers": workers,
        "defect": defect,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def config_hashes() -> dict[str, str]:
    """The SHA-256 of the model settings and of each prompt file, to tell later which models and prompts a run used."""
    configs = [PROJECT_ROOT / "config" / "models.toml", *sorted((PROJECT_ROOT / "config" / "prompts").glob("*.toml"))]
    return {file.relative_to(PROJECT_ROOT).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
            for file in configs}


def code_state() -> dict[str, Any]:
    """The commit a run started from and whether the working tree had changes; None where git gives no answer."""
    status = _git("status", "--porcelain")
    return {"commit": _git("rev-parse", "HEAD"), "dirty": None if status is None else bool(status)}


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip()


def load_behavior() -> list[Case]:
    from eval.behavior.scenarios import SCENARIOS

    return list(SCENARIOS)


def load_benchmark(path: Path) -> tuple[list[Case], dict[str, dict[str, Any]]]:
    """The benchmark questions as single-ask cases grouped by category, and the questions by id."""
    questions = {question["id"]: question for question in read_jsonl(Path(path))}
    cases = [Case(id=qid, group=question["category"], steps=(Ask(question["question"]),))
             for qid, question in questions.items()]
    return cases, questions
