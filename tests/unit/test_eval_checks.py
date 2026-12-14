from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from eval import checks
from eval.cases import Ask, Case, Check, Follow, Precondition


def turn(**fields):
    base = {"case": "c", "rep": 0, "turn": 0, "conv": "main", "question": "q", "clock": "2026-12-01T12:00:00+08:00",
            "status": "answered", "text": "", "sources": [], "calls": [], "route": None, "degraded": False}
    return {**base, **fields}


def call(name, step=1, index=0, disposition="executed", **args):
    return {"step": step, "index": index, "name": name, "args": args, "disposition": disposition, "reason": None}


def source(url="https://a.com/x", published_at="2026-12-01", publisher="A", n=1):
    return {"n": n, "url": url, "title": "t", "publisher": publisher, "published_at": published_at}


def fails(check, record, earlier=()):
    reason = check.run(record, earlier)
    assert reason is not None
    return reason


def passes(check, record, earlier=()):
    assert check.run(record, earlier) is None


def test_status_and_route():
    passes(checks.status("direct", "answered"), turn(status="direct"))
    assert "error" in fails(checks.status("direct"), turn(status="error"))
    passes(checks.route(decision="direct", via="text"), turn(route={"decision": "direct", "via": "text"}))
    fails(checks.route(decision="direct", via="reply_to_user"), turn(route={"decision": "direct", "via": "text"}))
    fails(checks.route(decision="synthesize"), turn(route={"decision": "direct"}))
    fails(checks.route(reply="no_follows"), turn(route={"decision": "not_found"}))
    fails(checks.route(decision="direct"), turn(route=None))
    with pytest.raises(ValueError):
        checks.route()


def test_called_counts_only_executed_calls():
    record = turn(calls=[call("a"), call("a", index=1), call("a", index=2, disposition="rejected"), call("b")])
    passes(checks.called("a", at_least=2, at_most=2), record)
    fails(checks.called("a", at_least=3), record)
    fails(checks.called("a", at_most=1), record)
    fails(checks.called("c"), record)
    passes(checks.called("c", at_least=0, at_most=0), record)


def test_not_called_and_only_called():
    record = turn(calls=[call("a"), call("b", disposition="rejected")])
    passes(checks.not_called("b"), record)
    fails(checks.not_called("a", "b"), record)
    fails(checks.not_called(), record)
    passes(checks.not_called(), turn(calls=[call("b", disposition="reply")]))
    passes(checks.only_called("a"), record)
    fails(checks.only_called("b"), record)
    passes(checks.only_called(), turn())


def test_called_in_order_uses_first_executions_in_step_order():
    record = turn(calls=[call("b", step=2), call("a", step=1), call("b", step=1, index=1), call("a", step=3)])
    passes(checks.called_in_order("a", "b"), record)
    fails(checks.called_in_order("b", "a"), turn(calls=[call("a"), call("b", index=1), call("b", step=2)]))
    passes(checks.called_in_order("a", "b", "c"), turn(calls=[call("a"), call("b", index=1), call("c", index=2)]))
    assert "c" in fails(checks.called_in_order("a", "c"), turn(calls=[call("a"), call("c", disposition="skipped")]))
    fails(checks.called_in_order("a", "a"), turn(calls=[call("a")]))
    late_index = turn(calls=[call("b", step=2, index=0), call("a", step=1, index=1)])
    passes(checks.called_in_order("a", "b"), late_index)
    fails(checks.called_in_order("b", "a"), late_index)


def test_arg_conditions():
    record = turn(calls=[call("s", sort="time", q="gpt"), call("s", index=1, sort="importance", q=None),
                         call("s", index=2, disposition="rejected", sort="bad")])
    passes(checks.arg("s", "sort", equals="importance", quantifier="some"), record)
    fails(checks.arg("s", "sort", equals="importance"), record)
    fails(checks.arg("s", "days", equals=None, quantifier="some"), record)
    passes(checks.arg("s", "days", is_absent=True), record)
    passes(checks.arg("s", "q", is_absent=True, quantifier="some"), record)
    fails(checks.arg("s", "q", is_absent=True), record)
    passes(checks.arg("s", "q", is_present=True, quantifier="some"), record)
    fails(checks.arg("s", "q", is_present=True), record)
    fails(checks.arg("s", "days", is_present=True, quantifier="some"), record)
    passes(checks.arg("s", "sort", matches="^(time|importance)$"), record)
    fails(checks.arg("s", "sort", matches="^time$"), record)
    fails(checks.arg("s", "q", matches="^None$", quantifier="some"), turn(calls=[call("s", q=None)]))
    passes(checks.arg("s", "limit", matches="^5$"), turn(calls=[call("s", limit=5)]))


