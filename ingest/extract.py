"""Article text in Jina Reader markdown.

Reader returns either the article alone or the whole page around it: navigation, cookie and privacy notices, related
links, newsletter boxes, the footer. The article is one contiguous block of the page, so it is taken as the run of lines
with the highest total score. Prose scores its word count, short lines such as menu items cost a little, boilerplate
costs its length and a section label such as "Related" costs a lot. When the page repeats the title as a heading, the
run starts after it. What follows an article can read as prose too, such as a company description under "About AMD",
acknowledgements or the author's bio, so the article ends at the first such heading or bio.
"""

from __future__ import annotations

import re

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9'’.-]*")
_MARKUP = re.compile(r"^\s*(?:#{1,6}\s+|[*+-]\s+|\d+[.)]\s+|>\s*)+")
_EMPHASIS = re.compile(r"^[\s*_`~]+|[\s*_`~]+$")
_TERMINAL = re.compile(r"[.!?:;。！？…][\"'”’)\]]*$")
_INVISIBLE = re.compile("[\u200b-\u200d\u2060\ufeff]")
_NEW_WINDOW = re.compile(r"\(opens in (?:a )?new (?:window|tab)\)", re.I)
# Reader's placeholder for an embedded player: [Video 3](https://...).
_MEDIA = re.compile(r"\[(?:Video|Audio|Image) \d+\]\([^)]*\)")
# Matched only in lines shorter than _LONG_WORDS: in a paragraph these phrases are more often what the article is about.
_BOILERPLATE = re.compile(
    r"we use cookies|cookies? (?:policy|preferences|settings|notice)|accept all|reject all|all rights reserved"
    r"|privacy policy|terms of (?:use|service)|by signing up|by submitting your email|follow us on|share this article"
    r"|found this article interesting|your privacy choices|manage (?:your )?(?:consent|preferences|cookies)"
    r"|do not sell or share|protected by recaptcha|(?:sign up|subscribe) (?:for|to) (?:our|the) .{0,40}newsletter",
    re.I,
)
_CALL_TO_ACTION = re.compile(
    r"(?:^|[.?!]\s+)(?:subscribe|sign up|sign in|log in)\b|\bnewsletters?\b|we may earn a (?:small )?commission", re.I
)
_COOKIE = re.compile(r"\bcookies?\b", re.I)
_VISITOR = re.compile(r"\b(?:you|your)\b", re.I)
_PARTNERS = re.compile(r"\bwe and our (?:\d+ )?(?:partners|vendors)\b", re.I)
_PRIVACY = re.compile(
    r"cookies?|consent|opt(?:ed)?[- ]?outs?|personal (?:data|information|info)|targeted (?:advertising|ads)"
    r"|privacy (?:policy|choices|notice|rights)|legitimate interest",
    re.I,
)
# A section label after the article. "Read more" also introduces links inside an article or a newsletter, so it costs
# as much but does not end the article.
_SECTION_END = re.compile(
    r"more like this|related(?: articles| stories| posts| content| reading| coverage)?|read next|keep reading"
    r"|most (?:read|popular|viewed)|recommended(?: for you| stories| articles)?|you (?:may|might) also like"
    r"|more (?:from|on|in) .{1,40}|trending(?: now| stories)?|latest (?:news|stories|articles)"
    r"|popular (?:posts|stories|articles)|editor.s picks|comments?|\d+ comments",
    re.I,
)
_READ_MORE = re.compile(r"read more", re.I)
# A heading that opens what follows an article: a description, acknowledgements, a legal notice, an earnings call, tags.
_ATTACHMENT = re.compile(
    r"about .{1,40}|acknowledg(?:e)?ments?|(?:\w+ )?(?:cautionary statement|forward-looking statements)|disclaimers?"
    r"|conference call(?: and webcast)?(?: information)?|(?:\w+ )?teleconference|topics|posted in",
    re.I,
)
# "Ashley is a senior policy reporter for Ars Technica, dedicated to tracking ..."
_AUTHOR_BIO = re.compile(
    r"[A-Z][\w.'’-]+(?: [A-Z][\w.'’-]+){0,3} (?:is|was|has been) (?:a|an|the)\b[^.]{0,80}"
    r"\b(?i:reporter|editor|writer|journalist)s?\b"
)
# The same bio with the name on a line of its own before it.
_NAMELESS_BIO = re.compile(r"(?:is|was) (?:a|an|the)\b[^.]{0,80}\b(?i:reporter|editor|writer|journalist)s?\b")
# "When you purchase through links in our articles, we may earn a small commission."
_PURCHASE_NOTICE = re.compile(r"\bwe may earn a (?:small )?commission\b", re.I)
_TITLE_WORD = re.compile(r"[a-z0-9]{3,}")
_TITLE_SEPARATOR = re.compile(r"\s+[|–—·-]\s+")
_LIST_ITEM = re.compile(r"^\s*(?:(?:[*+-]|\d+[.)])\s+|[•▪◦‣\u2600-\u27bf\U0001f300-\U0001faff]\ufe0f?\s*)\S")
# What a paywalled page shows after its free part: Ghost sites such as 404 Media, and SCMP Plus.
_PAYWALL = re.compile(r"this post is for paid members only|to enjoy scmp plus on a mobile device", re.I)
# The lines of the SCMP Plus promotion that stands inside free SCMP articles.
_PROMOTION = re.compile(
    r"scmp plus is a new premium news platform that gives you an|all-inclusive edge to stay ahead on china news\."
    r"|to access our exclusive content you['’]ll need to subscribe\.|already a subscriber\?|log in",
    re.I,
)

