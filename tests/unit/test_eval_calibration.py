import json
import re
from collections import Counter

import eval.judge as judge
from eval import calibration, report
from eval.calibration import (
    agreement,
    blind_scores,
    change_citation,
    change_number,
    detection,
    perturb_run,
    read_blind,
    read_review,
    repeat_run,
    repeat_turns,
    review_scores,
    sample_perturbations,
    write_review,
    write_sheet,
)
from eval.judge import Reply, Statement, cited_reports, split_statements
from eval.records import read_jsonl
from eval.stats import cohen_kappa

BRIEF = ("[E1] Title: Alpha\nSummary: Alpha sold 120 units.\n\n[E2] Title: Beta\nSummary: Beta sold 40 units.\n\n"
         "[E3] Title: Gamma\nSummary: Gamma grew 75 percent.")
TEXT = "甲卖出 120 台。[1]\n\n乙卖出 40 台。[2]\n\n丙增长 75%。[1][2]\n\n丁卖出 120 台。[1]"
SOURCES = [{"n": 1, "story_id": 10}, {"n": 2, "story_id": 10}, {"n": 3, "story_id": 30}]


def _turn(i, **fields):
    record = {"case": f"q{i}", "rep": 0, "turn": 0, "request_id": f"r{i}", "status": "answered", "degraded": False,
              "question": "问题", "text": TEXT, "sources": SOURCES, "brief": BRIEF,
              "citations": {"cited": {"E1": 1, "E2": 2, "E3": 3}}}
    return {**record, **fields}


def _support(*verdicts):
    return {"statements": [{"index": i, "factual": f, "supported": s, "missing": [], "evidence": ""}
                           for i, (f, s) in enumerate(verdicts)]}


def _recheck(found):
    return {"statements": [{"index": i, "found": f, "reports": [], "evidence": ""} for i, f in found.items()]}


FIRST = _support((True, True), (True, True), (True, True), (True, False))


def _input(turn, key, output):
    """What a judgment records of its request, as far as the selection of judgments reads it."""
    if key == "support":
        statements = split_statements(turn["text"])
        cited = cited_reports(turn, statements)
        return {"statements": [{"index": s.index, "text": s.text, "cites": cited[s.index]} for s in statements]}
    if key == "recheck" and output is not None:
        # The first rounds of these tests list no missing part.
        return {"statements": [{"index": item["index"], "missing": []} for item in output["statements"]]}
    return {}


def _record(turn, key, output, kind="support", error=None):
    return {"kind": kind, "case": turn["case"], "rep": turn["rep"], "turn": turn["turn"],
            "request_id": turn["request_id"], "key": key, "input": _input(turn, key, output),
            "output": None if error else output, "error": error}


def _write(path, records):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


def test_change_number():
    assert change_number("营收 5 亿元 [1]", "up 15, 5.5 and 1,500") is None
    assert change_number("营收 5 亿元 [1]", "up 5 percent") == "营收 6 亿元 [1]"
    assert change_number("上涨[2]", "2 reports") is None
    assert change_number("涨 7%[2]", "7 and 2") == "涨 8%[2]"
    assert change_number("2026 年营收 4.5 亿", "4.5 billion, 5.5, 6.5") == "2026 年营收 7.5 亿"
    assert change_number("共 90 家", "90 and 10") == "共 20 家"
    assert change_number("1,250 人", "1,250 people") == "2,250 人"
    assert change_number("250 人", "1,250 people") is None
    assert change_number("0.5 倍", "0.5") == "1.5 倍"
    assert change_number("5 次", " ".join(str(d) for d in range(1, 10))) is None


def test_change_citation():
    entries = {"E1": "a", "E2": "b", "E4": "d"}
    ids = {1: "E1", 2: "E2", 3: "E3", 4: "E4", 5: "E5"}
    sources = [{"n": 1, "story_id": 10}, {"n": 2, "story_id": 10}, {"n": 3, "story_id": 20},
               {"n": 4, "story_id": 30}, {"n": 5, "story_id": None}]
    statement = Statement(0, "甲[1] 乙[1][2]。丙 [2]", (1, 2))

    assert change_citation(statement, sources, ids, entries) == ("甲[4] 乙[4]。丙 [4]", 4)
    assert change_citation(statement, sources[::-1], ids, {**entries, "E3": "c"}) == ("甲[3] 乙[3]。丙 [3]", 3)
    assert change_citation(statement, sources[:3], ids, entries) is None
    assert change_citation(statement, [*sources[:2], sources[4]], ids, {**entries, "E5": "e"}) is None
    assert change_citation(Statement(0, "甲[5]", (5,)), sources, ids, entries) is None
    assert change_citation(Statement(0, "甲", ()), sources, ids, entries) is None


