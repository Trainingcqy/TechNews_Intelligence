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
from agent.retrieval.rerank import RERANK_MODE_ENV_VAR, RERANK_MODE_NONE
from agent.tools.types import SearchNewsArgs
from eval.records import ABORTED_STATUSES, PoolItem, RetrievalRecord, SearchRecord, TurnRecord, append_jsonl, read_jsonl
from eval.snapshot import Snapshot
from eval.stats import Metric

CONFIGS = ("product", "no_rerank", "no_semantic", "raw_question")
SEARCH_LIMIT = 20
RECORDED_ARGS = ("query", "sort", "days", "start_date", "end_date")

GAINS = {"subject": 2, "mention": 1}
CHANNELS = (("lexical", "text_score"), ("semantic", "semantic_score"), ("exact", "exact_score"))
MISS_STAGES = ("no_search", "not_in_pool", "cut_by_rerank", "beyond_limit")
ATTRIBUTION_KEYS = ("both", "reference_only", "agent_only", "neither")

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
                            retrieval_search.get_query_embedding)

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
    retrieval_search.get_query_embedding = embed_query
    try:
        yield capture
    finally:
        retrieval_search.fetch_hybrid_rows = fetch
        retrieval_search.rerank_candidates = rerank
        retrieval_search.get_query_embedding = embed


@contextmanager
def _configured(config: str) -> Iterator[None]:
    if config == "no_rerank":
        saved = os.environ.get(RERANK_MODE_ENV_VAR)
        os.environ[RERANK_MODE_ENV_VAR] = RERANK_MODE_NONE
        try:
            yield
        finally:
            if saved is None:
                os.environ.pop(RERANK_MODE_ENV_VAR, None)
            else:
                os.environ[RERANK_MODE_ENV_VAR] = saved
    elif config == "no_semantic":
        # The embedding fails as when Jina's endpoint is down; _capturing wraps this replacement per search.
        embed = retrieval_search.get_query_embedding
        retrieval_search.get_query_embedding = lambda query: None
        try:
            yield
        finally:
            retrieval_search.get_query_embedding = embed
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


def _questions_to_search(questions: Mapping[str, Question], config: str, prefixes: tuple[str, ...],
                         done: set[tuple[str, str]]) -> Iterator[tuple[str, Question]]:
    """The questions with a reference search, among those the prefixes select, without a successful record under the
    config."""
    for qid, question in questions.items():
        is_selected = not prefixes or qid.startswith(prefixes)
        if question.get("search") and is_selected and (qid, config) not in done:
            yield qid, question


def _search_args(question: Question, config: str) -> dict[str, Any]:
    if config == "raw_question":
        # The question as the user asked it stands in for the query written for it.
        return {**question["search"], "query": question["question"]}
    return question["search"]


def _reference_search(qid: str, question: Question, config: str, snapshot: Snapshot) -> RetrievalRecord:
    args = SearchNewsArgs(**_search_args(question, config), limit=SEARCH_LIMIT)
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
    return RetrievalRecord(
        qid=qid, config=config, args=args.model_dump(mode="json", include=set(RECORDED_ARGS)),
        stories=stories, pool=_pool(capture.rows), reranked=_reranked(capture),
        latency_ms=latency_ms, error=error,
    )


def run_reference_searches(questions: Mapping[str, Question], *, snapshot: Snapshot, out_path: Path,
                           config: str = "product", only: Sequence[str] | str | None = None) -> dict[str, int]:
    """`only` is one id prefix or several."""
    if config not in CONFIGS:
        raise ValueError(f"unknown config {config!r}, expected one of {', '.join(CONFIGS)}")
    done = {(r["qid"], r["config"]) for r in read_jsonl(out_path) if r["error"] is None}
    counts = {"ok": 0, "failed": 0}
    prefixes = (only,) if isinstance(only, str) else tuple(only or ())
    with _configured(config):
        for qid, question in _questions_to_search(questions, config, prefixes, done):
            record = _reference_search(qid, question, config, snapshot)
            append_jsonl(out_path, dict(record))
            counts["failed" if record["error"] else "ok"] += 1
            print(f"{qid}  pool={len(record['pool'])}  stories={len(record['stories'])}  {record['latency_ms']}ms  "
                  f"{record['error'] or ''}".rstrip())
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


def _rank(story_ids: Iterable[int | None], gold: set[int]) -> int | None:
    """The rank, from 1, of the first story in `gold`."""
    return next((rank for rank, story_id in enumerate(story_ids, 1) if story_id in gold), None)


