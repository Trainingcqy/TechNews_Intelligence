"""User memory: the followed queries of a user, and the answers given to the user before."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from langchain_core.messages import HumanMessage, SystemMessage

from agent.config import user_zone
from agent.context import message_text
from agent.llm import ModelCallError, build_role_model, call_text
from agent.types import Answer
from common import prompt_text
from common.db import db_cursor, db_transaction
from common.urls import url_key

logger = logging.getLogger(__name__)

MAX_FOLLOWS = 20


class FollowLimitError(ValueError):
    pass


class FollowQueryError(Exception):
    """The English search query of a follow could not be generated. Not a ValueError: the API maps that to 422."""


@dataclass(frozen=True)
class Follow:
    follow_id: int
    query: str
    last_checked_at: datetime | None
    search_query: str | None


@dataclass(frozen=True)
class PastAnswer:
    day: date  # the day of the answer in the user's zone
    question: str
    text: str
    sources: list[dict]


def past_answers(messages: list[dict]) -> list[PastAnswer]:
    """The model messages with sources, each with the latest user message before it in its thread, oldest first."""
    question_by_thread: dict[str, str] = {}
    answers = []
    for message in messages:
        if message.get("role") == "user":
            question_by_thread[message["thread_id"]] = message_text(message)
        elif message.get("role") == "model" and message.get("sources"):
            day = message["created_at"].astimezone(user_zone()).date()
            question = question_by_thread.get(message["thread_id"], "")
            answers.append(PastAnswer(day, question, message_text(message), message["sources"]))
    return answers


def told_dates(answers: list[PastAnswer]) -> dict[str, date]:
    """The url_key of each source of the past answers, oldest first, and the day of the latest answer that cites it."""
    return {url_key(source["url"]): answer.day for answer in answers for source in answer.sources}


def list_follows(user_key: str, limit: int) -> list[Follow]:
    with db_cursor() as (_, cur):
        cur.execute(
            """
            SELECT follow_id, query, last_checked_at, search_query
            FROM public.user_follow
            WHERE user_key = %s AND active
            ORDER BY created_at, follow_id
            LIMIT %s
            """,
            (user_key, limit),
        )
        return [Follow(*row) for row in cur.fetchall()]


def _generate_search_query(query: str) -> str:
    """The English search query of a follow: the text itself when it is ASCII, else one model call."""
    if query.isascii():
        return query
    messages = [SystemMessage(prompt_text.text("follow.system")), HumanMessage(query)]
    try:
        text = call_text(build_role_model("follow"), messages)
    except ModelCallError as exc:
        raise FollowQueryError(f"model call failed: {exc}") from exc
    if not text or not text.isascii() or len(text.splitlines()) > 1:
        raise FollowQueryError(f"invalid search query: {text!r}")
    return text


def add_follow(user_key: str, query: str) -> Follow:
    query = query.strip()
    if not 0 < len(query) <= 200:
        raise ValueError("query must have 1 to 200 characters")
    search_query = _generate_search_query(query)
    with db_transaction() as (_, cur):
        cur.execute(
            "SELECT COUNT(*) FROM public.user_follow WHERE user_key = %s AND active AND LOWER(query) <> LOWER(%s)",
            (user_key, query),
        )
        if cur.fetchone()[0] >= MAX_FOLLOWS:
            raise FollowLimitError(f"at most {MAX_FOLLOWS} follows")
        # A removed follow is only deactivated, so adding the same query again revives that row.
        cur.execute(
            """
            INSERT INTO public.user_follow (user_key, query, search_query)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_key, LOWER(query)) DO UPDATE SET active = TRUE, search_query = EXCLUDED.search_query
            RETURNING follow_id, query, last_checked_at, search_query
            """,
            (user_key, query, search_query),
        )
        return Follow(*cur.fetchone())


def remove_follow(user_key: str, follow_id: int) -> bool:
    with db_transaction() as (_, cur):
        cur.execute(
            """
            UPDATE public.user_follow SET active = FALSE
            WHERE user_key = %s AND follow_id = %s AND active
            """,
            (user_key, follow_id),
        )
        return cur.rowcount > 0


def check_times(user_key: str) -> dict[int, str | None]:
    """The time of the last check of each active follow, to be put back when the turn about to move it is replaced."""
    return {follow.follow_id: follow.last_checked_at and follow.last_checked_at.isoformat()
            for follow in list_follows(user_key, MAX_FOLLOWS)}


def restore_check_times(user_key: str, message_id: int) -> None:
    """Put back the check times stored with the answer of the turn being replaced."""
    with db_transaction() as (_, cur):
        cur.execute(
            """
            UPDATE public.user_follow f SET last_checked_at = c.value::timestamptz
            FROM public.conversation_messages m, jsonb_each_text(m.metadata->'check_times') c
            WHERE m.id = %s AND f.user_key = %s AND f.follow_id = c.key::bigint
            """,
            (message_id, user_key),
        )


def record_turn(user_key: str, answer: Answer) -> None:
    if not answer.followed_queries:
        return
    try:
        with db_transaction() as (_, cur):
            cur.execute(
                """
                UPDATE public.user_follow SET last_checked_at = %s
                WHERE user_key = %s AND active AND LOWER(query) = ANY(%s)
                """,
                (answer.follows_checked_at, user_key, [query.lower() for query in answer.followed_queries]),
            )
    except Exception:
        logger.exception("recording the turn in user memory failed")
