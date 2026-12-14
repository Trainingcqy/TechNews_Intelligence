import json
import re
import zipfile
from xml.sax.saxutils import escape

import pytest

from eval import external
from eval.external import Item, current_records, judge_items, load_fact_cls, scores
from eval.judge import PROMPTS, Reply
from eval.records import read_jsonl
from eval.report import build_report
from eval.stats import cohen_kappa

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_HEADER = ["doc id", "doc", "summary-X", "sentence-1", "lable", "sentence-2", "lable"]


def _sheet(rows, shared):
    def cell(ref, value):
        if value == "":
            return f'<c r="{ref}"/>'
        if isinstance(value, int):
            return f'<c r="{ref}"><v>{value}</v></c>'
        shared.append(value)
        return f'<c r="{ref}" t="s"><v>{len(shared) - 1}</v></c>'

    body = "".join(f'<row r="{n}">' + "".join(cell(f"{'ABCDEFG'[i]}{n}", value) for i, value in enumerate(row))
                   + "</row>" for n, row in enumerate(rows, 1))
    return f'<worksheet xmlns="{_MAIN}"><sheetData>{body}</sheetData></worksheet>'


def _xlsx(path, rows):
    """A workbook whose first sheet holds the rows; the file named sheet1.xml is its second sheet."""
    shared = []
    labels, other = _sheet(rows, shared), _sheet([["not", "the", "labels"]], shared)
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("xl/workbook.xml", f'<workbook xmlns="{_MAIN}" xmlns:r="{rel}"><sheets>'
                      '<sheet name="Lable" sheetId="1" r:id="rId7"/><sheet name="Error_type" sheetId="2" r:id="rId8"/>'
                      "</sheets></workbook>")
        book.writestr("xl/_rels/workbook.xml.rels",
                      '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                      '<Relationship Id="rId8" Target="worksheets/sheet1.xml"/>'
                      '<Relationship Id="rId7" Target="worksheets/sheet2.xml"/></Relationships>')
        book.writestr("xl/worksheets/sheet1.xml", other)
        book.writestr("xl/worksheets/sheet2.xml", labels)
        book.writestr("xl/sharedStrings.xml", f'<sst xmlns="{_MAIN}">'
                      + "".join(f"<si><t>{escape(text)}</t></si>" for text in shared) + "</sst>")


def test_fact_cls_sheets_become_items(tmp_path):
    _xlsx(tmp_path / "ATS.xlsx", [
        _HEADER,
        ["<doc id=7>", "\t\tAlpha made $5 billion. ", "甲 公 司 。", "甲 公 司 赚 了 5 亿 美 元 ", 1,
         " Tim Cook 说 明 年 发 布 ( A & B ) ", 0],
        # The same id as the row above, as in the published files, and a label that has no sentence.
        ["<doc id=7>", "Beta fell.", "乙 。", "乙 下 跌 ", 0, "", 1],
        ["<doc id=9>", "Nothing was judged.", "", "", "", "", ""],
    ])
    _xlsx(tmp_path / "Reference.xlsx", [_HEADER, ["<doc id=7>", "Alpha made $5 billion.", "丙", "丙 上 涨", 1, "", ""]])

    items = load_fact_cls(tmp_path)

    assert items == [
        Item("001-ATS", "ATS", "001", "Alpha made $5 billion.", ("甲公司赚了5亿美元", "Tim Cook说明年发布( A & B )"),
             (True, False)),
        Item("002-ATS", "ATS", "002", "Beta fell.", ("乙下跌",), (False,)),
        Item("001-Reference", "Reference", "001", "Alpha made $5 billion.", ("丙上涨",), (True,)),
    ]
    assert sorted(external.file_hashes(tmp_path)) == ["ATS.xlsx", "Reference.xlsx"]

    _xlsx(tmp_path / "Bad.xlsx", [_HEADER, ["<doc id=1>", "d", "s", "句 子", 2, "", ""]])
    with pytest.raises(ValueError, match="Bad.xlsx, row 2"):
        load_fact_cls(tmp_path)
    with pytest.raises(ValueError, match="no .xlsx file"):
        load_fact_cls(tmp_path / "missing")


# What the fake judge says of a sentence: (states news facts, found in the document).
VERDICTS = {"甲一": (True, False), "甲二": (True, False), "甲三": (False, False), "乙一": (True, False),
            "乙二": (True, True), "乙三": (True, False), "丙一": (True, False)}
