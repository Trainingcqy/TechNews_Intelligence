"""Connects an evaluation process to a snapshot database.

Evaluation writes request records and follows into the database it is connected to, so it must never run on
production. A snapshot built by scripts/db/snapshot_eval.sh carries a one-row table public.eval_snapshot; the
production database has no such table, and connect() exits when the table is missing.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime

import psycopg2.errors

import common.db
from common import script_env


@dataclass(frozen=True)
class Snapshot:
    name: str
    taken_at: datetime  # timezone-aware
    source_db: str
    articles: int


def connect(db: str, *, idle_connections: int = 1) -> Snapshot:
    """Point the process at database `db` and return its snapshot row; exit unless it is a snapshot. The pool keeps
    `idle_connections` connections open between uses."""
    if common.db.is_pool_open():
        raise SystemExit(
            f"cannot connect to {db}: the database pool is already open, so the process is connected to "
            "another database"
        )
    # Set before load_env, which keeps variables already present, so the given name wins over .env.
    os.environ["DB_NAME"] = db
    script_env.load_env()
    common.db.init_db_pool(minconn=idle_connections)
    try:
        with common.db.db_cursor() as (_, cur):
            cur.execute("SELECT name, taken_at, source_db, articles FROM public.eval_snapshot")
            rows = cur.fetchall()
    except psycopg2.errors.UndefinedTable:
        raise SystemExit(f"{db} is not an evaluation snapshot: table public.eval_snapshot does not exist") from None
    if len(rows) != 1:
        raise SystemExit(f"{db} is not a valid evaluation snapshot: public.eval_snapshot has {len(rows)} rows")
    name, taken_at, source_db, articles = rows[0]
    return Snapshot(name=name, taken_at=taken_at, source_db=source_db, articles=articles)
