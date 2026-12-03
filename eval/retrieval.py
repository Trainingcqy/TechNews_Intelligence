"""Retrieval evaluation: reference searches under the snapshot clock, and recall from the records of both places.

A reference search runs agent.tools.search.run_search_news, the function the search_news tool executes. The fused
candidates, the reranked order and whether the query embedding arrived are read by wrapping three names of
agent.retrieval.search for the duration of one search, so the product code carries no switch for the evaluation.
"""

from __future__ import annotations

import math
import os
import time
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import agent.retrieval.search as retrieval_search
import agent.tools.search as tool_search
from agent.config import DEFAULT_ZONE, using_clock, using_zone
from agent.retrieval.hybrid import candidate_from_row
from agent.retrieval.rerank import DEFAULT_RERANK_MODE_ENV, RERANK_MODE_NONE
from agent.tools.registry import SearchNewsArgs
from eval.records import PoolItem, RetrievalRecord, SearchRecord, TurnRecord, append_jsonl, read_jsonl
from eval.snapshot import Snapshot
from eval.stats import Metric

CONFIGS = ("product", "no_rerank", "no_semantic")
SEARCH_LIMIT = 20
RECORDED_ARGS = ("query", "sort", "days", "start_date", "end_date")

GAINS = {"subject": 2, "mention": 1}
CHANNELS = (("lexical", "text_score"), ("semantic", "semantic_score"), ("exact", "exact_score"))
MISS_STAGES = ("no_search", "not_in_pool", "cut_by_rerank", "beyond_limit")
ATTRIBUTION_KEYS = ("both", "reference_only", "agent_only", "neither")
SKIPPED_STATUSES = frozenset({"error", "stopped"})

Question = Mapping[str, Any]


# --- reference searches ---


@dataclass
class _Capture:
    rows: list[tuple] = field(default_factory=list)
    embedded: bool | None = None  # None when the embedding was not requested
    rerank_input: int = 0
    reranked: list[dict[str, Any]] | None = None


@contextmanager
def _capturing() -> Iterator[_Capture]:
    capture = _Capture()
    fetch, rerank, embed = (retrieval_search.fetch_hybrid_rows, retrieval_search.rerank_candidates,
                            retrieval_search._get_query_embedding)

    def fetch_rows(*args, **kwargs):
        rows = fetch(*args, **kwargs)
        capture.rows = list(rows)
        return rows

    def rerank_rows(query, candidates, *args, **kwargs):
        result = rerank(query, candidates, *args, **kwargs)
        capture.rerank_input = len(candidates)
        capture.reranked = list(result)
        return result

    def embed_query(*args, **kwargs):
        vec = embed(*args, **kwargs)
        capture.embedded = vec is not None
        return vec

    retrieval_search.fetch_hybrid_rows = fetch_rows
    retrieval_search.rerank_candidates = rerank_rows
    retrieval_search._get_query_embedding = embed_query
    try:
        yield capture
    finally:
        retrieval_search.fetch_hybrid_rows = fetch
        retrieval_search.rerank_candidates = rerank
        retrieval_search._get_query_embedding = embed


@contextmanager
def _configured(config: str) -> Iterator[None]:
    if config == "no_rerank":
        saved = os.environ.get(DEFAULT_RERANK_MODE_ENV)
        os.environ[DEFAULT_RERANK_MODE_ENV] = RERANK_MODE_NONE
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop(DEFAULT_RERANK_MODE_ENV, None)
            else:
                os.environ[DEFAULT_RERANK_MODE_ENV] = saved
    elif config == "no_semantic":
        # The embedding fails as when Jina's endpoint is down; _capturing wraps this replacement per search.
        embed = retrieval_search._get_query_embedding
        retrieval_search._get_query_embedding = lambda query: None
        try:
            yield
        finally:
            retrieval_search._get_query_embedding = embed
    else:
        yield


def _pool(rows: list[tuple]) -> list[PoolItem]:
    pool = []
    for row in rows:
        candidate = candidate_from_row(row)
        pool.append(PoolItem(
            article_id=candidate["article"].article_id, story_id=candidate["article"].story_id,
            text_score=candidate["text_score"], semantic_score=candidate["semantic_score"],
            exact_score=candidate["exact_score"],
        ))
    return pool


def _reranked(capture: _Capture) -> list[int] | None:
    # Without a score on every item the reranker did not run (one candidate or fewer) or failed.
    if not capture.reranked or not all("rerank_score" in item for item in capture.reranked):
        return None
    return [item["article"].article_id for item in capture.reranked]


