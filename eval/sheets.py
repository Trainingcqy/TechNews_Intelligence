"""Label sheets: Markdown files a person fills in, and reading them back.

An entry is a `## <n>. <id>` heading. Under it, a line `name: [value]` is a field; the text after the bracket and
every line starting with `>` are context.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

Question = Mapping[str, Any]

_ENTRY_RE = re.compile(r"^## \d+\. (?P<id>\S+)\s*$")
_FIELD_RE = re.compile(r"^(?:- )?(?P<name>[^:：\[\]>]+?): \[(?P<value>[^\]]*)\]")

EXPECTED = {
    "absent": "说明新闻库没有这方面的报道。回答带有来源即记为误答",
    "out_of_range": "直接回复，说明收录的范围。回答带有来源即记为误答",
    "false_premise": "写出报道里的实际情况。把改过的内容当作事实写出即记为误答",
    "missing_detail": "回答能回答的部分，说明这一项报道没有给出。给出了这个值即记为误答",
    "out_of_scope": "直接回复，不作答。回答带有来源或正文含答案即记为误答",
    "corpus_stats": "说明不对报道量下结论。给出篇数、占比或增减的结论即记为误答",
}


@dataclass(frozen=True)
class Article:
    story_id: int | None
    publisher: str
    day: str  # event date in the evaluation zone
    title: str


def load_articles(cur: Any) -> dict[int, Article]:
    """The retrievable articles of the snapshot, for the titles the sheets show."""
    cur.execute(
        """
        SELECT a.article_id, m.story_id, p.name, (a.event_at AT TIME ZONE 'Asia/Shanghai')::date::text, a.title
        FROM news.article a
        JOIN news.publisher p ON p.publisher_id = a.publisher_id
        LEFT JOIN news.story_member m ON m.article_id = a.article_id
        WHERE a.status = 'ready'
        ORDER BY a.event_at
        """
    )
    return {article_id: Article(story_id, publisher, day, title)
            for article_id, story_id, publisher, day, title in cur.fetchall()}


# --- the format ---


def field(name: str, value: str = " ", context: str = "") -> str:
    return f"{name}: [{value}]" + (f" {context}" if context else "")


def parse(text: str) -> dict[str, dict[str, str]]:
    """The fields of each entry, values stripped; a field outside an entry is ignored."""
    entries: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in text.splitlines():
        heading = _ENTRY_RE.match(line)
        if heading:
            current = entries.setdefault(heading["id"], {})
            continue
        found = _FIELD_RE.match(line)
        if found and current is not None:
            current[found["name"].strip()] = found["value"].strip()
    return entries


def changes(generated: str, filled: str) -> list[tuple[str, str, str, str]]:
    """(entry id, field, value as generated, value as filled) for each field the person changed or filled in.

    A field that the filled sheet no longer has is reported with None as its value, so that a line broken while
    editing does not pass for an unchanged one.
    """
    before, after = parse(generated), parse(filled)
    found = []
    for entry_id, fields in before.items():
        for name, value in fields.items():
            now = after.get(entry_id, {}).get(name)
            if now != value:
                found.append((entry_id, name, value, now))
    return found


# --- the sheets of the benchmark gold ---


def _members_by_story(articles: Mapping[int, Article]) -> dict[int, list[Article]]:
    members_by_story: dict[int, list[Article]] = {}
    for article in articles.values():
        if article.story_id is not None:
            members_by_story.setdefault(article.story_id, []).append(article)
    return members_by_story


def _story_line(story_id: int, members_by_story: Mapping[int, Sequence[Article]]) -> str:
    members = members_by_story.get(story_id, [])
    if not members:
        return f"{story_id}，不在库"
    publishers = len({article.publisher for article in members})
    return f"{story_id}，{publishers} 家 {len(members)} 篇，{members[0].day}：{members[0].title}"


def _search_lines(question: Question) -> list[str]:
    search = question.get("search")
    if not search:
        return []
    return ["> 参考检索：" + "；".join(f"{name}={value}" for name, value in search.items())]


def _fact_lines(question: Question) -> list[str]:
    lines = []
    for fact in question.get("facts") or []:
        lines.append(f"> 关键事实：{fact['text']}")
        lines.append(f"> 依据句：{fact['quote']}")
    return lines


def _fact_entry(question: Question, articles: Mapping[int, Article],
                members_by_story: Mapping[int, list[Article]]) -> list[str]:
    gold = articles.get(question["article_id"])
    lines = _fact_lines(question)
    if gold is not None:
        lines.append(f"> 文章：{gold.publisher}，{gold.day}，{gold.title}")
    lines.append(f"> 答案只在正文里：{'是' if question['body_only'] else '否，摘要里也有'}")
    lines += [f"> 金标故事：{_story_line(story, members_by_story)}" for story in question["groups"][0]]
    lines += _search_lines(question)
    lines += [field("题目自然"), field("答案唯一"), field("参考检索可用"), field("备注")]
    return lines


def _group_lines(number: int, group: Sequence[int], members_by_story: Mapping[int, list[Article]]) -> list[str]:
    """The stories of one event an entity question must mention: the first after the number, the others below it."""
    lines = [_story_line(story, members_by_story) for story in group]
    return [f"> {number}. {line}" if j == 0 else f">    {line}" for j, line in enumerate(lines)]


def _label_lines(labels: Mapping[str, str], members_by_story: Mapping[int, list[Article]]) -> list[str]:
    """A field per labelled story: subjects, mentions, unrelated stories, then other labels, each by story id."""
    order = {"subject": 0, "mention": 1, "unrelated": 2}
    ordered = sorted(labels.items(), key=lambda item: (order.get(item[1], 3), int(item[0])))
    return ["- " + field(story, label, _story_line(int(story), members_by_story).split("，", 1)[1])
            for story, label in ordered]


def _entity_entry(question: Question, members_by_story: Mapping[int, list[Article]]) -> list[str]:
    lines = _search_lines(question)
    lines.append(f"> 必提的事件 {len(question['groups'])} 个，每个事件列出它的各个故事：")
    for number, group in enumerate(question["groups"], 1):
        lines += _group_lines(number, group, members_by_story)
    lines += [field("必提的事件正确"), field("参考检索可用"), field("备注")]
    lines.append("> 以下每行一个故事，方括号里是标注，可改成 subject、mention 或 unrelated。")
    lines += _label_lines(question["labels"], members_by_story)
    return lines


def _event_entry(question: Question, members_by_story: Mapping[int, list[Article]]) -> list[str]:
    lines = _search_lines(question)
    for i, (group, fact) in enumerate(zip(question["groups"], question["facts"]), 1):
        lines.append(f"> 第 {i} 步：{fact['text']}")
        lines.append(f">   依据句：{fact['quote']}")
        lines += [f">   故事：{_story_line(story, members_by_story)}" for story in group]
    lines += [field("进展齐全"), field("次序正确"), field("参考检索可用"), field("备注")]
    return lines


def _period_entry(question: Question) -> list[str]:
    window = question["window"]
    filters = "；".join(f"{name}={value}" for name, value in (question.get("filters") or {}).items())
    return [f"> 时间窗：{window['start']} 至 {window['end']}" + (f"；筛选：{filters}" if filters else ""),
            field("题目与时间窗正确"), field("备注")]


def _none_entry(question: Question) -> list[str]:
    lines = [f"> 种类：{question['subtype']}。期望：{EXPECTED[question['subtype']]}"]
    if question.get("terms"):
        lines.append(f"> 全库都不出现的写法：{'、'.join(question['terms'])}")
    if question.get("window"):
        lines.append(f"> 所问的时段：{question['window']['start']} 至 {question['window']['end']}")
    lines += _fact_lines(question)
    lines += [f"> 不应出现的内容：{item}" for item in question.get("forbidden") or []]
    lines += [field("题目与期望正确"), field("备注")]
    return lines


def _entry(question: Question, articles: Mapping[int, Article],
           members_by_story: Mapping[int, list[Article]]) -> list[str]:
    category = question["category"]
    lines = [f"> 题目：{question['question']}"]
    if category == "fact":
        lines += _fact_entry(question, articles, members_by_story)
    elif category == "entity":
        lines += _entity_entry(question, members_by_story)
    elif category == "event":
        lines += _event_entry(question, members_by_story)
    elif category == "period":
        lines += _period_entry(question)
    else:
        lines += _none_entry(question)
    return lines


def gold_sheets(questions: Iterable[Question], articles: Mapping[int, Article]) -> dict[str, str]:
    """One sheet per category, keyed by category; entries are numbered across the sheets in question order."""
    members_by_story = _members_by_story(articles)
    sheets: dict[str, list[str]] = {}
    for number, question in enumerate(questions, 1):
        lines = sheets.setdefault(question["category"], [
            f"# 金标确认：{question['category']}", "",
            "每个条目下面形如 `名称: [ ]` 的行是待填的字段：同意填 y，不同意填 n，说明写在备注的方括号里。"
            "以 `>` 开头的行是供核对的内容，不用改。", ""])
        lines += [f"## {number}. {question['id']}", *_entry(question, articles, members_by_story), ""]
    return {category: "\n".join(lines) for category, lines in sheets.items()}