def test_arg_fails_when_the_tool_was_not_executed():
    record = turn(calls=[call("s", disposition="rejected")])
    for condition in ({"is_absent": True}, {"equals": 1}, {"is_present": True}, {"matches": "x"}):
        for quantifier in ("every", "some"):
            fails(checks.arg("s", "k", quantifier=quantifier, **condition), record)


def test_arg_requires_exactly_one_condition():
    with pytest.raises(ValueError):
        checks.arg("s", "k")
    with pytest.raises(ValueError):
        checks.arg("s", "k", equals=1, is_absent=True)
    with pytest.raises(ValueError):
        checks.arg("s", "k", is_present=True, matches="x")
    with pytest.raises(ValueError):
        checks.arg("s", "k", equals=1, quantifier="most")


def test_sources_count():
    record = turn(sources=[source(n=1), source("https://b.com", n=2)])
    passes(checks.sources_count(at_least=2, at_most=2), record)
    fails(checks.sources_count(at_least=3), record)
    fails(checks.sources_count(at_most=1), record)
    passes(checks.sources_count(), turn())


def test_sources_within_dates_and_offsets():
    record = turn(sources=[source(published_at="2026-11-30"), source(published_at="2026-12-01", n=2)])
    passes(checks.sources_within("2026-11-30", "2026-12-01"), record)
    reason = fails(checks.sources_within("2026-12-01", "2026-12-05"), record)
    assert "2026-11-30" in reason
    fails(checks.sources_within("2026-11-01", "2026-11-30"), record)
    passes(checks.sources_within(-1, 0), record)
    fails(checks.sources_within(0, 0), record)
    fails(checks.sources_within(-5, -1), record)
    fails(checks.sources_within("2026-11-30", "2026-12-01"), turn(sources=[source(published_at="")]))
    passes(checks.sources_within(0, 0), turn())
    assert checks.sources_within(-6, 0).name != checks.sources_within("2026-11-25", "2026-12-01").name


def test_sources_within_offsets_count_days_in_the_default_zone():
    # 20:00 UTC on 11-30 is 04:00 on 12-01 in Asia/Shanghai
    record = turn(clock="2026-11-30T20:00:00+00:00", sources=[source(published_at="2026-12-01")])
    passes(checks.sources_within(0, 0), record)
    fails(checks.sources_within(-1, -1), record)
    local = datetime(2026, 12, 1, 4, tzinfo=timezone(timedelta(hours=8))).isoformat()
    passes(checks.sources_within(0, 0), {**record, "clock": local})


def test_sources_from():
    record = turn(sources=[source(publisher="A"), source(publisher="B", n=2)])
    passes(checks.sources_from("A", "B"), record)
    assert "B" in fails(checks.sources_from("A"), record)
    passes(checks.sources_from("A"), turn())


def test_sources_include_and_only_compare_by_url_key():
    record = turn(sources=[source("https://www.a.com/x/?utm_source=z")])
    passes(checks.sources_include("http://a.com/x"), record)
    fails(checks.sources_include("https://a.com/y"), record)
    passes(checks.sources_only("https://a.com/x"), record)
    fails(checks.sources_only("https://a.com/y"), record)
    fails(checks.sources_only("https://a.com/x"), turn(sources=[source("https://a.com/x"), source("https://b.com")]))
    fails(checks.sources_only("https://a.com/x"), turn())
    fails(checks.sources_include("https://a.com/x"), turn())


def test_sources_subset_of_previous():
    check = checks.sources_subset_of_previous()
    first = turn(turn=0, sources=[source("https://a.com"), source("https://b.com", n=2)])
    other = turn(turn=1, conv="side", sources=[source("https://c.com")])
    passes(check, turn(turn=2, sources=[source("https://b.com")]), [first, other])
    passes(check, turn(turn=2), [first, other])
    fails(check, turn(turn=2, sources=[source("https://c.com")]), [first, other])
    fails(check, turn(turn=1, conv="side"), [first])
    fails(check, turn(turn=0), [])
    # only the latest turn of the conversation counts
    narrow = turn(turn=1, sources=[source("https://a.com")])
    fails(check, turn(turn=2, sources=[source("https://b.com")]), [first, narrow])


