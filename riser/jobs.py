"""PostgreSQL-backed job queue (``FOR UPDATE SKIP LOCKED``) with a background
worker thread. No Redis: the shared home-server PostgreSQL is the queue.

The worker claims jobs one at a time (a single concurrent job keeps the 8 GB
homeserver stable), dispatches to per-kind handlers and surfaces progress in the
UI. Startup recovery re-queues any job left ``running`` by a crash.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Callable, Dict, List, Optional

from . import pg

PENDING = "pending"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
MAX_ATTEMPTS = 3

_worker_lock = threading.Lock()


def enqueue(user_id: int, kind: str, payload: dict, note: str = "") -> int:
    pg.ensure_schema()
    row = pg.fetch_one(
        "INSERT INTO job_queue (user_id, kind, payload, note) VALUES (%s,%s,%s,%s) RETURNING id",
        (user_id, kind, pg.json_dumps(payload), note),
    )
    return int(row["id"])


def claim_one(kinds: Optional[List[str]] = None, worker: str = "") -> Optional[dict]:
    """Atomically claim the oldest pending job (single worker at a time)."""
    pg.ensure_schema()
    with _worker_lock:
        conn = pg.get_conn()
        # FOR UPDATE SKIP LOCKED requires an explicit transaction.
        autocommit = conn.autocommit
        conn.autocommit = False
        try:
            with conn.cursor() as cur:
                if kinds:
                    placeholders = ",".join(["%s"] * len(kinds))
                    cur.execute(
                        "SELECT id, user_id, kind, payload FROM job_queue "
                        "WHERE status = %s AND kind IN (" + placeholders + ") "
                        "ORDER BY created_at, id FOR UPDATE SKIP LOCKED LIMIT 1",
                        (PENDING, *kinds),
                    )
                else:
                    cur.execute(
                        "SELECT id, user_id, kind, payload FROM job_queue "
                        "WHERE status = %s ORDER BY created_at, id "
                        "FOR UPDATE SKIP LOCKED LIMIT 1",
                        (PENDING,),
                    )
                columns = [col.name for col in cur.description]
                row = cur.fetchone()
                if row is None:
                    conn.commit()
                    return None
                job = dict(zip(columns, row))
                cur.execute(
                    "UPDATE job_queue SET status=%s, attempts=attempts+1, "
                    "claimed_at=now(), started_at=now(), note=%s WHERE id=%s",
                    (RUNNING, f"claimed by {worker}" if worker else "claimed", job["id"]),
                )
            conn.commit()
            job["payload"] = job["payload"] or {}
            return job
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.autocommit = autocommit


def update_progress(job_id: int, progress: float, note: str = "") -> None:
    pg.execute(
        "UPDATE job_queue SET progress=%s, note=%s WHERE id=%s",
        (max(0.0, min(1.0, progress)), note, job_id),
    )


def complete(job_id: int, note: str = "") -> None:
    pg.execute(
        "UPDATE job_queue SET status=%s, progress=1, note=%s, completed_at=now() WHERE id=%s",
        (SUCCEEDED, note, job_id),
    )


def fail(job_id: int, error: str) -> None:
    row = pg.fetch_one("SELECT attempts FROM job_queue WHERE id=%s", (job_id,))
    attempts = int((row or {}).get("attempts") or 0)
    status = PENDING if attempts < MAX_ATTEMPTS else FAILED
    pg.execute(
        "UPDATE job_queue SET status=%s, error=%s, completed_at=now() WHERE id=%s",
        (status, error[:2000], job_id),
    )


def statuses(user_id: int, limit: int = 20) -> List[dict]:
    return pg.query(
        "SELECT id, kind, status, attempts, error, progress, note, created_at, "
        "started_at, completed_at FROM job_queue WHERE user_id=%s "
        "ORDER BY created_at DESC LIMIT %s",
        (user_id, limit),
    )


def recover_stale() -> None:
    """Re-queue jobs that a crashed worker left ``running``."""
    pg.execute(
        "UPDATE job_queue SET status=%s, note='re-queued after restart' "
        "WHERE status=%s",
        (PENDING, RUNNING),
    )


JobHandler = Callable[[dict], None]


class Worker:
    def __init__(self, handlers: Dict[str, JobHandler], poll_interval: float = 1.0):
        self.handlers = handlers
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        recover_stale()
        self._thread = threading.Thread(target=self._run, name="riser-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        worker_id = uuid.uuid4().hex[:8]
        while not self._stop.is_set():
            try:
                job = claim_one(list(self.handlers.keys()), worker=worker_id)
                if job is None:
                    self._stop.wait(self.poll_interval)
                    continue
                handler = self.handlers.get(job["kind"])
                if handler is None:
                    fail(job["id"], f"unknown job kind {job['kind']}")
                    continue
                try:
                    handler(job)
                    complete(job["id"])
                except Exception as exc:  # noqa: BLE001 - surface in the queue row
                    fail(job["id"], str(exc))
            except Exception:
                # Never let the worker thread die on a transient DB error.
                self._stop.wait(self.poll_interval)