# --- fixed queries ---


def _dcg(gains: Iterable[float]) -> float:
    return sum(gain / math.log2(rank + 1) for rank, gain in enumerate(gains, 1))


def _group_values(record: RetrievalRecord, question: Question) -> list[tuple[str, float, float]]:
    """Recall of the gold groups at each stage and, for a fact question, the reciprocal rank of its gold stories."""
    groups = _groups(question)
    if not groups:
        return []
    stories = record["stories"]
    values = [("pool_recall", sum(_found(groups, (p["story_id"] for p in record["pool"]))), len(groups)),
              ("rerank_recall", sum(_found(groups, _reranked_stories(record))), len(groups)),
              ("recall@20", sum(_found(groups, stories[:20])), len(groups)),
              ("recall@8", sum(_found(groups, stories[:8])), len(groups))]
    if question["category"] == "fact":
        rank = _rank(stories[:20], set().union(*groups))
        values.append(("mrr", 1 / rank if rank else 0.0, 1))
    return values


def _label_values(record: RetrievalRecord, question: Question) -> list[tuple[str, float, float]]:
    """Precision@8 and nDCG@8 of an entity question by its labels; one without gold groups is still scored by them."""
    if question["category"] != "entity":
        return []
    labels = question.get("labels") or {}
    top = record["stories"][:8]
    values = []
    if top:
        values.append(("precision@8", sum(labels.get(str(s)) == "subject" for s in top), len(top)))
    ideal_dcg = _dcg(sorted((GAINS.get(label, 0) for label in labels.values()), reverse=True)[:8])
    if ideal_dcg > 0:
        values.append(("ndcg@8", _dcg(GAINS.get(labels.get(str(s)), 0) for s in top) / ideal_dcg, 1))
    return values


def fixed_query_metrics(records: Sequence[RetrievalRecord], questions: Mapping[str, Question]) -> dict[str, Metric]:
    names = ("pool_recall", "rerank_recall", "recall@8", "recall@20", "mrr", "precision@8", "ndcg@8")
    metrics: dict[str, dict[str, list[tuple[float, float]]]] = {name: {} for name in names}
    for record in records:
        question = questions.get(record["qid"])
        if question is None:
            continue
        for name, numerator, denominator in [*_group_values(record, question), *_label_values(record, question)]:
            metrics[name].setdefault(record["qid"], []).append((numerator, denominator))
    return metrics


def _channel_combination(item: PoolItem) -> str:
    """The channels that scored the item above 0, joined by +; none when no channel did."""
    return "+".join(name for name, key in CHANNELS if item[key] > 0) or "none"


def channel_breakdown(records: Sequence[RetrievalRecord], questions: Mapping[str, Question]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for record in records:
        for group in _groups(questions.get(record["qid"])):
            first = next((item for item in record["pool"] if item["story_id"] in group), None)
            if first is not None:
                counts[_channel_combination(first)] += 1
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
        if not groups or turn["status"] in ABORTED_STATUSES or turn["degraded"]:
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


def _first_hit_rank(group: set[int], searches: Sequence[SearchRecord]) -> int | None:
    """The rank of the group in the earliest search that returned it."""
    ranks = (_rank(search["stories"], group) for search in searches)
    return next((rank for rank in ranks if rank is not None), None)


def first_hit_ranks(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> list[int]:
    ranks = (_first_hit_rank(group, searches) for _, groups, searches in _runs(turns, questions) for group in groups)
    return [rank for rank in ranks if rank is not None]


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


def _reference_tops(records: Sequence[RetrievalRecord]) -> dict[str, set[int]]:
    """The top 8 stories of the successful product search of each question."""
    return {r["qid"]: set(r["stories"][:8]) for r in records if r["config"] == "product" and r["error"] is None}


def _attribution_key(reference_hit: bool, agent_hit: bool) -> str:
    if reference_hit and agent_hit:
        return "both"
    if reference_hit:
        return "reference_only"
    if agent_hit:
        return "agent_only"
    return "neither"


def attribution(records: Sequence[RetrievalRecord], turns: Sequence[TurnRecord],
                questions: Mapping[str, Question]) -> dict[str, int]:
    top_by_qid = _reference_tops(records)
    counts = dict.fromkeys(ATTRIBUTION_KEYS, 0)
    for turn, groups, searches in _runs(turns, questions):
        top = top_by_qid.get(turn["case"])
        if top is None:
            continue
        returned = _returned(searches)
        for group in groups:
            counts[_attribution_key(bool(group & top), bool(group & returned))] += 1
    return counts
