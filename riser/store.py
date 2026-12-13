"""User-scoped PostgreSQL data access for the ``saas`` mode.

Every query is scoped by ``user_id``; no function here ever crosses tenants.
Secrets (OAuth tokens, DeepSeek key) are encrypted by the caller (see
``riser.auth`` / ``riser.crypto``) or stored encrypted here where noted.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from . import config, crypto, pg

# --------------------------------------------------------------------------
# Admin settings (global, not per-user)
# --------------------------------------------------------------------------
def get_admin_settings() -> Dict[str, Any]:
    pg.ensure_schema()
    rows = pg.query("SELECT key, value FROM admin_settings")
    raw = {row["key"]: row["value"] for row in rows}
    settings: Dict[str, Any] = dict(config.DEFAULT_SETTINGS)
    for key, value in raw.items():
        if key in settings:
            settings[key] = value
    # Decrypt the DeepSeek key for in-process use.
    if settings.get("deepseek_api_key"):
        settings["deepseek_api_key"] = crypto.decrypt_text(
            config.SECRET_KEY, settings["deepseek_api_key"]
        )
    return settings


def set_admin_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    pg.ensure_schema()
    allowed = set(config.DEFAULT_SETTINGS.keys())
    for key, value in updates.items():
        if key not in allowed:
            continue
        if key in config.SECRET_SETTINGS and value:
            value = crypto.encrypt_text(config.SECRET_KEY, str(value))
        elif key in config.SECRET_SETTINGS and not value:
            value = ""
        pg.execute(
            "INSERT INTO admin_settings (key, value, updated_at) VALUES (%s, %s, now()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            (key, "" if value is None else str(value)),
        )
    return get_admin_settings()


# --------------------------------------------------------------------------
# Tags
# --------------------------------------------------------------------------
def list_tags(user_id: int) -> List[dict]:
    pg.ensure_schema()
    rows = pg.query(
        "SELECT id, name, notes, color, embedding FROM tags WHERE user_id = %s ORDER BY name",
        (user_id,),
    )
    out = []
    for row in rows:
        tag = {
            "id": row["id"],
            "name": row["name"],
            "notes": row["notes"] or "",
            "color": row["color"] or "#60a5fa",
        }
        if row.get("embedding") is not None:
            tag["embedding"] = pg.vec_from_row(row)
        out.append(tag)
    return out


def upsert_tag(user_id: int, tag: dict, embedding: Optional[List[float]] = None) -> None:
    pg.ensure_schema()
    embedding_literal = pg.vec_literal(embedding) if embedding else None
    if embedding_literal is not None:
        pg.execute(
            "INSERT INTO tags (id, user_id, name, notes, color, embedding, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s::vector, now()) "
            "ON CONFLICT (user_id, id) DO UPDATE SET name=EXCLUDED.name, "
            "notes=EXCLUDED.notes, color=EXCLUDED.color, embedding=EXCLUDED.embedding, "
            "updated_at=now()",
            (
                tag["id"],
                user_id,
                tag["name"],
                tag.get("notes") or "",
                tag.get("color") or "#60a5fa",
                embedding_literal,
            ),
        )
    else:
        pg.execute(
            "INSERT INTO tags (id, user_id, name, notes, color, updated_at) "
            "VALUES (%s,%s,%s,%s,%s, now()) "
            "ON CONFLICT (user_id, id) DO UPDATE SET name=EXCLUDED.name, "
            "notes=EXCLUDED.notes, color=EXCLUDED.color, updated_at=now()",
            (
                tag["id"],
                user_id,
                tag["name"],
                tag.get("notes") or "",
                tag.get("color") or "#60a5fa",
            ),
        )


def delete_tag(user_id: int, tag_id: str) -> None:
    pg.execute("DELETE FROM tags WHERE user_id = %s AND id = %s", (user_id, tag_id))
    pg.execute(
        "DELETE FROM tag_assignments WHERE user_id = %s AND tag_id = %s",
        (user_id, tag_id),
    )


def replace_tags(user_id: int, tags: List[dict]) -> None:
    """Full sync: delete the user's tags and re-insert (preserving embeddings)."""
    pg.ensure_schema()
    pg.execute("DELETE FROM tags WHERE user_id = %s", (user_id,))
    for tag in tags:
        upsert_tag(user_id, tag, embedding=tag.get("embedding"))


