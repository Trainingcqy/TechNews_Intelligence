"""Postgres-only hybrid retrieval primitives.

This module implements the shared SQL pipeline used by query-oriented retrieval:

    FTS rank + pgvector rank + exact match of the query + RRF fusion.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import datetime
from typing import Any

from .literal import exact_pattern, literal_match, name_spellings
from .stories import ARTICLE_COLUMNS, ARTICLE_JOINS, article_from_row


RRF_K = 60
LEXICAL_WEIGHT = 1.0
SEMANTIC_WEIGHT = 1.0
EXACT_WEIGHT = 0.7

# With reranking on, the pool handed to the reranker is CANDIDATE_MULTIPLIER times the result limit, CANDIDATE_MAX
# articles at most. To fill a pool, the semantic channel fetches CANDIDATE_MULTIPLIER times its size and the lexical
# and exact channels 4 times, each capped at CANDIDATE_MAX but never below the pool size.
CANDIDATE_MULTIPLIER = 6
CANDIDATE_MAX = 72
# A candidate that only the semantic channel found is dropped below this similarity.
SIM_FLOOR = 0.20

_TRGM_THRESHOLD = 0.42

_FILTERS = """
              AND a.status = 'ready'
              AND (%(topic)s::text IS NULL OR a.topics @> ARRAY[%(topic)s::text])
              AND (%(kinds)s::text[] IS NULL OR a.kind = ANY(%(kinds)s::text[]))
              AND (%(publisher_kind)s::text IS NULL OR p.kind = %(publisher_kind)s)
              AND (%(seen_after)s::timestamptz IS NULL OR EXISTS (SELECT 1 FROM news.story_member sm
                   WHERE sm.article_id = a.article_id AND sm.assigned_at > %(seen_after)s))
              AND (%(exclude_url_keys)s::text[] IS NULL OR a.url_key <> ALL(%(exclude_url_keys)s::text[]))"""

_TRGM_HIT = "similarity(LOWER(COALESCE(a.title, '')), LOWER(q.raw_query)) >= %(trgm_threshold)s"


def clamp_int(value: int, minimum: int, maximum: int) -> int:
    try:
        n = int(value)
    except Exception:
        n = minimum
    return max(minimum, min(maximum, n))


def _vector_literal(query_vec: list[float] | None) -> str | None:
    if not query_vec:
        return None
    return "[" + ",".join(str(v) for v in query_vec) + "]"


def _channel_limits(limit: int) -> tuple[int, int, int]:
    pool_limit = clamp_int(limit, 1, 500)
    channel_limit = max(pool_limit, min(pool_limit * 4, CANDIDATE_MAX))
    semantic_limit = max(pool_limit, min(pool_limit * CANDIDATE_MULTIPLIER, CANDIDATE_MAX))
    return pool_limit, channel_limit, semantic_limit


def fetch_hybrid_rows(
    cur,
    *,
    query: str,
    limit: int,
    query_vec: list[float] | None,
    start_at: datetime,
    end_at: datetime,
    topic: str | None = None,
    kinds: tuple[str, ...] | None = None,
    publisher_kind: str | None = None,
    seen_after: datetime | None = None,
    exclude_url_keys: Collection[str] = (),
    matches_any_term: bool = False,
) -> list[tuple]:
    """Execute the hybrid RRF SQL; each row is ARTICLE_COLUMNS followed by the five score columns.

    The lexical channel matches articles containing every word of the query; with matches_any_term, articles
    containing any word, ranked first by how many of the words they contain."""
    query_clean = (query or "").strip()
    if not query_clean:
        return []

    result_limit, lexical_limit, semantic_limit = _channel_limits(limit)

    query_vec_literal = _vector_literal(query_vec)
    has_vector = bool(query_vec_literal)

    if matches_any_term:
        # The simple configuration keeps stop words, so a word is dropped when the english one finds no lexeme in it.
        # A negated word such as -openai is dropped too: on its own it would match every article without that word.
        terms_cte = """terms AS (
            SELECT websearch_to_tsquery('english', w.word) || websearch_to_tsquery('simple', w.word) AS term
            FROM unnest(%(words)s::text[]) AS w(word)
            WHERE numnode(websearch_to_tsquery('english', w.word)) > 0
              AND querytree(websearch_to_tsquery('english', w.word)) <> 'T'
        ),
        """
        tsq = "(SELECT string_agg('(' || term::text || ')', ' | ')::tsquery FROM terms)"
        matched_terms = "\n                (SELECT count(*) FROM terms t WHERE a.search_tsv @@ t.term) AS matched_terms,"
        lexical_order = "matched_terms DESC, "
    else:
        terms_cte = ""
        tsq = """(SELECT string_agg('(' || (websearch_to_tsquery('english', s) || websearch_to_tsquery('simple', s))::text || ')', ' | ')::tsquery
                    FROM unnest(%(spellings)s::text[]) AS s
                    WHERE numnode(websearch_to_tsquery('english', s) || websearch_to_tsquery('simple', s)) > 0)"""
        matched_terms = ""
        lexical_order = ""

    pattern = exact_pattern(query_clean)
    title_hit = literal_match("a.title", pattern, "q.raw_query")
    summary_hit = literal_match("COALESCE(a.summary, '')", pattern, "q.raw_query")

    semantic_cte = f"""
        semantic AS (
            SELECT
                a.article_id,
                ROW_NUMBER() OVER (ORDER BY e.embedding <=> %(query_vec)s::vector, a.event_at DESC) AS semantic_rank,
                (1 - (e.embedding <=> %(query_vec)s::vector))::float AS semantic_score
            FROM news.article a
            JOIN news.publisher p ON p.publisher_id = a.publisher_id
            JOIN news.article_embedding e ON e.article_id = a.article_id
            WHERE a.event_at >= %(start_at)s AND a.event_at < %(end_at)s{_FILTERS}
            ORDER BY e.embedding <=> %(query_vec)s::vector
            LIMIT %(semantic_limit)s
        )
    """ if has_vector else """
        semantic AS (
            SELECT
                NULL::bigint AS article_id,
                NULL::bigint AS semantic_rank,
                NULL::float AS semantic_score
            WHERE FALSE
        )
    """

    sql = f"""
        WITH {terms_cte}q AS (
            SELECT
                %(query)s::text AS raw_query,
                {tsq} AS tsq
        ),
        lexical_ranked AS (
            SELECT
                a.article_id,
                ts_rank_cd(a.search_tsv, q.tsq, 32)::float AS text_score,{matched_terms}
                a.event_at
            FROM q
            JOIN news.article a ON numnode(q.tsq) > 0 AND a.search_tsv @@ q.tsq
            JOIN news.publisher p ON p.publisher_id = a.publisher_id
            WHERE a.event_at >= %(start_at)s AND a.event_at < %(end_at)s{_FILTERS}
            ORDER BY {lexical_order}text_score DESC, a.event_at DESC
            LIMIT %(lexical_limit)s
        ),
        lexical AS (
            SELECT
                article_id,
                ROW_NUMBER() OVER (ORDER BY {lexical_order}text_score DESC, event_at DESC) AS lexical_rank,
                text_score
            FROM lexical_ranked
        ),
        {semantic_cte},
        exact_source AS (
            SELECT
                a.article_id,
                (CASE
                    WHEN {title_hit} THEN 2.0
                    WHEN {_TRGM_HIT} THEN 1.4
                    WHEN {summary_hit} THEN 0.8
                    ELSE 0.0
                END)::float AS exact_score,
                a.event_at
            FROM q
            JOIN news.article a ON {title_hit} OR {_TRGM_HIT} OR {summary_hit}
            JOIN news.publisher p ON p.publisher_id = a.publisher_id
            WHERE a.event_at >= %(start_at)s AND a.event_at < %(end_at)s{_FILTERS}
            ORDER BY exact_score DESC, a.event_at DESC
            LIMIT %(lexical_limit)s
        ),
        exact AS (
            SELECT
                article_id,
                ROW_NUMBER() OVER (ORDER BY exact_score DESC, event_at DESC) AS exact_rank,
                exact_score
            FROM exact_source
        ),
        fused_ids AS (
            SELECT article_id FROM lexical
            UNION
            SELECT article_id FROM semantic
            UNION
            SELECT article_id FROM exact
        ),
        fused AS (
            SELECT
                u.article_id,
                (
                    COALESCE(%(lexical_weight)s::float / (%(rrf_k)s::float + l.lexical_rank::float), 0.0)
                  + COALESCE(%(semantic_weight)s::float / (%(rrf_k)s::float + s.semantic_rank::float), 0.0)
                  + COALESCE(%(exact_weight)s::float / (%(rrf_k)s::float + x.exact_rank::float), 0.0)
                )::float AS rrf_score,
                COALESCE(l.text_score, 0.0)::float AS text_score,
                COALESCE(s.semantic_score, 0.0)::float AS semantic_score,
                COALESCE(x.exact_score, 0.0)::float AS exact_score
            FROM fused_ids u
            LEFT JOIN lexical l ON l.article_id = u.article_id
            LEFT JOIN semantic s ON s.article_id = u.article_id
            LEFT JOIN exact x ON x.article_id = u.article_id
        )
        SELECT
            {ARTICLE_COLUMNS},
            f.rrf_score AS score,
            COALESCE(f.text_score, 0.0)::float AS text_score,
            COALESCE(f.semantic_score, 0.0)::float AS semantic_score,
            COALESCE(f.exact_score, 0.0)::float AS exact_score,
            GREATEST(
                COALESCE(f.semantic_score, 0.0)::float,
                CASE
                    WHEN COALESCE(f.exact_score, 0.0) > 0.0
                        THEN (COALESCE(f.exact_score, 0.0)::float / (1.0 + COALESCE(f.exact_score, 0.0)::float))
                    ELSE 0.0
                END,
                CASE
                    WHEN COALESCE(f.text_score, 0.0) > 0.0
                        THEN (COALESCE(f.text_score, 0.0)::float / (1.0 + COALESCE(f.text_score, 0.0)::float))
                    ELSE 0.0
                END
            )::float AS match_score
        FROM fused f
        JOIN news.article a ON a.article_id = f.article_id
        {ARTICLE_JOINS}
        WHERE (
            f.semantic_score = 0.0
            OR f.semantic_score >= %(sim_floor)s::float
            OR f.text_score > 0.0
            OR f.exact_score > 0.0
        )
        ORDER BY score DESC, a.event_at DESC
        LIMIT %(result_limit)s
    """

    cur.execute(
        sql,
        {
            "query": query_clean,
            "spellings": name_spellings(query_clean),
            "words": query_clean.split(),
            "start_at": start_at,
            "end_at": end_at,
            "topic": topic,
            # psycopg2 adapts a tuple to a row literal, not an array.
            "kinds": list(kinds) if kinds is not None else None,
            "publisher_kind": publisher_kind,
            "seen_after": seen_after,
            "exclude_url_keys": list(exclude_url_keys) or None,
            "query_vec": query_vec_literal,
            "lexical_limit": lexical_limit,
            "semantic_limit": semantic_limit,
            "result_limit": result_limit,
            "rrf_k": RRF_K,
            "lexical_weight": LEXICAL_WEIGHT,
            "semantic_weight": SEMANTIC_WEIGHT,
            "exact_weight": EXACT_WEIGHT,
            "trgm_threshold": _TRGM_THRESHOLD,
            "exact_pattern": pattern,
            "sim_floor": SIM_FLOOR,
        },
    )
    return list(cur.fetchall())


def candidate_from_row(row: tuple) -> dict[str, Any]:
    """{"article": Article, "score": float, "text_score": float,
        "semantic_score": float, "exact_score": float, "match_score": float,
        "title": str, "summary": str, "source_type": str, "url": str}"""
    article = article_from_row(row)
    score, text_score, semantic_score, exact_score, match_score = (float(v or 0.0) for v in row[-5:])
    return {
        "article": article,
        "score": score,
        "text_score": text_score,
        "semantic_score": semantic_score,
        "exact_score": exact_score,
        "match_score": match_score,
        "title": article.title,
        "summary": article.summary,
        "source_type": article.publisher,
        "url": article.url,
    }
