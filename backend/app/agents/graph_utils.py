"""
graph_utils.py  -  small helpers shared by ALL our LangGraph agents.

1. get_checkpointer()   -> where a paused graph saves its state.
2. checkpoint_db_url()  -> the Postgres URL IF the checkpointer really connected (else "").
3. pending_interrupt()  -> "is this graph waiting for a human? what is it asking?"

WHAT CHANGED (fixes empty "Email approvals" + 30 s / HTTP 500 on /api/admin/followups):
    OLD: if CHECKPOINT_DB_URL was set but unreachable (e.g. it pointed to localhost:5432 on Render),
         PostgresSaver.setup() waited 30 s and raised. lru_cache does NOT cache exceptions, so every
         request / call-end built a NEW ConnectionPool (pool-2, pool-3 ... pool-22 in your log), and
         every leaked pool kept retrying localhost forever. Result: 500 errors, no draft ever saved.
    NEW: - the URL is cleaned (+psycopg2 removed) and a localhost URL is reported loudly
         - the pool is opened with a 10 s timeout and CLOSED if it fails (no leaked pools)
         - the result (success OR fallback) is cached ONCE, so we never retry per request
         - if Postgres is unreachable we fall back to MemorySaver and log an ERROR.
           (Set REQUIRE_CHECKPOINT_DB=true to crash at startup instead of falling back.)
"""

import logging
import os
from urllib.parse import urlparse

from langgraph.checkpoint.memory import MemorySaver

logger = logging.getLogger(__name__)

_CHECKPOINTER = None      # cached result (Postgres saver OR MemorySaver)
_ACTIVE_DB_URL = ""       # set only when Postgres really connected


def _clean_url(url: str) -> str:
    """psycopg needs a plain postgresql:// address (not the SQLAlchemy +psycopg2 one)."""
    url = url.strip().strip('"').strip("'")
    for prefix in ("postgresql+psycopg2://", "postgresql+psycopg://"):
        if url.startswith(prefix):
            url = "postgresql://" + url[len(prefix):]
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def _build_postgres_saver(db_url: str):
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    pool_kwargs = dict(
        conninfo=db_url,
        min_size=1,
        max_size=5,
        timeout=10,                 # give up after 10 s, not 30 s
        max_idle=300,               # drop idle connections before Neon closes them
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,                 # open it ourselves so we can close it on failure
    )
    check = getattr(ConnectionPool, "check_connection", None)   # psycopg_pool >= 3.2
    if check:
        pool_kwargs["check"] = check

    pool = ConnectionPool(**pool_kwargs)
    try:
        pool.open(wait=True, timeout=10)
        saver = PostgresSaver(pool)
        saver.setup()               # creates the checkpoint tables if missing
    except Exception:
        pool.close()                # stop the background workers: no more log spam
        raise
    return saver


def get_checkpointer():
    """Build the checkpointer ONCE per process and reuse it (also caches a fallback)."""
    global _CHECKPOINTER, _ACTIVE_DB_URL
    if _CHECKPOINTER is not None:
        return _CHECKPOINTER

    raw = os.getenv("CHECKPOINT_DB_URL", "")
    if not raw.strip():
        logger.warning("CHECKPOINT_DB_URL is empty -> using MemorySaver (approvals lost on restart).")
        _CHECKPOINTER = MemorySaver()
        return _CHECKPOINTER

    db_url = _clean_url(raw)
    host = (urlparse(db_url).hostname or "").lower()
    if host in ("", "localhost", "127.0.0.1", "::1"):
        logger.error(
            "CHECKPOINT_DB_URL points to %r. On Render this can never work. "
            "Set it to your Neon connection string.", host or "(no host)")

    try:
        _CHECKPOINTER = _build_postgres_saver(db_url)
        _ACTIVE_DB_URL = db_url
        logger.info("Checkpointer: PostgreSQL connected (host=%s)", host)
    except Exception:
        logger.exception("Checkpointer: PostgreSQL FAILED (host=%s)", host)
        if os.getenv("REQUIRE_CHECKPOINT_DB", "").lower() == "true":
            raise
        logger.error("Falling back to MemorySaver. Approvals will be lost on restart.")
        _CHECKPOINTER = MemorySaver()
    return _CHECKPOINTER


def checkpoint_db_url() -> str:
    """The Postgres URL if the checkpointer is really using it, else ''.
    Use this (not os.getenv) for the duplicate-send table so it never hits a dead URL."""
    get_checkpointer()
    return _ACTIVE_DB_URL


def pending_interrupt(graph, config: dict):
    """
    Return what the graph is waiting for, or None if it is not paused.

    When a node calls interrupt({...}), the graph stops. The dictionary we
    passed to interrupt() is stored in the saved state. This function reads it
    back, so our API can show it to a human (for example: the email draft).
    """
    snapshot = graph.get_state(config)      # the latest saved state of this run
    for task in snapshot.tasks:             # each unfinished step is a "task"
        if task.interrupts:
            return task.interrupts[0].value
    return None