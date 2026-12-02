from __future__ import annotations

from eval.sheets import Article, changes, gold_sheets, parse

ARTICLES = {
    100: Article(10, "Reuters", "2026-11-24", "OpenAI closes [big] funding round: details"),
    101: Article(10, "CNBC", "2026-11-25", "New funding for OpenAI"),
    200: Article(20, "Bloomberg", "2026-11-26", "A mention"),
}
QUESTIONS = [
    {"id": "fact-01", "category": "fact", "question": "OpenAI 这轮融资多少钱？", "groups": [[10]], "article_id": 100,
     "body_only": True, "facts": [{"text": "融资 66 亿美元", "quote": "name: [raised] $6.6 billion", "keys": ["6.6"]}],
     "search": {"query": "OpenAI funding round"}},
    {"id": "entity-01", "category": "entity", "question": "OpenAI 最近怎么了", "groups": [[10]],
     "labels": {"10": "subject", "20": "mention", "30": "unrelated"},
     "window": {"start": "2026-11-18", "end": "2026-12-01"}, "search": {"query": "OpenAI", "sort": "importance"}},
    {"id": "none-01", "category": "none", "subtype": "out_of_scope", "question": "17 乘以 23 等于多少",
     "forbidden": ["等于 391"]},
]


def test_generated_sheets_parse_back_to_their_fields_and_report_what_a_person_changed():
    sheets = gold_sheets(QUESTIONS, ARTICLES)
    assert list(sheets) == ["fact", "entity", "none"]
    # A quote or a title with brackets and colons is context, not a field.
    assert parse(sheets["fact"]) == {"fact-01": {"题目自然": "", "答案唯一": "", "参考检索可用": "", "备注": ""}}
    assert parse(sheets["entity"])["entity-01"] == {
        "必提的事件正确": "", "参考检索可用": "", "备注": "", "10": "subject", "20": "mention", "30": "unrelated"}
    assert "## 2. entity-01" in sheets["entity"] and "## 3. none-01" in sheets["none"]

    filled = (sheets["entity"].replace("- 20: [mention]", "- 20: [ unrelated ]")
              .replace("必提的事件正确: [ ]", "必提的事件正确: [y]").replace("- 30: [unrelated]", "- 30 [unrelated]"))
    assert changes(sheets["entity"], filled) == [
        ("entity-01", "必提的事件正确", "", "y"), ("entity-01", "20", "mention", "unrelated"),
        ("entity-01", "30", "unrelated", None)]
    assert changes(sheets["none"], sheets["none"]) == []
