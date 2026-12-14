"""Second-stage reranking utilities for retrieval-oriented tools."""

from __future__ import annotations

import logging
import os
from typing import Any, Sequence

from agent.trace import trace_span
from common import model_settings

from . import jina

logger = logging.getLogger(__name__)

RERANK_MODE_NONE = "none"
RERANK_MODE_JINA = "llm_rerank"

RERANK_MODE_ENV_VAR = "NEWS_RERANK_MODE"
RERANK_TIMEOUT_SEC = 15
JINA_RERANK_URL = "https://api.jina.ai/v1/rerank"
JINA_RERANK_MODEL = model_settings.get("rerank").model


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _candidate_text(candidate: dict[str, Any]) -> str:
    title = str(candidate.get("title") or "").strip()
    summary = str(candidate.get("summary") or "").strip()
    source_type = str(candidate.get("source_type") or "").strip()
    url = str(candidate.get("url") or "").strip()

    parts: list[str] = []
    if title:
        parts.append(f"Title: {title}")
    if summary:
        parts.append(f"Summary: {summary}")
    if source_type:
        parts.append(f"Source: {source_type}")
    if url:
        parts.append(f"URL: {url}")
    return "\n".join(parts)


def resolve_rerank_mode(mode: str | None = None) -> str:
    """The explicit mode, else NEWS_RERANK_MODE: reranking is on unless the value is none."""
    raw = (mode or os.getenv(RERANK_MODE_ENV_VAR, "")).strip().lower()
    return RERANK_MODE_NONE if raw == RERANK_MODE_NONE else RERANK_MODE_JINA


def _call_jina_rerank(
    *,
    query: str,
    candidates: Sequence[dict[str, Any]],
    top_k: int,
    model: str,
) -> list[dict[str, Any]]:
    api_key = os.getenv("JINA_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("JINA_API_KEY not set.")

    if not model:
        raise RuntimeError("rerank model is empty.")

    documents = [_candidate_text(candidate) for candidate in candidates]
    results = _post_rerank(api_key, model=model, query=query, documents=documents, top_k=top_k)
    ranked = _candidates_in_result_order(candidates, results, top_k)
    if not ranked:
        raise RuntimeError("rerank response has no valid result indices.")
    return ranked


def _post_rerank(api_key: str, *, model: str, query: str, documents: list[str], top_k: int) -> list:
    response = jina.session.post(
        JINA_RERANK_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "query": query,
            "documents": documents,
            "top_n": top_k,
        },
        timeout=RERANK_TIMEOUT_SEC,
    )
    response.raise_for_status()
    results = response.json().get("results")
    if not isinstance(results, list):
        raise RuntimeError("invalid rerank response: missing results.")
    return results


def _candidates_in_result_order(candidates: Sequence[dict[str, Any]], results: list,
                                top_k: int) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    taken: set[int] = set()
    for result in results:
        index = _candidate_index(result, len(candidates))
        if index is None or index in taken:
            continue
        taken.add(index)
        ranked.append({**candidates[index], "rerank_score": _safe_float(result.get("relevance_score"), 0.0)})
        if len(ranked) >= top_k:
            break
    return ranked


def _candidate_index(result: Any, count: int) -> int | None:
    index = result.get("index") if isinstance(result, dict) else None
    return index if isinstance(index, int) and 0 <= index < count else None


def rerank_candidates(
    query: str,
    candidates: Sequence[dict[str, Any]],
    *,
    mode: str | None = None,
    top_k: int | None = None,
) -> list[dict[str, Any]]:
    """Rerank candidate dictionaries and return the top k; on failure keep the given order."""
    resolved_mode = resolve_rerank_mode(mode)
    ranked = list(candidates)
    if not ranked:
        return []

    if top_k is None:
        top_k = len(ranked)
    top_k = max(1, min(int(top_k), len(ranked)))

    if resolved_mode == RERANK_MODE_NONE or len(ranked) <= 1:
        return ranked[:top_k]

    with trace_span("rerank", input={"candidates": len(ranked)},
                    attributes={"model": JINA_RERANK_MODEL, "top_k": top_k}) as span:
        try:
            reranked = _call_jina_rerank(query=query, candidates=ranked, top_k=top_k, model=JINA_RERANK_MODEL)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rerank failed, keeping the fused order: %s", exc)
            span.fail(exc)
            span.warn("rerank_fallback")
            return ranked[:top_k]
        span.output = {"ranked": [
            {"article_id": getattr(item.get("article"), "article_id", None), "score": item["rerank_score"]}
            for item in reranked
        ]}
        return reranked