def _failure(config: str, capture: _Capture) -> str | None:
    if config != "no_semantic" and not capture.embedded:
        return "embedding_failed"
    if config != "no_rerank" and capture.rerank_input > 1 and _reranked(capture) is None:
        return "rerank_failed"
    return None


def run_reference_searches(questions: Mapping[str, Question], *, snapshot: Snapshot, out_path: Path,
                           config: str = "product", only: Sequence[str] | str | None = None) -> dict[str, int]:
    """`only` is one id prefix or several."""
    if config not in CONFIGS:
        raise ValueError(f"unknown config {config!r}, expected one of {', '.join(CONFIGS)}")
    done = {(r["qid"], r["config"]) for r in read_jsonl(out_path) if r["error"] is None}
    counts = {"ok": 0, "failed": 0}
    prefixes = (only,) if isinstance(only, str) else tuple(only or ())
    with _configured(config):
        for qid, question in questions.items():
            search = question.get("search")
            if not search or (prefixes and not qid.startswith(prefixes)) or (qid, config) in done:
                continue
            args = SearchNewsArgs(**search, limit=SEARCH_LIMIT)
            stories: list[int] = []
            started = time.perf_counter()
            with _capturing() as capture:
                try:
                    with using_zone(DEFAULT_ZONE), using_clock(snapshot.taken_at):
                        result = tool_search.run_search_news(args)
                    stories = [hit.stats.story_id for hit in result.hits]
                    error = _failure(config, capture)
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
            latency_ms = round((time.perf_counter() - started) * 1000)
            record = RetrievalRecord(
                qid=qid, config=config, args=args.model_dump(mode="json", include=set(RECORDED_ARGS)),
                stories=stories, pool=_pool(capture.rows), reranked=_reranked(capture),
                latency_ms=latency_ms, error=error,
            )
            append_jsonl(out_path, dict(record))
            counts["failed" if error else "ok"] += 1
            print(f"{qid}  pool={len(record['pool'])}  stories={len(stories)}  {latency_ms}ms  {error or ''}".rstrip())
    return counts


# --- shared helpers ---


def _groups(question: Question | None) -> list[set[int]]:
    return [set(group) for group in (question or {}).get("groups") or []]


def _found(groups: list[set[int]], story_ids: Iterable[int | None]) -> list[bool]:
    seen = set(story_ids)
    return [bool(group & seen) for group in groups]


def _reranked_stories(item: RetrievalRecord | SearchRecord) -> list[int | None]:
    pool = item["pool"] or []
    if item["reranked"] is None:
        return [p["story_id"] for p in pool]
    story_of = {p["article_id"]: p["story_id"] for p in pool}
    return [story_of.get(article_id) for article_id in item["reranked"]]


# --- fixed queries ---


def fixed_query_metrics(records: Sequence[RetrievalRecord], questions: Mapping[str, Question]) -> dict[str, Metric]:
    names = ("pool_recall", "rerank_recall", "recall@8", "recall@20", "mrr", "precision@8", "ndcg@8")
    metrics: dict[str, dict[str, list[tuple[float, float]]]] = {name: {} for name in names}

    def add(name: str, qid: str, numerator: float, denominator: float) -> None:
        metrics[name].setdefault(qid, []).append((numerator, denominator))

    for record in records:
        qid = record["qid"]
        question = questions.get(qid)
        if question is None:
            continue
        groups = _groups(question)
        category = question["category"]
        stories = record["stories"]
        if groups:
            add("pool_recall", qid, sum(_found(groups, (p["story_id"] for p in record["pool"]))), len(groups))
            add("rerank_recall", qid, sum(_found(groups, _reranked_stories(record))), len(groups))
            add("recall@20", qid, sum(_found(groups, stories[:20])), len(groups))
            if category in ("fact", "entity"):
                add("recall@8", qid, sum(_found(groups, stories[:8])), len(groups))
            if category == "fact":
                gold = set().union(*groups)
                rank = next((i for i, story_id in enumerate(stories[:20], 1) if story_id in gold), None)
                add("mrr", qid, 1 / rank if rank else 0.0, 1)
        # An entity question without gold groups is still scored by its labels.
        if category == "entity":
            labels = question.get("labels") or {}
            top = stories[:8]
            if top:
                add("precision@8", qid, sum(labels.get(str(s)) == "subject" for s in top), len(top))
            ideal = sorted((GAINS.get(label, 0) for label in labels.values()), reverse=True)[:8]
            idcg = sum(gain / math.log2(i + 1) for i, gain in enumerate(ideal, 1))
            if idcg > 0:
                dcg = sum(GAINS.get(labels.get(str(s)), 0) / math.log2(i + 1) for i, s in enumerate(top, 1))
                add("ndcg@8", qid, dcg / idcg, 1)
    return metrics


