"""The records of an evaluation run, one JSON object per line in eval/runs/<run>/.

Checks, metrics and the judge read these records and nothing else, so a number can be recomputed without running a
model again. The harness writes turns.jsonl, the retrieval command retrieval.jsonl, the judge judgments.jsonl, the
calibrate command calibration.jsonl.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any, TypedDict

RUN_FILE = "run.json"
TURNS_FILE = "turns.jsonl"
RETRIEVAL_FILE = "retrieval.jsonl"
JUDGMENTS_FILE = "judgments.jsonl"

# Warnings of a turn whose retrieval ran without a channel or without the reranker because Jina failed.
DEGRADED_WARNINGS = frozenset({"semantic_skipped", "rerank_fallback"})
# Statuses of a turn that ended without an answer: it failed or was stopped.
ABORTED_STATUSES = frozenset({"error", "stopped"})


class SourceRecord(TypedDict):
    n: int
    url: str
    title: str
    publisher: str
    published_at: str  # YYYY-MM-DD in the zone of the run
    article_id: int | None  # of the evidence row cited as n; None when no row carries n
    story_id: int | None


class CallRecord(TypedDict):
    """A tool call the gather model proposed, as its step recorded it."""

    step: int  # 1-based
    index: int  # position among the calls of the step
    name: str
    args: dict[str, Any]  # as the model wrote them
    disposition: str  # executed | rejected | reply | skipped | dropped
    reason: str | None  # of a rejection: call_limit, unknown_tool, duplicate, invalid_args, read_quota


class ToolRecord(TypedDict):
    """An executed tool call: the tool span without the text returned to the model."""

    step: int
    index: int
    name: str
    input: dict[str, Any]  # the validated arguments
    output: dict[str, Any]
    ok: bool


class PoolItem(TypedDict):
    article_id: int
    story_id: int | None
    text_score: float  # above 0 when the lexical channel found the article
    semantic_score: float  # above 0 when the semantic channel found it
    exact_score: float  # above 0 when the exact channel found it


class SearchRecord(TypedDict):
    """A search_news or browse_news call with the stages of its retrieval."""

    step: int
    index: int
    name: str  # search_news | browse_news
    args: dict[str, Any]
    stories: list[int]  # story ids returned, in order
    pool: list[PoolItem] | None  # the fused candidates, in order; None without a query
    reranked: list[int] | None  # article ids the reranker kept, in order; None when it did not run or failed


class FollowRecord(TypedDict):
    query: str
    search_query: str | None


class TurnRecord(TypedDict):
    case: str
    rep: int  # 0-based
    turn: int  # index of the ask among the asks of the case, 0-based
    conv: str  # the conversation of the ask within the case
    question: str
    clock: str  # the time the turn ran at, ISO 8601
    follows: list[FollowRecord]  # the follows of this repetition when the turn ran
    request_id: str
    status: str  # agent.types.AnswerStatus
    error_code: str | None
    text: str
    sources: list[SourceRecord]
    followed_queries: list[str]
    calls: list[CallRecord]
    gather_reply: str | None  # the text that ended the gathering: DONE, a direct reply or a reply_to_user text
    tools: list[ToolRecord]
    searches: list[SearchRecord]
    route: dict[str, Any] | None  # agent_runs.output.route
    citations: dict[str, Any] | None  # agent_runs.output.citations
    evidence: list[dict[str, Any]]  # agent_runs.output.evidence
    brief: str | None  # the reports as the writer received them; None when no answer was written from reports
    warnings: list[str]
    latency_ms: int | None
    token_usage: dict[str, Any] | None
    models: dict[str, list[str]]  # the models that answered, by role
    degraded: bool  # a DEGRADED_WARNINGS code among the warnings


class RetrievalRecord(TypedDict):
    """One reference search run directly through search_stories."""

    qid: str  # the benchmark question the search belongs to
    config: str  # product | no_rerank | no_semantic | raw_question
    args: dict[str, Any]  # query, sort, days, start_date, end_date
    stories: list[int]
    pool: list[PoolItem]
    reranked: list[int] | None
    latency_ms: int
    error: str | None  # set when the embedding, the reranker or the call failed; the record is then left out of
    # the metrics


def rubric_key(check_name: str) -> str:
    """The key of the judgment of a rubric check."""
    return f"rubric:{check_name}"


class Judgment(TypedDict):
    kind: str  # support | facts | rubric
    case: str
    rep: int
    turn: int
    request_id: str  # of the turn judged: a rerun turn has a new one, so its old judgments no longer apply
    key: str  # support, recheck (the second round of support), facts, or rubric:<check name>
    input: dict[str, Any]
    output: dict[str, Any] | None  # the judge's structured output; None when the call failed
    model: str
    latency_ms: int
    cost_usd: float | None
    error: str | None


class CalibrationJudgment(TypedDict):
    kind: str  # number | citation (the perturbations) | repeat
    case: str
    rep: int
    turn: int
    request_id: str
    key: str  # <kind>:<statement index> for a perturbation; support or recheck for a repeat
    input: dict[str, Any]  # a perturbation: the original text, the changed text, the evidence ids it now cites
    output: dict[str, Any] | None
    model: str
    latency_ms: int
    cost_usd: float | None
    error: str | None


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as lines:
        for line in lines:
            if line.strip():
                yield json.loads(line)


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def is_selected(item_id: str, prefixes: Sequence[str] | None) -> bool:
    """Whether --only selects the id: it starts with one of the prefixes, or no prefixes were given."""
    return prefixes is None or any(item_id.startswith(prefix) for prefix in prefixes)


def current_judgments(judgments: Iterator[dict[str, Any]], turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The judgments of the turns given: those of turns that were rerun since are left out, as are failed ones that a
    later judgment of the same turn and key replaced."""
    request_ids = {turn["request_id"] for turn in turns}
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for judgment in judgments:
        key = (judgment["request_id"], judgment["key"])
        if judgment["request_id"] in request_ids and (judgment["error"] is None or key not in latest):
            latest[key] = judgment
    return list(latest.values())