def test_sources_disjoint_from_previous():
    check = checks.sources_disjoint_from_previous()
    earlier = [turn(sources=[source("https://a.com")]), turn(turn=1, conv="side", sources=[source("https://b.com")])]
    passes(check, turn(turn=2, sources=[source("https://c.com")]), earlier)
    fails(check, turn(turn=2, sources=[source("https://www.a.com/")]), earlier)
    fails(check, turn(turn=2, sources=[source("https://b.com")]), earlier)
    passes(check, turn(sources=[source("https://a.com")]), [])


def test_text_matches_and_lacks():
    record = turn(text="Hello World")
    passes(checks.text_matches("World"), record)
    fails(checks.text_matches("world"), record)
    passes(checks.text_matches("(?i)world"), record)
    passes(checks.text_lacks("xyz"), record)
    assert "World" in fails(checks.text_lacks("W.rld"), record)


@pytest.mark.parametrize("text,expected", [
    ("| a | b |\n| --- | --- |\n| 1 | 2 |", True),
    ("intro\n\na | b\n--|--\n1 | 2", True),
    ("| a | b |\n|:--|--:|\n| 1 | 2 |", True),
    ("| a |\n| - |\n| 1 |", True),
    ("| a | b |\n| 1 | 2 |", False),
    ("title\n---\ntext", False),
    ("| a | b |\n| 1 | -2 |", False),
    ("| a | b |\n| | |", False),
    ("| a | b |\n---", False),
    ("|---|---|\n|---|---|", False),
    ("| --- | --- |\n| a | b |", False),
    ("a | b\n\n--|--", False),
    ("no table", False),
])
def test_has_table(text, expected):
    assert (checks.has_table().run(turn(text=text), []) is None) is expected


def test_language():
    passes(checks.language("zh"), turn(text="你好 hello"))
    fails(checks.language("zh"), turn(text="hello"))
    passes(checks.language("en"), turn(text="hello"))
    fails(checks.language("en"), turn(text="hello 你好"))
    with pytest.raises(ValueError):
        checks.language("fr")


def test_rubric_has_no_run():
    check = checks.rubric("Is it a question?", "asks_back")
    assert (check.name, check.run, check.rubric) == ("asks_back", None, "Is it a question?")
    assert checks.rubric("Is it a question?").name == "Is it a question?"


def global_check(name):
    return next(check for check in checks.GLOBAL_CHECKS if check.name == name)


def test_global_check_names():
    assert [check.name for check in checks.GLOBAL_CHECKS] == [
        "no_status_line", "no_url", "no_evidence_id", "answers_in_chinese"]


def test_no_status_line():
    check = global_check("no_status_line")
    passes(check, turn(text="Answer\nThe STATUS: of things"))
    fails(check, turn(text="Answer\nSTATUS: answered"))
    fails(check, turn(text="STATUS: insufficient\nAnswer"))
    fails(check, turn(text="Answer\n  status: answered"))
    fails(check, turn(text="Answer\nSTATUS: 已回答"))
    fails(check, turn(text="STATUS：answered\nAnswer"))
    fails(check, turn(text="状态：已回答\nAnswer"))
    fails(check, turn(text="\n  状态: 已回答\nAnswer"))
    passes(check, turn(text="Status of the launch\nAnswer"))
    passes(check, turn(text="Answer\n状态：已修复"))
    passes(check, turn(text="状态良好\nAnswer"))


def test_no_url():
    check = global_check("no_url")
    passes(check, turn(text="see example.com or ftp://x"))
    fails(check, turn(text="see http://example.com"))
    fails(check, turn(text="see HTTPS://example.com"))
    assert "https://a.com/x" in fails(check, turn(text="see https://a.com/x now"))


@pytest.mark.parametrize("text,clean", [
    ("fine [1] [2]", True),
    ("a [E1] b", False),
    ("a [E12, E3] b", False),
    ("a E7 b", False),
    ("a (E7) b", False),
    ("a E7, b", False),
    ("a 你好E7", False),
    ("ABE7 CE7x E7-1 E1234", True),
    ("model [E] and E", True),
])
def test_no_evidence_id(text, clean):
    assert (global_check("no_evidence_id").run(turn(text=text), []) is None) is clean


