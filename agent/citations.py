from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date

from agent.config import local_day
from agent.evidence import EvidenceRegistry
from agent.types import Answer, Evidence, Source
from common.urls import URL_RE

NOT_FOUND_TEXT = {
    "zh": "新闻库中没有找到相关报道。新闻库只收录固定的科技媒体和公司官方渠道的文章，"
    "这件事可能不在收录范围内。也可以换一种说法或放宽时间范围再问。",
    "en": "No relevant reports were found in the news database. It only covers a fixed set of tech media "
    "and official company channels, so this may be outside its coverage. "
    "You can also rephrase the question or widen the time range and ask again.",
}
# By language, then by where the user manages follows.
NO_FOLLOWS_TEXT = {
    "zh": {
        "web": "你还没有关注项，在页面侧边栏的关注列表里添加后，可以问我它们的新进展。",
        "telegram": "你还没有关注项，用 /follow <检索词> 添加后，可以问我它们的新进展。",
    },
    "en": {
        "web": "You have no follows yet. Once you add some in the follow list in the page's sidebar, "
        "you can ask me about their new developments.",
        "telegram": "You have no follows yet. Once you add some with /follow <query>, "
        "you can ask me about their new developments.",
    },
}
BLOCKED_TEXT = {
    "zh": "抱歉，这个问题我没能依据新闻库里的报道给出有把握的回答。新闻库里可能没有直接相关的报道，"
    "可以换一个更具体的对象或时间范围再问。",
    "en": "Sorry, I couldn't give a well-supported answer to this from the reports in the news database. "
    "It may have no directly relevant reports; try a more specific subject or time range.",
}
ERROR_TEXT = {
    "zh": "抱歉，本次分析未能完成，请稍后重试。",
    "en": "Sorry, this analysis could not be completed. Please try again later.",
}
GREETING_TEXT = {
    "zh": "我可以依据新闻库里的报道回答科技新闻的问题。你可以问某家公司、某个产品、某件事，或某段时间里发生了什么。",
    "en": "I answer questions about technology news from the reports in the news database. "
    "Ask about a company, a product, an event, or what happened in a period.",
}

_CJK_BASIC_RE = re.compile(r"[一-龥]")
_EMOJI_RE = re.compile(
    r"(?:[0-9#*]️?⃣)"
    r"|(?:[\U0001F1E6-\U0001F1FF]{2})"
    r"|(?:[\U0001F300-\U0001FAFF☀-➿]️?"
    r"(?:‍[\U0001F300-\U0001FAFF☀-➿]️?)*)"
    r"|[︎️‍]"
)
_SOURCE_HEADER_RE = re.compile(
    r"^\s{0,3}(?:#{1,6}\s*)?(?:来源|证据来源|sources?|evidence\s+sources?)\s*:?.*",
    re.IGNORECASE,
)
_STATUS_RE = re.compile(r"^\s*STATUS:\s*(answered|insufficient)\s*$", re.IGNORECASE)
_LOOSE_STATUS_RE = re.compile(r"^\s*(?:(?:STATUS|状态)[:：](.*)|【(?:STATUS|状态)[:：]([^】]*)】\s*)$", re.IGNORECASE)
_ANSWERED_RE = re.compile(r"answered$|(?:已|部分|已部分)?(?:回答|答复|解答|作答|答)(?!不|案)", re.IGNORECASE)
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December")
NUMERIC_CITATION_RE = re.compile(r"\[(\d{1,3})\]")
_EID_LIST_RE = re.compile(r"\[(E\d{1,3}(?:\s*[,，、]\s*E\d{1,3})+)\]")
EID_RE = re.compile(r"\[E(\d{1,3})\]|(?<![A-Za-z0-9_\[])E(\d{1,3})(?![A-Za-z0-9_\]-])")
_WIDE_BRACKET_RE = re.compile(r"［(E\d{1,3}(?:\s*[,，、]\s*E\d{1,3})*)］")
# DeepSeek's search prompt has the model cite as [citation:X]; now and then it writes an evidence id that way.
_PREFIXED_ID_RE = re.compile(r"\[citation:(E\d{1,3})\]")
EID_MARKER_RE = re.compile(r"\[E\d{1,3}(?:\s*[,，、]\s*E\d{1,3})*\]")
# A number counted in 亿, which is 100 million.
_YI_RE = re.compile(r"(?<![\d.,])(\d[\d,]*(?:\.\d+)?)(?=\s*亿)")
_AMOUNT_RE = re.compile(
    r"(?<![\d.,])(\d[\d,]*(?:\.\d+)?)[\s-]*(trillion|billion|million|tn|bn|mn|[tbm])?(?![a-z])", re.IGNORECASE
)
_UNIT_BY_INITIAL = {"": 1, "m": 10**6, "b": 10**9, "t": 10**12}
# Deletions leave a placeholder so that the cleanup at the end of resolve_citations touches only the spots
# where something was removed, never brackets or spacing the model wrote itself.
_DELETED = "\x00"
_DUPLICATE_MARKER_RE = re.compile(r"(\[\d{1,3}\])(?:[ \t\x00]*\1)+")
_EMPTY_BRACKETS_RE = re.compile(r"[(（\[][ \t\x00]*\x00[ \t\x00]*[)）\]]")
_DELETED_RUN_RE = re.compile(r"[ \t]*\x00[ \t\x00]*")
_NO_SPACE_BEFORE = frozenset("\n，。、；：！？）,.;:!?)")