def channel_breakdown(records: Sequence[RetrievalRecord], questions: Mapping[str, Question]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for record in records:
        for group in _groups(questions.get(record["qid"])):
            first = next((p for p in record["pool"] if p["story_id"] in group), None)
            if first is not None:
                counts["+".join(name for name, key in CHANNELS if first[key] > 0) or "none"] += 1
    return dict(counts)


def unjudged_at_8(records: Sequence[RetrievalRecord], questions: Mapping[str, Question]) -> int:
    total = 0
    for record in records:
        question = questions.get(record["qid"])
        if question and question["category"] == "entity":
            labels = question.get("labels") or {}
            total += sum(str(story_id) not in labels for story_id in record["stories"][:8])
    return total


# --- searches while answering ---


def _runs(turns: Sequence[TurnRecord], questions: Mapping[str, Question]
          ) -> Iterator[tuple[TurnRecord, list[set[int]], list[SearchRecord]]]:
    for turn in turns:
        groups = _groups(questions.get(turn["case"]))
        if not groups or turn["status"] in SKIPPED_STATUSES or turn["degraded"]:
            continue
        yield turn, groups, query_searches(turn)


def query_searches(turn: TurnRecord) -> list[SearchRecord]:
    """The search_news calls of a turn in the order they were made."""
    return sorted((s for s in turn["searches"] if s["name"] == "search_news"), key=lambda s: (s["step"], s["index"]))


def miss_stage(group: set[int], searches: Sequence[SearchRecord]) -> str:
    """The furthest stage a gold group reached in the searches that did not return it."""
    if not searches:
        return "no_search"
    if any(group & set(_reranked_stories(s)) for s in searches):
        return "beyond_limit"
    if any(group & {p["story_id"] for p in s["pool"] or []} for s in searches):
        return "cut_by_rerank"
    return "not_in_pool"


def _returned(searches: list[SearchRecord]) -> set[int]:
    return {story_id for s in searches for story_id in s["stories"]}


def in_agent_metrics(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> dict[str, Metric]:
    recall: dict[str, list[tuple[float, float]]] = {}
    for turn, groups, searches in _runs(turns, questions):
        recall.setdefault(turn["case"], []).append((sum(_found(groups, _returned(searches))), len(groups)))
    return {"e2e_recall": recall}


def first_hit_ranks(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> list[int]:
    ranks = []
    for _, groups, searches in _runs(turns, questions):
        for group in groups:
            for search in searches:
                rank = next((i for i, story_id in enumerate(search["stories"], 1) if story_id in group), None)
                if rank is not None:
                    ranks.append(rank)
                    break
    return ranks


def search_counts(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> list[int]:
    return [len(searches) for _, _, searches in _runs(turns, questions)]


def miss_categories(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> dict[str, int]:
    counts = dict.fromkeys(MISS_STAGES, 0)
    for _, groups, searches in _runs(turns, questions):
        returned = _returned(searches)
        for group in groups:
            if not group & returned:
                counts[miss_stage(group, searches)] += 1
    return counts


# --- both places ---


def attribution(records: Sequence[RetrievalRecord], turns: Sequence[TurnRecord],
                questions: Mapping[str, Question]) -> dict[str, int]:
    # A time-sorted search is cut to its limit before it is sorted, so its first 8 are not the result of limit=8:
    # an event question counts the whole list, as recall@20 does.
    reference = {
        r["qid"]: set(r["stories"] if (questions.get(r["qid"]) or {}).get("category") == "event" else r["stories"][:8])
        for r in records if r["config"] == "product" and r["error"] is None
    }
    counts = dict.fromkeys(ATTRIBUTION_KEYS, 0)
    for turn, groups, searches in _runs(turns, questions):
        top = reference.get(turn["case"])
        if top is None:
            continue
        returned = _returned(searches)
        for group in groups:
            by_reference, by_agent = bool(group & top), bool(group & returned)
            key = ("both" if by_agent else "reference_only") if by_reference else (
                "agent_only" if by_agent else "neither")
            counts[key] += 1
    return counts