_LONG_WORDS, _PROSE_WORDS, _SHORT_WORDS = 20, 10, 3
_SHORT_COST = 3
_LABEL_COST = 100
# Score from which the article counts as found, so that a section label, a stretch without text or what follows an
# article ends it.
_FOUND_SCORE = 40
_STATEMENT_WORDS = 3
_DIVERSITY_TOKENS, _MIN_DIVERSITY = 40, 0.5
_REPEATED = 3
_KEY_CHARS = 20
_PREFIX_WORDS = 40
_MAX_FILLER = 15
_EXTEND_FILLER = 2


def extract_article(content: str, title: str | None) -> str:
    """The article text of a Reader page, or the whole content when no line reads as prose.

    title is the article's title as the page or the feed gives it; the heading that repeats it marks the start. On a
    paywalled page the article is the free part before the paywall notice, and nothing when none of it reads as prose:
    what follows the notice is the site's, such as teasers of other articles.
    """
    lines = [line for line in content.splitlines() if not _PROMOTION.fullmatch(_text(line))]
    paywall_line = next((i for i, line in enumerate(lines) if _PAYWALL.search(line)), None)
    if paywall_line is not None:
        lines = lines[:paywall_line]
    span = _article_span(lines, title)
    if span is None:
        return "" if paywall_line is not None else content.strip()
    start, end = span
    kept = _drop_repeats([line for line in lines[start:end + 1] if not _MEDIA.fullmatch(line.strip())])
    # A horizontal rule or other line of markup only does not open or close the article.
    while kept and not _text(kept[0]):
        kept.pop(0)
    while kept and not _text(kept[-1]):
        kept.pop()
    return "\n".join(kept)


def _drop_repeats(lines: list[str]) -> list[str]:
    """The lines without the paragraphs that repeat an earlier one and the blank lines after a blank line."""
    kept: list[str] = []
    seen: set[str] = set()
    for line in lines:
        key = _text(line).lower()
        is_repeat = len(key) >= _KEY_CHARS and key in seen
        is_second_blank = not line.strip() and bool(kept) and not kept[-1].strip()
        if is_repeat or is_second_blank:
            continue
        seen.add(key)
        kept.append(line)
    return kept


def is_paywalled(content: str) -> bool:
    """Whether Reader content is the free part of a paywalled article."""
    return bool(_PAYWALL.search(content))


def _text(line: str) -> str:
    return _EMPHASIS.sub("", _MARKUP.sub("", _INVISIBLE.sub("", _NEW_WINDOW.sub("", line)).strip()))


def _is_notice(text: str) -> bool:
    """A cookie or privacy notice addresses the visitor; an article about privacy mostly does not."""
    if _PARTNERS.search(text):
        return True
    if not _VISITOR.search(text):
        return False
    return bool(_COOKIE.search(text)) or len({m.lower() for m in _PRIVACY.findall(text)}) >= 2


