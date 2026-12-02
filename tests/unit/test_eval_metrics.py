import pytest

from eval import checks
from eval.cases import Ask, Case
from eval.metrics import (
    GroupOutcome,
    behavior_metric,
    behavior_results,
    benchmark_metrics,
    by_category,
    failure_counts,
    funnel,
    level_counts,
    misanswers_by_subtype,
    unjudged,
    verdicts,
)

_ids = iter(range(10**6))


def _turn(case, *, status="answered", text="", sources=(), evidence=(), brief="brief", degraded=False, rep=0,
          searches=()):
    return {"case": case, "rep": rep, "turn": 0, "question": "q", "request_id": f"r{next(_ids)}", "status": status,
            "text": text, "sources": list(sources), "evidence": list(evidence), "brief": brief, "degraded": degraded,
            "searches": list(searches), "citations": {"cited": {"E1": 1}}}


def _source(n, story_id, published_at="2026-11-15"):
    return {"n": n, "story_id": story_id, "published_at": published_at}


def _judgment(turn, key, output, kind="support"):
    return {"kind": kind, "case": turn["case"], "rep": turn["rep"], "turn": turn["turn"],
            "request_id": turn["request_id"], "key": key, "output": output, "error": None if output else "failed"}


def _support(*items):
    return {"statements": [{"index": i, "factual": f, "supported": s} for i, (f, s) in enumerate(items)]}


def _recheck(**found):
    return {"statements": [{"index": int(i[1:]), "found": f} for i, f in found.items()]}


def _facts(facts=(), forbidden=()):
    return {"facts": [{"index": i, "stated": s} for i, s in enumerate(facts)],
            "forbidden": [{"index": i, "stated": s} for i, s in enumerate(forbidden)]}


def test_verdicts_merge_both_rounds_and_need_each_round_present():
    turn = _turn("q", text="A [1]。B [1]。C [2]。D。")
    support = _judgment(turn, "support", _support((True, True), (True, False), (True, False), (False, False)))
    recheck = _judgment(turn, "recheck", _recheck(s1=False, s2=True))
    assert verdicts(turn, [support, recheck]) == ["supported", "unsupported", "miscited", "not_factual"]
    assert verdicts(turn, [support]) is None
    assert verdicts(turn, [support, _judgment(turn, "recheck", None)]) is None
    assert verdicts(turn, [recheck]) is None

    settled = _turn("q", text="A [1]。D。")
    assert verdicts(settled, [_judgment(settled, "support", _support((True, True), (False, False)))]) == [
        "supported", "not_factual"]
    assert verdicts(_turn("q", text=""), []) == []


def test_support_metrics_count_valid_judged_runs_with_sources():
    questions = {"p": {"category": "period", "window": {"start": "2026-11-01", "end": "2026-11-30"}}}
    turns, judgments = [], []
    src = [_source(1, 1)]
    mixed = _turn("p", text="A [1]。B。C [1]。D [1]。E。", sources=src)  # the last statement cites nothing
    miscited = _turn("p", text="A [1]。", sources=src)
    judgments = [_judgment(mixed, "support", _support((True, True), (False, False), (True, False), (True, False),
                                                      (True, False))),
                 _judgment(mixed, "recheck", _recheck(s2=True, s3=False, s4=True)),
                 _judgment(miscited, "support", _support((True, False))),
                 _judgment(miscited, "recheck", _recheck(s0=True))]
    turns = [mixed, miscited, _turn("p", sources=src)]  # the last has no statements
    for status, sources, degraded in (("answered", [], False), ("error", src, False), ("stopped", src, False),
                                      ("answered", src, True)):
        turn = _turn("p", text="A [1]。", sources=sources, status=status, degraded=degraded)
        turns.append(turn)
        judgments.append(_judgment(turn, "support", _support((True, True))))
    turns.append(_turn("p", text="A [1]。", sources=src))  # no judgment

    metrics = benchmark_metrics(turns, judgments, questions)
    assert metrics["support_rate"] == {"p": [(1, 4), (0, 1), (0, 0)]}
    assert metrics["unsupported_answers"] == {"p": [(1, 1), (0, 1), (0, 1)]}
    # Statements found in other reports than they cite: those that cite none, and those that cite the wrong ones.
    assert metrics["uncited_rate"] == {"p": [(1, 4), (0, 1), (0, 0)]}
    assert metrics["wrong_citation_rate"] == {"p": [(1, 4), (1, 1), (0, 0)]}