# --------------------------------------------------------------------------
# Repos
# --------------------------------------------------------------------------
_REPO_SCALARS = ("id", "full_name", "status", "content_hash", "tag_fingerprint", "updated_at")


def load_repos(user_id: int) -> List[dict]:
    pg.ensure_schema()
    rows = pg.query(
        "SELECT id, full_name, status, content_hash, tag_fingerprint, profile, updated_at "
        "FROM repos WHERE user_id = %s",
        (user_id,),
    )
    out = []
    for row in rows:
        profile = row.get("profile") or {}
        if isinstance(profile, str):
            profile = json.loads(profile)
        repo = dict(profile) if isinstance(profile, dict) else {}
        repo["id"] = int(row["id"])
        repo["full_name"] = row["full_name"]
        repo["status"] = row["status"]
        repo["content_hash"] = row["content_hash"]
        repo["tag_fingerprint"] = row["tag_fingerprint"]
        repo["updated_at"] = row["updated_at"].isoformat() if row.get("updated_at") else repo.get("updated_at")
        out.append(repo)
    return out


def upsert_repos(user_id: int, repos: List[dict]) -> None:
    pg.ensure_schema()
    for repo in repos:
        profile = {k: v for k, v in repo.items() if k not in _REPO_SCALARS}
        profile.pop("commits", None)
        updated_at = repo.get("updated_at")
        pg.execute(
            "INSERT INTO repos (id, user_id, full_name, status, content_hash, tag_fingerprint, profile, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (user_id, id) DO UPDATE SET full_name=EXCLUDED.full_name, "
            "status=EXCLUDED.status, content_hash=EXCLUDED.content_hash, "
            "tag_fingerprint=EXCLUDED.tag_fingerprint, profile=EXCLUDED.profile, "
            "updated_at=EXCLUDED.updated_at",
            (
                int(repo.get("id")),
                user_id,
                repo.get("full_name") or repo.get("name") or "",
                repo.get("status") or "pending",
                repo.get("content_hash"),
                repo.get("tag_fingerprint"),
                pg.json_dumps(profile),
                updated_at,
            ),
        )


def delete_all_repos(user_id: int) -> None:
    pg.execute("DELETE FROM repos WHERE user_id = %s", (user_id,))


# --------------------------------------------------------------------------
# Chats
# --------------------------------------------------------------------------
def _chat_row_to_dict(row: dict) -> dict:
    def load_json(value, default):
        if value is None:
            return default
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return default
        return value

    return {
        "id": row["id"],
        "source": row["source"],
        "title": row["title"],
        "summary": row["summary"],
        "language": row["language"],
        "closure_reason": row["closure_reason"],
        "created_on": row["created_on"].isoformat() if row.get("created_on") else None,
        "text": row["text"] or "",
        "messages": load_json(row.get("messages"), []),
        "tags": load_json(row.get("tags"), {}),
        "is_mixed": bool(row.get("is_mixed")),
        "shift_points": load_json(row.get("shift_points"), []),
        "source_file": row.get("source_file"),
        "media": load_json(row.get("media"), []),
    }


def list_chats(user_id: int) -> List[dict]:
    pg.ensure_schema()
    rows = pg.query(
        "SELECT id, source, title, summary, language, closure_reason, created_on, "
        "text, messages, tags, is_mixed, shift_points, source_file, media "
        "FROM chats WHERE user_id = %s ORDER BY created_at DESC",
        (user_id,),
    )
    return [_chat_row_to_dict(row) for row in rows]


