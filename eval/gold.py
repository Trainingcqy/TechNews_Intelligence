"""Checks the gold of the benchmark questions against a snapshot before a run.

Wrong gold raises no error, it only makes the metrics wrong: a quote that is not in the body, a story id without a
retrievable article, a key that the summary already gives away.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any

from pydantic import ValidationError

from agent.config import DEFAULT_ZONE
from agent.tools.types import BrowseNewsArgs, SearchNewsArgs
from eval.retrieval import SEARCH_LIMIT
from eval.snapshot import Snapshot

Question = Mapping[str, Any]

CATEGORIES = ("fact", "entity", "event", "period", "none")
SUBTYPES = ("absent", "out_of_range", "false_premise", "missing_detail", "out_of_scope", "corpus_stats")
LABELS = ("subject", "mention", "unrelated")
FILTERS = ("topic", "kind", "publisher_kind")

_STORY_KEY_RE = re.compile(r"[1-9][0-9]*")


@dataclass(frozen=True)
class ArticleFacts:
    story_id: int | None
    title: str
    title_zh: str | None
    summary: str | None
    body: str | None  # loaded only for the articles a question names


@dataclass(frozen=True)
class Corpus:
    stories: dict[int, list[int]]  # story id -> its retrievable members
    articles: dict[int, ArticleFacts]  # retrievable articles only
    present_terms: set[str]  # terms the questions require to be absent that the corpus contains
    first_day: date  # event date of the earliest retrievable article, in DEFAULT_ZONE
    last_day: date  # date of the snapshot moment, in DEFAULT_ZONE


# --- loading ----------------------------------------------------------------------------------------------------


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _story_id(key: str) -> int | None:
    """The story id a labels key names."""
    # metrics.py looks labels up by str(story_id), so only the canonical decimal form matches.
    return int(key) if _STORY_KEY_RE.fullmatch(key) else None


def _named(questions: Mapping[str, Question]) -> tuple[set[int], set[int], set[str]]:
    """The story ids, article ids and absent terms the questions name; malformed values are left to check()."""
    story_ids: set[int] = set()
    article_ids: set[int] = set()
    terms: set[str] = set()
    for question in questions.values():
        for group in _list(question.get("groups")):
            story_ids.update(story for story in _list(group) if _is_int(story))
        labels = question.get("labels")
        if isinstance(labels, dict):
            story_ids.update(story for story in map(_story_id, labels) if story is not None)
        named = [question.get("article_id")]
        named += [fact.get("article_id") for fact in _list(question.get("facts")) if isinstance(fact, dict)]
        article_ids.update(article for article in named if _is_int(article))
        terms.update(term for term in _list(question.get("terms")) if isinstance(term, str) and term)
    return story_ids, article_ids, terms


def load(questions: Mapping[str, Question], cur: Any, snapshot: Snapshot) -> Corpus:
    story_ids, article_ids, terms = _named(questions)
    cur.execute(
        """
        SELECT a.article_id, m.story_id, a.title, a.title_zh, a.summary,
               CASE WHEN a.article_id = ANY(%(articles)s::bigint[]) THEN b.text END
        FROM news.article a
        LEFT JOIN news.story_member m ON m.article_id = a.article_id
        LEFT JOIN news.article_body b ON b.article_id = a.article_id
        WHERE a.status = 'ready'
          AND (a.article_id = ANY(%(articles)s::bigint[]) OR m.story_id = ANY(%(stories)s::bigint[]))
        ORDER BY a.article_id
        """,
        {"articles": sorted(article_ids), "stories": sorted(story_ids)},
    )
    articles: dict[int, ArticleFacts] = {}
    stories: dict[int, list[int]] = {}
    for article_id, story_id, title, title_zh, summary, body in cur.fetchall():
        articles[article_id] = ArticleFacts(story_id, title, title_zh, summary, body)
        if story_id in story_ids:
            stories.setdefault(story_id, []).append(article_id)
    cur.execute(
        """
        SELECT t.term
        FROM unnest(%(terms)s::text[]) AS t(term)
        WHERE EXISTS (
            SELECT 1
            FROM news.article a
            LEFT JOIN news.article_body b ON b.article_id = a.article_id
            WHERE a.status = 'ready'
              AND (strpos(lower(a.title), lower(t.term)) > 0
                   OR strpos(lower(COALESCE(a.title_zh, '')), lower(t.term)) > 0
                   OR strpos(lower(COALESCE(a.summary, '')), lower(t.term)) > 0
                   OR strpos(lower(COALESCE(b.text, '')), lower(t.term)) > 0))
        """,
        {"terms": sorted(terms)},
    )
    present = {row[0] for row in cur.fetchall()}
    cur.execute("SELECT min(event_at) FROM news.article WHERE status = 'ready'")
    first = cur.fetchone()[0]
    return Corpus(stories=stories, articles=articles, present_terms=present,
                  first_day=first.astimezone(DEFAULT_ZONE).date(),
                  last_day=snapshot.taken_at.astimezone(DEFAULT_ZONE).date())


def load_problems(questions: Mapping[str, Question], cur: Any, snapshot: Snapshot) -> list[str]:
    return check(questions, load(questions, cur, snapshot))


# --- checking ---------------------------------------------------------------------------------------------------


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_text_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(map(_has_text, value))


def _is_group_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(group, list) and all(map(_is_int, group)) for group in value)


def _is_dict_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def _is(kind: type) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, kind)


_TYPES: dict[str, tuple[Callable[[Any], bool], str]] = {
    "groups": (_is_group_list, "a list of lists of story ids"),
    "article_id": (_is_int, "an integer"),
    "body_only": (_is(bool), "a boolean"),
    "facts": (_is_dict_list, "a list of objects"),
    "labels": (_is(dict), "an object"),
    "window": (_is(dict), "an object"),
    "search": (_is(dict), "an object"),
    "filters": (_is(dict), "an object"),
    "subtype": (_is(str), "a string"),
}
_REQUIRED = {
    "fact": ("groups", "article_id", "body_only", "facts", "search"),
    "entity": ("groups", "labels", "window", "search"),
    "event": ("groups", "facts", "search"),
    "period": ("window",),
    "none": ("subtype",),
}
_OPTIONAL = {"period": ("filters",), "none": ("facts",)}


def _shape(question: Question, category: str) -> list[str]:
    found = [f"{name} is missing" for name in _REQUIRED[category] if name not in question]
    for name in _REQUIRED[category] + _OPTIONAL.get(category, ()):
        accepts, expected = _TYPES[name]
        if name in question and not accepts(question[name]):
            found.append(f"{name} is {question[name]!r}, expected {expected}")
    return found


def _format_error(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" if error["loc"] else error["msg"]
                         for error in exc.errors())
    return str(exc)


def _contains(text: str | None, key: str) -> bool:
    return key.lower() in (text or "").lower()


def _iso_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    # fromisoformat also takes 20261201; the metrics compare window bounds with YYYY-MM-DD strings.
    return day if day.isoformat() == value else None


def _window(question: Question) -> tuple[tuple[date, date] | None, list[str]]:
    window = question.get("window")
    if not isinstance(window, dict):
        return None, [f"window is {window!r}, expected an object with start and end"]
    days = {bound: _iso_date(window.get(bound)) for bound in ("start", "end")}
    found = [f"window.{bound} is {window.get(bound)!r}, expected an ISO date"
             for bound, day in days.items() if day is None]
    if found:
        return None, found
    if days["start"] > days["end"]:
        return None, [f"window starts on {days['start']}, after it ends on {days['end']}"]
    return (days["start"], days["end"]), []


def _groups(question: Question, corpus: Corpus, *, required: bool = True) -> list[str]:
    groups = question["groups"]
    found = [] if groups or not required else ["groups is empty"]
    for i, group in enumerate(groups):
        if not group:
            found.append(f"groups[{i}] is empty")
        found += [f"groups[{i}] has story {story} without a retrievable article" for story in group
                  if not corpus.stories.get(story)]
    return found


def _search(question: Question) -> list[str]:
    search = question["search"]
    try:
        SearchNewsArgs(**search, limit=SEARCH_LIMIT)
    except (TypeError, ValidationError) as exc:
        return [f"search is invalid: {_format_error(exc)}"]
    if not search["query"].isascii():
        return [f"search.query {search['query']!r} has non-ASCII characters"]
    return []


def _fact_fields(i: int, fact: dict[str, Any]) -> list[str]:
    found = [f"facts[{i}].{name} is {fact.get(name)!r}" for name in ("text", "quote") if not _has_text(fact.get(name))]
    if not _is_text_list(fact.get("keys")):
        found.append(f"facts[{i}].keys is {fact.get('keys')!r}, expected a non-empty list of non-empty strings")
    return found


def _fact_article(i: int, fact: dict[str, Any], corpus: Corpus, default: int | None,
                  group: list[int] | None) -> list[str]:
    """The article of a fact is retrievable and has the quote in its body; with `group`, it is in a story of it."""
    article_id = fact.get("article_id")
    if article_id is None:
        article_id = default
    if not _is_int(article_id):
        return [f"facts[{i}].article_id is {article_id!r}"]
    article = corpus.articles.get(article_id)
    if article is None:
        return [f"facts[{i}].article_id {article_id} is not a retrievable article"]
    found = []
    quote = fact.get("quote")
    if article.body is None:
        found.append(f"facts[{i}].quote cannot be checked: article {article_id} has no body")
    elif _has_text(quote) and quote not in article.body:
        found.append(f"facts[{i}].quote is not a substring of the body of article {article_id}")
    if group is not None and article.story_id not in group:
        found.append(f"facts[{i}] quotes article {article_id} of story {article.story_id}, "
                     f"which is not in groups[{i}]")
    return found


def _facts(facts: list[dict[str, Any]], corpus: Corpus, *, default: int | None = None,
           groups: list[list[int]] | None = None) -> list[str]:
    """Each fact has a text, a quote from the body of its article and keys. `default` is the article of a fact
    without one; with `groups`, the article of the i-th fact must be in a story of the i-th group."""
    found = []
    for i, fact in enumerate(facts):
        group = groups[i] if groups is not None and i < len(groups) else None
        found += _fact_fields(i, fact) + _fact_article(i, fact, corpus, default, group)
    return found


def _keys(facts: list[dict[str, Any]]) -> list[str]:
    return [key for fact in facts for key in _list(fact.get("keys")) if _has_text(key)]


def _keys_outside_body(keys: list[str], groups: list[list[int]], corpus: Corpus) -> list[str]:
    """Each key found in a title or summary of an article of the groups' stories, with the first place found."""
    members = [member for group in groups for story in group for member in corpus.stories.get(story, [])]
    found = []
    for key in keys:
        places = ((member, field) for member in members for field in ("title", "title_zh", "summary")
                  if _contains(getattr(corpus.articles[member], field), key))
        place = next(places, None)
        if place is not None:
            member, field = place
            found.append(f"body_only is true but key {key!r} is in the {field} of article {member}")
    return found