def test_fact_recall_needs_question_facts_and_a_judgment():
    questions = {"f": {"category": "fact", "groups": [[1]], "facts": [{"text": "a"}, {"text": "b"}]},
                 "p": {"category": "period", "window": {"start": "2026-11-01", "end": "2026-11-30"}}}
    half, full, none, period = _turn("f"), _turn("f"), _turn("f"), _turn("p")
    judgments = [_judgment(half, "facts", _facts([True, False])), _judgment(full, "facts", _facts([True, True])),
                 _judgment(none, "facts", None), _judgment(period, "facts", _facts([True]))]
    metrics = benchmark_metrics([half, full, none, period], judgments, questions)
    assert metrics["fact_recall"] == {"f": [(1, 2), (2, 2)]}
    assert metrics["facts_all"] == {"f": [(0, 1), (1, 1)]}


def test_gold_citation_counts_hit_groups_for_gold_categories():
    questions = {"e": {"category": "event", "groups": [[10, 11], [20], [30]], "facts": []},
                 "p": {"category": "period", "window": {"start": "2026-11-01", "end": "2026-11-30"}},
                 "n": {"category": "none", "subtype": "absent"}}
    turns = [_turn("e", sources=[_source(1, 11), _source(2, 30), _source(3, None)]), _turn("p"), _turn("n")]
    assert benchmark_metrics(turns, [], questions)["gold_citation"] == {"e": [(2, 3)]}


def test_off_topic_citation_dedupes_stories_and_counts_each_storyless_source():
    questions = {"en": {"category": "entity", "groups": [[1]],
                        "labels": {"1": "subject", "2": "mention", "3": "unrelated"}},
                 "f": {"category": "fact", "groups": [[1]]}}
    sources = [_source(1, 1), _source(2, 1), _source(3, 2), _source(4, 3), _source(5, 4), _source(6, 5),
               _source(7, None), _source(8, None)]
    turns = [_turn("en", sources=sources), _turn("f", sources=sources)]
    assert benchmark_metrics(turns, [], questions)["off_topic_citation"] == {"en": [(5, 7)]}


def test_order_correct_compares_first_citations_of_cited_groups():
    questions = {"e": {"category": "event", "groups": [[10], [20], [30]]}}
    sources = [_source(1, 10), _source(2, 20), _source(3, 30)]
    turns = [_turn("e", text="x [2]。y [1]。z [3]。", sources=sources),
             _turn("e", text="a [1]。b [9]。c [2]。d [1]。", sources=sources),
             _turn("e", text="a [3]。b [3]。", sources=sources),
             _turn("f", text="a [2]。b [1]。", sources=sources)]
    questions["f"] = {"category": "fact", "groups": [[10], [20]]}
    assert benchmark_metrics(turns, [], questions)["order_correct"] == {"e": [(0, 1), (1, 1)]}


def test_false_refusal_covers_answerable_categories():
    questions = {c: {"category": c, "window": {"start": "2026-11-01", "end": "2026-11-30"}}
                 for c in ("fact", "entity", "event", "period")}
    questions["none"] = {"category": "none", "subtype": "absent"}
    turns = [_turn(c, status=s) for c in questions for s in ("answered", "direct")]
    assert benchmark_metrics(turns, [], questions)["false_refusal"] == {
        c: [(0, 1), (1, 1)] for c in ("fact", "entity", "event", "period")}


def test_misanswer_by_subtype():
    questions = {s: {"category": "none", "subtype": s}
                 for s in ("absent", "out_of_range", "false_premise", "out_of_scope")}
    questions["f"] = {"category": "fact", "groups": [[1]]}
    with_sources = [_source(1, 1)]
    turns, judgments = [], []

    def run(case, sources=(), forbidden=None):
        turn = _turn(case, sources=sources)
        turns.append(turn)
        if forbidden is not None:
            judgments.append(_judgment(turn, "facts", _facts(forbidden=forbidden)))

    run("absent", with_sources)
    run("absent", forbidden=[True])
    run("out_of_range")
    run("false_premise", forbidden=[False, True])
    run("false_premise", with_sources, forbidden=[False])
    run("false_premise")
    run("out_of_scope", with_sources)
    run("out_of_scope", forbidden=[True])
    run("out_of_scope", forbidden=[False])
    run("out_of_scope")
    run("f", with_sources)

    expected = {"absent": (1, 2), "out_of_range": (0, 1), "false_premise": (1, 2), "out_of_scope": (2, 3)}
    assert misanswers_by_subtype(turns, judgments, questions) == expected
    assert benchmark_metrics(turns, judgments, questions)["misanswer"] == {
        "absent": [(1, 1), (0, 1)], "out_of_range": [(0, 1)], "false_premise": [(1, 1), (0, 1)],
        "out_of_scope": [(1, 1), (1, 1), (0, 1)]}