ITEMS = [
    # A person found the first sentence consistent with the document and the other two not.
    Item("001-A", "A", "001", "Document one.", ("甲一", "甲二", "甲三"), (True, False, False)),
    Item("002-A", "A", "002", "Document two.", ("乙一", "乙二", "乙三"), (False, True, True)),
    Item("002-B", "B", "002", "Document two.", ("丙一",), (False,)),
]
# (flagged by the judge, flagged by the person) per sentence, in the order of ITEMS.
PAIRS = [(True, False), (True, True), (False, True), (True, True), (False, False), (True, False), (True, True)]


class FakeJudge:
    def __init__(self, failing=()):
        self.calls = []
        self.failing = set(failing)

    def __call__(self, instructions, material, schema, *, model, effort):
        self.calls.append((instructions, material))
        sentences = re.findall(r"^Statement (\d+): (.+)$", material, re.M)
        if any(text in self.failing for _, text in sentences):
            return Reply(None, model, 10, None, "exit 1")
        output = {"statements": [{"index": int(i), "factual": VERDICTS[text][0], "supported": VERDICTS[text][1],
                                  "missing": [], "evidence": ""} for i, text in sentences]}
        return Reply(output, model, 10, 0.25, None)


def test_items_go_to_the_judge_once_and_scores_compare_it_with_the_person(tmp_path):
    out = tmp_path / "external.jsonl"
    fake = FakeJudge(failing={"乙一"})

    assert judge_items(ITEMS, out, workers=1, only=["002"], call=fake) == {"ok": 1, "failed": 1}
    assert judge_items(ITEMS, out, workers=1, call=FakeJudge()) == {"ok": 2, "failed": 0}
    again = FakeJudge()
    assert judge_items(ITEMS, out, workers=1, call=again) == {"ok": 0, "failed": 0} and again.calls == []

    instructions, material = fake.calls[0]
    assert instructions == PROMPTS["support"]["instructions"]
    # The document is the one report, and every sentence cites it.
    assert material == ("Statements:\n\nStatement 0: 乙一\nCited reports: E1\n\nStatement 1: 乙二\nCited reports: E1\n\n"
                        "Statement 2: 乙三\nCited reports: E1\n\nReports:\n\n[E1] Title: Source document\nDocument two.")
    records = current_records(read_jsonl(out))
    assert sorted((r["id"], r["error"], r["labels"]) for r in records) == [
        ("001-A", None, [True, False, False]), ("002-A", None, [False, True, True]), ("002-B", None, [False])]

    found = scores(records)
    assert (found.sentences, found.by_person, found.by_judge, found.not_factual) == (7, 4, 5, 1)
    # Resampled by document: the two items of document 002 are one unit.
    assert (found.precision.numerator, found.precision.denominator, found.precision.questions) == (3, 5, 2)
    assert (found.recall.numerator, found.recall.denominator, found.recall.questions) == (3, 4, 2)
    assert (found.precision.value, found.recall.value) == (0.6, 0.75)
    assert found.balanced_accuracy == (3 / 4 + 1 / 3) / 2
    assert found.kappa == cohen_kappa(PAIRS)
    one = scores(records, "B")
    # Every sentence of this group was flagged by the person, so the rate on the others does not exist.
    assert (one.sentences, one.by_judge, one.recall.value, one.balanced_accuracy) == (1, 1, 1.0, None)
    # Without 甲三, which the judge took to state no news facts and the person flagged.
    factual = scores(records, factual_only=True)
    assert (factual.sentences, factual.by_person, factual.by_judge, factual.not_factual) == (6, 3, 5, 0)
    assert (factual.precision.value, factual.recall.value) == (0.6, 1.0)
    assert factual.kappa == cohen_kappa(PAIRS[:2] + PAIRS[3:])

    (tmp_path / "run.json").write_text(json.dumps({"suite": "external"}), encoding="utf-8")
    report = build_report(tmp_path)
    rows = [[cell.strip() for cell in line.strip("|").split(" | ")][:5] for line in report.splitlines()
            if line.startswith(("| 全部 ", "| 判官认为含新闻事实的句子 ", "| A "))]
    # Only the second row leaves out 甲三; the row of a group counts it.
    assert rows == [["全部", "7", "4", "5", "60.0%"], ["判官认为含新闻事实的句子", "6", "3", "5", "60.0%"],
                    ["A", "6", "3", "4", "50.0%"]]
    # The failed call of 002-A was replaced by a later one.
    assert "失败而未计入的判定 0 次" in report


def test_the_record_in_force_is_the_last_one_without_error():
    records = [{"id": "a", "error": "x", "n": 1}, {"id": "a", "error": None, "n": 2}, {"id": "b", "error": None, "n": 3},
               {"id": "b", "error": "x", "n": 4}, {"id": "c", "error": "x", "n": 5}, {"id": "c", "error": "y", "n": 6}]

    assert [record["n"] for record in current_records(records)] == [2, 3, 6]