def _line_score(line: str, is_repeated: bool) -> int:
    """The score of a line outside code blocks and tables."""
    text = _text(line.strip())
    if not text:
        return 0
    words = _WORD.findall(text)
    word_count = len(words)
    label = text.rstrip(":")
    if _SECTION_END.fullmatch(label) or (_READ_MORE.fullmatch(label) and not line.lstrip().startswith("#")):
        return -_LABEL_COST
    is_quoted = line.lstrip().startswith((">", "“", '"'))
    if is_repeated or (_is_notice(text) and not is_quoted) or _is_short_boilerplate(text, word_count):
        return -max(word_count, _SHORT_COST)
    if _is_link_row(words):
        return -_SHORT_COST
    is_sentence = word_count >= _SHORT_WORDS and bool(_TERMINAL.search(text))
    if word_count >= _LONG_WORDS or is_sentence:
        return word_count
    if word_count >= _PROSE_WORDS:
        return 0
    return -_SHORT_COST


def _is_short_boilerplate(text: str, word_count: int) -> bool:
    return word_count < _LONG_WORDS and bool(_BOILERPLATE.search(text) or _CALL_TO_ACTION.search(text))


def _is_link_row(words: list[str]) -> bool:
    """A row of repeated link labels, such as "Share on Facebook Share on X"."""
    head = [word.lower() for word in words[:_DIVERSITY_TOKENS]]
    return len(head) >= _PROSE_WORDS and len(set(head)) / len(head) < _MIN_DIVERSITY


def _title_line(lines: list[str], title: str | None) -> int | None:
    """Index of the first heading that repeats the title, or a part of it when the title also carries the site name."""
    part_words = [set(_TITLE_WORD.findall(part.lower())) for part in _TITLE_SEPARATOR.split(title or "")]
    title_parts = [words for words in part_words if len(words) >= 2]
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("#"):
            continue
        heading_words = set(_TITLE_WORD.findall(line.lower()))
        if any(len(words & heading_words) / len(words) >= 0.8 for words in title_parts):
            return i
    return None


def _list_blocks(lines: list[str]) -> list[list[int]]:
    """Runs of list items; blank lines and lines of markup only, such as a horizontal rule, do not end a run."""
    blocks, current = [], []
    for i, line in enumerate(lines):
        if not line.strip() or not _text(line):
            continue
        if _LIST_ITEM.match(line):
            current.append(i)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def _score_lines(lines: list[str]) -> tuple[list[int], list[bool | None]]:
    """Each line's score, and whether it is filler: text that is not the article. Blank lines are neither (None)."""
    repeated_keys = _repeated_keys(lines)
    table_lines = {i for i, line in enumerate(lines) if line.strip().startswith("|")}
    non_filler_lines = _code_lines(lines) | table_lines
    scores = [0 if i in non_filler_lines else _line_score(line, is_repeated=_text(line).lower() in repeated_keys)
              for i, line in enumerate(lines)]
    # The items of a list of statements belong to the article; a list of short items is more likely navigation.
    for i in _statement_items(lines):
        if scores[i] == -_SHORT_COST:
            scores[i] = 0
        if scores[i] == 0:
            non_filler_lines.add(i)
    filler_flags = [None if not line.strip() or not _text(line) else i not in non_filler_lines and scores[i] <= 0
                    for i, line in enumerate(lines)]
    return scores, filler_flags


def _repeated_keys(lines: list[str]) -> set[str]:
    count_by_key: dict[str, int] = {}
    for line in lines:
        key = _text(line).lower()
        if len(key) >= _KEY_CHARS:
            count_by_key[key] = count_by_key.get(key, 0) + 1
    return {key for key, count in count_by_key.items() if count >= _REPEATED}


def _code_lines(lines: list[str]) -> set[int]:
    """Indices of the lines of fenced code blocks, the fences included."""
    code_lines: set[int] = set()
    is_in_code = False
    for i, line in enumerate(lines):
        is_fence = line.strip().startswith("```")
        if is_fence or is_in_code:
            code_lines.add(i)
        if is_fence:
            is_in_code = not is_in_code
    return code_lines