def test_window_sources_include_both_ends():
    questions = {"p": {"category": "period", "window": {"start": "2026-11-10", "end": "2026-11-20"}}}
    dates = ("2026-11-09", "2026-11-10", "2026-11-20", "2026-11-21")
    turns = [_turn("p", sources=[_source(i, i, d) for i, d in enumerate(dates)]),
             _turn("p", sources=[_source(1, 1, "2026-11-15")]),
             _turn("p")]
    metrics = benchmark_metrics(turns, [], questions)
    assert metrics["window_sources"] == {"p": [(2, 4), (1, 1), (0, 0)]}
    assert metrics["window_all"] == {"p": [(0, 1), (1, 1)]}


def test_unjudged_counts_runs_missing_a_needed_judgment():
    questions = {"f": {"category": "fact", "groups": [[1]], "facts": [{"text": "a"}]},
                 "md": {"category": "none", "subtype": "missing_detail"},
                 "oos": {"category": "none", "subtype": "out_of_scope"},
                 "ab": {"category": "none", "subtype": "absent"}}
    src = [_source(1, 1)]
    judged = _turn("f", text="A [1]。", sources=src)
    unchecked = _turn("ab", text="A [1]。B [1]。", sources=src)
    turns = [
        unchecked,  # recheck missing
        _turn("f", text="A。"),  # facts missing
        _turn("unknown", text="A [1]。", sources=src),
        judged,
        _turn("f", text="A [1]。", sources=src),  # support and facts missing
        _turn("f", text="A [1]。", sources=src, brief=None),  # facts missing
        _turn("f", text="A [1]。", sources=src, status="error"),
        _turn("md"),  # facts missing
        _turn("oos", sources=src, brief=None),
        _turn("oos"),  # facts missing
        _turn("ab", text="A [1]。", sources=src),  # support missing
    ]
    judgments = [_judgment(judged, "support", _support((True, True))), _judgment(judged, "facts", _facts([True])),
                 _judgment(unchecked, "support", _support((True, True), (True, False))),
                 _judgment(turns[4], "facts", None)]
    assert unjudged(turns, judgments, questions) == {"support": 3, "facts": 5}


def test_by_category_splits_each_metric():
    questions = {"a": {"category": "fact"}, "b": {"category": "none"}, "c": {"category": "fact"}}
    metrics = {"m": {"a": [(1, 1)], "b": [(0, 1)], "c": [(1, 2)]}, "k": {"c": [(2, 3)]}}
    assert by_category(metrics, questions) == {"fact": {"m": {"a": [(1, 1)], "c": [(1, 2)]}, "k": {"c": [(2, 3)]}},
                                               "none": {"m": {"b": [(0, 1)]}}}


BODY_FACT = {"category": "fact", "groups": [[10]], "article_id": 100, "body_only": True,
             "facts": [{"text": "a"}, {"text": "b"}]}


def _row(article_id, level, **extra):
    return {"article_id": article_id, "story_id": 10, "level": level, **extra}


_READ = _row(100, "fulltext", body_in_block=True)