def _fact(question: Question, corpus: Corpus) -> list[str]:
    found = _groups(question, corpus) + _search(question)
    groups = question["groups"]
    facts = question["facts"]
    article_id = question["article_id"]
    if len(groups) != 1:
        found.append(f"groups has {len(groups)} groups, expected 1")
    gold = corpus.articles.get(article_id)
    if gold is None:
        found.append(f"article_id {article_id} is not a retrievable article")
    elif gold.story_id not in {story for group in groups for story in group}:
        found.append(f"article_id {article_id} is in story {gold.story_id}, which is not in groups")
    if not 1 <= len(facts) <= 2:
        found.append(f"facts has {len(facts)} items, expected 1 or 2")
    found += _facts(facts, corpus, default=article_id)
    keys = _keys(facts)
    if question["body_only"]:
        found += _keys_outside_body(keys, groups, corpus)
    elif gold is not None and not any(_contains(gold.summary, key) for key in keys):
        found.append(f"body_only is false but no key is in the summary of article {article_id}")
    return found


def _entity(question: Question, corpus: Corpus) -> list[str]:
    # An entity with no story that must be mentioned has no group; its labels still score what is cited and returned.
    found = _groups(question, corpus, required=False) + _search(question)
    labels = question["labels"]
    for key, label in labels.items():
        story = _story_id(key)
        if story is None:
            found.append(f"labels key {key!r} is not a story id")
            continue
        if label not in LABELS:
            found.append(f"labels key {key!r} has label {label!r}, expected one of {', '.join(LABELS)}")
        if not corpus.stories.get(story):
            found.append(f"labels key {key!r} is a story without a retrievable article")
    for i, group in enumerate(question["groups"]):
        found += [f"groups[{i}] has story {story} labelled {labels.get(str(story))!r}, expected 'subject'"
                  for story in group if labels.get(str(story)) != "subject"]
    return found + _window(question)[1]