def _statement_items(lines: list[str]) -> list[int]:
    items: list[int] = []
    for block in _list_blocks(lines):
        word_counts = sorted(len(_WORD.findall(_text(lines[i]))) for i in block)
        median_words = word_counts[len(word_counts) // 2]
        if len(block) >= 2 and median_words >= _STATEMENT_WORDS:
            items.extend(block)
    return items


def _article_span(lines: list[str], title: str | None) -> tuple[int, int] | None:
    scores, filler_flags = _score_lines(lines)
    title_line = _title_line(lines, title)
    # The title heading starts the article only when little prose comes before it.
    starts_after_title = title_line is not None and sum(s for s in scores[:title_line] if s > 0) < _PREFIX_WORDS
    begin = title_line + 1 if starts_after_title else 0
    # After the title heading, the article found so far ends at a section label or a long stretch without text.
    # Without the heading the run is not cut, since a long table can separate an article from its later parts.
    end_lines = _article_end_lines(lines, scores, filler_flags, begin) if starts_after_title else set()
    run = _best_run(scores, begin, end_lines)
    if run is None:
        return None
    start, end = _extend_run(run, scores, filler_flags, begin)
    return _cut_at_attachment(lines, scores, start, end)


def _article_end_lines(lines: list[str], scores: list[int], filler_flags: list[bool | None], begin: int) -> set[int]:
    """Indices of the lines that end an article found before them: section labels, and each line of a stretch
    without article text from its _MAX_FILLER-th filler line on."""
    end_lines: set[int] = set()
    filler_streak = 0
    for i in range(begin, len(lines)):
        if filler_flags[i] is not None:
            filler_streak = filler_streak + 1 if filler_flags[i] else 0
        is_section_end = scores[i] == -_LABEL_COST and bool(_SECTION_END.fullmatch(_text(lines[i]).rstrip(":")))
        if filler_streak >= _MAX_FILLER or is_section_end:
            end_lines.add(i)
    return end_lines


def _best_run(scores: list[int], begin: int, end_lines: set[int]) -> tuple[int, int] | None:
    """The run of lines from begin with the highest total score, or None when no line scores above zero. Once the
    best run scores _FOUND_SCORE, the search stops at the next of end_lines."""
    best_score = 0
    best_span = None
    run_score = 0
    run_start = begin
    for i in range(begin, len(scores)):
        if best_score >= _FOUND_SCORE and i in end_lines:
            break
        if run_score <= 0:
            run_score = 0
            run_start = i
        run_score += scores[i]
        if run_score > best_score:
            best_score = run_score
            best_span = (run_start, i)
    return best_span


def _extend_run(
    run: tuple[int, int], scores: list[int], filler_flags: list[bool | None], begin: int
) -> tuple[int, int]:
    """Lines next to the run that cost nothing, such as a standfirst, a table or a list of statements, belong to it."""
    start, end = run
    fillers_before = 0
    while start - 1 >= begin and scores[start - 1] >= 0 and fillers_before < _EXTEND_FILLER:
        start -= 1
        fillers_before += bool(filler_flags[start])
    fillers_after = 0
    while end + 1 < len(scores) and scores[end + 1] >= 0 and fillers_after < _EXTEND_FILLER:
        end += 1
        fillers_after += bool(filler_flags[end])
    return start, end


def _cut_at_attachment(lines: list[str], scores: list[int], start: int, end: int) -> tuple[int, int]:
    """What follows the article ends it, although it can score as prose."""
    prose_score = 0
    for i in range(start, end + 1):
        if prose_score >= _FOUND_SCORE:
            if _is_attachment_start(lines[i]):
                return start, i - 1
            if _NAMELESS_BIO.match(_text(lines[i])):
                name_line = next((j for j in range(i - 1, start, -1) if _text(lines[j])), i)
                return start, name_line - 1
        prose_score += max(scores[i], 0)
    return start, end


def _is_attachment_start(line: str) -> bool:
    """An attachment heading, an author bio or a purchase notice. A heading does not end like a sentence."""
    text = _text(line)
    label = text.rstrip(":")
    is_heading = bool(_ATTACHMENT.fullmatch(label)) and not _TERMINAL.search(label)
    return is_heading or bool(_AUTHOR_BIO.match(text) or _PURCHASE_NOTICE.search(text))