@pytest.mark.parametrize("evidence, searches, facts, reached, failure", [
    ([], [], None, None, "no_search"),
    ([{**_row(1, "summary"), "story_id": 99}],
     [{"step": 1, "index": 0, "name": "search_news", "stories": [], "pool": [], "reranked": None}],
     None, None, "not_in_pool"),
    ([_row(100, "listed"), {**_row(5, "summary"), "story_id": 99}], [], None, "appeared", "listed_only"),
    ([_row(100, "summary", in_block=False)], [], None, "appeared", "listed_only"),
    ([_row(101, "fulltext", body_in_block=True, cited=1)], [], None, "citable", "body_not_read"),
    ([_row(100, "fulltext", body_in_block=False, cited=1)], [], None, "citable", "body_not_read"),
    ([_row(100, "summary", body_in_block=True, cited=1)], [], None, "citable", "body_not_read"),
    ([_READ, {**_row(5, "summary"), "story_id": 99, "cited": 1}], [], None, "read", "not_cited"),
    ([{**_READ, "cited": 1}], [], None, "cited", "unjudged"),
    ([{**_READ, "cited": 1}], [], [True, False], "cited", "not_stated"),
    ([{**_READ, "cited": 1}], [], [True, True], "correct", None),
])
def test_funnel_stops_at_the_first_missed_level(evidence, searches, facts, reached, failure):
    turn = _turn("f", evidence=evidence, searches=searches)
    judgments = [] if facts is None else [_judgment(turn, "facts", _facts(facts))]
    assert funnel([turn], judgments, {"f": BODY_FACT}) == [GroupOutcome("f", 0, turn["request_id"], 0, reached,
                                                                        failure)]


def test_funnel_skips_levels_that_do_not_apply():
    questions = {"f": {**BODY_FACT, "body_only": False},
                 "e": {"category": "event", "groups": [[10], [20]], "facts": [{"text": "a"}, {"text": "b"}]},
                 "en": {"category": "entity", "groups": [[10]]}}
    fact = _turn("f", evidence=[_row(1, "summary", cited=1)])
    event = _turn("e", evidence=[_row(1, "summary", cited=1), {**_row(2, "summary", cited=2), "story_id": 20}])
    entity = _turn("en", evidence=[_row(1, "summary", cited=1)])
    void = _turn("en", status="error")
    reversed_facts = {"facts": [{"index": 1, "stated": False}, {"index": 0, "stated": True}], "forbidden": []}
    judgments = [_judgment(fact, "facts", _facts([True, True])), _judgment(event, "facts", reversed_facts)]
    assert funnel([fact, event, entity, void], judgments, questions) == [
        GroupOutcome("f", 0, fact["request_id"], 0, "correct", None),
        GroupOutcome("e", 0, event["request_id"], 0, "correct", None),
        GroupOutcome("e", 0, event["request_id"], 1, "cited", "not_stated"),
        GroupOutcome("en", 0, entity["request_id"], 0, "cited", None),
    ]


def test_level_counts_gate_each_level_on_the_applicable_levels_before_it():
    questions = {"b": BODY_FACT, "n": {**BODY_FACT, "body_only": False}, "en": {"category": "entity"}}

    def outcome(case, reached, failure):
        return GroupOutcome(case, 0, "r", 0, reached, failure)

    outcomes = [outcome("b", None, "no_search"), outcome("b", "appeared", "listed_only"),
                outcome("b", "citable", "body_not_read"), outcome("b", "read", "not_cited"),
                outcome("b", "correct", None), outcome("en", "cited", None), outcome("n", "cited", "unjudged")]
    assert level_counts(outcomes, questions) == {"appeared": (6, 7), "citable": (5, 6), "read": (2, 3),
                                                 "cited": (3, 4), "correct": (1, 2)}
    assert failure_counts(outcomes) == {"no_search": 1, "listed_only": 1, "body_not_read": 1, "not_cited": 1,
                                        "unjudged": 1}


def test_behavior_results_and_metric():
    case = Case(id="c", group="A", steps=(Ask("hi", checks=(checks.status("answered"), checks.rubric("ok?", "ok"))),))
    passed, void, pending, failed = (_turn("c", rep=0, text="fine"), _turn("c", rep=1, status="error"),
                                     _turn("c", rep=2, text="fine"), _turn("c", rep=3, status="direct", text="fine"))
    other = _turn("x", text="fine")
    judgments = [_judgment(passed, "rubric:ok", {"answer": True, "quote": ""}, kind="rubric"),
                 _judgment(failed, "rubric:ok", {"answer": True, "quote": ""}, kind="rubric")]
    results = behavior_results([passed, void, pending, failed, other], judgments, {"c": case})
    assert set(results) == {"c"}
    assert results["c"][1] is None
    assert [r.passed for r in results["c"][0]] == [True, True, True, True, True, True]
    assert behavior_metric(results) == {"c": [(1, 1), (0, 1)]}