def get_chat(user_id: int, chat_id: str) -> Optional[dict]:
    row = pg.fetch_one(
        "SELECT id, source, title, summary, language, closure_reason, created_on, "
        "text, messages, tags, is_mixed, shift_points, source_file, media "
        "FROM chats WHERE user_id = %s AND id = %s",
        (user_id, chat_id),
    )
    return _chat_row_to_dict(row) if row else None


def delete_chats_by_source(user_id: int, source_file: str) -> List[dict]:
    """Delete chats for a source file; returns the deleted chat ids."""
    rows = pg.query(
        "SELECT id FROM chats WHERE user_id = %s AND source_file = %s",
        (user_id, source_file),
    )
    ids = [row["id"] for row in rows]
    for chat_id in ids:
        pg.execute(
            "DELETE FROM chat_chunks WHERE user_id = %s AND chat_id = %s",
            (user_id, chat_id),
        )
        pg.execute(
            "DELETE FROM repo_chat_links WHERE user_id = %s AND chat_id = %s",
            (user_id, chat_id),
        )
        pg.execute(
            "DELETE FROM tag_assignments WHERE user_id = %s AND bucket = 'chats' AND entity_id = %s",
            (user_id, chat_id),
        )
    pg.execute(
        "DELETE FROM chats WHERE user_id = %s AND source_file = %s",
        (user_id, source_file),
    )
    return [{"id": chat_id} for chat_id in ids]


def upsert_chat(user_id: int, chat: dict) -> None:
    pg.ensure_schema()
    search_text = " ".join(
        filter(None, [chat.get("title") or "", chat.get("summary") or "", chat.get("text") or ""])
    )
    pg.execute(
        "INSERT INTO chats (id, user_id, source, title, summary, language, closure_reason, "
        "created_on, text, messages, tags, is_mixed, shift_points, source_file, media, search) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_tsvector('simple', %s)) "
        "ON CONFLICT (user_id, id) DO UPDATE SET source=EXCLUDED.source, title=EXCLUDED.title, "
        "summary=EXCLUDED.summary, language=EXCLUDED.language, closure_reason=EXCLUDED.closure_reason, "
        "created_on=EXCLUDED.created_on, text=EXCLUDED.text, messages=EXCLUDED.messages, "
        "tags=EXCLUDED.tags, is_mixed=EXCLUDED.is_mixed, shift_points=EXCLUDED.shift_points, "
        "source_file=EXCLUDED.source_file, media=EXCLUDED.media, search=EXCLUDED.search",
        (
            chat["id"],
            user_id,
            chat.get("source"),
            chat.get("title"),
            chat.get("summary"),
            chat.get("language"),
            chat.get("closure_reason"),
            chat.get("created_on"),
            chat.get("text") or "",
            pg.json_dumps(chat.get("messages") or []),
            pg.json_dumps(chat.get("tags") or {}),
            bool(chat.get("is_mixed")),
            pg.json_dumps(chat.get("shift_points") or []),
            chat.get("source_file"),
            pg.json_dumps(chat.get("media") or []),
            search_text,
        ),
    )


def list_chat_sources(user_id: int) -> List[dict]:
    """Distinct imported sources (for the "Imported Files" panel)."""
    rows = pg.query(
        "SELECT source_file, source, max(created_at) AS uploaded_at FROM chats "
        "WHERE user_id = %s AND source_file IS NOT NULL GROUP BY source_file, source "
        "ORDER BY uploaded_at DESC",
        (user_id,),
    )
    return [
        {
            "name": row["source_file"],
            "type": row["source"] or "Unknown",
            "size": 0,
            "uploaded_at": row["uploaded_at"].strftime("%Y-%m-%d %H:%M:%S UTC")
            if row.get("uploaded_at")
            else "",
        }
        for row in rows
    ]