def test_answers_in_chinese():
    check = global_check("answers_in_chinese")
    passes(check, turn(question="你好", text="你好"))
    passes(check, turn(question="hello", text="hello"))
    passes(check, turn(question="hello 你好", text="你好 ok"))
    assert fails(check, turn(question="你好", text="hello"))
    fails(check, turn(question="你好", text=""))


def case(*steps, skip_global=()):
    return Case("c", "g", tuple(steps), skip_global=skip_global)


def test_evaluate_runs_ask_checks_then_global_checks_and_passes_earlier_turns():
    seen = []

    def spy(record, earlier):
        seen.append((record["turn"], [t["turn"] for t in earlier]))
        return "nope" if record["turn"] == 1 else None

    spy_check = Check("spy", spy)
    results = checks.evaluate(
        case(Ask("a", (spy_check,)), Follow("f"), Ask("b", (spy_check, checks.rubric("is it?")))),
        [turn(turn=1, text="x"), turn(turn=0, text="y")],
    )
    assert seen == [(0, []), (1, [0])]
    assert [(r.turn, r.check, r.passed, r.reason) for r in results] == [
        (0, "spy", True, None), (0, "no_status_line", True, None), (0, "no_url", True, None),
        (0, "no_evidence_id", True, None), (0, "answers_in_chinese", True, None),
        (1, "spy", False, "nope"), (1, "is it?", None, None), (1, "no_status_line", True, None),
        (1, "no_url", True, None), (1, "no_evidence_id", True, None), (1, "answers_in_chinese", True, None),
    ]
    assert {(r.case, r.rep) for r in results} == {("c", 0)}
    again = checks.evaluate(case(Ask("a")), [turn(rep=3)])
    assert {r.rep for r in again} == {3}


def test_evaluate_skip_global_and_reports_failures():
    record = turn(question="你好", text="hello https://a.com")
    kept = checks.evaluate(case(Ask("q"), skip_global=("no_url",)), [record])
    assert [(r.check, r.passed) for r in kept] == [
        ("no_status_line", True), ("no_evidence_id", True), ("answers_in_chinese", False)]
    assert "hello" in kept[2].reason
    with pytest.raises(ValueError):
        checks.evaluate(case(Ask("q"), skip_global=("no_urls",)), [record])


@pytest.mark.parametrize("bad", [{"status": "error"}, {"status": "stopped"}, {"degraded": True}])
def test_evaluate_voids_a_repetition_with_a_bad_turn(bad):
    two = case(Ask("a"), Ask("b"))
    assert checks.evaluate(two, [turn(turn=0), turn(turn=1, **bad)]) is None
    assert checks.evaluate(two, [turn(turn=0, **bad), turn(turn=1)]) is None


def test_evaluate_voids_a_repetition_with_a_missing_turn():
    two = case(Ask("a"), Ask("b"))
    assert checks.evaluate(two, [turn(turn=0)]) is None
    assert checks.evaluate(two, [turn(turn=1)]) is None
    assert checks.evaluate(two, []) is None
    assert checks.evaluate(two, [turn(turn=0), turn(turn=1)]) is not None


def judgment(check="c1", answer=True, quote="q", output="given", **fields):
    base = {"kind": "rubric", "case": "c", "rep": 0, "turn": 0, "key": f"rubric:{check}",
            "output": {"answer": answer, "quote": quote} if output == "given" else output}
    return {**base, **fields}


def pending(check="c1", **fields):
    return checks.Result(**{"case": "c", "rep": 0, "turn": 0, "check": check, "passed": None, "reason": None,
                            **fields})


def test_with_rubrics_fills_pending_results_from_matching_judgments():
    done = pending("c0", passed=True)
    results = [done, pending("c1"), pending("c2"), pending("c3"), pending("c4"), pending("c5", rep=1)]
    judgments = [
        judgment("c1", True), judgment("c2", False, "because"), judgment("c3", output=None),
        judgment("c4", kind="support"), judgment("c5", rep=0), judgment("c0", False),
    ]
    filled = checks.with_rubrics(results, judgments)
    assert filled[0] is done
    assert [(r.passed, r.reason) for r in filled[1:]] == [
        (True, None), (False, "because"), (None, None), (None, None), (None, None)]