@dataclass(frozen=True)
class CitationCheck:
    """What citation checking found in the synthesis output."""

    status_line: str | None = None  # answered | insufficient; None without a status line or with another value
    cited: tuple[tuple[str, int], ...] = ()  # 证据编号与重编号后的序号，按首次出现的顺序
    removed_eids: tuple[str, ...] = ()  # 不可引用而被删除的编号
    removed_urls: int = 0
    removed_numeric: int = 0

    @property
    def removed_any(self) -> bool:
        return bool(self.removed_eids or self.removed_urls or self.removed_numeric)


def has_cjk(text: str) -> bool:
    return bool(_CJK_BASIC_RE.search(text or ""))


def reply_language(text: str) -> str:
    return "zh" if has_cjk(text) else "en"


def strip_emoji(text: str) -> str:
    return _EMOJI_RE.sub("", text or "")


def strip_source_section(text: str) -> str:
    lines = (text or "").splitlines()
    start = None
    for i, line in enumerate(lines):
        if _SOURCE_HEADER_RE.match(line.strip()):
            start = i
            break
    if start is None:
        return (text or "").rstrip()
    return "\n".join(lines[:start]).rstrip()


def split_status(raw: str) -> tuple[str | None, str]:
    """The status and the body without its status line: a well-formed status line anywhere, else a loose one on the
    first non-blank line, which is removed even when its value is not recognized."""
    lines = raw.splitlines(keepends=True)
    for index, line in enumerate(lines):
        strict = _STATUS_RE.match(line)
        if strict is not None:
            return strict.group(1).lower(), "".join(lines[:index] + lines[index + 1 :])
    first = next((index for index, line in enumerate(lines) if line.strip()), None)
    loose = _LOOSE_STATUS_RE.match(lines[first]) if first is not None else None
    if loose is None or EID_MARKER_RE.search(lines[first]):
        return None, raw
    return _loose_status((loose.group(1) or loose.group(2) or "").strip()), "".join(lines[:first] + lines[first + 1 :])


def _loose_status(value: str) -> str | None:
    if _ANSWERED_RE.match(value):
        return "answered"
    if "insufficient" in value.lower() or any(char in value for char in "不无未没"):
        return "insufficient"
    return None


def words_like_ids(*texts: str) -> frozenset[str]:
    """The words of the texts that have the shape of an evidence id, such as the trade show E3."""
    return frozenset(match.group(0) for text in texts for match in EID_RE.finditer(text))