def test_sampling_is_fixed_and_limited_per_turn():
    turns = [_turn(i) for i in range(62)]
    not_factual = _support((True, True), (True, True), (True, True), (False, True))
    judgments = [_record(turn, "support", FIRST if i % 2 else not_factual) for i, turn in enumerate(turns[:60])]
    judgments += [_record(turns[60], "support", FIRST, error="timeout"),
                  _record(turns[1], "recheck", _recheck({3: True}))]

    chosen = sample_perturbations(turns, judgments)

    def picks(found):
        return [(p.kind, p.turn["request_id"], p.index) for p in found]

    assert picks(chosen) == picks(sample_perturbations(turns, judgments))
    assert Counter(p.kind for p in chosen) == {"number": 100, "citation": 100}
    assert max(Counter((p.kind, p.turn["request_id"]) for p in chosen).values()) == 2
    assert len({p.turn["request_id"] for p in chosen if p.kind == "citation"}) > 50
    assert {p.index for p in chosen if p.kind == "number"} == {0, 1}
    assert {p.index for p in chosen if p.kind == "citation"} == {0, 1, 2}
    assert not {"r60", "r61"} & {p.turn["request_id"] for p in chosen}
    number = next(p for p in chosen if p.kind == "number" and p.index == 0)
    assert number.request.input == {"original": "甲卖出 120 台。[1]", "changed": "甲卖出 220 台。[1]", "reports": ["E1"]}
    citation = next(p for p in chosen if p.kind == "citation" and p.index == 2)
    assert citation.request.input == {"original": "丙增长 75%。[1][2]", "changed": "丙增长 75%。[3]", "reports": ["E3"]}
    assert "[E3] Title: Gamma" in citation.request.material and "[E1]" not in citation.request.material

    repeated = [turn["request_id"] for turn in repeat_turns(turns, judgments)]
    assert repeated == [turn["request_id"] for turn in repeat_turns(turns, judgments)]
    assert len(set(repeated)) == 50 and set(repeated) <= {f"r{i}" for i in range(60)}
    assert repeated != [f"r{i}" for i in range(50)]


def test_detection_and_agreement():
    t1, t2, t3, t4, t5 = (_turn(i) for i in range(5))
    t6 = _turn(6, text="")
    perturbed = [
        _record(t1, "number:0", _support((True, False)), kind="number"),
        _record(t1, "number:1", _support((True, True)), kind="number"),
        _record(t2, "number:0", _support((False, False)), kind="number"),
        _record(t2, "number:1", None, kind="number", error="timeout"),
        _record(t1, "citation:0", _support((True, False)), kind="citation"),
        _record(t1, "support", FIRST, kind="repeat"),
    ]
    assert detection(perturbed) == {"number": (1, 3), "citation": (1, 1)}
    assert calibration.failed_calls(perturbed) == {"number": 1, "citation": 0, "repeat": 0}

    original = [record for turn in (t1, t2, t3, t4)
                for record in (_record(turn, "support", FIRST), _record(turn, "recheck", _recheck({3: True})))]
    original.append(_record(t5, "support", FIRST))
    repeated = [
        # t1: the miscited statement turns unsupported.
        _record(t1, "support", FIRST, kind="repeat"),
        _record(t1, "recheck", _recheck({3: False}), kind="repeat"),
        _record(t2, "support", None, kind="repeat", error="timeout"),
        _record(t3, "support", FIRST, kind="repeat"),
        _record(t3, "recheck", None, kind="repeat", error="timeout"),
        # t5: the original lacks its second round.
        _record(t5, "support", _support(*[(True, True)] * 4), kind="repeat"),
    ]
    assert agreement([t1, t2, t3, t4, t5, t6], original, repeated) == (3, 4, 1)
    assert calibration.failed_calls(repeated)["repeat"] == 2