def replace_chunks(
    user_id: int, chat_id: str, chunks: List[dict]
) -> None:
    """``chunks`` is a list of ``{text, embedding}``; order preserved by index."""
    pg.execute(
        "DELETE FROM chat_chunks WHERE user_id = %s AND chat_id = %s",
        (user_id, chat_id),
    )
    for index, chunk in enumerate(chunks):
        embedding = chunk.get("embedding")
        if not embedding:
            continue
        pg.execute(
            "INSERT INTO chat_chunks (chat_id, user_id, chunk_index, text, embedding) "
            "VALUES (%s,%s,%s,%s,%s::vector)",
            (
                chat_id,
                user_id,
                index,
                chunk.get("text") or "",
                pg.vec_literal(embedding),
            ),
        )


def list_chunks(user_id: int, chat_id: str) -> List[dict]:
    rows = pg.query(
        "SELECT chunk_index, text, embedding FROM chat_chunks "
        "WHERE user_id = %s AND chat_id = %s ORDER BY chunk_index",
        (user_id, chat_id),
    )
    out = []
    for row in rows:
        out.append(
            {
                "index": row["chunk_index"],
                "text": row["text"],
                "embedding": pg.vec_from_row(row),
            }
        )
    return out


# --------------------------------------------------------------------------
# Repository Markdown docs (pgvector)
# --------------------------------------------------------------------------
def replace_repo_docs(
    user_id: int,
    repo_id: int,
    docs: List[dict],
    commit_sha: Optional[str] = None,
    pushed_at: Optional[str] = None,
) -> None:
    """Replace one repo's doc chunks; raw files never leave RAM."""
    pg.ensure_schema()
    pg.execute(
        "DELETE FROM repo_docs WHERE user_id = %s AND repo_id = %s",
        (user_id, repo_id),
    )
    for doc in docs:
        embedding = doc.get("embedding")
        if not embedding:
            continue
        pg.execute(
            "INSERT INTO repo_docs "
            "(user_id, repo_id, file_path, chunk_index, text, embedding, commit_sha, pushed_at) "
            "VALUES (%s,%s,%s,%s,%s,%s::vector,%s,%s)",
            (
                user_id,
                int(repo_id),
                doc.get("file_path") or "README.md",
                int(doc.get("chunk_index") or 0),
                doc.get("text") or "",
                pg.vec_literal(embedding),
                commit_sha,
                pushed_at,
            ),
        )


def repo_docs_commit(user_id: int, repo_id: int) -> Optional[str]:
    pg.ensure_schema()
    row = pg.fetch_one(
        "SELECT commit_sha FROM repo_docs WHERE user_id = %s AND repo_id = %s "
        "AND commit_sha IS NOT NULL LIMIT 1",
        (user_id, repo_id),
    )
    return row.get("commit_sha") if row else None


def delete_repo_docs(user_id: int, repo_id: int) -> None:
    pg.execute(
        "DELETE FROM repo_docs WHERE user_id = %s AND repo_id = %s",
        (user_id, repo_id),
    )


def list_repo_docs(user_id: int, repo_id: int, limit: int = 8) -> List[dict]:
    rows = pg.query(
        "SELECT file_path, chunk_index, text, commit_sha, pushed_at FROM repo_docs "
        "WHERE user_id = %s AND repo_id = %s ORDER BY file_path, chunk_index LIMIT %s",
        (user_id, repo_id, limit),
    )
    return [
        {
            "file_path": row["file_path"],
            "chunk_index": row["chunk_index"],
            "text": row["text"] or "",
            "commit_sha": row.get("commit_sha"),
            "pushed_at": row["pushed_at"].isoformat() if row.get("pushed_at") else None,
        }
        for row in rows
    ]


