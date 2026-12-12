"""Embedding-based tagging and chunk-level topic-shift (MIXED) detection.

Tags are embedded from ``name + notes`` using the configured embedding model
(``bge-m3``, 1024 dims), so rich domain categories in any language work. Repos
and chats are scored by cosine similarity between their embeddings and each tag
embedding.

Long conversations are split into ~500-800 token chunks (plus a summary chunk)
before embedding. A conversation is flagged ``MIXED`` when distinct segments map
to different dominant tags (e.g. brainstorming -> debugging) or when consecutive
chunks show a sharp semantic drop; the shift points are surfaced in the UI.
"""
from __future__ import annotations

import math
import re
from typing import Dict, List, Optional, Sequence, Tuple

from . import config

# bge-m3 embeddings are normalized; cosine similarity == dot product, but we
# normalize defensively so any upstream provider still yields a valid metric.
def _norm(vec: Sequence[float]) -> float:
    total = sum(float(x) * float(x) for x in vec)
    return math.sqrt(total) if total > 0 else 0.0


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    denom = _norm(a) * _norm(b)
    if denom == 0.0:
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    return max(-1.0, min(1.0, dot / denom))


def cosine_similarities(
    vec: Sequence[float], vectors: Sequence[Sequence[float]]
) -> List[float]:
    return [cosine(vec, other) for other in vectors]


# --------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|\n+")


def _approx_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def chunk_text(
    text: str,
    summary: str = "",
    target_tokens: int = 600,
    min_tokens: int = 450,
    max_tokens: int = 800,
) -> List[str]:
    """Split ``text`` into ~500-800 token chunks, prepending a summary chunk."""
    text = (text or "").strip()
    chunks: List[str] = []
    summary = (summary or "").strip()
    if summary:
        chunks.append(summary[: max_tokens * 4])

    if not text:
        return chunks or [""]

    if _approx_tokens(text) <= max_tokens:
        chunks.append(text)
        return chunks

    target_chars = target_tokens * 4
    max_chars = max_tokens * 4
    min_chars = min_tokens * 4

    pieces = [p.strip() for p in _SENTENCE_RE.split(text) if p.strip()]
    current = ""
    for piece in pieces:
        if current and len(current) + len(piece) > target_chars and len(current) >= min_chars:
            chunks.append(current)
            current = piece
        elif len(current) + len(piece) > max_chars:
            # Oversized single sentence: hard-split by word.
            if current:
                chunks.append(current)
                current = ""
            words = piece.split()
            buffer = ""
            for word in words:
                if buffer and len(buffer) + len(word) + 1 > max_chars:
                    chunks.append(buffer)
                    buffer = word
                else:
                    buffer = f"{buffer} {word}".strip()
            if buffer:
                current = buffer
        else:
            current = f"{current} {piece}".strip()
    if current:
        chunks.append(current)

    # A summary chunk must not be the only signal: if it ended up empty, drop it.
    return [c for c in chunks if c.strip()] or [text[:max_chars]]


# --------------------------------------------------------------------------
# Tag scoring
# --------------------------------------------------------------------------
def embed_tag_texts(tags: Sequence[dict]) -> Tuple[List[dict], List[str]]:
    """Return ``(tags, tag_texts)`` where each text is ``name + notes``."""
    tag_texts = []
    for tag in tags:
        name = str(tag.get("name") or tag.get("id") or "").strip()
        notes = str(tag.get("notes") or "").strip()
        tag_texts.append(f"{name}. {notes}" if notes else name)
    return list(tags), tag_texts


def score_embeddings_for_tags(
    embedding: Sequence[float],
    tag_embeddings: Sequence[Sequence[float]],
    tag_names: Sequence[str],
) -> Dict[str, float]:
    """Map ``tag_names -> cosine similarity`` for a single embedding."""
    scores: Dict[str, float] = {}
    for name, tag_vec in zip(tag_names, tag_embeddings):
        if not tag_vec:
            continue
        scores[str(name)] = round(max(0.0, cosine(embedding, tag_vec)), 3)
    return scores


def score_chunks_for_tags(
    chunk_embeddings: Sequence[Sequence[float]],
    tag_embeddings: Sequence[Sequence[float]],
    tag_names: Sequence[str],
) -> Dict[str, float]:
    """Per-tag maximum cosine across all chunk embeddings (best segment wins)."""
    best: Dict[str, float] = {}
    for chunk_vec in chunk_embeddings:
        for name, tag_vec in zip(tag_names, tag_embeddings):
            if not tag_vec or not chunk_vec:
                continue
            value = max(0.0, cosine(chunk_vec, tag_vec))
            best[str(name)] = round(max(best.get(str(name), 0.0), value), 3)
    return best


# --------------------------------------------------------------------------
# MIXED / topic-shift detection
# --------------------------------------------------------------------------
TAG_CHANGE = "tag_change"
SEMANTIC_DROP = "semantic_drop"


def detect_topic_shifts(
    chunks: Sequence[str],
    chunk_embeddings: Sequence[Sequence[float]],
    tag_embeddings: Sequence[Sequence[float]],
    tag_names: Sequence[str],
    threshold: float = 0.7,
    semantic_drop_threshold: float = 0.3,
) -> dict:
    """Flag ``MIXED`` conversations and locate the shift points.

    Returns ``{"is_mixed": bool, "shift_points": [...]}``. A shift point is
    recorded when a chunk's dominant tag differs from the previous chunk's
    dominant tag, or when the similarity between consecutive chunks drops below
    ``semantic_drop_threshold``.
    """
    if not chunks or not chunk_embeddings:
        return {"is_mixed": False, "shift_points": []}

    dominant: List[Optional[str]] = []
    for chunk_vec in chunk_embeddings:
        if not chunk_vec or not tag_embeddings:
            dominant.append(None)
            continue
        best_name = None
        best_score = 0.0
        for name, tag_vec in zip(tag_names, tag_embeddings):
            if not tag_vec:
                continue
            score = cosine(chunk_vec, tag_vec)
            if score > best_score:
                best_score = score
                best_name = str(name)
        # A chunk only "maps" to a tag when it clears the confidence bar.
        dominant.append(best_name if best_score >= threshold else None)

    shift_points: List[dict] = []
    for index in range(1, len(chunk_embeddings)):
        prev, curr = chunk_embeddings[index - 1], chunk_embeddings[index]
        prev_tag, curr_tag = dominant[index - 1], dominant[index]

        # Sharp semantic drop between consecutive chunks.
        similarity = cosine(prev, curr) if prev and curr else 1.0
        if prev and curr and similarity < semantic_drop_threshold:
            shift_points.append(
                {
                    "index": index,
                    "kind": SEMANTIC_DROP,
                    "similarity": round(similarity, 3),
                    "from_tag": prev_tag,
                    "to_tag": curr_tag,
                    "preview": (chunks[index] or "")[:160],
                }
            )
            continue

        # Dominant-tag change between consecutive mapped chunks.
        if (
            prev_tag is not None
            and curr_tag is not None
            and prev_tag != curr_tag
        ):
            shift_points.append(
                {
                    "index": index,
                    "kind": TAG_CHANGE,
                    "similarity": round(similarity, 3),
                    "from_tag": prev_tag,
                    "to_tag": curr_tag,
                    "preview": (chunks[index] or "")[:160],
                }
            )

    return {
        "is_mixed": bool(shift_points),
        "shift_points": shift_points,
    }