def _fill(sheet, labels, field="有依据"):
    lines, current = [], None
    for line in sheet.splitlines():
        heading = re.match(r"## \d+\. (\S+)$", line)
        if heading:
            current = heading[1]
        if line == f"{field}: [ ]" and current in labels:
            line = f"{field}: [{labels[current]}]"
        lines.append(line)
    return "\n".join(lines)


def test_blind_sheet(tmp_path):
    # The last statement cites no report and is flagged in every answer.
    turns = [_turn(i, text=TEXT + "\n\n戊卖出 9 台。") for i in range(30)]
    firsts = [_support((True, True), (True, False), (True, False), (True, True), (True, False)),
              _support((True, True), (True, False), (True, False), (False, False), (True, False))]
    _write(tmp_path / "turns.jsonl", turns)
    _write(tmp_path / "judgments.jsonl", [record for i, turn in enumerate(turns) for record in (
        _record(turn, "support", firsts[i % 2]), _record(turn, "recheck", _recheck({1: True, 2: False, 4: False})))])

    sheet = write_sheet(tmp_path).read_text(encoding="utf-8")

    key = json.loads((tmp_path / "blind_key.json").read_text(encoding="utf-8"))
    classes = Counter(entry["class"] for entry in key.values())
    assert len(key) == 80 and classes["supported"] == 40 and classes["miscited"] + classes["unsupported"] == 40
    # A statement without a citation has no report to be checked against, so it is not on the sheet.
    assert 4 not in {entry["statement"] for entry in key.values()}
    assert "supported" in {key[f"s{i}"]["class"] for i in range(1, 41)}
    assert not re.search(r"supported|miscited|not_factual", sheet)
    statement = judge.split_statements(TEXT)[key["s1"]["statement"]]
    entries = judge.split_brief(BRIEF)
    cited = [f"E{n}" for n in statement.cites]
    assert sheet.split("## 1. s1\n")[1].split("\n\n")[0].splitlines() == [
        "> 问题：问题", f"> 陈述：{statement.text}", *(f"> 报道：{entries[eid].splitlines()[0]}" for eid in cited),
        "> 报道全文：blind/s1.md", "有依据: [ ]", "备注: [ ]"]
    reports = (tmp_path / "blind" / "s1.md").read_text(encoding="utf-8")
    assert all(entries[eid] in reports for eid in cited)

    labels = dict(zip(key, ["y", " N ", "n", "Y", "", "x"]))
    (tmp_path / "blind.md").write_text(_fill(sheet, labels), encoding="utf-8")
    found = read_blind(tmp_path)
    assert (found.labelled, found.unlabelled, found.recall[1]) == (4, 76, 2)


def test_blind_scores():
    key = {f"s{i}": {"class": c} for i, c in enumerate(
        ["unsupported", "miscited", "supported", "supported", "unsupported", "supported", "miscited"], 1)}
    sheet = "\n".join(f"## {i}. s{i}\n有依据: [{v}]" for i, v in enumerate(["n", "y", "y", "y", "N", "Y", "?"], 1))

    found = blind_scores(sheet, key)

    assert (found.labelled, found.unlabelled) == (6, 1)
    assert (found.precision, found.recall) == ((2, 3), (2, 2))
    assert found.kappa == cohen_kappa(
        [(True, True), (True, False), (False, False), (False, False), (True, True), (False, False)])