def search_repo_docs(
    user_id: int,
    query_text: str,
    limit: int = 10,
    vector: Optional[List[float]] = None,
) -> List[dict]:
    """Semantic or keyword search over repository Markdown chunks."""
    pg.ensure_schema()
    base_fields = (
        "d.repo_id, r.full_name, d.file_path, d.text, d.commit_sha, d.pushed_at"
    )
    if vector is not None:
        rows = pg.query(
            f"SELECT {base_fields}, 1 - (d.embedding <=> %s::vector) AS similarity "
            "FROM repo_docs d JOIN repos r ON r.user_id = d.user_id AND r.id = d.repo_id "
            "WHERE d.user_id = %s AND d.embedding IS NOT NULL "
            "ORDER BY d.embedding <=> %s::vector LIMIT %s",
            (pg.vec_literal(vector), user_id, pg.vec_literal(vector), limit * 4),
        )
        out: List[dict] = []
        seen = set()
        for row in rows:
            key = (row["repo_id"], row["file_path"])
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "repo_id": int(row["repo_id"]),
                    "full_name": row["full_name"],
                    "file_path": row["file_path"],
                    "text": row["text"] or "",
                    "commit_sha": row.get("commit_sha"),
                    "pushed_at": row["pushed_at"].isoformat() if row.get("pushed_at") else None,
                    "similarity": float(row["similarity"] or 0),
                    "match": "semantic",
                }
            )
            if len(out) >= limit:
                break
        return out

    like = f"%{query_text}%"
    rows = pg.query(
        f"SELECT {base_fields} FROM repo_docs d "
        "JOIN repos r ON r.user_id = d.user_id AND r.id = d.repo_id "
        "WHERE d.user_id = %s AND (d.text ILIKE %s OR d.file_path ILIKE %s OR r.full_name ILIKE %s) "
        "ORDER BY d.repo_id, d.file_path, d.chunk_index LIMIT %s",
        (user_id, like, like, like, limit),
    )
    out = []
    seen = set()
    for row in rows:
        key = (row["repo_id"], row["file_path"])
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "repo_id": int(row["repo_id"]),
                "full_name": row["full_name"],
                "file_path": row["file_path"],
                "text": row["text"] or "",
                "commit_sha": row.get("commit_sha"),
                "pushed_at": row["pushed_at"].isoformat() if row.get("pushed_at") else None,
                "match": "keyword",
            }
        )
    return out


# --------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------
def get_links(user_id: int, repo_id: int) -> List[dict]:
    rows = pg.query(
        "SELECT repo_id, chat_id, fingerprint, score, reason, pinned "
        "FROM repo_chat_links WHERE user_id = %s AND repo_id = %s",
        (user_id, repo_id),
    )
    return [
        {
            "chat_id": row["chat_id"],
            "fingerprint": row["fingerprint"],
            "score": row["score"],
            "reason": row["reason"],
            "pinned": bool(row["pinned"]),
        }
        for row in rows
    ]


def set_links(user_id: int, repo_id: int, links: List[dict], rejected: List[str]) -> None:
    pg.execute(
        "DELETE FROM repo_chat_links WHERE user_id = %s AND repo_id = %s",
        (user_id, repo_id),
    )
    for link in links:
        pg.execute(
            "INSERT INTO repo_chat_links (repo_id, chat_id, user_id, fingerprint, score, reason, pinned) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                repo_id,
                link.get("chat_id"),
                user_id,
                link.get("fingerprint"),
                link.get("score"),
                link.get("reason") or "",
                bool(link.get("pinned")),
            ),
        )


# --------------------------------------------------------------------------
# Tag assignments
# --------------------------------------------------------------------------
def get_assignments(user_id: int) -> Dict[str, Dict[str, List[str]]]:
    rows = pg.query(
        "SELECT bucket, entity_id, tag_id FROM tag_assignments WHERE user_id = %s",
        (user_id,),
    )
    result: Dict[str, Dict[str, List[str]]] = {"repos": {}, "chats": {}}
    for row in rows:
        bucket = row["bucket"]
        entity = str(row["entity_id"])
        result.setdefault(bucket, {}).setdefault(entity, []).append(row["tag_id"])
    return result


