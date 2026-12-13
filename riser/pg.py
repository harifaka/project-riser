"""PostgreSQL storage layer for the ``saas`` mode.

A thread-local connection is used so each request/worker thread owns its own
connection (no shared mutable cursor state). The schema is created idempotently
on first use and includes the ``vector`` extension (provided by the pgvector
image cloud-zephyr provisions), full-text search and HNSW vector indexes.
"""
from __future__ import annotations

import json
import threading
from typing import Any, Iterable, Optional

import psycopg
from pgvector.psycopg import register_vector

from . import config

_VECTOR = "vector(1024)"

_local = threading.local()


def _connect():
    if not config.DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured (required in saas mode).")
    conn = psycopg.connect(config.DATABASE_URL, autocommit=True)
    register_vector(conn)
    return conn


def get_conn() -> psycopg.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None or conn.closed:
        conn = _connect()
        _local.conn = conn
    return conn


def close_conn() -> None:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None


def query(sql: str, params: Optional[Iterable[Any]] = None):
    """Run a statement and return the row list (dicts)."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params) if params is not None else None)
        if cur.description is None:
            return []
        columns = [col.name for col in cur.description]
        return [dict(zip(columns, row)) for row in cur.fetchall()]


def execute(sql: str, params: Optional[Iterable[Any]] = None) -> int:
    """Run a statement; returns the rowcount."""
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params) if params is not None else None)
        return cur.rowcount


def fetch_one(sql: str, params: Optional[Iterable[Any]] = None) -> Optional[dict]:
    conn = get_conn()
    with conn.cursor() as cur:
        cur.execute(sql, tuple(params) if params is not None else None)
        if cur.description is None:
            return None
        columns = [col.name for col in cur.description]
        row = cur.fetchone()
        return dict(zip(columns, row)) if row is not None else None


# --------------------------------------------------------------------------
# Vector helpers
# --------------------------------------------------------------------------
def vec_literal(vec: Iterable[float]) -> str:
    """Format a float list as a PostgreSQL ``vector`` literal."""
    return "[" + ",".join(str(round(float(x), 6)) for x in vec) + "]"


def vec_from_row(row: dict, column: str = "embedding") -> Optional[list[float]]:
    """Read a pgvector value back as a list of floats."""
    value = row.get(column)
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip().strip("[]")
        if not value:
            return None
        return [float(x) for x in value.split(",")]
    return [float(x) for x in value]


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------
SCHEMA = [
    # idempotent extension (the image already ships pgvector, but be explicit)
    "CREATE EXTENSION IF NOT EXISTS vector",
    """
    CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        github_id BIGINT UNIQUE,
        login TEXT NOT NULL,
        name TEXT,
        email TEXT,
        avatar_url TEXT,
        access_token_encrypted TEXT,
        refresh_token_encrypted TEXT,
        token_expires_at TIMESTAMPTZ,
        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_login_at TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tags (
        id TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        color TEXT NOT NULL DEFAULT '#60a5fa',
        embedding vector(1024),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repos (
        id BIGINT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        full_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        content_hash TEXT,
        tag_fingerprint TEXT,
        profile JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chats (
        id TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        source TEXT,
        title TEXT,
        summary TEXT,
        language TEXT,
        closure_reason TEXT,
        created_on DATE,
        text TEXT NOT NULL DEFAULT '',
        messages JSONB NOT NULL DEFAULT '[]'::jsonb,
        tags JSONB NOT NULL DEFAULT '{}'::jsonb,
        is_mixed BOOLEAN NOT NULL DEFAULT FALSE,
        shift_points JSONB NOT NULL DEFAULT '[]'::jsonb,
        source_file TEXT,
        media JSONB NOT NULL DEFAULT '[]'::jsonb,
        search tsvector,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_chunks (
        id BIGSERIAL PRIMARY KEY,
        chat_id TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        chunk_index INT NOT NULL,
        text TEXT NOT NULL,
        embedding vector(1024),
        UNIQUE (user_id, chat_id, chunk_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repo_chat_links (
        repo_id BIGINT NOT NULL,
        chat_id TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        fingerprint TEXT NOT NULL,
        score REAL,
        reason TEXT,
        pinned BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (user_id, repo_id, fingerprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS repo_docs (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        repo_id BIGINT NOT NULL,
        file_path TEXT NOT NULL,
        chunk_index INT NOT NULL,
        text TEXT NOT NULL,
        embedding vector(1024),
        commit_sha TEXT,
        pushed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (user_id, repo_id, file_path, chunk_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tag_assignments (
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        bucket TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        tag_id TEXT NOT NULL,
        PRIMARY KEY (user_id, bucket, entity_id, tag_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS job_queue (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        payload JSONB NOT NULL DEFAULT '{}'::jsonb,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INT NOT NULL DEFAULT 0,
        error TEXT,
        progress REAL NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        claimed_at TIMESTAMPTZ,
        started_at TIMESTAMPTZ,
        completed_at TIMESTAMPTZ
    )
    """,
]

INDEXES = [
    "CREATE INDEX IF NOT EXISTS idx_chats_user_created ON chats (user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_repos_user ON repos (user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_chunks_chat ON chat_chunks (user_id, chat_id)",
    "CREATE INDEX IF NOT EXISTS idx_docs_repo ON repo_docs (user_id, repo_id)",
    "CREATE INDEX IF NOT EXISTS idx_links_repo ON repo_chat_links (user_id, repo_id)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON job_queue (status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_user ON job_queue (user_id, created_at DESC)",
    # Full-text search: titles, summaries and message bodies.
    "CREATE INDEX IF NOT EXISTS idx_chats_search ON chats USING GIN (search)",
    # Vector search: HNSW cosine over 1024-dim chunk embeddings.
    "CREATE INDEX IF NOT EXISTS idx_chunks_embedding ON chat_chunks "
    "USING hnsw (embedding vector_cosine_ops)",
    "CREATE INDEX IF NOT EXISTS idx_docs_embedding ON repo_docs "
    "USING hnsw (embedding vector_cosine_ops)",
    "CREATE INDEX IF NOT EXISTS idx_tags_embedding ON tags USING hnsw (embedding vector_cosine_ops)",
]

_migrated = threading.Event()


def ensure_schema() -> None:
    if _migrated.is_set():
        return
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            for statement in SCHEMA:
                cur.execute(statement)
            for statement in INDEXES:
                cur.execute(statement)
    except Exception:
        # A fresh connection may be needed if the previous one was closed.
        _local.conn = None
        raise
    _migrated.set()


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)