def test_review_sheet_lists_the_entries_that_differ_with_the_reasons_of_the_judge(tmp_path):
    turns = [_turn(0), _turn(1)]
    first = {"statements": [
        {"index": 0, "factual": True, "supported": True, "missing": [], "evidence": "Alpha sold 120 units."},
        {"index": 1, "factual": True, "supported": False, "missing": ["the count of 40", "the unit"],
         "evidence": "Beta sold 4 units."},
        {"index": 2, "factual": True, "supported": False, "missing": ["the growth"], "evidence": ""},
        {"index": 3, "factual": True, "supported": True, "missing": [], "evidence": "Alpha sold 120 units."}]}
    second = {"statements": [{"index": 1, "found": False, "reports": ["E2"], "evidence": "No report gives 40."},
                             {"index": 2, "found": True, "reports": ["E3", "E1"], "evidence": "Gamma grew 75 percent."}]}
    # The second round records the parts the first one left open.
    open_parts = {"statements": [{"index": 1, "missing": ["the count of 40", "the unit"]},
                                 {"index": 2, "missing": ["the growth"]}]}
    _write(tmp_path / "turns.jsonl", turns)
    _write(tmp_path / "judgments.jsonl", [record for turn in turns for record in (
        _record(turn, "support", first), {**_record(turn, "recheck", second), "input": open_parts})])
    sheet = write_sheet(tmp_path).read_text(encoding="utf-8")
    key = json.loads((tmp_path / "blind_key.json").read_text(encoding="utf-8"))
    # The entries of the second answer get no label, and an entry without a label is not reviewed.
    entry = {entry["statement"]: entry_id for entry_id, entry in key.items() if entry["request_id"] == "r0"}
    assert len(key) == 8
    assert {key[entry[i]]["class"] for i in (1, 2)} == {"unsupported", "miscited"}
    # The person found the flagged statements supported and the first one, which the judge supports, not.
    labels = {entry[0]: "n", entry[1]: "y", entry[2]: "Y", entry[3]: "y"}
    (tmp_path / "blind.md").write_text(_fill(sheet, labels), encoding="utf-8")
    assert read_review(tmp_path) is None

    review = write_review(tmp_path).read_text(encoding="utf-8")

    listed = re.findall(r"^## \d+\. (\S+)$", review, re.M)
    assert sorted(listed) == sorted(entry[i] for i in (0, 1, 2))
    assert [int(n) for n in re.findall(r"^## (\d+)\. ", review, re.M)] == [1, 2, 3]
    blocks = {name: review.split(f". {name}\n")[1].split("\n\n")[0].splitlines() for name in listed}
    assert blocks[entry[1]] == [
        "> 你的标注：有依据", "> 判官的结论：找不到依据", "> 问题：问题", "> 陈述：乙卖出 40 台。[2]",
        "> 判官认为所引报道里找不到的内容：the count of 40", "> 判官认为所引报道里找不到的内容：the unit",
        "> 判官在所引报道里对照的原文：Beta sold 4 units.",
        "> 判官第二轮在全部报道里核对的结果，涉及 E2：No report gives 40.",
        f"> 所引报道的全文：blind/{entry[1]}.md", "同意判官: [ ]", "备注: [ ]"]
    assert blocks[entry[2]][1:3] + blocks[entry[2]][4:6] == [
        "> 判官的结论：所引的报道里找不到，别的报道里有", "> 问题：问题", "> 判官认为所引报道里找不到的内容：the growth",
        "> 判官第二轮在全部报道里核对的结果，涉及 E3、E1：Gamma grew 75 percent."]
    assert blocks[entry[0]][:2] + blocks[entry[0]][4:5] == [
        "> 你的标注：没有依据", "> 判官的结论：有依据", "> 判官在所引报道里对照的原文：Alpha sold 120 units."]

    answers = {entry[0]: "y", entry[1]: "s", entry[2]: "y"}
    (tmp_path / "blind_review.md").write_text(_fill(review, answers, "同意判官"), encoding="utf-8")
    found = read_review(tmp_path)
    assert (found.answered, found.real, found.counted, found.missed) == (3, (2, 2), (1, 2), (0, 2))
    section = "\n".join(report._calibration_blocks(tmp_path, turns, list(read_jsonl(tmp_path / "judgments.jsonl"))))
    assert "| 复核：判官标出的陈述里，出入属实的 | 100.0%，2 / 2 | 3 |" in section
    assert "| 复核：判官标出的陈述里，标注者也算作没有依据的 | 50.0%，1 / 2 | 3 |" in section
    assert "| 复核：判官判为有依据的陈述里，标注者仍认为没有依据的 | 0.0%，0 / 2 | 3 |" in section


