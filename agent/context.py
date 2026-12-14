"""Thread context: recent turns as model messages, with their sources re-registered as evidence."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from agent.citations import rewrite_history_citations, strip_source_section
from agent.config import AgentConfig
from agent.evidence import EvidenceRegistry
from agent.retrieval.stories import fetch_articles_by_url_keys
from agent.trace import warn
from agent.types import Answer, Process
from common.db import get_conn, put_conn
from common.urls import extract_urls, url_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnContext:
    messages: list[BaseMessage]
    user_url_keys: set[str]
    history_turns: int  # 历史中的完整轮数
    turns_used: int  # 带入本轮的轮数


def build_context(history: list[dict], registry: EvidenceRegistry, config: AgentConfig) -> TurnContext:
    all_turns = _complete_turns(history)
    turns = all_turns[max(0, len(all_turns) - config.history_turns):]

    turn_sources = [_sources(reply) for _, reply in turns]
    # Only the latest answer with sources becomes evidence: a follow-up question is about it. The citations of
    # earlier answers are dropped from their text.
    latest_sources = next((sources for sources in reversed(turn_sources) if sources), [])
    register_history_sources(list(dict.fromkeys(url_key(source["url"]) for source in latest_sources)), registry)

    messages: list[BaseMessage] = []
    for (user, reply), sources in zip(turns, turn_sources):
        text = strip_source_section(message_text(reply))
        text = rewrite_history_citations(text, sources, registry)[: config.history_answer_chars]
        messages.append(HumanMessage(content=message_text(user)))
        messages.append(AIMessage(content=text))

    user_url_keys = {
        url_key(url)
        for message in history
        if message.get("role") == "user"
        for url in extract_urls(message_text(message))
    }
    return TurnContext(messages=messages, user_url_keys=user_url_keys, history_turns=len(all_turns),
                       turns_used=len(turns))


def _complete_turns(history: list[dict]) -> list[tuple[dict, dict]]:
    """The user and model message pairs of the history: a model message pairs with the latest unanswered user message
    before it, and a message left without a pair is dropped."""
    turns: list[tuple[dict, dict]] = []
    pending_user: dict | None = None
    for message in history:
        if message.get("role") == "user":
            pending_user = message
        elif message.get("role") == "model" and pending_user is not None:
            turns.append((pending_user, message))
            pending_user = None
    return turns


def user_history_item(message: str) -> dict:
    return {"role": "user", "parts": [{"text": str(message or "")}]}


def model_history_item(answer: Answer) -> dict:
    item = {
        "role": "model",
        "parts": [{"text": answer.text}],
        "status": answer.status,
        "sources": [asdict(source) for source in answer.sources],
    }
    if answer.process is not None:
        item["process"] = process_dict(answer.process)
    return item


def process_dict(process: Process) -> dict:
    return {"summary": process.summary, "items": [asdict(item) for item in process.items]}


def message_text(message: dict) -> str:
    return "".join(part.get("text", "") for part in message.get("parts", []))


def _sources(reply: dict) -> list[dict]:
    if reply.get("sources"):
        return reply["sources"]
    return [{"url": url} for url in reply.get("citation_urls") or []]


def register_history_sources(keys: list[str], registry: EvidenceRegistry) -> None:
    if not keys:
        return
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        articles = fetch_articles_by_url_keys(cur, keys)
        cur.close()
    except Exception:
        logger.exception("history source lookup failed")
        warn("history_sources_unavailable")
        return
    finally:
        if conn is not None:
            put_conn(conn)
    article_by_key = {url_key(article.url): article for article in articles}
    for key in keys:
        if key in article_by_key:
            registry.add_article(article_by_key[key], "summary", history=True)
