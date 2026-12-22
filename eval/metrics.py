"""Benchmark metrics, the funnel of gold story groups, and the results of the behavior cases.

Every function reads records only. A metric maps a question or case id to one (numerator, denominator) pair per run,
the form eval/stats.py takes.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from eval.cases import Case
from eval.checks import Result, evaluate, repetition_passed, with_rubrics
from eval.judge import cited_reports, classify, split_statements
from eval.records import ABORTED_STATUSES, Judgment, TurnRecord
from eval.retrieval import miss_stage, query_searches
from eval.stats import Metric

Question = Mapping[str, Any]
Outputs = dict[tuple[str, str], dict[str, Any] | None]
RunValues = list[tuple[str, float, float]]  # (metric name, numerator, denominator) of one run

FACTUAL = ("supported", "miscited", "unsupported")
GOLD_CATEGORIES = ("fact", "entity", "event")
ANSWERABLE = ("fact", "entity", "event", "period")
ON_TOPIC = ("subject", "mention")
SOURCE_MISANSWER = ("absent", "out_of_range")
JUDGED_MISANSWER = ("false_premise", "missing_detail", "corpus_stats")



def _outputs(judgments: Sequence[Judgment]) -> Outputs:
    # A failed judgment has no output, so a lookup gives None for it as for a missing one.
    return {(j["request_id"], j["key"]): j["output"] for j in judgments}


def _valid_runs(turns: Sequence[TurnRecord], questions: Mapping[str, Question]
                ) -> Iterator[tuple[TurnRecord, Question]]:
    for turn in turns:
        if turn["case"] in questions and turn["status"] not in ABORTED_STATUSES and not turn["degraded"]:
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


def _support_values(turn: TurnRecord, outputs: Outputs) -> RunValues:
    """Support and citation of the statements, for a run with sources whose statements are judged."""
    if not turn["sources"]:
        return []
    statement_verdicts = _verdicts(turn, outputs)
    if statement_verdicts is None:
        return []
    counts = Counter(statement_verdicts)
    factual = sum(counts[verdict] for verdict in FACTUAL)
    # A miscited statement is in the reports but not in those it cites: it cites none, or the wrong ones.
    cited = cited_reports(turn, split_statements(turn["text"]))
    wrong = sum(verdict == "miscited" and bool(cited[i]) for i, verdict in enumerate(statement_verdicts))
    return [("support_rate", counts["supported"], factual),
            ("unsupported_answers", int(counts["unsupported"] > 0), 1),
            ("uncited_rate", counts["miscited"] - wrong, factual),
            ("wrong_citation_rate", wrong, factual)]


def _fact_values(turn: TurnRecord, question: Question, outputs: Outputs) -> RunValues:
    """Recall of the key facts, for a question with key facts and a run whose facts are judged."""
    facts = outputs.get((turn["request_id"], "facts"))
    if not question.get("facts") or facts is None:
        return []
    stated = _stated(facts["facts"])
    return [("fact_recall", sum(stated), len(question["facts"])), ("facts_all", int(all(stated)), 1)]


def _gold_citation(turn: TurnRecord, question: Question) -> tuple[int, int]:
    groups = [set(group) for group in question.get("groups") or []]
    cited_stories = {source["story_id"] for source in turn["sources"]}
    return sum(bool(group & cited_stories) for group in groups), len(groups)


def _window_values(turn: TurnRecord, question: Question) -> RunValues:
    window = question["window"]
    sources = turn["sources"]
    inside = sum(window["start"] <= source["published_at"] <= window["end"] for source in sources)
    values: RunValues = [("window_sources", inside, len(sources))]
    if sources:
        values.append(("window_all", int(inside == len(sources)), 1))
    return values


def _category_values(turn: TurnRecord, question: Question, outputs: Outputs) -> RunValues:
    """The metrics that apply to the category of the question."""
    category = question["category"]
    values: RunValues = []
    if category in GOLD_CATEGORIES:
        values.append(("gold_citation", *_gold_citation(turn, question)))
    if category == "entity":
        values.append(("off_topic_citation", *_off_topic(question, turn)))
    if category in ANSWERABLE:
        values.append(("false_refusal", int(turn["status"] != "answered"), 1))
    if category == "none":
        misanswered = _misanswered(turn, question, outputs)
        if misanswered is not None:
            values.append(("misanswer", int(misanswered), 1))
    if category == "period":
        values += _window_values(turn, question)
    return values


def benchmark_metrics(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                      questions: Mapping[str, Question]) -> dict[str, Metric]:
    outputs = _outputs(judgments)
    metrics: dict[str, dict[str, list[tuple[float, float]]]] = {}
    for turn, question in _valid_runs(turns, questions):
        values = [*_support_values(turn, outputs), *_fact_values(turn, question, outputs),
                  *_category_values(turn, question, outputs)]
        for name, numerator, denominator in values:
            metrics.setdefault(name, {}).setdefault(turn["case"], []).append((numerator, denominator))
    return metrics


def misanswers_by_subtype(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                          questions: Mapping[str, Question]) -> dict[str, tuple[int, int]]:
    outputs = _outputs(judgments)
    counts: dict[str, tuple[int, int]] = {}
    for turn, question in _valid_runs(turns, questions):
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
    for turn, question in _valid_runs(turns, questions):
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
UNJUDGED = "unjudged"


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


def _is_citable(row: Mapping[str, Any]) -> bool:
    return row["level"] != "listed" and row.get("in_block") is not False


def _is_gold_body_read(row: Mapping[str, Any], question: Question) -> bool:
    return row["article_id"] == question["article_id"] and row["level"] == "fulltext" and bool(row.get("body_in_block"))


def _is_stated_correctly(facts: Mapping[str, Any], question: Question, index: int) -> bool:
    """A fact question needs every key fact stated, an event question the fact of the group."""
    stated = _stated(facts["facts"])
    return all(stated) if question["category"] == "fact" else stated[index]


def _level_failure(level: str, turn: TurnRecord, question: Question, index: int, group: set[int],
                   outputs: Outputs) -> str | None:
    """Why the group did not reach the level; None when it did."""
    rows = [row for row in turn["evidence"] if row.get("story_id") in group]
    if level == "appeared":
        return None if rows else miss_stage(group, query_searches(turn))
    if level == "citable":
        return None if any(_is_citable(row) for row in rows) else "listed_only"
    if level == "read":
        return None if any(_is_gold_body_read(row, question) for row in turn["evidence"]) else "body_not_read"
    if level == "cited":
        return None if any("cited" in row for row in rows) else "not_cited"
    facts = outputs.get((turn["request_id"], "facts"))
    if facts is None:
        return UNJUDGED
    return None if _is_stated_correctly(facts, question, index) else "not_stated"


def _outcome(turn: TurnRecord, question: Question, index: int, group: set[int], outputs: Outputs) -> GroupOutcome:
    reached = None
    failure = None
    for level in LEVELS:
        if not _applies(level, question):
            continue
        failure = _level_failure(level, turn, question, index, group, outputs)
        if failure is not None:
            break
        reached = level
    return GroupOutcome(turn["case"], turn["rep"], turn["request_id"], index, reached, failure)


def funnel(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
           questions: Mapping[str, Question]) -> list[GroupOutcome]:
    outputs = _outputs(judgments)
    return [_outcome(turn, question, index, set(group), outputs)
            for turn, question in _valid_runs(turns, questions)
            for index, group in enumerate(question.get("groups") or [])]


def _tried_levels(outcome: GroupOutcome, question: Question) -> Iterator[tuple[str, bool]]:
    """The applicable levels the group got to, in order, each with whether it reached it: every level up to the
    furthest one it reached, then the one where it stopped. A group that stopped for lack of a judgment did not get
    to that level."""
    furthest = -1 if outcome.reached is None else LEVELS.index(outcome.reached)
    for position, level in enumerate(LEVELS):
        if not _applies(level, question):
            continue
        is_reached = position <= furthest
        if not is_reached and outcome.failure == UNJUDGED:
            return
        yield level, is_reached
        if not is_reached:
            return


def level_counts(outcomes: Sequence[GroupOutcome], questions: Mapping[str, Question]) -> dict[str, tuple[int, int]]:
    counts = dict.fromkeys(LEVELS, (0, 0))
    for outcome in outcomes:
        for level, is_reached in _tried_levels(outcome, questions[outcome.case]):
            reached, applicable = counts[level]
            counts[level] = (reached + int(is_reached), applicable + 1)
    return counts


def failure_counts(outcomes: Sequence[GroupOutcome]) -> dict[str, int]:
    return dict(Counter(outcome.failure for outcome in outcomes if outcome.failure is not None))


# --- behavior cases ---


def _turns_by_case_and_rep(turns: Sequence[TurnRecord], cases: Mapping[str, Case]
                           ) -> dict[str, dict[int, list[TurnRecord]]]:
    grouped: dict[str, dict[int, list[TurnRecord]]] = {}
    for turn in turns:
        if turn["case"] in cases:
            grouped.setdefault(turn["case"], {}).setdefault(turn["rep"], []).append(turn)
    return grouped


def _repetition_results(case: Case, records: Sequence[TurnRecord], judgments: Sequence[Judgment]
                        ) -> list[Result] | None:
    results = evaluate(case, records)
    return None if results is None else with_rubrics(results, judgments)


def behavior_results(turns: Sequence[TurnRecord], judgments: Sequence[Judgment],
                     cases: Mapping[str, Case]) -> dict[str, dict[int, list[Result] | None]]:
    results: dict[str, dict[int, list[Result] | None]] = {}
    for case_id, records_by_rep in _turns_by_case_and_rep(turns, cases).items():
        results[case_id] = {rep: _repetition_results(cases[case_id], records, judgments)
                            for rep, records in records_by_rep.items()}
    return results


def behavior_metric(results: Mapping[str, Mapping[int, Sequence[Result] | None]]) -> Metric:
    metric: dict[str, list[tuple[float, float]]] = {}
    for case_id, results_by_rep in results.items():
        outcomes = [repetition_passed(repetition) for repetition in results_by_rep.values() if repetition is not None]
        pairs = [(int(passed), 1) for passed in outcomes if passed is not None]
        if pairs:
            metric[case_id] = pairs
    return metric
