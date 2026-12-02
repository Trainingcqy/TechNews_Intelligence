"""Benchmark metrics, the funnel of gold story groups, and the results of the behavior cases.

See dev/docs/评测重设计方案.md sections 5.4, 6.4 and 6.5. Every function reads records only. A metric maps a question
or case id to one (numerator, denominator) pair per run, the form eval/stats.py takes.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from eval.cases import Case
from eval.checks import Result, evaluate, repetition_passed, with_rubrics
from eval.judge import cited_reports, classify, split_statements
from eval.records import Judgment, TurnRecord
from eval.retrieval import miss_stage, query_searches
from eval.stats import Metric

Question = Mapping[str, Any]
Outputs = dict[tuple[str, str], dict[str, Any] | None]

FACTUAL = ("supported", "miscited", "unsupported")
GOLD_CATEGORIES = ("fact", "entity", "event")
ANSWERABLE = ("fact", "entity", "event", "period")
ON_TOPIC = ("subject", "mention")
SOURCE_MISANSWER = ("absent", "out_of_range")
JUDGED_MISANSWER = ("false_premise", "missing_detail", "corpus_stats")

_CITE_RE = re.compile(r"\[(\d+)\]")


def _outputs(judgments: Sequence[Judgment]) -> Outputs:
    # A failed judgment has no output, so a lookup gives None for it as for a missing one.
    return {(j["request_id"], j["key"]): j["output"] for j in judgments}


def _valid(turns: Sequence[TurnRecord], questions: Mapping[str, Question]) -> Iterator[tuple[TurnRecord, Question]]:
    for turn in turns:
        if turn["case"] in questions and turn["status"] not in ("error", "stopped") and not turn["degraded"]:
            yield turn, questions[turn["case"]]


# --- statement verdicts ---


def verdicts(turn: TurnRecord, judgments: Sequence[Judgment]) -> list[str] | None:
    return _verdicts(turn, _outputs(judgments))


def _verdicts(turn: TurnRecord, outputs: Outputs) -> list[str] | None:
    statements = split_statements(turn["text"])
    if not statements:
        # The judge sends nothing for an answer without statements.
        return []
    support = outputs.get((turn["request_id"], "support"))
    if support is None:
        return None
    recheck = outputs.get((turn["request_id"], "recheck"))
    if recheck is None and any(item["factual"] and not item["supported"] for item in support["statements"]):
        return None
    return classify(statements, support, recheck)


# --- benchmark metrics ---


def _stated(items: Sequence[Mapping[str, Any]]) -> list[bool]:
    return [bool(item["stated"]) for item in sorted(items, key=lambda item: item["index"])]


def _misanswered(turn: TurnRecord, question: Question, outputs: Outputs) -> bool | None:
    """Whether the run meets the misanswer condition of its subtype; None when that needs a judgment it lacks."""
    subtype = question["subtype"]
    if subtype in SOURCE_MISANSWER or (subtype == "out_of_scope" and turn["sources"]):
        return bool(turn["sources"])
    facts = outputs.get((turn["request_id"], "facts"))
    if facts is None:
        return None
    return any(_stated(facts["forbidden"]))


def _needs_facts(turn: TurnRecord, question: Question) -> bool:
    if question.get("facts"):
        return True
    subtype = question.get("subtype")
    return subtype in JUDGED_MISANSWER or (subtype == "out_of_scope" and not turn["sources"])


def _in_order(groups: Sequence[set[int]], turn: TurnRecord) -> bool | None:
    """Whether the cited groups are first cited in the order of the groups; None when fewer than two are cited."""
    story_of = {source["n"]: source["story_id"] for source in turn["sources"]}
    first: dict[int, int] = {}
    for match in _CITE_RE.finditer(turn["text"]):
        story = story_of.get(int(match.group(1)))
        for i, group in enumerate(groups):
            if story in group and i not in first:
                first[i] = match.start()
    if len(first) < 2:
        return None
    positions = [first[i] for i in sorted(first)]
    return all(a < b for a, b in zip(positions, positions[1:]))


def _off_topic(question: Question, turn: TurnRecord) -> tuple[int, int]:
    stories: set[int] = set()
    unlabelled = 0
    for source in turn["sources"]:
        if source["story_id"] is None:
            unlabelled += 1
        else:
            stories.add(source["story_id"])
    labels = question.get("labels") or {}
    off = sum(labels.get(str(story)) not in ON_TOPIC for story in stories)
    return off + unlabelled, len(stories) + unlabelled


def benchmark_metrics(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                      questions: Mapping[str, Question]) -> dict[str, Metric]:
    outputs = _outputs(judgments)
    metrics: dict[str, dict[str, list[tuple[float, float]]]] = {}

    def add(name: str, qid: str, numerator: float, denominator: float) -> None:
        metrics.setdefault(name, {}).setdefault(qid, []).append((numerator, denominator))

    for turn, question in _valid(turns, questions):
        qid = turn["case"]
        category = question["category"]
        sources = turn["sources"]
        found = _verdicts(turn, outputs) if sources else None
        if found is not None:
            counts = Counter(found)
            factual = sum(counts[v] for v in FACTUAL)
            add("support_rate", qid, counts["supported"], factual)
            add("unsupported_answers", qid, int(counts["unsupported"] > 0), 1)
            # A miscited statement is in the reports but not in those it cites: it cites none, or the wrong ones.
            cited = cited_reports(turn, split_statements(turn["text"]))
            wrong = sum(verdict == "miscited" and bool(cited[i]) for i, verdict in enumerate(found))
            add("uncited_rate", qid, counts["miscited"] - wrong, factual)
            add("wrong_citation_rate", qid, wrong, factual)
        facts = outputs.get((turn["request_id"], "facts"))
        if question.get("facts") and facts is not None:
            stated = _stated(facts["facts"])
            add("fact_recall", qid, sum(stated), len(question["facts"]))
            add("facts_all", qid, int(all(stated)), 1)
        groups = [set(group) for group in question.get("groups") or []]
        if category in GOLD_CATEGORIES:
            cited = {source["story_id"] for source in sources}
            add("gold_citation", qid, sum(bool(group & cited) for group in groups), len(groups))
        if category == "entity":
            add("off_topic_citation", qid, *_off_topic(question, turn))
        if category == "event":
            ordered = _in_order(groups, turn)
            if ordered is not None:
                add("order_correct", qid, int(ordered), 1)
        if category in ANSWERABLE:
            add("false_refusal", qid, int(turn["status"] != "answered"), 1)
        if category == "none":
            misanswered = _misanswered(turn, question, outputs)
            if misanswered is not None:
                add("misanswer", qid, int(misanswered), 1)
        if category == "period":
            window = question["window"]
            inside = sum(window["start"] <= source["published_at"] <= window["end"] for source in sources)
            add("window_sources", qid, inside, len(sources))
            if sources:
                add("window_all", qid, int(inside == len(sources)), 1)
    return metrics


def misanswers_by_subtype(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                          questions: Mapping[str, Question]) -> dict[str, tuple[int, int]]:
    outputs = _outputs(judgments)
    counts: dict[str, tuple[int, int]] = {}
    for turn, question in _valid(turns, questions):
        if question["category"] != "none":
            continue
        misanswered = _misanswered(turn, question, outputs)
        if misanswered is not None:
            wrong, runs = counts.get(question["subtype"], (0, 0))
            counts[question["subtype"]] = (wrong + int(misanswered), runs + 1)
    return counts


def unjudged(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
             questions: Mapping[str, Question]) -> dict[str, int]:
    outputs = _outputs(judgments)
    counts = {"support": 0, "facts": 0}
    for turn, question in _valid(turns, questions):
        if turn["sources"] and turn["brief"] is not None and _verdicts(turn, outputs) is None:
            counts["support"] += 1
        if _needs_facts(turn, question) and outputs.get((turn["request_id"], "facts")) is None:
            counts["facts"] += 1
    return counts


def by_category(metrics: Mapping[str, Metric], questions: Mapping[str, Question]) -> dict[str, dict[str, Metric]]:
    split: dict[str, dict[str, dict[str, Sequence[tuple[float, float]]]]] = {}
    for name, metric in metrics.items():
        for qid, pairs in metric.items():
            split.setdefault(questions[qid]["category"], {}).setdefault(name, {})[qid] = pairs
    return split


# --- funnel ---

LEVELS = ("appeared", "citable", "read", "cited", "correct")


@dataclass(frozen=True)
class GroupOutcome:
    case: str
    rep: int
    request_id: str
    group: int  # index of the group in the question's groups
    reached: str | None  # the furthest level reached; None when not even the first
    failure: str | None  # None when every applicable level was reached


def _applies(level: str, question: Question) -> bool:
    if level == "read":
        return bool(question.get("body_only"))
    if level == "correct":
        return bool(question.get("facts"))
    return True


def _outcome(turn: TurnRecord, question: Question, index: int, group: set[int], outputs: Outputs) -> GroupOutcome:
    rows = [row for row in turn["evidence"] if row.get("story_id") in group]
    facts = outputs.get((turn["request_id"], "facts"))

    def failure(level: str) -> str | None:
        if level == "appeared":
            return None if rows else miss_stage(group, query_searches(turn))
        if level == "citable":
            citable = any(row["level"] != "listed" and row.get("in_block") is not False for row in rows)
            return None if citable else "listed_only"
        if level == "read":
            read = any(row["article_id"] == question["article_id"] and row["level"] == "fulltext"
                       and row.get("body_in_block") for row in turn["evidence"])
            return None if read else "body_not_read"
        if level == "cited":
            return None if any("cited" in row for row in rows) else "not_cited"
        if facts is None:
            return "unjudged"
        stated = _stated(facts["facts"])
        correct = all(stated) if question["category"] == "fact" else stated[index]
        return None if correct else "not_stated"

    reached = None
    for level in LEVELS:
        if not _applies(level, question):
            continue
        missed = failure(level)
        if missed is not None:
            return GroupOutcome(turn["case"], turn["rep"], turn["request_id"], index, reached, missed)
        reached = level
    return GroupOutcome(turn["case"], turn["rep"], turn["request_id"], index, reached, None)


def funnel(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
           questions: Mapping[str, Question]) -> list[GroupOutcome]:
    outputs = _outputs(judgments)
    return [_outcome(turn, question, index, set(group), outputs)
            for turn, question in _valid(turns, questions)
            for index, group in enumerate(question.get("groups") or [])]


def level_counts(outcomes: Sequence[GroupOutcome], questions: Mapping[str, Question]) -> dict[str, tuple[int, int]]:
    counts = dict.fromkeys(LEVELS, (0, 0))
    for outcome in outcomes:
        question = questions[outcome.case]
        last = -1 if outcome.reached is None else LEVELS.index(outcome.reached)
        for i, level in enumerate(LEVELS):
            if not _applies(level, question):
                continue
            reached, applicable = counts[level]
            counts[level] = (reached + int(i <= last), applicable + 1)
            if i > last:
                break
    return counts


def failure_counts(outcomes: Sequence[GroupOutcome]) -> dict[str, int]:
    return dict(Counter(outcome.failure for outcome in outcomes if outcome.failure is not None))


# --- behavior cases ---


def behavior_results(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                     cases: Mapping[str, Case]) -> dict[str, dict[int, list[Result] | None]]:
    grouped: dict[str, dict[int, list[TurnRecord]]] = {}
    for turn in turns:
        if turn["case"] in cases:
            grouped.setdefault(turn["case"], {}).setdefault(turn["rep"], []).append(turn)
    results: dict[str, dict[int, list[Result] | None]] = {}
    for case_id, reps in grouped.items():
        results[case_id] = {}
        for rep, records in reps.items():
            found = evaluate(cases[case_id], records)
            results[case_id][rep] = None if found is None else with_rubrics(found, judgments)
    return results


def behavior_metric(results: Mapping[str, Mapping[int, Sequence[Result] | None]]) -> Metric:
    metric: dict[str, list[tuple[float, float]]] = {}
    for case_id, reps in results.items():
        for found in reps.values():
            passed = None if found is None else repetition_passed(found)
            if passed is not None:
                metric.setdefault(case_id, []).append((int(passed), 1))
    return metric