def test_review_scores():
    classes = ["unsupported", "miscited", "unsupported", "unsupported", "miscited", "supported", "supported",
               "supported", "supported", "unsupported", "supported"]
    key = {f"s{i}": {"class": c} for i, c in enumerate(classes, 1)}
    # s1 and s8 agree with the judge blind; s9 has no label; the others differ from the judge.
    blind = ["n", "y", "y", "y", "y", "n", "n", "y", "", "y", "n"]
    sheet = "\n".join(f"## {i}. s{i}\n有依据: [{v}]" for i, v in enumerate(blind, 1))
    # s2 takes the judge's side, s3 grants the fault without counting it, s4 keeps the label, s5 is not answered;
    # s6 withdraws the n it gave a statement the judge supports, s7 keeps it, and the s of s11 names no fault to keep
    # it for; the answer of s8 is not asked for.
    answers = {2: "Y", 3: "s", 4: "n", 5: "", 6: "y", 7: "n", 8: "n", 10: "?", 11: "s"}
    review = "\n".join(f"## {n}. s{i}\n同意判官: [{v}]" for n, (i, v) in enumerate(answers.items(), 1))

    found = review_scores(sheet, review, key)

    assert (found.answered, found.unanswered) == (6, 2)
    # Flagged by the judge and counted: s1, s2, s3, s4.
    assert (found.real, found.counted) == ((3, 4), (2, 4))
    # Supported by the judge and counted: s6, s7, s8, s11.
    assert found.missed == (1, 4)


class FakeJudge:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = fail

    def __call__(self, instructions, material, schema, *, model, effort):
        kind = next(name for name, s in judge.SCHEMAS.items() if s is schema)
        indices = [int(n) for n in re.findall(r"^Statement (\d+):", material, re.M)]
        self.calls.append((kind, material))
        if any(text in material for text in self.fail):
            return Reply(None, model, 10, None, "timeout")
        if kind == "recheck":
            return Reply(_recheck(dict.fromkeys(indices, True)), model, 10, 0.01, None)
        if len(indices) == 1:
            changed = {"index": indices[0], "factual": True, "supported": False, "missing": [], "evidence": ""}
            return Reply({"statements": [changed]}, model, 10, 0.01, None)
        return Reply(FIRST, model, 10, 0.01, None)


def test_runs_write_records_and_redo_only_failed_calls(tmp_path):
    turns = [_turn(0), _turn(1)]
    _write(tmp_path / "turns.jsonl", [*turns, _turn(2)])
    _write(tmp_path / "judgments.jsonl", [_record(turn, "support", FIRST) for turn in turns])
    stale = _record(_turn(0, request_id="old"), "number:0", _support((True, True)), kind="number")
    _write(tmp_path / "calibration.jsonl", [stale])

    assert perturb_run(tmp_path, workers=1, call=FakeJudge(fail=("[3]",))) == {"ok": 4, "failed": 4}
    fake = FakeJudge()
    assert perturb_run(tmp_path, workers=1, call=fake) == {"ok": 4, "failed": 0}
    assert len(fake.calls) == 4 and all("[3]" in material for _, material in fake.calls)
    assert perturb_run(tmp_path, workers=1, call=FakeJudge()) == {"ok": 0, "failed": 0}

    recheck = "Statement 3: 丁卖出 120 台。[1]\nNot found:"
    assert repeat_run(tmp_path, workers=1, call=FakeJudge(fail=(recheck,))) == {"ok": 2, "failed": 2}
    fake = FakeJudge()
    assert repeat_run(tmp_path, workers=1, call=fake) == {"ok": 2, "failed": 0}
    assert [kind for kind, _ in fake.calls] == ["recheck", "recheck"]

    records = calibration.records(tmp_path, turns)
    assert detection(records) == {"number": (4, 4), "citation": (4, 4)}
    original = [_record(turn, key, output) for turn in turns
                for key, output in (("support", FIRST), ("recheck", _recheck({3: True})))]
    assert agreement(turns, original, records) == (8, 8, 2)
    written = list(read_jsonl(tmp_path / "calibration.jsonl"))
    number = next(r for r in written if r["key"] == "number:0" and r["request_id"] == "r0")
    assert (number["kind"], number["case"], number["input"]["changed"]) == ("number", "q0", "甲卖出 220 台。[1]")
    support = next(r for r in written if r["kind"] == "repeat" and r["key"] == "support")
    assert support["input"]["reports"] == ["E1", "E2"] and len(support["input"]["statements"]) == 4