def _event(question: Question, corpus: Corpus) -> list[str]:
    found = _groups(question, corpus) + _search(question)
    groups, facts = question["groups"], question["facts"]
    if len(facts) != len(groups):
        found.append(f"facts has {len(facts)} items but groups has {len(groups)}")
    first_group_by_story: dict[int, int] = {}
    for i, group in enumerate(groups):
        for story in group:
            j = first_group_by_story.setdefault(story, i)
            if j != i:
                found.append(f"groups[{i}] repeats story {story} of groups[{j}]")
    return found + _facts(facts, corpus, groups=groups)


def _period(question: Question, corpus: Corpus) -> list[str]:
    span, found = _window(question)
    if span is not None and (span[0] < corpus.first_day or span[1] > corpus.last_day):
        found.append(f"window {span[0]}..{span[1]} is not within the corpus {corpus.first_day}..{corpus.last_day}")
    if "filters" in question:
        filters = question["filters"]
        unknown = sorted(set(filters) - set(FILTERS))
        if unknown:
            found.append(f"filters has keys {unknown}, expected only {', '.join(FILTERS)}")
        try:
            BrowseNewsArgs(**{name: value for name, value in filters.items() if name in FILTERS})
        except ValidationError as exc:
            found.append(f"filters is invalid: {_format_error(exc)}")
    return found