def set_assignments(user_id: int, assignments: Dict[str, Dict[str, List[str]]]) -> None:
    pg.execute("DELETE FROM tag_assignments WHERE user_id = %s", (user_id,))
    for bucket, entities in (assignments or {}).items():
        for entity_id, tag_ids in entities.items():
            for tag_id in tag_ids:
                pg.execute(
                    "INSERT INTO tag_assignments (user_id, bucket, entity_id, tag_id) "
                    "VALUES (%s,%s,%s,%s)",
                    (user_id, bucket, str(entity_id), tag_id),
                )


# --------------------------------------------------------------------------
# Search
# --------------------------------------------------------------------------
def search_chats(
    user_id: int,
    query_text: str,
    limit: int = 20,
    vector: Optional[List[float]] = None,
) -> List[dict]:
    """Keyword (tsquery) + optional semantic (pgvector) search over chats."""
    pg.ensure_schema()
    rows: List[dict] = []
    if vector is not None:
        rows = pg.query(
            "SELECT c.id, c.title, c.summary, c.source, c.created_on, c.closure_reason, "
            "1 - (k.embedding <=> %s::vector) AS similarity "
            "FROM chat_chunks k JOIN chats c ON c.id = k.chat_id AND c.user_id = k.user_id "
            "WHERE k.user_id = %s ORDER BY k.embedding <=> %s::vector LIMIT %s",
            (pg.vec_literal(vector), user_id, pg.vec_literal(vector), limit * 2),
        )
        # Collapse to one row per chat, best similarity first.
        seen = {}
        ordered: List[dict] = []
        for row in rows:
            chat_id = row["id"]
            if chat_id in seen:
                continue
            seen[chat_id] = True
            ordered.append(
                {
                    "id": chat_id,
                    "title": row["title"],
                    "summary": row["summary"],
                    "source": row["source"],
                    "created_on": row["created_on"].isoformat() if row.get("created_on") else None,
                    "closure_reason": row["closure_reason"],
                    "similarity": float(row["similarity"] or 0),
                    "match": "semantic",
                }
            )
        return ordered[:limit]

    # Keyword search: websearch_to_tsquery handles a plain query string safely.
    rows = pg.query(
        "SELECT id, title, summary, source, created_on, closure_reason, "
        "ts_rank(search, websearch_to_tsquery('simple', %s)) AS rank "
        "FROM chats WHERE user_id = %s AND search @@ websearch_to_tsquery('simple', %s) "
        "ORDER BY rank DESC LIMIT %s",
        (query_text, user_id, query_text, limit),
    )
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "summary": row["summary"],
            "source": row["source"],
            "created_on": row["created_on"].isoformat() if row.get("created_on") else None,
            "closure_reason": row["closure_reason"],
            "rank": float(row["rank"] or 0),
            "match": "keyword",
        }
        for row in rows
    ]


def search_repos(
    user_id: int,
    query_text: str,
    limit: int = 10,
    vector: Optional[List[float]] = None,
) -> List[dict]:
    """Lightweight repo search: keyword over profile text, or by linked chat."""
    del vector  # repo semantic search rides on chat links; keep interface stable
    pg.ensure_schema()
    rows = pg.query(
        "SELECT id, full_name, status, profile FROM repos WHERE user_id = %s AND "
        "(full_name ILIKE %s OR profile::text ILIKE %s) LIMIT %s",
        (user_id, f"%{query_text}%", f"%{query_text}%", limit),
    )
    out = []
    for row in rows:
        profile = row.get("profile") or {}
        if isinstance(profile, str):
            profile = json.loads(profile)
        out.append(
            {
                "id": int(row["id"]),
                "full_name": row["full_name"],
                "status": row["status"],
                "description": profile.get("description") or "",
                "match": "keyword",
            }
        )
    return out