def _report_text(evidence: Evidence) -> str:
    return "\n".join((evidence.article.title, evidence.article.summary, evidence.fulltext or ""))


def _given_words(question: str, registry: EvidenceRegistry) -> frozenset[str]:
    texts = [question.upper(), *map(_report_text, registry.items())]
    texts += [*registry.follows_without_news, *(name for names in registry.follows_by_eid.values() for name in names)]
    return words_like_ids(*texts)


def resolve_citations(body: str, registry: EvidenceRegistry,
                      words: frozenset[str] = frozenset()) -> tuple[str, tuple[Source, ...], CitationCheck]:
    """words are the bare ids that are names in what the writer was given; they stay as they are."""
    body = _PREFIXED_ID_RE.sub(r"[\1]", _WIDE_BRACKET_RE.sub(r"[\1]", body))
    text, removed_numeric = NUMERIC_CITATION_RE.subn(_DELETED, body)
    text = _EID_LIST_RE.sub(lambda m: "".join(f"[{eid.strip()}]" for eid in re.split(r"[,，、]", m.group(1))), text)
    text, removed_urls = URL_RE.subn(_DELETED, text)

    citable_ids = registry.citable_ids()
    number_by_eid: dict[str, int] = {}
    removed_eids: dict[str, None] = {}

    def renumber(match: re.Match[str]) -> str:
        bracketed = match.group(1) is not None
        eid = f"E{match.group(1) if bracketed else match.group(2)}"
        if not bracketed and eid in words:
            return match.group(0)
        if eid in citable_ids:
            number_by_eid.setdefault(eid, len(number_by_eid) + 1)
            return f"[{number_by_eid[eid]}]"
        # A bare id that cannot be cited is ordinary text.
        if not bracketed:
            return match.group(0)
        removed_eids[eid] = None
        return _DELETED

    text = EID_RE.sub(renumber, text)
    text = _DUPLICATE_MARKER_RE.sub(r"\1", text)
    text = _EMPTY_BRACKETS_RE.sub(_DELETED, text)
    text = _DELETED_RUN_RE.sub(_close_gap, text)

    sources = tuple(_source(n, registry.get(eid)) for eid, n in number_by_eid.items())
    check = CitationCheck(cited=tuple(number_by_eid.items()), removed_eids=tuple(removed_eids),
                          removed_urls=removed_urls, removed_numeric=removed_numeric)
    return text, sources, check


def _amounts(text: str) -> list[tuple[float, int]]:
    """The numbers in a text, each with the value of the unit after it."""
    return [(float(digits.replace(",", "")), _UNIT_BY_INITIAL[unit[:1].lower()])
            for digits, unit in _AMOUNT_RE.findall(text)]


def _only_in_billions(number: float, amounts: list[tuple[float, int]]) -> bool:
    """Whether the amounts give this number in billions and give nothing close to this number of 亿."""
    stated = number * 10**8
    return (number, 10**9) in amounts and not any(abs(n * unit - stated) <= 0.05 * stated for n, unit in amounts)


def _correct_billions(text: str, cited: tuple[tuple[str, int], ...], registry: EvidenceRegistry, question: str) -> str:
    """The writer at times turns "8 billion" into 8 亿, which is 800 million. A number in 亿 is multiplied by ten when
    the reports cited on its line give it in billions and give nothing close to what it says. A number that the
    question gives in 亿 is left alone: the answer may repeat it to say that it is wrong."""
    amounts_by_number = {number: _amounts(_report_text(registry.get(eid))) for eid, number in cited}
    asked = _YI_RE.findall(question)

    def correct(match: re.Match[str], amounts: list[tuple[float, int]]) -> str:
        number = float(match.group(1).replace(",", ""))
        if match.group(1) in asked or not _only_in_billions(number, amounts):
            return match.group(0)
        return f"{number * 10:.10g}"

    lines = []
    for line in text.split("\n"):
        amounts = [amount for n in NUMERIC_CITATION_RE.findall(line) for amount in amounts_by_number.get(int(n), [])]
        lines.append(_YI_RE.sub(lambda match: correct(match, amounts), line))
    return "\n".join(lines)