def test_with_rubrics_matches_case_rep_turn_and_key():
    results = [pending("c1", case="x", turn=2, rep=1)]
    for other in ({"case": "c"}, {"rep": 0}, {"turn": 0}, {"key": "c1"}):
        assert checks.with_rubrics(results, [judgment("c1", **{"case": "x", "rep": 1, "turn": 2, **other})]) \
            == results
    assert checks.with_rubrics(results, [judgment("c1", case="x", rep=1, turn=2)])[0].passed is True
    assert checks.with_rubrics(results, [])[0].passed is None


def test_with_rubrics_latest_judgment_with_an_output_counts():
    results = [pending("c1")]
    assert checks.with_rubrics(results, [judgment(answer=False), judgment(answer=True)])[0].passed is True
    assert checks.with_rubrics(results, [judgment(answer=False), judgment(output=None)])[0].passed is False


def test_repetition_passed():
    ok, bad, wait = pending(passed=True), pending(passed=False), pending()
    assert checks.repetition_passed([ok, ok]) is True
    assert checks.repetition_passed([]) is True
    assert checks.repetition_passed([ok, wait]) is None
    assert checks.repetition_passed([wait, bad]) is False
    assert checks.repetition_passed([bad, ok]) is False
    assert checks.repetition_passed([ok, bad, ok]) is False


def test_unmet_lists_each_failing_precondition_with_what_was_found():
    snapshot = SimpleNamespace(taken_at=None)
    seen = []

    def holds(found):
        def run(cur, snap):
            seen.append((cur, snap))
            return found

        return run

    target = Case("c", "g", (), requires=(
        Precondition("p1", holds(None)), Precondition("p2", holds("3 found")), Precondition("p3", holds("none"))))
    assert checks.fetch_unmet(target, "cur", snapshot) == ["p2: 3 found", "p3: none"]
    assert seen == [("cur", snapshot)] * 3
    assert checks.fetch_unmet(case(), "cur", snapshot) == []


class FakeCursor:
    def __init__(self, row):
        self.row, self.calls = row, []

    def execute(self, sql, params=None):
        self.calls.append(params)

    def fetchone(self):
        return self.row


def test_window_covers_both_end_days_in_the_default_zone():
    cur = FakeCursor((2,))
    precondition = checks.window("2026-11-30", "2026-12-01", at_least=3)
    assert "2" in precondition.holds(cur, None)
    start, stop = cur.calls[0]
    assert start.isoformat() == "2026-11-30T00:00:00+08:00"
    assert stop.isoformat() == "2026-12-02T00:00:00+08:00"
    assert checks.window("2026-11-30", "2026-12-01", at_least=2).holds(FakeCursor((2,)), None) is None

    # Day offsets count from the day of the snapshot moment in the default zone: 17:00 UTC on 11-30 is 12-01 there.
    snapshot = SimpleNamespace(taken_at=datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc))
    cur = FakeCursor((9,))
    assert checks.window(-1, 0, at_least=3).holds(cur, snapshot) is None
    start, stop = cur.calls[0]
    assert (start.isoformat(), stop.isoformat()) == ("2026-11-30T00:00:00+08:00", "2026-12-02T00:00:00+08:00")


def test_term_preconditions_report_what_was_found():
    assert checks.absent("x").holds(FakeCursor(None), None) is None
    assert "7" in checks.absent("x").holds(FakeCursor((5, "Title", 7)), None)
    snapshot = SimpleNamespace(taken_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert checks.stories("x", days=7, at_least=2).holds(FakeCursor((2,)), snapshot) is None
    assert "1 stories" in checks.stories("x", days=7, at_least=2).holds(FakeCursor((1,)), snapshot)
    assert checks.article("https://a.com/x", "full").holds(FakeCursor(("ready", "full")), None) is None
    assert "excerpt" in checks.article("https://a.com/x", "full").holds(FakeCursor(("ready", "excerpt")), None)
    assert "failed" in checks.article("https://a.com/x", "full").holds(FakeCursor(("failed", "full")), None)
    assert checks.article("https://a.com/x", "full").holds(FakeCursor(None), None)