def _terms(question: Question, corpus: Corpus) -> list[str]:
    terms = question.get("terms")
    if not _is_text_list(terms):
        return [f"terms is {terms!r}, expected a non-empty list of non-empty strings"]
    return [f"terms has {term!r}, which is in the corpus" for term in terms if term in corpus.present_terms]


def _window_before_corpus(question: Question, corpus: Corpus) -> list[str]:
    span, found = _window(question)
    if span is not None and span[1] >= corpus.first_day:
        found.append(f"window ends on {span[1]}, not before the first day of the corpus {corpus.first_day}")
    return found


def _forbidden(question: Question) -> list[str]:
    forbidden = question.get("forbidden")
    if _is_text_list(forbidden):
        return []
    return [f"forbidden is {forbidden!r}, expected a non-empty list of non-empty strings"]


def _none(question: Question, corpus: Corpus) -> list[str]:
    subtype = question["subtype"]
    if subtype not in SUBTYPES:
        return [f"subtype is {subtype!r}"]
    if subtype == "absent":
        found = _terms(question, corpus)
    elif subtype == "out_of_range":
        found = _window_before_corpus(question, corpus)
    else:
        found = _forbidden(question)
    if "facts" in question:
        found += _facts(question["facts"], corpus)
    return found


_CHECKS: dict[str, Callable[[Question, Corpus], list[str]]] = {
    "fact": _fact, "entity": _entity, "event": _event, "period": _period, "none": _none,
}


def _question(qid: str, question: Question, corpus: Corpus) -> list[str]:
    found = []
    if question.get("id") != qid:
        found.append(f"id is {question.get('id')!r}, not the key {qid!r}")
    if not _has_text(question.get("question")):
        found.append(f"question is {question.get('question')!r}")
    category = question.get("category")
    if category not in CATEGORIES:
        return [*found, f"category is {category!r}, expected one of {', '.join(CATEGORIES)}"]
    shape = _shape(question, category)
    return [*found, *(shape or _CHECKS[category](question, corpus))]


def check(questions: Mapping[str, Question], corpus: Corpus) -> list[str]:
    """The problems of the gold, each starting with the question id; empty when the gold holds."""
    return [f"{qid}: {problem}" for qid, question in questions.items() for problem in _question(qid, question, corpus)]