def finalize_answer(raw: str, registry: EvidenceRegistry, question: str) -> tuple[Answer, CitationCheck]:
    language = reply_language(question)
    if not raw.strip():
        return Answer(status="error", text=ERROR_TEXT[language], error_code="empty_synthesis"), CitationCheck()
    status, body = split_status(raw)
    text, sources, check = resolve_citations(strip_emoji(body), registry, _given_words(question, registry))
    check = replace(check, status_line=status)
    text = _correct_billions(text, check.cited, registry, question).strip()
    if status == "insufficient":
        if not text:
            return Answer(status="error", text=ERROR_TEXT[language], error_code="empty_synthesis"), check
        return Answer(status="insufficient", text=text, sources=sources), check
    if not sources:
        return Answer(status="blocked", text=BLOCKED_TEXT[language], error_code="no_valid_citation"), check
    return Answer(status="answered", text=text, sources=sources), check


def clean_direct_reply(text: str, question: str) -> str:
    cleaned = URL_RE.sub("", strip_emoji(text))
    cleaned = EID_MARKER_RE.sub("", cleaned).strip()
    if cleaned:
        return cleaned
    return GREETING_TEXT[reply_language(question)]


def no_new_reports_text(language: str, follows: list[tuple[str, date | None, int]]) -> str:
    """The reply when no follow has new reports. Each follow is its name, the day of its last check in the user's
    zone, None when it was never checked, and the days searched."""
    if language == "en":
        clauses = [_english_clause(name, checked_on, days) for name, checked_on, days in follows]
        if len(clauses) == 1:
            return f"There are no new reports on {clauses[0]}."
        return f"None of your follows has new reports: {', '.join(clauses)}."
    clauses = [_chinese_clause(name, checked_on, days) for name, checked_on, days in follows]
    if len(clauses) == 1:
        first_name = follows[0][0]
        return f"你关注的{_space(first_name[0])}{clauses[0]}没有新报道。"
    return f"你关注的各项都没有新报道：{'，'.join(clause + '没有' for clause in clauses)}。"


def _english_clause(name: str, checked_on: date | None, days: int) -> str:
    if checked_on:
        return f"{name} since {_MONTHS[checked_on.month - 1]} {checked_on.day}"
    return f"{name} in the last {days} days"


def _chinese_clause(name: str, checked_on: date | None, days: int) -> str:
    if checked_on:
        return f"{name}{_space(name[-1])}自 {checked_on.month} 月 {checked_on.day} 日以来"
    return f"{name}{_space(name[-1])}最近 {days} 天里"


def rewrite_history_citations(text: str, sources: list[dict], registry: EvidenceRegistry) -> str:
    def rewrite(match: re.Match[str]) -> str:
        n = int(match.group(1))
        if not 1 <= n <= len(sources):
            return ""
        evidence = registry.by_url(sources[n - 1]["url"])
        return f"[{evidence.eid}]" if evidence else ""

    return NUMERIC_CITATION_RE.sub(rewrite, text)


def _close_gap(match: re.Match[str]) -> str:
    start, end = match.span()
    before = match.string[start - 1] if start else "\n"
    after = match.string[end] if end < len(match.string) else "\n"
    spaced = any(char in " \t" for char in match.group(0))
    return " " if spaced and before != "\n" and after not in _NO_SPACE_BEFORE else ""


def _space(char: str) -> str:
    return " " if char.isascii() and char.isalnum() else ""


def _source(n: int, evidence: Evidence) -> Source:
    article = evidence.article
    return Source(
        n=n,
        url=article.url,
        title=article.title,
        source=article.publisher,
        published_at=local_day(article.published_at),
    )
