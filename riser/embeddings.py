"""Workstation-first embedding routing.

Embeddings power tagging, topic-shift detection and semantic search. They are
always produced by a local Ollama endpoint:

1. The *primary* workstation Ollama URL (if configured and healthy).
2. Otherwise the shared fallback ``EMBEDDING_FALLBACK_URL`` (``zephyr-embed``)
   running ``bge-m3`` (1024 dimensions).

Health is cached with a cooldown so an offline workstation does not stall
requests, and background vectorization jobs are serialized (one concurrent
embedding call) to protect the 8 GB homeserver while live search stays
responsive through a separate, wider lane.
"""
from __future__ import annotations

import threading
import time
from typing import List, Optional, Sequence

import requests

from . import config

_HEALTHY = "healthy"
_COOLDOWN_S = 30.0
_BACKGROUND_MAX = 1
_LIVE_MAX = 3


class EmbeddingError(Exception):
    pass


class EmbeddingService:
    def __init__(self, settings_getter=None):
        # settings_getter() -> dict is used so the service always reads the
        # latest admin settings (they can change without a restart).
        self._settings = settings_getter or (lambda: {})
        self._state = {}  # url -> {"healthy": bool, "until": float}
        self._lock = threading.Lock()
        self._background = threading.Semaphore(_BACKGROUND_MAX)
        self._live = threading.Semaphore(_LIVE_MAX)

    # -- configuration -----------------------------------------------------
    def _setting(self, key: str, default=None):
        value = self._settings().get(key)
        return value if value not in (None, "") else default

    def model(self) -> str:
        return self._setting("embedding_model", config.EMBEDDING_MODEL) or "bge-m3"

    def primary_url(self) -> str:
        return self._setting("primary_embedding_url", "") or ""

    def fallback_url(self) -> str:
        return (
            self._setting("embedding_fallback_url", config.EMBEDDING_FALLBACK_URL)
            or config.EMBEDDING_FALLBACK_URL
        )

    def _urls(self) -> List[str]:
        urls = []
        seen = set()
        for url in (self.primary_url(), self.fallback_url()):
            url = (url or "").strip().rstrip("/")
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
        return urls

    # -- health / cooldown -------------------------------------------------
    def _is_available(self, url: str) -> bool:
        with self._lock:
            entry = self._state.get(url)
            if entry is None:
                return True
            if not entry["healthy"] and time.monotonic() < entry["until"]:
                return False
            return True

    def _mark(self, url: str, healthy: bool) -> None:
        with self._lock:
            self._state[url] = {
                "healthy": healthy,
                "until": time.monotonic() + (_COOLDOWN_S if not healthy else 0),
            }

    # -- core --------------------------------------------------------------
    def _embed_batch(self, url: str, model: str, texts: Sequence[str]) -> List[List[float]]:
        # Ollama batch endpoint.
        try:
            resp = requests.post(
                f"{url}/api/embed",
                json={"model": model, "input": list(texts)},
                timeout=120,
            )
            if resp.status_code == 200:
                payload = resp.json() or {}
                embeddings = payload.get("embeddings")
                if isinstance(embeddings, list) and len(embeddings) == len(texts):
                    return [[float(x) for x in vec] for vec in embeddings]
        except Exception:
            raise EmbeddingError("batch embedding request failed")

        # Single-prompt endpoint (older Ollama builds).
        out = []
        for text in texts:
            try:
                resp = requests.post(
                    f"{url}/api/embeddings",
                    json={"model": model, "prompt": text},
                    timeout=120,
                )
                if resp.status_code != 200:
                    raise EmbeddingError(f"embedding HTTP {resp.status_code}")
                payload = resp.json() or {}
                vec = payload.get("embedding")
                if not isinstance(vec, list) or not vec:
                    raise EmbeddingError("empty embedding response")
                out.append([float(x) for x in vec])
            except EmbeddingError:
                raise
            except Exception as exc:
                raise EmbeddingError(str(exc)) from exc
        return out

    def embed(self, texts: Sequence[str], background: bool = False) -> List[List[float]]:
        texts = [str(t or "") for t in texts]
        if not texts:
            return []
        semaphore = self._background if background else self._live
        with semaphore:
            return self._embed_serial(texts)

    def embed_one(self, text: str, background: bool = False) -> List[float]:
        result = self.embed([text], background=background)
        if not result:
            raise EmbeddingError("no embedding produced")
        return result[0]

    def _embed_serial(self, texts: Sequence[str]) -> List[List[float]]:
        model = self.model()
        errors: List[str] = []
        for url in self._urls():
            if not self._is_available(url):
                continue
            try:
                result = self._embed_batch(url, model, texts)
                self._mark(url, True)
                return result
            except Exception as exc:  # noqa: BLE001 - mark the endpoint down and move on
                self._mark(url, False)
                errors.append(f"{url}: {exc}")
        detail = "; ".join(errors) if errors else "no embedding endpoint configured"
        raise EmbeddingError(detail)

    def status(self) -> dict:
        urls = self._urls()
        return {
            "primary_url": self.primary_url(),
            "fallback_url": self.fallback_url(),
            "model": self.model(),
            "endpoints": [
                {
                    "url": url,
                    "available": self._is_available(url),
                    "cooldown": (
                        not self._is_available(url) if url in self._state else False
                    ),
                }
                for url in urls
            ],
        }


_embedding_service: Optional[EmbeddingService] = None


def get_embedding_service(settings_getter=None) -> EmbeddingService:
    global _embedding_service
    if _embedding_service is None:
        _embedding_service = EmbeddingService(settings_getter)
    return _embedding_service
