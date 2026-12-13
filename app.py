import os
import json
import uuid
import secrets
import functools
import datetime
import hashlib
import threading
import time
import requests
import re
import io
import zipfile
import html
from html.parser import HTMLParser
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from github import Github
from werkzeug.utils import secure_filename

from riser import auth as riser_auth
from riser import config as riser_config
from riser import jobs as riser_jobs
from riser import pg as riser_pg
from riser import store as riser_store
from riser import tagging as riser_tagging
from riser.embeddings import get_embedding_service

app = Flask(__name__)
# Static assets revalidate on every load (ETag/304), so a deployed fix is never
# hidden behind the old four-hour browser cache during an active session.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['OUTPUT_FOLDER'] = 'output'
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024  # chunked uploads stay far below this
app.secret_key = riser_config.SECRET_KEY or os.urandom(24).hex()
BASE_DIR = Path(__file__).resolve().parent


def _asset_version():
    """Cache-busting stamp so Cloudflare/browsers fetch new assets after a deploy."""
    files = [
        BASE_DIR / 'static' / 'js' / 'app.js',
        BASE_DIR / 'static' / 'css' / 'style.css',
    ]
    stamps = [int(path.stat().st_mtime) for path in files if path.exists()]
    return str(max(stamps) if stamps else 0)


@app.context_processor
def _asset_context():
    return {'asset_version': _asset_version()}


DATA_DIR = BASE_DIR / 'data'
DATA_DIR.mkdir(exist_ok=True)
TAGS_CACHE_PATH = DATA_DIR / 'tags.json'
SCAN_CACHE_PATH = DATA_DIR / 'scan_cache.json'


def write_json_atomic(path, payload):
    temp_path = path.with_name(f'{path.name}.tmp')
    temp_path.write_text(json.dumps(payload, indent=2), encoding='utf-8')
    for attempt in range(3):
        try:
            os.replace(temp_path, path)
            return
        except OSError:
            if attempt == 2:
                raise
            time.sleep(0.05)


class FIFOCache:
    def __init__(self, capacity=5):
        self.capacity = capacity
        self.cache = OrderedDict()

    def set_capacity(self, new_capacity):
        self.capacity = max(1, int(new_capacity))
        self._trim()

    def get(self, key):
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        return None

    def put(self, key, value):
        self.cache[key] = value
        self.cache.move_to_end(key)
        self._trim()

    def delete(self, key):
        self.cache.pop(key, None)

    def _trim(self):
        while len(self.cache) > self.capacity:
            self.cache.popitem(last=False)


class ConcurrencyGate:
    def __init__(self):
        self._cond = threading.Condition()
        self._active = 0

    def __enter__(self):
        with self._cond:
            limit = max(1, int(state.settings.get('chunk_size', 5))) if 'state' in globals() else 5
            while self._active >= limit:
                self._cond.wait()
            self._active += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify()
        return False


class StateManager:
    DEFAULT_TAGS = [
        {"id": "backend", "name": "backend", "color": "#22c55e"},
        {"id": "frontend", "name": "frontend", "color": "#38bdf8"},
        {"id": "debugging", "name": "debugging", "color": "#f59e0b"},
        {"id": "architecture", "name": "architecture", "color": "#a78bfa"},
        {"id": "database", "name": "database", "color": "#f472b6"},
        {"id": "devops", "name": "devops", "color": "#f87171"},
    ]

    def __init__(self):
        self.chat_tags = ["backend", "frontend", "debugging", "architecture", "database", "devops"]
        self.repo_tags = ["backend", "frontend", "abandoned", "react", "python", "data_science"]
        self.tags = []
        self.tag_assignments = {"repos": {}, "chats": {}}
        self.conversations = []
        self.chat_files = []
        self.repos = []
        self.stats = {"total_loc": 0, "abandoned_count": 0, "secrets_found": 0, "smells_found": 0}
        self.repo_cache = FIFOCache(capacity=5)
        self.lock = threading.RLock()
        self.scan_log = []
        self.scan_in_progress = False
        self.scan_started_at = None
        self.scan_finished_at = None
        self.scan_active_futures = set()
        self.scan_generation = 0
        self.chat_retag_generation = 0
        self.chat_retag_in_progress = False
        self.chat_retag_done = 0
        self.chat_retag_total = 0
        self.link_generation = 0
        self.link_in_progress = False
        self.link_done = 0
        self.link_total = 0
        self._dirty_writes = 0
        self._save_timer = None
        self.work_gate = ConcurrencyGate()
        self._laya_backend_logged = None
        self.settings = {
            "cache_size": 5,
            "description_word_budget": 18,
            "chunk_size": 5,
            "confidence": 70,
            "laya_backend": "auto",
            "laya_model": "facebook/bart-large-mnli",
            "ollama_url": "http://localhost:11434",
            "ollama_model": "llama3.1",
            "zip_processing_enabled": True,
        }
        self.load_tag_cache()
        self.load_scan_cache()

    def load_scan_cache(self):
        with self.lock:
            if not SCAN_CACHE_PATH.exists():
                return
            try:
                payload = json.loads(SCAN_CACHE_PATH.read_text(encoding='utf-8'))
                if isinstance(payload, dict):
                    self.repos = payload.get('repos', []) or []
                    stats = payload.get('stats', {}) or {}
                    self.stats = {"total_loc": int(stats.get('total_loc', 0)), "abandoned_count": int(stats.get('abandoned_count', 0)), "secrets_found": int(stats.get('secrets_found', 0)), "smells_found": int(stats.get('smells_found', 0))}
                    self.scan_in_progress = False
                    self.scan_started_at = datetime.datetime.fromisoformat(payload['scan_started_at']) if payload.get('scan_started_at') else None
                    self.scan_finished_at = datetime.datetime.fromisoformat(payload['scan_finished_at']) if payload.get('scan_finished_at') else None
                    self.recompute_stats()
            except Exception:
                self.repos = []
                self.stats = {"total_loc": 0, "abandoned_count": 0, "secrets_found": 0, "smells_found": 0}

    def _scan_payload(self):
        safe_repos = []
        for repo in self.repos:
            record = dict(repo)
            record.pop('commits', None)
            safe_repos.append(self._json_safe(record))
        return {
            'repos': safe_repos,
            'stats': self._json_safe(self.stats),
            'scan_in_progress': self.scan_in_progress,
            'scan_started_at': self.scan_started_at.isoformat() if self.scan_started_at else None,
            'scan_finished_at': self.scan_finished_at.isoformat() if self.scan_finished_at else None,
        }

    def save_scan_cache(self):
        self.flush_scan_cache()

    def flush_scan_cache(self):
        with self.lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            self._dirty_writes = 0
            payload = self._scan_payload()
            write_json_atomic(SCAN_CACHE_PATH, payload)

    def note_scan_dirty(self):
        with self.lock:
            self._dirty_writes += 1
            if self._dirty_writes >= 5:
                self._dirty_writes = 0
                if self._save_timer is not None:
                    self._save_timer.cancel()
                    self._save_timer = None
                return True
            if self._save_timer is None:
                timer = threading.Timer(2.0, self.flush_scan_cache)
                timer.daemon = True
                self._save_timer = timer
                timer.start()
            return False

    def load_tag_cache(self):
        with self.lock:
            if TAGS_CACHE_PATH.exists():
                try:
                    payload = json.loads(TAGS_CACHE_PATH.read_text(encoding='utf-8'))
                    if isinstance(payload, dict):
                        self.tags = payload.get('tags') or self.DEFAULT_TAGS
                        self.tag_assignments = payload.get('assignments') or {"repos": {}, "chats": {}}
                        self.settings.update({
                            key: value for key, value in (payload.get('settings') or {}).items() if key in self.settings
                        })
                        self.repo_cache.set_capacity(int(self.settings.get('cache_size', 5)))
                        return
                except Exception:
                    pass
            self.tags = list(self.DEFAULT_TAGS)
            self.tag_assignments = {"repos": {}, "chats": {}}
            self.save_tag_cache()

    def save_tag_cache(self):
        with self.lock:
            payload = {
                "tags": self.tags,
                "assignments": self.tag_assignments,
                "settings": self.settings,
            }
            write_json_atomic(TAGS_CACHE_PATH, payload)

    @staticmethod
    def _json_safe(value):
        if isinstance(value, dict):
            return {str(k): StateManager._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [StateManager._json_safe(v) for v in value]
        if hasattr(value, 'isoformat') and callable(value.isoformat):
            return value.isoformat()
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    def get_tag_names(self):
        return [str(tag.get('name', tag.get('id', ''))).strip() for tag in self.tags if tag.get('name') or tag.get('id')]

    def tag_fingerprint(self):
        names = sorted(name.lower() for name in self.get_tag_names())
        return hashlib.sha256('|'.join(names).encode('utf-8')).hexdigest()[:16]

    def recompute_stats(self):
        loc = 0
        abandoned = 0
        secrets = 0
        smells = 0
        for repo in self.repos:
            if repo.get('custom_lines') is None and repo.get('status') != 'ready':
                continue
            loc += int(repo.get('custom_lines') or 0)
            if repo.get('abandon_score') is not None and int(repo.get('abandon_score') or 0) > 70:
                abandoned += 1
            secrets += int(repo.get('secrets') or 0)
            smells += len(repo.get('smells') or [])
        self.stats = {
            'total_loc': loc,
            'abandoned_count': abandoned,
            'secrets_found': secrets,
            'smells_found': smells,
        }

    def replace_source_conversations(self, source_file, chats):
        with self.lock:
            existing = [chat for chat in self.conversations if chat.get('source_file') == source_file]
            preserved = {}
            for chat in existing:
                manual = list(self.tag_assignments.get('chats', {}).get(str(chat.get('id')), []) or [])
                if manual:
                    preserved[ChatLinker.chat_fingerprint(chat)] = manual
            self.conversations = [chat for chat in self.conversations if chat.get('source_file') != source_file]
            for chat in chats:
                manual = preserved.get(ChatLinker.chat_fingerprint(chat))
                if manual:
                    self.tag_assignments.setdefault('chats', {})[str(chat.get('id'))] = list(manual)
            self.conversations.extend(chats)
            valid = {str(chat.get('id')) for chat in self.conversations}
            changed = bool(preserved)
            for key in list(self.tag_assignments.setdefault('chats', {})):
                if key not in valid:
                    self.tag_assignments['chats'].pop(key, None)
                    changed = True
            ChatLinker.rebind_loaded_chats()
        if changed:
            self.save_tag_cache()

    def prune_chat_assignments(self):
        with self.lock:
            valid = {str(chat.get('id')) for chat in self.conversations}
            chats = self.tag_assignments.setdefault('chats', {})
            removed = [key for key in chats if key not in valid]
            for key in removed:
                chats.pop(key, None)
        if removed:
            self.save_tag_cache()
        return bool(removed)

    def start_scan_generation(self):
        with self.lock:
            self.scan_generation += 1
            self.scan_log = []
            self.scan_in_progress = True
            self.scan_started_at = datetime.datetime.now(datetime.timezone.utc)
            self.scan_finished_at = None
            self.scan_active_futures.clear()
            return self.scan_generation

    def is_current_scan(self, generation):
        with self.lock:
            return generation == self.scan_generation

    def is_current_link(self, generation):
        with self.lock:
            return generation == self.link_generation

    def reset_scan(self):
        self.start_scan_generation()

    def track_future(self, future, generation=None):
        with self.lock:
            if generation is not None and generation != self.scan_generation:
                return
            self.scan_active_futures.add(future)

        def _on_done(done_future):
            finish = False
            with self.lock:
                self.scan_active_futures.discard(done_future)
                if generation is not None and generation != self.scan_generation:
                    return
                if not self.scan_active_futures:
                    self.scan_in_progress = False
                    self.scan_finished_at = datetime.datetime.now(datetime.timezone.utc)
                    self.recompute_stats()
                    finish = True
            if finish:
                self.log('[repo-sync] background scan finished')
                self.flush_scan_cache()

        future.add_done_callback(_on_done)

    def log(self, message):
        print(message)
        with self.lock:
            self.scan_log.append({"time": datetime.datetime.now(datetime.timezone.utc).isoformat(), "message": message})
            if len(self.scan_log) > 200:
                self.scan_log = self.scan_log[-200:]


def coerce_datetime(value):
    if value is None or value == '':
        return None
    if isinstance(value, datetime.datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=datetime.timezone.utc)
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=datetime.timezone.utc)
        return parsed
    return None


def content_fingerprint(repo_id, pushed_at, size):
    stamp = ''
    moment = coerce_datetime(pushed_at)
    if moment is not None:
        stamp = moment.isoformat()
    raw = f'{repo_id}|{stamp}|{size}'
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def pushed_at_of(repo):
    pushed = getattr(repo, 'pushed_at', None)
    if isinstance(pushed, datetime.datetime):
        return pushed
    updated = getattr(repo, 'updated_at', None)
    if isinstance(updated, datetime.datetime):
        return updated
    return None


def repo_sort_key(repo):
    updated = coerce_datetime(repo.get('updated_at') or repo.get('last_update')) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    return (updated, str(repo.get('name') or ''))


def public_repo(repo):
    record = StateManager._json_safe(dict(repo))
    record.pop('commits', None)
    record['manual_tags'] = list(state.tag_assignments.get('repos', {}).get(str(repo.get('id')), []) or [])
    record['linked_chats'] = ChatLinker.public_links(repo)
    record.pop('rejected_chat_fingerprints', None)
    return record


def scan_status_payload():
    with state.lock:
        ordered = sorted(state.repos, key=repo_sort_key, reverse=True)
        total = len(ordered)
        analyzed = sum(1 for repo in ordered if repo.get('status') in ('ready', 'error'))
        cached = sum(1 for repo in ordered if repo.get('cache_hit') and repo.get('status') == 'ready')
        return {
            'status': 'started' if state.scan_in_progress else 'idle',
            'scan_in_progress': state.scan_in_progress,
            'repo_count': total,
            'total_count': total,
            'analyzed_count': analyzed,
            'cached_count': cached,
            'link_in_progress': state.link_in_progress,
            'link_done': state.link_done,
            'link_total': state.link_total,
            'repos': [public_repo(repo) for repo in ordered],
            'scan_log': list(state.scan_log[-40:]),
        }


def confidence_ratio():
    return max(0.0, min(1.0, float(state.settings.get('confidence', 70)) / 100.0))


def chat_matches_tag(chat, tag):
    manual = set(state.tag_assignments.get('chats', {}).get(str(chat.get('id')), []) or [])
    if tag.get('id') in manual or tag.get('name') in manual:
        return True
    scores = chat.get('tags') or {}
    score = scores.get(tag.get('name'), scores.get(tag.get('id'), 0))
    try:
        return float(score) >= confidence_ratio()
    except (TypeError, ValueError):
        return False


def chat_overview_payload():
    with state.lock:
        threshold = confidence_ratio()
        day_counts = {}
        dated = 0
        sources = {}
        closures = {}
        tag_counts = []
        items = []
        for chat in state.conversations:
            source = chat.get('source') or 'Unknown'
            sources[source] = sources.get(source, 0) + 1
            closure = chat.get('closure_reason') or 'TIMEOUT'
            closures[closure] = closures.get(closure, 0) + 1
            day = ChatAnalyzer._coerce_day(chat.get('created_on'))
            if day:
                dated += 1
                day_counts[day] = day_counts.get(day, 0) + 1
            visible = [tag.get('name') for tag in state.tags if chat_matches_tag(chat, tag)]
            items.append({
                'id': chat.get('id'),
                'title': chat.get('title'),
                'source': source,
                'created_on': day,
                'language': chat.get('language') or ChatAnalyzer._detect_language(chat.get('text') or ''),
                'summary': chat.get('summary'),
                'closure_reason': closure,
                'tags': visible,
                'manual_tags': list(state.tag_assignments.get('chats', {}).get(str(chat.get('id')), []) or []),
            })
        for tag in state.tags:
            tag_counts.append({
                'id': tag.get('id'),
                'name': tag.get('name'),
                'color': tag.get('color'),
                'count': sum(1 for chat in state.conversations if chat_matches_tag(chat, tag)),
            })
        heatmap = []
        if day_counts:
            start = datetime.date.fromisoformat(min(day_counts))
            end = datetime.date.fromisoformat(max(day_counts))
            if (end - start).days > 3660:
                start = end - datetime.timedelta(days=3660)
            cursor = start
            while cursor <= end:
                key = cursor.isoformat()
                heatmap.append({'date': key, 'count': day_counts.get(key, 0)})
                cursor += datetime.timedelta(days=1)
        total = len(state.conversations)
        done = state.chat_retag_done
        return {
            'total': total,
            'dated': dated,
            'undated': total - dated,
            'sources': sources,
            'closures': closures,
            'heatmap': heatmap,
            'tag_counts': tag_counts,
            'chats': items,
            'confidence': state.settings.get('confidence', 70),
            'threshold': threshold,
            'retag_in_progress': state.chat_retag_in_progress,
            'retag_done': done,
            'retag_total': state.chat_retag_total,
        }


# ---------------------------------------------------------------------------
# SaaS multi-tenant state.
#
# In ``saas`` mode the global ``state`` becomes a dispatcher that forwards every
# attribute to the *current user's* ``SaaSState``. The current user is set per
# request (Flask session) and per background job (worker thread), so every
# read/write of repos, chats, tags and assignments is strictly user-scoped.
# ---------------------------------------------------------------------------
_current_user_local = threading.local()


def set_current_user(user_id):
    _current_user_local.user_id = user_id


def get_current_user():
    return getattr(_current_user_local, "user_id", None)


class ScopedFIFOCache:
    """RAM-only ZIP cache, keyed per tenant so a repo name never leaks across users."""

    def __init__(self, capacity=5, scope_getter=None):
        self._cache = FIFOCache(capacity)
        self._scope = scope_getter or (lambda: 0)

    def set_capacity(self, new_capacity):
        self._cache.set_capacity(new_capacity)

    def get(self, key):
        return self._cache.get(f"{self._scope()}:{key}")

    def put(self, key, value):
        self._cache.put(f"{self._scope()}:{key}", value)

    def delete(self, key):
        self._cache.delete(f"{self._scope()}:{key}")


class SaaSState(StateManager):
    """Per-user StateManager whose persistence goes to PostgreSQL instead of JSON."""

    def __init__(self, user_id):
        self.user_id = user_id
        StateManager.__init__(self)
        self.settings = riser_store.get_admin_settings()
        self.repo_cache = ScopedFIFOCache(
            capacity=int(self.settings.get("cache_size", 5)),
            scope_getter=get_current_user,
        )

    def invalidate_settings(self):
        with self.lock:
            self.settings = riser_store.get_admin_settings()

    # -- persistence overrides -------------------------------------------
    def load_tag_cache(self):
        with self.lock:
            self.tags = riser_store.list_tags(self.user_id)
            self.tag_assignments = riser_store.get_assignments(self.user_id)
            if not self.tags:
                self.tags = list(self.DEFAULT_TAGS)
                self.save_tag_cache()

    def load_scan_cache(self):
        with self.lock:
            self.repos = riser_store.load_repos(self.user_id)
            self.scan_in_progress = False
            self.scan_started_at = None
            self.scan_finished_at = None
            self.recompute_stats()

    def save_tag_cache(self):
        with self.lock:
            riser_store.replace_tags(self.user_id, self.tags)
            riser_store.set_assignments(self.user_id, self.tag_assignments)

    def flush_scan_cache(self):
        with self.lock:
            if self._save_timer is not None:
                self._save_timer.cancel()
                self._save_timer = None
            self._dirty_writes = 0
            riser_store.upsert_repos(self.user_id, self.repos)

    def replace_source_conversations(self, source_file, chats):
        new_chat_ids = []
        with self.lock:
            existing = [
                chat for chat in self.conversations if chat.get("source_file") == source_file
            ]
            preserved = {}
            for chat in existing:
                manual = list(
                    self.tag_assignments.get("chats", {}).get(str(chat.get("id")), []) or []
                )
                if manual:
                    preserved[ChatLinker.chat_fingerprint(chat)] = manual
            riser_store.delete_chats_by_source(self.user_id, source_file)
            for chat in chats:
                manual = preserved.get(ChatLinker.chat_fingerprint(chat))
                if manual:
                    self.tag_assignments.setdefault("chats", {})[str(chat.get("id"))] = list(manual)
                riser_store.upsert_chat(self.user_id, chat)
                new_chat_ids.append(str(chat.get("id")))
            self.conversations = riser_store.list_chats(self.user_id)
            valid = {str(chat.get("id")) for chat in self.conversations}
            for key in list(self.tag_assignments.setdefault("chats", {})):
                if key not in valid:
                    self.tag_assignments["chats"].pop(key, None)
            self.save_tag_cache()
            ChatLinker.rebind_loaded_chats()
        if new_chat_ids:
            riser_jobs.enqueue(
                self.user_id,
                "chat_vectorize",
                {"chat_ids": new_chat_ids},
                f"vectorize {len(new_chat_ids)} chats",
            )


class SaaSDispatcher:
    """Forward every attribute of the global ``state`` to the current tenant."""

    def __getattr__(self, name):
        return getattr(current_saas_state(), name)

    def __setattr__(self, name, value):
        setattr(current_saas_state(), name, value)


_saas_states = {}
_saas_states_lock = threading.Lock()


def current_saas_state():
    user_id = get_current_user()
    if user_id is None:
        raise RuntimeError("No current user in saas mode (unauthenticated state access).")
    with _saas_states_lock:
        if user_id not in _saas_states:
            _saas_states[user_id] = SaaSState(user_id)
        return _saas_states[user_id]


def current_chat_files():
    if riser_config.IS_SAAS:
        user_id = get_current_user()
        if user_id is None:
            return []
        return riser_store.list_chat_sources(user_id)
    return state.chat_files


if riser_config.IS_SAAS:
    state = SaaSDispatcher()
else:
    state = StateManager()

executor = ThreadPoolExecutor(max_workers=4)


class LLMService:
    _resolve_cache = {}
    _failure_until = {}
    _cache_lock = threading.Lock()
    _RESOLVE_TTL = 60.0
    _FAILURE_COOLDOWN = 15.0

    @staticmethod
    def clamp_description(text, word_budget=None):
        if text is None:
            return ""
        cleaned = re.sub(r"\s+", " ", str(text)).strip()
        budget = int(word_budget if word_budget is not None else state.settings.get('description_word_budget', 18))
        if budget <= 0:
            return cleaned
        words = re.findall(r"\S+", cleaned)
        if not words:
            return ""
        return " ".join(words[:budget]).strip()

    @staticmethod
    def is_running_in_docker():
        return os.path.exists('/.dockerenv') or os.environ.get('DOCKER_CONTAINER') == 'true'

    @staticmethod
    def resolve_ollama_url(url=None):
        preferred = (url or '').strip()
        in_docker = LLMService.is_running_in_docker()
        cache_key = (preferred.rstrip('/'), in_docker)
        now = time.monotonic()
        with LLMService._cache_lock:
            cached = LLMService._resolve_cache.get(cache_key)
            if cached and now - cached[1] < LLMService._RESOLVE_TTL:
                return cached[0]
        candidates = []
        if in_docker:
            candidates.extend([
                'http://host.docker.internal:11434',
                'http://gateway.docker.internal:11434',
                'http://172.17.0.1:11434',
                'http://ollama:11434'
            ])
            if preferred:
                candidates.append(preferred)
        else:
            if preferred:
                candidates.append(preferred)
            candidates.extend([
                'http://localhost:11434',
                'http://127.0.0.1:11434'
            ])

        resolved = None
        seen = set()
        for candidate in candidates:
            norm = candidate.rstrip('/')
            if norm in seen:
                continue
            seen.add(norm)
            try:
                resp = requests.get(f"{norm}/api/tags", timeout=2)
                if resp.status_code == 200:
                    resolved = norm
                    break
            except Exception:
                continue

        if resolved is None:
            if preferred:
                resolved = preferred.rstrip('/')
            else:
                resolved = 'http://host.docker.internal:11434' if in_docker else 'http://localhost:11434'
        with LLMService._cache_lock:
            LLMService._resolve_cache[cache_key] = (resolved, time.monotonic())
        return resolved

    @staticmethod
    def list_available_models(url):
        resolved_url = LLMService.resolve_ollama_url(url)
        try:
            res = requests.get(f"{resolved_url}/api/tags", timeout=15)
            if res.status_code != 200:
                return ['llama3.1']
            payload = res.json() or {}
            models = []
            for entry in payload.get('models', []):
                if isinstance(entry, dict) and entry.get('name'):
                    models.append(entry['name'])
            if models:
                return models
            for entry in payload.get('data', []):
                if isinstance(entry, dict) and entry.get('name'):
                    models.append(entry['name'])
            return models or ['llama3.1']
        except Exception:
            return ['llama3.1']

    @staticmethod
    def fallback_for_prompt(prompt):
        _LLM_FALLBACK_FLAG.used = True
        lowered = (prompt or '').lower()
        if 'mood' in lowered or 'feeling' in lowered:
            return 'DONE'
        if 'resurrection effort' in lowered or 'effort' in lowered:
            return 'M'
        if 'summary' in lowered:
            return 'No code extracted.'
        return 'Unavailable'

    @staticmethod
    def keyword_overlap_scores(text, labels):
        lowered = (text or '').lower()
        label_map = {}
        if not labels:
            labels = state.get_tag_names() or ['backend', 'frontend', 'debugging']
        for label in labels:
            name = str(label).lower().strip()
            if not name:
                continue
            score = 0.0
            if name in lowered:
                score = 0.9
            else:
                tokens = set(re.findall(r'[a-z0-9]+', name))
                if tokens:
                    matches = sum(1 for token in tokens if token in lowered)
                    if matches:
                        score = min(0.85, 0.2 + (matches / max(1, len(tokens)) * 0.8))
            label_map[name] = round(score, 3)
        return label_map

    @staticmethod
    def laya_scores_for_text(text, labels=None):
        labels = labels or state.get_tag_names() or ['backend', 'frontend', 'debugging']
        scores = LLMService.keyword_overlap_scores(text, labels)
        ordered = {key: round(score, 3) for key, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True) if score > 0}
        return ordered

    @staticmethod
    def ask(prompt, url, model):
        provider = str(state.settings.get('primary_llm_provider') or 'ollama').lower()
        if provider == 'deepseek':
            return LLMService._ask_deepseek(prompt)
        if not model:
            fallback = LLMService.fallback_for_prompt(prompt)
            print(f'[llm-fallback] missing model config: {fallback}')
            return fallback
        resolved_url = LLMService.resolve_ollama_url(url or state.settings.get('ollama_url'))
        if not resolved_url:
            fallback = LLMService.fallback_for_prompt(prompt)
            print(f'[llm-fallback] missing ollama config: {fallback}')
            return fallback
        if url and str(url).strip() and resolved_url != str(url).strip().rstrip('/'):
            try:
                state.settings['ollama_url'] = resolved_url
            except Exception:
                pass
        failure_key = (resolved_url, str(model))
        with LLMService._cache_lock:
            down_until = LLMService._failure_until.get(failure_key, 0)
            if down_until > time.monotonic():
                return LLMService.fallback_for_prompt(prompt)
        try:
            response = requests.post(
                f'{resolved_url}/api/generate',
                json={'model': model, 'prompt': prompt, 'stream': False},
                timeout=45,
            )
            if response.status_code != 200:
                with LLMService._cache_lock:
                    LLMService._failure_until[failure_key] = time.monotonic() + LLMService._FAILURE_COOLDOWN
                fallback = LLMService.fallback_for_prompt(prompt)
                print(f'[llm-fallback] non-200 response ({response.status_code}): {fallback}')
                return fallback
            payload = response.json() or {}
            result = str(payload.get('response', '')).strip()
            if not result:
                with LLMService._cache_lock:
                    LLMService._failure_until[failure_key] = time.monotonic() + LLMService._FAILURE_COOLDOWN
                fallback = LLMService.fallback_for_prompt(prompt)
                print(f'[llm-fallback] empty response: {fallback}')
                return fallback
            with LLMService._cache_lock:
                LLMService._failure_until.pop(failure_key, None)
            return result
        except Exception:
            with LLMService._cache_lock:
                LLMService._failure_until[failure_key] = time.monotonic() + LLMService._FAILURE_COOLDOWN
            fallback = LLMService.fallback_for_prompt(prompt)
            print(f'[llm-fallback] offline/unavailable: {fallback}')
            return fallback

    @staticmethod
    def _ask_deepseek(prompt):
        """OpenAI-compatible DeepSeek chat completion (primary LLM provider)."""
        key = str(state.settings.get('deepseek_api_key') or '').strip()
        if not key:
            print('[llm-fallback] missing DeepSeek API key')
            return LLMService.fallback_for_prompt(prompt)
        model = str(state.settings.get('deepseek_model') or 'deepseek-chat').strip()
        base = str(state.settings.get('deepseek_base_url') or 'https://api.deepseek.com').rstrip('/')
        failure_key = ('deepseek', model)
        with LLMService._cache_lock:
            down_until = LLMService._failure_until.get(failure_key, 0)
            if down_until > time.monotonic():
                return LLMService.fallback_for_prompt(prompt)
        try:
            response = requests.post(
                f'{base}/chat/completions',
                headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'},
                json={
                    'model': model,
                    'messages': [{'role': 'user', 'content': prompt}],
                    'stream': False,
                    'temperature': 0.2,
                },
                timeout=60,
            )
            if response.status_code != 200:
                with LLMService._cache_lock:
                    LLMService._failure_until[failure_key] = time.monotonic() + LLMService._FAILURE_COOLDOWN
                print(f'[llm-fallback] DeepSeek HTTP {response.status_code}')
                return LLMService.fallback_for_prompt(prompt)
            payload = response.json() or {}
            choices = payload.get('choices') or []
            if not choices:
                return LLMService.fallback_for_prompt(prompt)
            content = str((choices[0].get('message') or {}).get('content') or '').strip()
            if not content:
                return LLMService.fallback_for_prompt(prompt)
            with LLMService._cache_lock:
                LLMService._failure_until.pop(failure_key, None)
            return content
        except Exception:
            with LLMService._cache_lock:
                LLMService._failure_until[failure_key] = time.monotonic() + LLMService._FAILURE_COOLDOWN
            print('[llm-fallback] DeepSeek offline/unavailable')
            return LLMService.fallback_for_prompt(prompt)


class LayaDecisionService:
    _pipeline = None
    _pipeline_model = None
    _pipeline_lock = threading.Lock()

    def __init__(self, backend=None):
        self.backend = backend

    def score(self, text, labels=None):
        labels = labels or state.get_tag_names() or ['backend', 'frontend', 'debugging']
        labels = [str(label).strip() for label in labels if str(label).strip()]
        if not labels:
            return {}
        if riser_config.IS_SAAS:
            return score_tags_with_embeddings(text, labels)
        chosen = self._resolve_backend()
        if state._laya_backend_logged != chosen:
            state._laya_backend_logged = chosen
            state.log(f'[laya] using {chosen}')
        if chosen == 'transformers':
            scored = self._score_transformers(text, labels)
            if scored is not None:
                return scored
            if (self.backend or state.settings.get('laya_backend') or 'auto') != 'transformers':
                scored = self._score_ollama(text, labels)
                if scored is not None:
                    return scored
        elif chosen == 'ollama':
            scored = self._score_ollama(text, labels)
            if scored is not None:
                return scored
        return LLMService.laya_scores_for_text(text, labels)

    def _resolve_backend(self):
        backend = (self.backend or state.settings.get('laya_backend') or 'auto').strip().lower()
        if backend == 'keyword':
            return 'keyword'
        if backend == 'ollama':
            return 'ollama'
        if backend == 'transformers':
            return 'transformers'
        if self._transformers_available():
            return 'transformers'
        if state.settings.get('ollama_url') and state.settings.get('ollama_model'):
            return 'ollama'
        return 'keyword'

    @classmethod
    def _transformers_available(cls):
        try:
            import transformers  # noqa: F401
            return True
        except Exception:
            return False

    @classmethod
    def _score_transformers(cls, text, labels):
        model_id = state.settings.get('laya_model') or 'facebook/bart-large-mnli'
        try:
            with cls._pipeline_lock:
                if cls._pipeline is None or cls._pipeline_model != model_id:
                    from transformers import pipeline
                    cls._pipeline = pipeline('zero-shot-classification', model=model_id)
                    cls._pipeline_model = model_id
                classifier = cls._pipeline
            result = classifier((text or '')[:2000], candidate_labels=labels, multi_label=True)
            names = result.get('labels') or []
            scores = result.get('scores') or []
            ordered = {str(name): round(float(score), 3) for name, score in zip(names, scores) if float(score) > 0}
            return ordered
        except Exception as exc:
            state.log(f'[laya] transformers unavailable: {exc}')
            cls._pipeline = None
            cls._pipeline_model = None
            return None

    @staticmethod
    def _score_ollama(text, labels):
        label_list = ', '.join(labels)
        prompt = (
            'Score each label from 0 to 1 for how well it fits the text. '
            'Reply with a JSON object only, keys exactly the labels, values numbers.\n'
            f'Labels: {label_list}\nText:\n{(text or "")[:2000]}'
        )
        raw = LLMService.ask(prompt, state.settings.get('ollama_url'), state.settings.get('ollama_model'))
        if not raw or raw in ('Unavailable', 'No code extracted.', 'DONE', 'M'):
            return None
        match = re.search(r'\{.*\}', raw, flags=re.DOTALL)
        if not match:
            return None
        try:
            payload = json.loads(match.group(0))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        scored = {}
        for label in labels:
            value = payload.get(label, payload.get(label.lower()))
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if number > 0:
                scored[label] = round(min(1.0, max(0.0, number)), 3)
        return scored or None


def _tag_by_name(name):
    for tag in state.tags:
        if str(tag.get('name') or tag.get('id')) == str(name):
            return tag
    return None


def ensure_tag_embeddings(embedder):
    """Embed every tag missing an embedding (``name + notes``); mutates in place."""
    pending_names = []
    pending_tags = []
    for tag in state.tags:
        if not tag.get('embedding'):
            pending_names.append(str(tag.get('name') or tag.get('id') or '').strip())
            pending_tags.append(tag)
    if not pending_names:
        return
    texts = []
    for tag in pending_tags:
        name = str(tag.get('name') or tag.get('id') or '').strip()
        notes = str(tag.get('notes') or '').strip()
        texts.append(f'{name}. {notes}' if notes else name)
    embeddings = embedder.embed(texts, background=True)
    for tag, embedding in zip(pending_tags, embeddings):
        tag['embedding'] = [float(x) for x in embedding]


def score_tags_with_embeddings(text, labels=None):
    """Score ``text`` against tags by cosine similarity over bge-m3 embeddings."""
    labels = [str(label).strip() for label in (labels or state.get_tag_names()) if str(label).strip()]
    if not labels:
        return {}
    try:
        embedder = get_embedding_service(lambda: state.settings)
        ensure_tag_embeddings(embedder)
        tag_embeddings = []
        tag_names = []
        for name in labels:
            tag = _tag_by_name(name)
            embedding = (tag or {}).get('embedding')
            if embedding:
                tag_embeddings.append(embedding)
                tag_names.append(name)
        if not tag_embeddings:
            return {}
        chunks = riser_tagging.chunk_text(text or '', summary='')
        chunk_embeddings = embedder.embed(chunks, background=False)
        return riser_tagging.score_chunks_for_tags(chunk_embeddings, tag_embeddings, tag_names)
    except Exception as exc:
        state.log(f'[embedding] tagging fell back to keyword overlap: {exc}')
        return LLMService.laya_scores_for_text(text, labels)


_TITLE_STOPWORDS = {
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'are', 'was', 'were', 'you', 'your',
    'our', 'not', 'but', 'have', 'has', 'had', 'will', 'just', 'into', 'about', 'then', 'than',
    'them', 'they', 'what', 'when', 'where', 'which', 'while', 'would', 'could', 'should',
    'there', 'their', 'been', 'being', 'also', 'can', 'its', 'let', 'use', 'using', 'used',
    'is', 'to', 'of', 'in', 'on', 'at', 'as', 'an', 'a', 'i', 'we', 'it', 'my', 'me', 'do',
    'does', 'did', 'how', 'why', 'all', 'any', 'some', 'very', 'too', 'so', 'if', 'or', 'by',
}


class _HtmlConversationExtractor(HTMLParser):
    BLOCK_TAGS = {'article', 'br', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'p', 'pre', 'td', 'tr'}
    SKIP_TAGS = {'script', 'style', 'title', 'noscript'}
    ROLE_LABELS = {'prompt', 'response', 'you said', 'gemini said', 'chatgpt said', 'assistant said'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.buffer = []
        self.stack = []
        self.role_stack = []
        self.skip_depth = 0

    @staticmethod
    def _role_hint(tag, attrs):
        values = [tag]
        for key, value in attrs:
            if key in ('class', 'id', 'data-message-author-role', 'data-test-id', 'aria-label'):
                values.append(str(value or ''))
        hint = ' '.join(values).lower()
        if re.search(r'\b(user|query|prompt|human)\b', hint):
            return 'user'
        if re.search(r'\b(assistant|model|response|bot)\b', hint):
            return 'assistant'
        return None

    def _current_role(self):
        return self.role_stack[-1] if self.role_stack else None

    def _flush(self):
        text = re.sub(r'\s+', ' ', ''.join(self.buffer)).strip()
        self.buffer = []
        if not text:
            return
        role = self._current_role()
        if role and text.lower() in self.ROLE_LABELS:
            return
        self.blocks.append((role, text))

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        role = self._role_hint(tag, attrs)
        self.stack.append((tag, role))
        if role:
            self.role_stack.append(role)
        if tag in self.BLOCK_TAGS:
            self._flush()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS and self.skip_depth:
            self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        role_boundary = bool(self.stack and self.stack[-1][0] == tag and self.stack[-1][1])
        if tag in self.BLOCK_TAGS or role_boundary:
            self._flush()
        while self.stack:
            open_tag, role = self.stack.pop()
            if role:
                self.role_stack.pop()
            if open_tag == tag:
                break

    def handle_data(self, data):
        if not self.skip_depth:
            self.buffer.append(data)

    def close(self):
        self._flush()
        super().close()


class ChatAnalyzer:
    @staticmethod
    def _fallback_title(text):
        words = re.findall(r"[A-Za-z0-9']+", (text or ''))
        meaningful = [w for w in words if len(w) > 2 and w.lower() not in _TITLE_STOPWORDS]
        if len(meaningful) < 4:
            meaningful = [w for w in words if len(w) > 2]
        if len(meaningful) < 4:
            meaningful = [w for w in (text or '').split() if w.strip()]
        words = meaningful[:4]
        defaults = ['Imported', 'Chat', 'Summary', 'Conversation']
        words.extend(defaults[len(words):])
        title = ' '.join(words)[:80]
        return title[:1].upper() + title[1:] if title else 'Imported Chat Summary Conversation'

    @staticmethod
    def _strict_title(title, text):
        candidate = re.sub(r'\s+', ' ', str(title or '').strip())
        if len(candidate.split()) == 4:
            return candidate[:80]
        return ChatAnalyzer._fallback_title(text)

    @staticmethod
    def _normalize_summary(summary):
        cleaned = re.sub(r'\s+', ' ', str(summary or '').strip())
        if not cleaned:
            return 'No summary available.'
        sentence = re.split(r'(?<=[.!?])\s+', cleaned)[0].strip()
        if not sentence:
            return 'No summary available.'
        if not sentence.endswith(('.', '!', '?')):
            sentence += '.'
        return sentence

    @staticmethod
    def _detect_language(text):
        text = (text or '')
        if re.search(r'[\u0400-\u04FF]', text):
            return 'ru'
        if re.search(r'[\u3040-\u30FF\u4E00-\u9FFF]', text):
            return 'ja'
        if re.search(r'[\uAC00-\uD7AF]', text):
            return 'ko'
        return 'en'

    @staticmethod
    def _parse_summary_payload(raw):
        if not raw:
            return None
        text = str(raw).strip()
        if not text:
            return None
        fenced = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, flags=re.DOTALL)
        if fenced:
            text = fenced.group(1)
        elif not text.startswith('{'):
            match = re.search(r'\{.*\}', text, flags=re.DOTALL)
            if match:
                text = match.group(0)
            else:
                return None
        try:
            payload = json.loads(text)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if 'title' not in payload and 'summary' not in payload and 'language' not in payload:
            return None
        return payload

    @staticmethod
    def _build_strict_summary(text, url, model):
        prompt = (
            'Return JSON only with keys "title", "summary", and "language". '
            'The title must be exactly 4 words, the summary must be exactly one sentence, and language must be a short code like "en" or "es".\n'
            f'Text:\n{text[:4000]}'
        )
        raw = LLMService.ask(prompt, url, model)
        payload = ChatAnalyzer._parse_summary_payload(raw)
        if not payload:
            return None
        title = str(payload.get('title') or '').strip()
        summary = str(payload.get('summary') or '').strip()
        language = str(payload.get('language') or '').strip() or ChatAnalyzer._detect_language(text)
        title = ChatAnalyzer._strict_title(title, text)
        summary = ChatAnalyzer._normalize_summary(summary or text)
        return {'title': title, 'summary': summary, 'language': language or 'en'}

    @staticmethod
    def _classify_closure(text, url, model):
        last_messages = (text or '')[-3000:]
        prompt = (
            'Analyze the end of this dev chat. Did the user get a solution (SOLVED), '
            'did the AI fail giving bad context (CONTEXT_LOST), or did it just end abruptly (TIMEOUT)? '
            'Reply with ONE exact word.\nChat end: ' + last_messages[-1000:]
        )
        raw = str(LLMService.ask(prompt, url, model) or '').upper()
        for label in ('CONTEXT_LOST', 'SOLVED', 'TIMEOUT'):
            pattern = r'\bCONTEXT[ _]LOST\b' if label == 'CONTEXT_LOST' else rf'\b{label}\b'
            if re.search(pattern, raw):
                return label
        return 'TIMEOUT'

    @staticmethod
    def _clean_text(value):
        if not value:
            return ''
        text = html.unescape(str(value))
        text = re.sub(r'<[^>]+>', ' ', text, flags=re.DOTALL)
        text = re.sub(r'\s+', ' ', text)
        return text.strip()

    @staticmethod
    def _extract_html_blocks(raw_html):
        if not raw_html:
            return []
        extractor = _HtmlConversationExtractor()
        try:
            extractor.feed(raw_html)
            extractor.close()
        except Exception:
            return []
        return list(extractor.blocks)

    @staticmethod
    def _extract_html_text(raw_html):
        return [text for _role, text in ChatAnalyzer._extract_html_blocks(raw_html)]

    @staticmethod
    def _extract_html_messages(raw_html):
        messages = []
        for role, text in ChatAnalyzer._extract_html_blocks(raw_html):
            if role not in ('user', 'assistant'):
                continue
            if messages and messages[-1]['role'] == role:
                messages[-1]['text'] = f"{messages[-1]['text']}\n{text}".strip()
            else:
                messages.append({'role': role, 'text': text})
        return messages

    @staticmethod
    def _extract_html_date(raw_html):
        patterns = (
            r'(?is)<meta[^>]+(?:property|name)=["\'](?:article:published_time|date|created)["\'][^>]+content=["\']([^"\']+)',
            r'(?is)<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:article:published_time|date|created)["\']',
            r'(?is)<time[^>]+datetime=["\']([^"\']+)',
        )
        for pattern in patterns:
            match = re.search(pattern, raw_html or '')
            if match:
                day = ChatAnalyzer._coerce_day(match.group(1))
                if day:
                    return day
        return None

    @staticmethod
    def _extract_from_mapping(mapping):
        parts = []

        def add_value(value):
            if isinstance(value, str):
                if value.strip():
                    parts.append(value)
            elif isinstance(value, list):
                for item in value:
                    add_value(item)
            elif isinstance(value, dict):
                for key in ('text', 'content', 'parts', 'value', 'message', 'response', 'prompt'):
                    if key in value:
                        add_value(value[key])

        if not isinstance(mapping, dict):
            return parts

        for node in mapping.values():
            add_value(node)

        return [p for p in parts if p]

    @staticmethod
    def _coerce_day(value):
        if value is None or value == '':
            return None
        if isinstance(value, datetime.datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=datetime.timezone.utc)
            return value.date().isoformat()
        if isinstance(value, (int, float)):
            number = float(value)
            if number <= 0:
                return None
            if number > 100000000000:
                number /= 1000.0
            try:
                return datetime.datetime.fromtimestamp(number, datetime.timezone.utc).date().isoformat()
            except (OverflowError, OSError, ValueError):
                return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if re.fullmatch(r'\d+(\.\d+)?', text):
                return ChatAnalyzer._coerce_day(float(text))
            try:
                parsed = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
                return parsed.date().isoformat()
            except ValueError:
                match = re.search(r'(\d{4}-\d{2}-\d{2})', text)
                return match.group(1) if match else None
        return None

    @staticmethod
    def _normalize_role(value):
        text = str(value or '').lower()
        if 'assistant' in text or 'model' in text:
            return 'assistant'
        if 'user' in text or 'human' in text:
            return 'user'
        if 'system' in text or 'tool' in text or 'function' in text:
            return 'system'
        return ''

    @staticmethod
    def _message_text(message):
        if not isinstance(message, dict):
            return ''
        content = message.get('content')
        if content is None or content == '':
            for key in ('text', 'parts', 'value', 'response', 'prompt', 'message'):
                if message.get(key) not in (None, ''):
                    content = message[key]
                    break
        parts = ChatAnalyzer._extract_from_mapping({'content': content})
        for key in ('text', 'value', 'response', 'prompt'):
            value = message.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value)
        return '\n'.join(dict.fromkeys(part for part in parts if str(part).strip()))

    @staticmethod
    def _chatgpt_mapping_messages(payload):
        mapping = payload.get('mapping')
        if not isinstance(mapping, dict):
            return []
        current_node = payload.get('current_node')
        nodes = []
        from_chain = False
        if current_node and current_node in mapping:
            from_chain = True
            seen = set()
            node_id = current_node
            chain = []
            while node_id and node_id in mapping and node_id not in seen:
                seen.add(node_id)
                node = mapping[node_id]
                if not isinstance(node, dict):
                    break
                chain.append(node)
                node_id = node.get('parent')
            nodes = list(reversed(chain))
        else:
            nodes = list(mapping.values())

        collected = []
        for index, node in enumerate(nodes):
            if not isinstance(node, dict):
                continue
            message = node.get('message')
            if not isinstance(message, dict):
                message = node if (node.get('content') or node.get('author')) else None
            if not isinstance(message, dict):
                continue
            author = message.get('author') or node.get('author') or {}
            role = ChatAnalyzer._normalize_role(author.get('role') if isinstance(author, dict) else author)
            if role == 'system':
                continue
            if role not in ('user', 'assistant'):
                role = 'user'
            text = ChatAnalyzer._message_text(message)
            if not text:
                continue
            created = message.get('create_time')
            if created is None:
                created = node.get('create_time')
            try:
                created = float(created) if created is not None else None
            except (TypeError, ValueError):
                created = None
            collected.append({
                'role': role,
                'text': text,
                'created': created,
                'index': index,
            })

        if not from_chain:
            collected.sort(key=lambda item: (item['created'] is None, item['created'] or 0.0, item['index']))
        messages = []
        for item in collected:
            if messages and messages[-1]['role'] == item['role'] and messages[-1]['text'] == item['text']:
                continue
            messages.append({'role': item['role'], 'text': item['text']})
        return messages

    @staticmethod
    def _extract_message_list(raw_messages):
        text_parts = []
        messages = []
        for msg in raw_messages:
            if not isinstance(msg, dict):
                continue
            payload = msg.get('message') if isinstance(msg.get('message'), dict) else msg
            text = ChatAnalyzer._message_text(payload)
            if not text:
                continue
            author = payload.get('author') or msg.get('author') or {}
            role = ChatAnalyzer._normalize_role(author.get('role') if isinstance(author, dict) else author)
            if not role:
                role = ChatAnalyzer._normalize_role(payload.get('role') or msg.get('role'))
            if role == 'system':
                continue
            if role not in ('user', 'assistant'):
                role = 'user'
            text_parts.append(text)
            messages.append({'role': role, 'text': text})
        return text_parts, messages

    @staticmethod
    def _extract_from_json(data):
        found = []
        if isinstance(data, list):
            for item in data:
                found.extend(ChatAnalyzer._extract_from_json(item))
        elif isinstance(data, dict):
            if 'mapping' in data:
                mapping = data.get('mapping')
                messages = ChatAnalyzer._chatgpt_mapping_messages(data)
                text_parts = [message['text'] for message in messages]
                if not text_parts:
                    text_parts = ChatAnalyzer._extract_from_mapping(mapping)
                found.append({
                    'title': data.get('title', 'Imported Chat'),
                    'source': 'ChatGPT',
                    'text_parts': text_parts,
                    'messages': messages,
                    'created_on': ChatAnalyzer._coerce_day(data.get('create_time') or data.get('update_time')),
                })
            else:
                raw_messages = None
                for key in ('messages', 'turns', 'contents', 'history'):
                    value = data.get(key)
                    if isinstance(value, list):
                        raw_messages = value
                        break
                if raw_messages is not None:
                    text_parts, messages = ChatAnalyzer._extract_message_list(raw_messages)
                    if text_parts:
                        found.append({
                            'title': data.get('title') or data.get('name') or 'Imported Chat',
                            'source': 'Gemini',
                            'text_parts': text_parts,
                            'messages': messages,
                            'created_on': ChatAnalyzer._coerce_day(data.get('update_time') or data.get('updateTime') or data.get('timestamp') or data.get('create_time')),
                        })
                else:
                    for key in ('title', 'text', 'content', 'prompt', 'response', 'value'):
                        if key in data and isinstance(data[key], str):
                            found.append({
                                'title': data.get('title', 'Imported Chat'),
                                'source': 'Gemini',
                                'text_parts': [data[key]],
                                'created_on': ChatAnalyzer._coerce_day(data.get('update_time') or data.get('updateTime') or data.get('timestamp') or data.get('create_time')),
                            })
                            break
                    if not found:
                        for key in ('conversations', 'chat', 'conversation'):
                            if key in data:
                                found.extend(ChatAnalyzer._extract_from_json(data[key]))
        return found

    @staticmethod
    def parse_and_analyze(file_data, url, model):
        extracted = []
        raw_text = (file_data or '').strip()
        if not raw_text:
            return extracted

        try:
            payload = json.loads(raw_text)
            parsed_entries = ChatAnalyzer._extract_from_json(payload)
        except Exception:
            parsed_entries = []

        if not parsed_entries:
            lowered = raw_text.lower()
            if any(token in lowered for token in ('<!doctype', '<html', '<body', '<article', '<div', '<p ')):
                title = re.search(r'(?is)<title\b[^>]*>(.*?)</title>', raw_text)
                title_text = ChatAnalyzer._clean_text(title.group(1)) if title else 'Gemini Export'
                html_messages = ChatAnalyzer._extract_html_messages(raw_text)
                text_parts = [message['text'] for message in html_messages] or ChatAnalyzer._extract_html_text(raw_text)
                parsed_entries = [{
                    'title': title_text,
                    'source': 'Gemini',
                    'text_parts': text_parts,
                    'messages': html_messages,
                    'created_on': ChatAnalyzer._extract_html_date(raw_text),
                }]

        if not parsed_entries:
            parsed_entries = [{'title': 'Imported Chat', 'source': 'Gemini', 'text_parts': [raw_text[:4000]], 'created_on': None}]

        for conv in parsed_entries:
            text_parts = conv.get('text_parts', [])
            if not text_parts:
                continue
            source = conv.get('source', 'Gemini')
            full_text = ' '.join(text_parts)
            closure = ChatAnalyzer._classify_closure(full_text, url, model)
            summary_payload = ChatAnalyzer._build_strict_summary(full_text, url, model)
            if summary_payload:
                title = summary_payload['title']
                summary = summary_payload['summary']
                language = summary_payload['language']
            else:
                title = ChatAnalyzer._strict_title(conv.get('title'), full_text)
                summary = ChatAnalyzer._normalize_summary(LLMService.clamp_description(full_text, state.settings.get('description_word_budget', 18)))
                language = ChatAnalyzer._detect_language(full_text)
            tags = LayaDecisionService().score(full_text)
            extracted.append({
                'id': str(uuid.uuid4()),
                'title': ChatAnalyzer._strict_title(title, full_text),
                'source': source,
                'text': full_text,
                'summary': summary,
                'language': language,
                'closure_reason': closure,
                'created_on': conv.get('created_on'),
                'messages': conv.get('messages') or [{'role': 'user', 'text': full_text}],
                'tags': tags,
            })
        return extracted


_USELESS_SUMMARIES = {
    'no code extracted',
    'unavailable',
    'done',
    'analysis failed',
    'github repository',
    'none',
    'n/a',
    's',
    'm',
    'l',
    'xl',
}


def _abandoned_days(repo_data, now=None):
    """Days since the last push/commit, always UTC-aware and never a fake 30."""
    moment = None
    for key in ('pushed_at', 'last_update', 'updated_at'):
        moment = coerce_datetime(repo_data.get(key))
        if moment is not None:
            break
    if moment is None:
        return 0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return max(0, (now.astimezone(datetime.timezone.utc) - moment.astimezone(datetime.timezone.utc)).days)


def _usable_summary(text):
    cleaned = LLMService.clamp_description(text)
    if not cleaned:
        return ''
    if cleaned.lower().strip(' .,:;!-') in _USELESS_SUMMARIES:
        return ''
    return cleaned


def _summary_with_fallback(llm_text, repo_data, name):
    """Keep a usable LLM summary; otherwise reuse the GitHub description."""
    summary = _usable_summary(llm_text)
    if summary:
        return summary
    existing = _usable_summary(repo_data.get('description'))
    if existing:
        return existing
    pretty = re.sub(r'[-_]+', ' ', str(name or '').split('/')[-1]).strip()
    if not pretty:
        pretty = str(name or 'Repository')
    return LLMService.clamp_description(f'{pretty} repository')


SYNC_SCOPES = ('public', 'private', 'organizations', 'shared')
_LLM_FALLBACK_FLAG = threading.local()

# Markdown documentation vectorization bounds: the homeserver has 8 GB RAM and
# the ZIP stays in memory, so cap both the number of docs and their total size.
MARKDOWN_SKIP_PARTS = (
    'node_modules/', '.git/', 'vendor/', 'dist/', 'build/', '.venv/', 'venv/',
    '__pycache__/', 'site-packages/', 'target/', 'coverage/', '.next/',
)
MARKDOWN_MAX_FILES = 40
MARKDOWN_MAX_FILE_BYTES = 250_000
MARKDOWN_MAX_TOTAL_CHARS = 450_000
MARKDOWN_MAX_CHUNKS = 6


def _markdown_priority(path):
    name = str(path or '').lower().rsplit('/', 1)[-1]
    order = ('readme.md', 'agents.md', 'roadmap.md', 'todo.md', 'architecture.md', 'claude.md')
    if name in order:
        return order.index(name)
    if str(path or '').lower().startswith('docs/'):
        return 10
    return 20


def _analysis_model_label():
    """Human-readable provider/model that produced the current analysis."""
    provider = str(state.settings.get('primary_llm_provider') or 'ollama').lower()
    if provider == 'deepseek':
        model = str(state.settings.get('deepseek_model') or 'deepseek-chat')
        if not str(state.settings.get('deepseek_api_key') or '').strip():
            return 'fallback/no-deepseek-key'
    else:
        model = str(state.settings.get('ollama_model') or 'llama3.1')
    label = f'{provider}/{model}'
    if getattr(_LLM_FALLBACK_FLAG, 'used', False):
        label = f'fallback ({label})'
    return label


def _is_markdown_path(path):
    lowered = str(path or '').lower()
    if not lowered.endswith('.md'):
        return False
    padded = f'/{lowered}'
    return not any(part in padded for part in MARKDOWN_SKIP_PARTS)


def extract_markdown_docs(zip_bytes):
    """Read ``*.md`` files from a ZIP in RAM (README, AGENTS, ROADMAP, ...)."""
    docs = []
    total_chars = 0
    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
            infos = sorted(
                archive.infolist(),
                key=lambda info: (_markdown_priority(info.filename), info.filename),
            )
            for info in infos:
                if len(docs) >= MARKDOWN_MAX_FILES or total_chars >= MARKDOWN_MAX_TOTAL_CHARS:
                    break
                if info.is_dir() or info.file_size > MARKDOWN_MAX_FILE_BYTES:
                    continue
                if not _is_markdown_path(info.filename):
                    continue
                try:
                    text = archive.read(info).decode('utf-8', errors='ignore').strip()
                except Exception:
                    continue
                if not text:
                    continue
                remaining = MARKDOWN_MAX_TOTAL_CHARS - total_chars
                text = text[:remaining]
                docs.append({'file_path': info.filename, 'text': text})
                total_chars += len(text)
    except zipfile.BadZipFile:
        return []
    return docs


def _chunk_markdown_docs(docs):
    chunks = []
    for doc in docs:
        for index, chunk in enumerate(riser_tagging.chunk_text(doc.get('text') or '')):
            text = (chunk or '').strip()
            if not text:
                continue
            chunks.append(
                {'file_path': doc.get('file_path') or 'README.md', 'chunk_index': index, 'text': text}
            )
            if len(chunks) >= MARKDOWN_MAX_CHUNKS:
                return chunks
    return chunks


def _embed_in_batches(embedder, texts, batch_size=1):
    """Keep Ollama requests small enough for the 8 GB homeserver to finish."""
    embeddings = []
    for start in range(0, len(texts), batch_size):
        embeddings.extend(embedder.embed(texts[start:start + batch_size], background=True))
    return embeddings



def _normalize_sync_scopes(payload):
    """Map the scope payload to the supported keys; missing means all repos."""
    raw = payload.get('scopes') if isinstance(payload, dict) else None
    if raw is None:
        return list(SYNC_SCOPES)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    normalized = []
    for scope in raw:
        key = str(scope or '').strip().lower()
        if key in SYNC_SCOPES and key not in normalized:
            normalized.append(key)
    return normalized


def _discover_github_repos(user, scopes):
    """List the user's repos for the selected scopes, de-duplicated by repo id."""
    scopes = set(scopes)
    discovered = []
    seen = set()

    def add(items):
        for repo in items:
            repo_id = getattr(repo, 'id', None)
            if repo_id is not None and repo_id in seen:
                continue
            if repo_id is not None:
                seen.add(repo_id)
            discovered.append(repo)

    def owned():
        return user.get_repos(
            affiliation='owner', sort='updated', direction='desc'
        )

    if 'public' in scopes or 'private' in scopes:
        for repo in owned():
            is_private = bool(getattr(repo, 'private', False))
            if (is_private and 'private' in scopes) or (not is_private and 'public' in scopes):
                add([repo])
    if 'organizations' in scopes:
        add(
            user.get_repos(
                affiliation='organization_member', sort='updated', direction='desc'
            )
        )
    if 'shared' in scopes:
        add(
            user.get_repos(
                affiliation='collaborator', sort='updated', direction='desc'
            )
        )
    return discovered


class RepoAnalyzer:
    MENTAL_DEBT_PATTERNS = (
        r'(?i)\b(?:fixme|todo)\b',
        r'(?i)\b(?:i hate this part|this is a mess|what a mess|ugly hack|quick hack|temporary workaround|workaround)\b',
        r'(?i)\b(?:hack|mess|broken|frustrat(?:ed|ing)|painful)\b',
    )

    def __init__(self, token, ollama_url, ollama_model):
        self.token = token
        self.headers = {'Authorization': f'token {token}'}
        self.ollama_url = ollama_url
        self.ollama_model = ollama_model

    @classmethod
    def _mental_debt_hits(cls, file_name, line, index):
        for pattern in cls.MENTAL_DEBT_PATTERNS:
            if re.search(pattern, line):
                snippet = re.sub(r'\s+', ' ', line).strip()
                return f'Mental debt: {file_name}:{index + 1} - {snippet[:90]}'
        return None

    def _recent_commits(self, repo_name):
        try:
            repo = Github(self.token).get_repo(repo_name)
            messages = []
            commits = list(repo.get_commits()[:5])
            for commit in commits:
                message = getattr(getattr(commit, 'commit', None), 'message', None)
                if message:
                    messages.append(message)
            commit_sha = commits[0].sha if commits else None
            return messages, commit_sha
        except Exception as exc:
            state.log(f'[repo-sync] commit fetch failed for {repo_name}: {exc}')
            return [], None

    def fetch_zip(self, repo_name):
        cached = state.repo_cache.get(repo_name)
        if cached:
            return cached
        resp = requests.get(
            f'https://api.github.com/repos/{repo_name}/zipball',
            headers=self.headers,
            timeout=120,
        )
        if resp.status_code == 200:
            state.repo_cache.put(repo_name, resp.content)
            return resp.content
        return None

    def _vectorize_markdown_docs(self, repo_data, docs, force=False):
        """Chunk + embed Markdown docs and store them in pgvector."""
        if not riser_config.IS_SAAS:
            return 0
        user_id = get_current_user()
        if user_id is None:
            return 0
        repo_id = repo_data.get('id')
        name = repo_data.get('full_name') or repo_data.get('name') or ''
        commit_sha = repo_data.get('commit_sha')
        if not force and commit_sha and riser_store.repo_docs_commit(user_id, repo_id) == commit_sha:
            state.log(f'[repo-docs] {name}: commit {str(commit_sha)[:7]} unchanged, skipping vectors')
            return 0
        chunks = _chunk_markdown_docs(docs)
        if not chunks:
            riser_store.replace_repo_docs(
                user_id, repo_id, [], commit_sha, repo_data.get('pushed_at')
            )
            state.log(f'[repo-docs] {name}: no Markdown docs found')
            return 0
        embedder = get_embedding_service(lambda: state.settings)
        embeddings = _embed_in_batches(embedder, [chunk['text'] for chunk in chunks])
        riser_store.replace_repo_docs(
            user_id,
            repo_id,
            [
                {**chunk, 'embedding': embedding}
                for chunk, embedding in zip(chunks, embeddings)
            ],
            commit_sha,
            repo_data.get('pushed_at'),
        )
        state.log(f'[repo-docs] {name}: vectorized {len(chunks)} chunks from {len(docs)} files')
        return len(chunks)

    def vectorize_markdown(self, repo_data, zip_content, force=False):
        return self._vectorize_markdown_docs(
            repo_data, extract_markdown_docs(zip_content), force=force
        )

    def fetch_readme_and_files(self, repo_name):
        payload = {'readme': '', 'files': [], 'tech_stack': []}
        try:
            files_resp = requests.get(f'https://api.github.com/repos/{repo_name}/contents', headers=self.headers, timeout=20)
            if files_resp.status_code == 200:
                entries = files_resp.json() or []
                if isinstance(entries, list):
                    payload['files'] = [str(item.get('name') or '') for item in entries if isinstance(item, dict) and item.get('name')]
            readme_resp = requests.get(f'https://api.github.com/repos/{repo_name}/readme', headers=self.headers, timeout=20)
            if readme_resp.status_code == 200:
                readme_data = readme_resp.json() or {}
                content = readme_data.get('content') or ''
                if content:
                    try:
                        import base64
                        payload['readme'] = base64.b64decode(content).decode('utf-8', errors='ignore')
                    except Exception:
                        payload['readme'] = str(content)
        except Exception:
            return payload
        file_names = [str(name).lower() for name in payload['files'] if str(name).strip()]
        payload['tech_stack'] = sorted({
            'nodejs' if 'package.json' in file_names else '',
            'python' if any(name.endswith('requirements.txt') or name.endswith('pyproject.toml') or name.endswith('poetry.lock') for name in file_names) else '',
            'rust' if 'cargo.toml' in file_names else '',
            'golang' if 'go.mod' in file_names else '',
            'docker' if 'dockerfile' in file_names else '',
            'docker-compose' if any(name.endswith('docker-compose.yml') or name.endswith('compose.yaml') for name in file_names) else '',
            'react' if any('react' in name for name in file_names) else '',
            'api' if any('flask' in name or 'fastapi' in name for name in file_names) else '',
        })
        payload['tech_stack'] = [item for item in payload['tech_stack'] if item]
        return payload

    @staticmethod
    def _detect_tech_stack(zip_bytes):
        stack = set()
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
            for info in z.infolist():
                if info.is_dir() or info.file_size > 200000:
                    continue
                name = info.filename.lower()
                if name.endswith('package.json'):
                    stack.add('nodejs')
                if name.endswith('requirements.txt'):
                    stack.add('python')
                if name.endswith('pyproject.toml') or name.endswith('poetry.lock'):
                    stack.add('python')
                if name.endswith('cargo.toml'):
                    stack.add('rust')
                if name.endswith('go.mod'):
                    stack.add('golang')
                if name.endswith('dockerfile'):
                    stack.add('docker')
                if name.endswith('prisma/schema.prisma'):
                    stack.add('prisma')
                if name.endswith('docker-compose.yml') or name.endswith('compose.yaml'):
                    stack.add('docker-compose')
                if 'react' in name:
                    stack.add('react')
                if 'flask' in name or 'fastapi' in name:
                    stack.add('api')
        return sorted(stack)

    def analyze(self, repo_data, generation=None, force_docs=False, defer_docs=False):
        name = repo_data['full_name']
        _LLM_FALLBACK_FLAG.used = False
        with state.work_gate:
            try:
                if generation is not None and not state.is_current_scan(generation):
                    return
                with state.lock:
                    if generation is not None and generation != state.scan_generation:
                        return
                    match = next((repo for repo in state.repos if str(repo.get('id')) == str(repo_data.get('id'))), None)
                    if match is not None:
                        match['status'] = 'analyzing'
                state.log(f'[repo-sync] starting {name}')
                messages, commit_sha = self._recent_commits(name)
                repo_data['commits'] = messages
                repo_data['commit_sha'] = commit_sha
                if not state.settings.get('zip_processing_enabled', True):
                    self._analyze_lightweight(repo_data, generation, name, force_docs=force_docs, defer_docs=defer_docs)
                    return
                zip_content = self.fetch_zip(name)
                if not zip_content:
                    state.log(f'[repo-sync] skipped {name}: zip unavailable')
                    self._finish_repo(repo_data, generation, {'status': 'error', 'description': repo_data.get('description') or 'ZIP unavailable'})
                    return
                self._analyze_zip(repo_data, generation, name, zip_content, force_docs=force_docs, defer_docs=defer_docs)
            except Exception as exc:
                state.log(f'[repo-sync] failed {name}: {exc}')
                self._finish_repo(repo_data, generation, {'status': 'error', 'description': 'Analysis failed'})

    def _analyze_lightweight(self, repo_data, generation, name, force_docs=False, defer_docs=False):
        repo_context = self.fetch_readme_and_files(name)
        readme = (repo_context.get('readme') or '').strip()
        file_names = repo_context.get('files') or []
        text = ' '.join(filter(None, [repo_data.get('description') or '', readme]))
        summary = _summary_with_fallback(text or '', repo_data, name)
        tags = LayaDecisionService().score(readme or text or name)
        days_abandoned = _abandoned_days(repo_data)
        mood = LLMService.ask(f"Analyze the developer's mood from these commits. Are they FRUSTRATED, BORED, or DONE? Reply one word:\n{' '.join(repo_data.get('commits', []))}", self.ollama_url, self.ollama_model)
        tshirt = LLMService.ask(f"Estimate resurrection effort (S, M, L, XL) based on {len(file_names)} files and the README context. Reply with one letter/word only.", self.ollama_url, self.ollama_model)
        if not mood:
            mood = 'DONE'
        if not tshirt:
            tshirt = 'M'
        if readme and not defer_docs:
            try:
                self._vectorize_markdown_docs(
                    repo_data,
                    [{'file_path': 'README.md', 'text': readme}],
                    force=force_docs,
                )
            except Exception as exc:
                state.log(f'[repo-docs] {name}: vectorization failed: {exc}')
        self._finish_repo(repo_data, generation, {
            'id': repo_data['id'],
            'name': name,
            'full_name': name,
            'description': summary,
            'mood': mood,
            'tshirt': tshirt,
            'abandon_score': min(100, max(0, int((days_abandoned / 365) * 60))),
            'days_abandoned': days_abandoned,
            'custom_lines': 0,
            'smells': [],
            'todos': [],
            'secrets': 0,
            'tech_stack': sorted(set(repo_context.get('tech_stack') or [])),
            'env_vars': [],
            'db_schemas': [],
            'endpoints': [],
            'updated_at': repo_data.get('last_update'),
            'status': 'ready',
            'tags': tags,
            'content_hash': repo_data.get('content_hash'),
            'tag_fingerprint': state.tag_fingerprint(),
            'commit_sha': repo_data.get('commit_sha'),
            'analyzed_model': _analysis_model_label(),
            'analyzed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'cache_hit': False,
            'readme_excerpt': readme[:2000],
        })
        state.log(f"[repo-sync] lightweight scan complete {name}: files={len(file_names)}, readme={len(readme) > 0}")

    def _finish_repo(self, repo_data, generation, fields):
        flush_now = False
        with state.lock:
            if generation is not None and generation != state.scan_generation:
                return
            repo_match = next((repo for repo in state.repos if str(repo.get('id')) == str(repo_data.get('id'))), None)
            if repo_match is None:
                return
            repo_match.update(fields)
            state.recompute_stats()
            flush_now = state.note_scan_dirty()
        if flush_now:
            state.flush_scan_cache()

    def _analyze_zip(self, repo_data, generation, name, zip_content, force_docs=False, defer_docs=False):

        data = {'todos': [], 'secrets': [], 'env_vars': set(), 'db_schemas': set(), 'tech_stack': [], 'custom_lines': 0, 'smells': [], 'endpoints': [], 'mental_debt': []}
        snippets = []
        sec_pat = re.compile(r'(?i)(api_key|secret|password|token)\s*[:=]\s*[\'\"][a-zA-Z0-9_\-]{10,}[\'\"]')

        with zipfile.ZipFile(io.BytesIO(zip_content)) as z:
            for info in z.infolist():
                if info.is_dir() or info.file_size > 500000 or 'node_modules' in info.filename:
                    continue
                fname = info.filename
                lower_name = fname.lower()
                if lower_name.endswith(('package.json', 'requirements.txt', 'pyproject.toml', 'cargo.toml', 'go.mod', 'dockerfile', 'docker-compose.yml', 'compose.yaml')):
                    data['tech_stack'].extend(self._detect_tech_stack(zip_content))
                if lower_name.endswith(('.env', 'config.json', '.env.example')):
                    try:
                        content = z.read(info).decode('utf-8', errors='ignore')
                        for line in content.splitlines():
                            if '=' in line and not line.strip().startswith('#'):
                                key = line.split('=', 1)[0].strip()
                                if key:
                                    data['env_vars'].add(key)
                    except Exception:
                        pass
                if fname.endswith(('.py', '.js', '.ts', '.rs', '.go', '.java')):
                    try:
                        content = z.read(info).decode('utf-8', errors='ignore')
                        lines = content.split('\n')
                        data['custom_lines'] += len(lines)
                        if len(lines) > 1000:
                            data['smells'].append(f'God File: {fname.split("/")[-1]}')
                        for i, line in enumerate(lines):
                            if 'TODO:' in line or 'FIXME:' in line:
                                data['todos'].append(line.strip()[:60])
                            mental_hit = self._mental_debt_hits(fname.split('/')[-1], line, i)
                            if mental_hit:
                                data['mental_debt'].append(mental_hit)
                                data['smells'].append(mental_hit)
                            if sec_pat.search(line):
                                data['secrets'].append(fname.split('/')[-1])
                            if re.search(r'@app\.route|router\.(get|post|put|delete)|app\.route|app\.(get|post|put|delete)', line):
                                data['endpoints'].append(line.strip())
                            if 'console.log' in line or 'print(' in line or 'var_dump' in line:
                                data['smells'].append(f'Console log: {fname.split("/")[-1]}:{i + 1}')
                            if 'prisma' in line.lower() or 'sqlalchemy' in line.lower() or 'mongoose' in line.lower():
                                data['db_schemas'].add(fname.split('/')[-1])
                        if len(snippets) < 2 and len(lines) > 15:
                            snippets.append('\n'.join(lines[:40]))
                    except Exception:
                        pass

        commits = '\n'.join(repo_data.get('commits', []))
        debt_hint = ' '.join(data['mental_debt'][:6])
        mood_prompt = f"Analyze the developer's mood from these commits. Are they FRUSTRATED, BORED, or DONE? Reply one word:\n{commits}"
        if debt_hint:
            mood_prompt = f"{mood_prompt}\nMental debt markers:\n{debt_hint}"
        mood = LLMService.ask(mood_prompt, self.ollama_url, self.ollama_model)
        tshirt = LLMService.ask(f"Estimate resurrection effort (S, M, L, XL) based on {data['custom_lines']} lines of code and {len(data['todos'])} TODOs. Reply with one letter/word only.", self.ollama_url, self.ollama_model)
        if snippets:
            desc = LLMService.ask(
                f"Write a summary of at most {state.settings.get('description_word_budget', 18)} words of this code:\n{' '.join(snippets)}",
                self.ollama_url,
                self.ollama_model,
            )
        else:
            desc = ''
        desc = _summary_with_fallback(desc, repo_data, name)

        days_abandoned = _abandoned_days(repo_data)
        abandon_score = min(100, max(0, int((days_abandoned / 365) * 60 + (len(data['todos']) * 5) + (len(data['smells']) * 2))))
        tags = LayaDecisionService().score(' '.join(snippets) or name)
        if generation is not None and not state.is_current_scan(generation):
            return
        try:
            if not defer_docs:
                self.vectorize_markdown(repo_data, zip_content, force=force_docs)
        except Exception as exc:
            state.log(f'[repo-docs] {name}: vectorization failed: {exc}')

        self._finish_repo(repo_data, generation, {
            'id': repo_data['id'],
            'name': name,
            'full_name': name,
            'description': desc,
            'mood': mood,
            'tshirt': tshirt,
            'abandon_score': abandon_score,
            'days_abandoned': days_abandoned,
            'custom_lines': data['custom_lines'],
            'smells': data['smells'],
            'todos': data['todos'],
            'mental_debt': data['mental_debt'],
            'secrets': len(data['secrets']),
            'tech_stack': sorted(set(data['tech_stack'] + list(self._detect_tech_stack(zip_content)))),
            'env_vars': sorted(data['env_vars']),
            'db_schemas': sorted(data['db_schemas']),
            'endpoints': data['endpoints'],
            'updated_at': repo_data.get('last_update'),
            'status': 'ready',
            'tags': tags,
            'content_hash': repo_data.get('content_hash'),
            'tag_fingerprint': state.tag_fingerprint(),
            'commit_sha': repo_data.get('commit_sha'),
            'analyzed_model': _analysis_model_label(),
            'analyzed_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'cache_hit': False,
        })
        state.log(f"[repo-sync] complete {name}: loc={data['custom_lines']}, mood={mood}, effort={tshirt}, abandoned_days={days_abandoned}")


_LINK_STOPWORDS = {
    'the', 'and', 'for', 'with', 'that', 'this', 'from', 'are', 'was', 'were', 'you', 'your',
    'our', 'not', 'but', 'have', 'has', 'had', 'will', 'just', 'into', 'about', 'then', 'than',
    'them', 'they', 'what', 'when', 'where', 'which', 'while', 'would', 'could', 'should',
    'there', 'their', 'been', 'being', 'also', 'can', 'its', 'let', 'use', 'using', 'used',
    'each', 'every', 'same', 'such', 'only', 'more', 'most', 'other', 'another', 'still',
    'next', 'first', 'last', 'new', 'old', 'one', 'two', 'three', 'much', 'many', 'even',
    'ever', 'again', 'back', 'down', 'out', 'off', 'through', 'after', 'before', 'over',
    'under', 'between', 'during', 'here', 'there', 'very', 'too', 'all', 'any', 'some',
}


class ChatLinker:
    def __init__(self, ollama_url=None, ollama_model=None):
        self.ollama_url = ollama_url or state.settings.get('ollama_url')
        self.ollama_model = ollama_model or state.settings.get('ollama_model')

    @staticmethod
    def tokenize(text):
        return {
            token for token in re.findall(r'[a-z0-9]{3,}', (text or '').lower())
            if token not in _LINK_STOPWORDS and not token.isdigit()
        }

    @staticmethod
    def chat_fingerprint(chat):
        raw = '|'.join([
            str(chat.get('title') or ''),
            str(chat.get('created_on') or ''),
            str(chat.get('text') or '')[:400],
        ])
        return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]

    @staticmethod
    def readme_excerpt(repo):
        explicit = repo.get('readme_excerpt') or repo.get('readme') or ''
        if explicit:
            return str(explicit)[:800]
        keys = [key for key in (repo.get('full_name'), repo.get('name')) if key]
        for key in keys:
            blob = state.repo_cache.get(key)
            if not blob:
                continue
            try:
                with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                    for info in archive.infolist():
                        if info.is_dir() or not info.filename.upper().endswith('README.MD'):
                            continue
                        return archive.read(info).decode('utf-8', errors='ignore')[:800]
            except Exception:
                continue
        return ''

    @staticmethod
    def repo_docs_excerpt(repo):
        """Markdown docs give the linker far richer behavior than the description."""
        if not riser_config.IS_SAAS:
            return ''
        user_id = get_current_user()
        if user_id is None:
            return ''
        try:
            docs = riser_store.list_repo_docs(user_id, repo.get('id'), limit=6)
        except Exception:
            return ''
        return ' '.join(str(doc.get('text') or '') for doc in docs)[:1200]

    @staticmethod
    def dossier_body(repo):
        parts = [
            repo.get('description') or '',
            ' '.join(repo.get('tech_stack') or []),
            ' '.join(str(item) for item in (repo.get('endpoints') or [])),
            ' '.join(str(item) for item in (repo.get('todos') or [])),
            ChatLinker.readme_excerpt(repo),
            ChatLinker.repo_docs_excerpt(repo),
        ]
        return '\n'.join(str(part) for part in parts if part)

    @staticmethod
    def _scores_above_confidence(scores):
        threshold = confidence_ratio()
        kept = {}
        for key, value in (scores or {}).items():
            try:
                number = float(value)
            except (TypeError, ValueError):
                continue
            if number >= threshold:
                kept[str(key).lower()] = number
        return kept

    @staticmethod
    def laya_overlap(repo, chat):
        repo_scores = ChatLinker._scores_above_confidence(repo.get('tags'))
        chat_scores = ChatLinker._scores_above_confidence(chat.get('tags'))
        shared = set(repo_scores) & set(chat_scores)
        if not shared:
            return 0.0
        return sum(min(repo_scores[key], chat_scores[key]) for key in shared) / len(shared)

    @staticmethod
    def cheap_score(repo, chat):
        body_tokens = ChatLinker.tokenize(ChatLinker.dossier_body(repo))
        chat_tokens = ChatLinker.tokenize(' '.join([
            chat.get('title') or '',
            chat.get('summary') or '',
            chat.get('text') or '',
        ]))
        overlap = body_tokens & chat_tokens
        if body_tokens and overlap:
            word = min(1.0, len(overlap) / min(6, len(body_tokens)))
        else:
            word = 0.0
        score = (0.5 * ChatLinker.laya_overlap(repo, chat)) + (0.5 * word)
        name = (repo.get('full_name') or repo.get('name') or '').split('/')[-1]
        name_tokens = ChatLinker.tokenize(name)
        if name_tokens and name_tokens <= chat_tokens and score >= 0.2:
            score = min(1.0, score + 0.05)
        return round(score, 3), overlap

    @staticmethod
    def overlap_reason(overlap):
        words = ', '.join(sorted(overlap)[:4])
        if not words:
            return 'This conversation matches how the repository behaves, not only its name.'
        return f'This conversation shares unfinished work around {words}.'

    def llm_decision(self, repo, chat, cheap_score, overlap):
        prompt = (
            'Decide whether this conversation is about the same unfinished project as the repository. '
            'A shared name is not enough; match on behavior, features, and the plan that was left unfinished. '
            'Reply with JSON only: {"match": <number from 0 to 1>, "reason": "<one English sentence>"}.\n'
            f'Repository:\n{ChatLinker.dossier_body(repo)[:1500]}\n\n'
            f'Conversation title: {chat.get("title") or ""}\n'
            f'Summary: {chat.get("summary") or ""}\n'
            f'Excerpt:\n{(chat.get("text") or "")[:1200]}'
        )
        raw = LLMService.ask(prompt, self.ollama_url, self.ollama_model)
        parsed = ChatLinker.parse_decision(raw)
        if parsed is None:
            return {'match': cheap_score, 'reason': ChatLinker.overlap_reason(overlap)}
        return parsed

    @staticmethod
    def parse_decision(raw):
        text = str(raw or '').strip()
        if not text:
            return None
        candidates = [text]
        fenced = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, flags=re.DOTALL)
        if fenced:
            candidates.insert(0, fenced.group(1))
        greedy = re.search(r'\{.*\}', text, flags=re.DOTALL)
        if greedy:
            candidates.append(greedy.group(0))
        payload = None
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except Exception:
                continue
            if isinstance(parsed, dict) and 'match' in parsed:
                payload = parsed
                break
        if payload is None:
            return None
        try:
            score = float(payload.get('match'))
        except (TypeError, ValueError):
            return None
        reason = re.sub(r'\s+', ' ', str(payload.get('reason') or '')).strip()
        if not reason:
            reason = 'This conversation describes the same unfinished project behavior.'
        return {'match': round(min(1.0, max(0.0, score)), 3), 'reason': ChatAnalyzer._normalize_summary(reason)}

    def propose_links(self, repo, chats, confirmer=None):
        rejected = set(repo.get('rejected_chat_fingerprints') or [])
        candidates = []
        threshold = confidence_ratio()
        for chat in chats:
            fingerprint = ChatLinker.chat_fingerprint(chat)
            if fingerprint in rejected:
                continue
            score, overlap = ChatLinker.cheap_score(repo, chat)
            if score < threshold:
                continue
            candidates.append((chat, score, overlap, fingerprint))

        accepted = []
        chunk = max(1, int(state.settings.get('chunk_size', 5)))
        for start in range(0, len(candidates), chunk):
            batch = candidates[start:start + chunk]
            decisions = self._decide_batch(repo, batch, confirmer)
            for (chat, _score, overlap, fingerprint), decision in zip(batch, decisions):
                try:
                    match = float((decision or {}).get('match') or 0)
                except (TypeError, ValueError):
                    match = 0.0
                if match < threshold:
                    continue
                accepted.append({
                    'chat_id': chat.get('id'),
                    'fingerprint': fingerprint,
                    'score': round(match, 3),
                    'reason': (decision or {}).get('reason') or ChatLinker.overlap_reason(overlap),
                    'title': chat.get('title') or 'Conversation',
                    'pinned': False,
                })
        accepted.sort(key=lambda item: float(item.get('score') or 0), reverse=True)
        return accepted

    def _decide_batch(self, repo, batch, confirmer):
        if confirmer is not None or len(batch) <= 1:
            return [self._decide_one(repo, item, confirmer) for item in batch]
        with ThreadPoolExecutor(max_workers=len(batch)) as pool:
            futures = [pool.submit(self._decide_one, repo, item, None) for item in batch]
            return [future.result() for future in futures]

    def _decide_one(self, repo, item, confirmer):
        chat, score, overlap, _fingerprint = item
        if confirmer is not None:
            return confirmer(repo, chat, score) or {'match': 0, 'reason': ''}
        return self.llm_decision(repo, chat, score, overlap)

    @staticmethod
    def merge_links(existing, auto_links, rejected):
        rejected = set(rejected or [])
        pinned = []
        pinned_fps = set()
        for link in existing or []:
            fingerprint = link.get('fingerprint')
            if not link.get('pinned') or not fingerprint or fingerprint in rejected:
                continue
            pinned.append(dict(link))
            pinned_fps.add(fingerprint)
        merged = list(pinned)
        for link in auto_links or []:
            fingerprint = link.get('fingerprint')
            if not fingerprint or fingerprint in rejected or fingerprint in pinned_fps:
                continue
            merged.append(dict(link))
        merged.sort(key=lambda item: (bool(item.get('pinned')), float(item.get('score') or 0)), reverse=True)
        return merged

    @staticmethod
    def find_chat(link):
        fingerprint = link.get('fingerprint')
        chat_id = str(link.get('chat_id') or '')
        by_id = next((chat for chat in state.conversations if str(chat.get('id')) == chat_id), None)
        if by_id is not None and ChatLinker.chat_fingerprint(by_id) == fingerprint:
            return by_id
        if fingerprint:
            matched = next((chat for chat in state.conversations if ChatLinker.chat_fingerprint(chat) == fingerprint), None)
            if matched is not None:
                link['chat_id'] = matched.get('id')
                link['title'] = matched.get('title') or link.get('title')
                return matched
        return by_id if not fingerprint else None

    @staticmethod
    def public_links(repo):
        visible = []
        for link in repo.get('linked_chats') or []:
            chat = ChatLinker.find_chat(link)
            visible.append({
                'chat_id': (chat or {}).get('id') or link.get('chat_id'),
                'fingerprint': link.get('fingerprint'),
                'title': (chat or {}).get('title') or link.get('title') or 'Conversation unavailable',
                'score': link.get('score'),
                'reason': link.get('reason') or '',
                'pinned': bool(link.get('pinned')),
                'available': chat is not None,
            })
        return visible

    @staticmethod
    def rebind_loaded_chats():
        for repo in state.repos:
            for link in repo.get('linked_chats') or []:
                ChatLinker.find_chat(link)

    def run(self, generation):
        with state.lock:
            repo_ids = [repo.get('id') for repo in state.repos if repo.get('status') == 'ready']
        try:
            for repo_id in repo_ids:
                if not state.is_current_link(generation):
                    return
                with state.lock:
                    repo = next((item for item in state.repos if str(item.get('id')) == str(repo_id)), None)
                    chats = list(state.conversations)
                    if repo is None:
                        continue
                    snapshot = dict(repo)
                auto_links = self.propose_links(snapshot, chats)
                flush_now = False
                with state.lock:
                    if not state.is_current_link(generation):
                        return
                    current = next((item for item in state.repos if str(item.get('id')) == str(repo_id)), None)
                    if current is not None:
                        rejected = set(current.get('rejected_chat_fingerprints') or [])
                        current['linked_chats'] = ChatLinker.merge_links(current.get('linked_chats'), auto_links, rejected)
                        state.link_done += 1
                        flush_now = state.note_scan_dirty()
                if flush_now:
                    state.flush_scan_cache()
        except Exception as exc:
            state.log(f'[linker] failed: {exc}')
        finally:
            finished = False
            with state.lock:
                if state.is_current_link(generation):
                    state.link_in_progress = False
                    state.link_done = state.link_total
                    finished = True
            if finished:
                state.log(f'[linker] linked conversations across {len(repo_ids)} repos')
                state.flush_scan_cache()


class TimeTravelService:
    @staticmethod
    def linked_memory(repo):
        links = repo.get('linked_chats') or []
        if not links:
            return 'No relevant conversations are linked to this repository.'
        blocks = []
        for link in links:
            chat = ChatLinker.find_chat(link)
            title = (chat or {}).get('title') or link.get('title') or 'Conversation'
            created = (chat or {}).get('created_on') or 'undated'
            summary = (chat or {}).get('summary') or ''
            excerpt = ((chat or {}).get('text') or '')[:600]
            if chat is None:
                excerpt = 'The conversation text is not loaded in this session.'
            blocks.append(
                f"### {title}\n"
                f"Date: {created}\n"
                f"Why it matches: {link.get('reason') or ''}\n"
                f"Summary: {summary}\n"
                f"Plan excerpt:\n{excerpt}"
            )
        return '\n\n'.join(blocks)

    @staticmethod
    def generate_master_prompt(repo_id, token):
        repo = next((r for r in state.repos if str(r['id']) == str(repo_id)), None)
        if not repo:
            return 'Repo not found in state.'
        chat_context = TimeTravelService.linked_memory(repo)

        cache_keys = [key for key in (repo.get('full_name'), repo.get('name')) if key]
        zip_content = None
        for key in cache_keys:
            zip_content = state.repo_cache.get(key)
            if zip_content:
                break
        if not zip_content and token and repo.get('full_name'):
            resp = requests.get(f"https://api.github.com/repos/{repo['full_name']}/zipball", headers={'Authorization': f'token {token}'})
            if resp.status_code == 200:
                zip_content = resp.content
                state.repo_cache.put(repo['full_name'], zip_content)

        readme_content = str(repo.get('readme_excerpt') or 'No README found.')
        main_code = ''
        if readme_content == 'No README found.' and zip_content:
            try:
                with zipfile.ZipFile(io.BytesIO(zip_content)) as z:
                    for info in z.infolist():
                        if 'README.md' in info.filename.upper():
                            readme_content = z.read(info).decode('utf-8', errors='ignore')[:1000]
                        if info.filename.endswith(('main.py', 'index.js', 'app.py', 'App.js')) and not main_code:
                            main_code = z.read(info).decode('utf-8', errors='ignore')[:1000]
            except Exception as exc:
                state.log(f'[time-travel] unable to read cached zip for {repo.get("full_name")}: {exc}')
        elif not readme_content:
            readme_content = 'No README found.'

        prompt = f"""# TIME TRAVEL MASTER PROMPT
**Role:** You are a senior AI coding assistant. We are resuming development on an abandoned project. You must act as if no time has passed.

## 1. Project Context
**Project Name:** {repo.get('full_name') or repo.get('name')}
**Current Assessment:** Effort is {repo.get('tshirt') or 'M'}, developer left feeling {repo.get('mood') or 'DONE'}.
**Description:** {repo.get('description') or ''}

## 2. Past AI Memory
{chat_context}

## 3. Current Architecture & Code State
**README Snippet:**
```
{readme_content}
```
**Main Entry Point Snippet:**
```
{main_code}
```
**Remaining TODOs:**
{chr(10).join(['- ' + t for t in repo.get('todos', [])])}

## 4. Your Mission
Based on the code state and the linked conversations, please provide:
1. A brief summary of where we left off.
2. The exact, specific next step (a single task) I need to code right now to get back into the flow. Do not give me a massive list, just the next logical block.
"""
        return prompt


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/healthz', methods=['GET'])
def healthz():
    return jsonify({'status': 'ok'})


@app.route('/api/stats', methods=['GET'])
def get_stats():
    with state.lock:
        state.recompute_stats()
        payload = dict(state.stats)
        payload['scan_in_progress'] = state.scan_in_progress
        payload['scan_started_at'] = state.scan_started_at.isoformat() if state.scan_started_at else None
        payload['scan_finished_at'] = state.scan_finished_at.isoformat() if state.scan_finished_at else None
        payload['scan_log'] = list(state.scan_log[-40:])
        return jsonify(payload)


@app.route('/api/repos', methods=['GET'])
def get_repos():
    return jsonify(scan_status_payload())


@app.route('/api/analytics', methods=['GET'])
def get_analytics():
    coma_index = {'Fresh': 0, 'Decomposing': 0, 'Skeleton': 0, 'Fossil': 0}
    moods = {'Frustrated': 0, 'Bored': 0, 'Done': 0, 'Other': 0}
    tshirts = {'S': 0, 'M': 0, 'L': 0, 'XL': 0}
    overlap_total = 0

    for r in state.repos:
        days = r.get('days_abandoned', 0)
        if days < 30:
            coma_index['Fresh'] += 1
        elif days < 180:
            coma_index['Decomposing'] += 1
        elif days < 365:
            coma_index['Skeleton'] += 1
        else:
            coma_index['Fossil'] += 1

        m = str(r.get('mood', '')).upper()
        if 'FRUSTRAT' in m:
            moods['Frustrated'] += 1
        elif 'BORED' in m:
            moods['Bored'] += 1
        elif 'DONE' in m:
            moods['Done'] += 1
        else:
            moods['Other'] += 1

        ts = str(r.get('tshirt', '')).upper()
        if ts in tshirts:
            tshirts[ts] += 1

        repo_tags = set(str(k).lower() for k in (r.get('tags') or {}).keys())
        if repo_tags:
            for chat in state.conversations:
                chat_tags = set(str(k).lower() for k in (chat.get('tags') or {}).keys())
                overlap_total += len(repo_tags & chat_tags)

    repo_count = max(1, len(state.repos))
    ai_potential_score = min(100, int((overlap_total / repo_count) * 25)) if state.repos else 0

    return jsonify({
        'coma_index': coma_index,
        'mood_xray': moods,
        'tshirt_cost': tshirts,
        'ai_match_score': ai_potential_score,
        'total_repos': len(state.repos),
    })


def public_settings_view():
    """Settings safe to return to the client: secrets masked, infra hidden for non-admins."""
    settings = dict(state.settings)
    for key in riser_config.SECRET_SETTINGS:
        if settings.get(key):
            settings[key] = 'configured'
    if riser_config.IS_SAAS and not getattr(g, 'is_admin', False):
        for key in riser_config.INFRASTRUCTURE_SETTINGS:
            settings.pop(key, None)
    return settings


@app.route('/api/settings', methods=['GET', 'POST'])
def update_settings():
    if request.method == 'GET':
        return jsonify({'settings': public_settings_view(), 'tags': state.tags})
    if riser_config.IS_SAAS:
        payload = request.get_json(silent=True) or {}
        updates = {}
        for key in riser_config.DEFAULT_SETTINGS:
            if key in payload:
                updates[key] = payload[key]
        for key in riser_config.SECRET_SETTINGS:
            if updates.get(key) == 'configured':
                updates.pop(key, None)
        if 'primary_llm_provider' in updates:
            provider = str(updates['primary_llm_provider']).strip().lower()
            updates['primary_llm_provider'] = provider if provider in ('ollama', 'deepseek') else 'ollama'
        if 'confidence' in updates:
            updates['confidence'] = max(0, min(100, int(updates['confidence'])))
        if 'cache_size' in updates:
            updates['cache_size'] = max(1, min(20, int(updates['cache_size'])))
        riser_store.set_admin_settings(updates)
        for tenant in list(_saas_states.values()):
            tenant.invalidate_settings()
        return jsonify({'status': 'success', 'settings': public_settings_view()})
    payload = request.get_json(silent=True) or {}
    if 'cache_size' in payload:
        state.settings['cache_size'] = max(1, min(20, int(payload.get('cache_size', state.settings['cache_size']))))
        state.repo_cache.set_capacity(state.settings['cache_size'])
    if 'chunk_size' in payload:
        state.settings['chunk_size'] = max(1, int(payload.get('chunk_size', state.settings['chunk_size'])))
    if 'description_word_budget' in payload:
        state.settings['description_word_budget'] = max(8, min(40, int(payload.get('description_word_budget', state.settings['description_word_budget']))))
    if 'confidence' in payload:
        state.settings['confidence'] = max(0, min(100, int(payload.get('confidence', state.settings['confidence']))))
    if 'laya_backend' in payload:
        backend = str(payload.get('laya_backend', state.settings['laya_backend'])).strip().lower()
        if backend not in ('auto', 'transformers', 'ollama', 'keyword'):
            backend = 'auto'
        state.settings['laya_backend'] = backend
        state._laya_backend_logged = None
    if 'laya_model' in payload:
        model_id = str(payload.get('laya_model') or '').strip()
        if model_id:
            state.settings['laya_model'] = model_id
            LayaDecisionService._pipeline = None
            LayaDecisionService._pipeline_model = None
    if 'ollama_url' in payload:
        state.settings['ollama_url'] = str(payload.get('ollama_url', state.settings['ollama_url']))
    if 'ollama_model' in payload:
        state.settings['ollama_model'] = str(payload.get('ollama_model', state.settings['ollama_model']))
    if 'zip_processing_enabled' in payload:
        state.settings['zip_processing_enabled'] = bool(payload.get('zip_processing_enabled', state.settings.get('zip_processing_enabled', True)))
    state.save_tag_cache()
    return jsonify({'status': 'success', 'settings': state.settings})


@app.route('/api/ollama/resolve-url', methods=['GET'])
def resolve_ollama_url():
    return jsonify({'url': LLMService.resolve_ollama_url(request.args.get('url'))})


@app.route('/api/ollama/models', methods=['GET'])
def get_ollama_models():
    url = request.args.get('url')
    return jsonify({'models': LLMService.list_available_models(url)})


@app.route('/api/chat_files', methods=['GET'])
def list_chat_files():
    return jsonify({'files': current_chat_files()})


@app.route('/api/chat_files/<path:filename>', methods=['DELETE'])
def delete_chat_file(filename):
    known = {str(item.get('name')) for item in current_chat_files()}
    target = filename if filename in known else secure_filename(filename)
    if riser_config.IS_SAAS:
        user_id = get_current_user()
        riser_store.delete_chats_by_source(user_id, target)
        tenant = current_saas_state()
        with tenant.lock:
            tenant.conversations = riser_store.list_chats(user_id)
            ChatLinker.rebind_loaded_chats()
        tenant.prune_chat_assignments()
        return jsonify({'status': 'success', 'removed': target})
    with state.lock:
        state.chat_files = [f for f in state.chat_files if f.get('name') != target]
        state.conversations = [c for c in state.conversations if c.get('source_file') != target]
        ChatLinker.rebind_loaded_chats()
    state.prune_chat_assignments()
    return jsonify({'status': 'success', 'removed': target})


@app.route('/api/import_chat_directory', methods=['POST'])
def import_chat_directory():
    payload = request.get_json(silent=True) or {}
    source_name = str(payload.get('source_type') or 'ChatGPT').strip() or 'ChatGPT'
    folder_name = str(payload.get('folder_name') or source_name).strip() or source_name
    ollama_url = str(payload.get('ollama_url') or state.settings.get('ollama_url') or '').strip()
    ollama_model = str(payload.get('ollama_model') or state.settings.get('ollama_model') or '').strip()
    imported = []
    for raw_chat in payload.get('chats') or []:
        if not isinstance(raw_chat, dict):
            continue
        messages = raw_chat.get('messages') or []
        if not isinstance(messages, list):
            messages = []
        normalized_messages = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = str(message.get('role') or 'user').strip().lower() or 'user'
            text = str(message.get('text') or '').strip()
            if text:
                normalized_messages.append({'role': 'assistant' if role.startswith('assistant') or role.startswith('model') else 'user', 'text': text})
        text = str(raw_chat.get('text') or '').strip()
        if not text and normalized_messages:
            text = '\n\n'.join(item.get('text', '') for item in normalized_messages if item.get('text'))
        if not text:
            text = str(raw_chat.get('summary') or 'Imported chat').strip()
        raw_title = str(raw_chat.get('title') or '').strip()
        raw_summary = str(raw_chat.get('summary') or '').strip()
        raw_language = str(raw_chat.get('language') or '').strip()
        summary_payload = None
        if len(raw_title.split()) != 4 or not raw_summary or not raw_language:
            summary_payload = ChatAnalyzer._build_strict_summary(
                text,
                ollama_url,
                ollama_model,
            )
        title = ChatAnalyzer._strict_title(raw_title or (summary_payload or {}).get('title'), text)
        summary = ChatAnalyzer._normalize_summary(
            raw_summary or (summary_payload or {}).get('summary')
            or LLMService.clamp_description(text, state.settings.get('description_word_budget', 18))
        )
        language = raw_language or (summary_payload or {}).get('language') or ChatAnalyzer._detect_language(text)
        closure = str(raw_chat.get('closure_reason') or '').strip().upper()
        if closure not in {'SOLVED', 'CONTEXT_LOST', 'TIMEOUT'}:
            closure = ChatAnalyzer._classify_closure(
                text,
                ollama_url,
                ollama_model,
            )
        tags = raw_chat.get('tags') or {}
        if not isinstance(tags, dict):
            tags = {}
        record = {
            'id': str(raw_chat.get('id') or uuid.uuid4()),
            'title': title,
            'source': str(raw_chat.get('source') or source_name),
            'text': text,
            'messages': normalized_messages or [{'role': 'user', 'text': text}],
            'summary': summary,
            'language': language,
            'closure_reason': closure,
            'created_on': ChatAnalyzer._coerce_day(raw_chat.get('created_on')),
            'tags': tags,
            'media': raw_chat.get('media') or [],
            'source_file': folder_name,
        }
        if not record['tags']:
            record['tags'] = LayaDecisionService().score(text)
        imported.append(record)
    if imported:
        state.replace_source_conversations(folder_name, imported)
    if not riser_config.IS_SAAS:
        state.chat_files = [f for f in state.chat_files if f.get('name') != folder_name]
        state.chat_files.append({'name': folder_name, 'type': source_name, 'size': 0, 'uploaded_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')})
    return jsonify({'status': 'success', 'count': len(imported), 'files': current_chat_files()})


@app.route('/api/upload_chats', methods=['POST'])
def upload_chats():
    url, model = request.form.get('ollama_url'), request.form.get('ollama_model')
    forced_source = str(request.form.get('source_type') or '').strip() or None
    uploaded_count = 0
    for file in request.files.getlist('file'):
        if not file or not file.filename:
            continue
        safe_name = secure_filename(file.filename)
        file_content = file.read()
        parsed = ChatAnalyzer.parse_and_analyze(file_content.decode('utf-8', errors='ignore'), url, model)
        for chat in parsed:
            chat['source_file'] = safe_name
            if forced_source and chat.get('source') in (None, '', 'Unknown'):
                chat['source'] = forced_source
            elif forced_source and chat.get('source'):
                chat['source'] = forced_source if str(chat.get('source')).lower() in ('chatgpt', 'gemini') else chat.get('source')
        if parsed:
            state.replace_source_conversations(safe_name, parsed)
        uploaded_count += len(parsed)
        if not riser_config.IS_SAAS:
            state.chat_files = [f for f in state.chat_files if f.get('name') != safe_name]
            state.chat_files.append({'name': safe_name, 'type': forced_source or (parsed[0].get('source') if parsed else 'Unknown'), 'size': len(file_content), 'uploaded_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')})
    return jsonify({'status': 'success', 'count': uploaded_count, 'files': current_chat_files()})


def _build_repo_profiles(ordered, tag_fp, previous, force_reanalyze=False):
    """Shared repo-card construction: seed every card, mark dirty ones for analysis."""
    profiles = []
    dirty = []
    for r in ordered:
        raw_name = getattr(r, 'name', None)
        repo_name = raw_name if isinstance(raw_name, str) and raw_name.strip() else r.full_name
        raw_description = getattr(r, 'description', None)
        repo_description = raw_description if isinstance(raw_description, str) else ''
        size = getattr(r, 'size', 0)
        if not isinstance(size, int):
            size = 0
        pushed = pushed_at_of(r)
        pushed_iso = pushed.isoformat() if isinstance(pushed, datetime.datetime) else None
        days_abandoned = _abandoned_days({'pushed_at': pushed_iso, 'last_update': r.updated_at})
        fingerprint = content_fingerprint(r.id, pushed, size)
        cached = previous.get(str(r.id))
        cache_hit = bool(
            not force_reanalyze
            and cached
            and cached.get('status') == 'ready'
            and cached.get('content_hash') == fingerprint
            and cached.get('tag_fingerprint') == tag_fp
        )
        if cache_hit:
            profile = dict(cached)
            profile.update({
                'full_name': r.full_name,
                'name': repo_name,
                'updated_at': r.updated_at,
                'last_update': r.updated_at,
                'size': size,
                'status': 'ready',
                'content_hash': fingerprint,
                'tag_fingerprint': tag_fp,
                'cache_hit': True,
                'pushed_at': pushed_iso,
                'days_abandoned': days_abandoned,
            })
            # Repair cards whose summary was replaced by the old
            # "No code extracted." placeholder, and keep the abandonment score
            # consistent with the refreshed push date.
            profile['description'] = _summary_with_fallback(
                profile.get('description'), {'description': repo_description}, repo_name
            )
            profile['abandon_score'] = min(
                100,
                max(
                    0,
                    int(
                        (days_abandoned / 365) * 60
                        + len(profile.get('todos') or []) * 5
                        + len(profile.get('smells') or []) * 2
                    ),
                ),
            )
        else:
            profile = {
                'id': r.id,
                'full_name': r.full_name,
                'name': repo_name,
                'description': _summary_with_fallback(
                    (cached or {}).get('description'), {'description': repo_description}, repo_name
                ),
                'last_update': r.updated_at,
                'updated_at': r.updated_at,
                'size': size,
                'status': 'pending',
                'tags': (cached or {}).get('tags') or {},
                'content_hash': fingerprint,
                'tag_fingerprint': tag_fp,
                'cache_hit': False,
                'pushed_at': pushed_iso,
                'days_abandoned': days_abandoned,
                'commit_sha': (cached or {}).get('commit_sha'),
                'analyzed_model': (cached or {}).get('analyzed_model'),
                'custom_lines': (cached or {}).get('custom_lines'),
                'abandon_score': (cached or {}).get('abandon_score'),
                'secrets': (cached or {}).get('secrets'),
                'smells': (cached or {}).get('smells'),
                'mood': (cached or {}).get('mood'),
                'tshirt': (cached or {}).get('tshirt'),
                'linked_chats': list((cached or {}).get('linked_chats') or []),
                'rejected_chat_fingerprints': list((cached or {}).get('rejected_chat_fingerprints') or []),
            }
            dirty.append(profile)
        profiles.append(profile)
    return profiles, dirty


def saas_scan_github():
    user_id = get_current_user()
    if user_id is None:
        return jsonify({'error': 'authentication required'}), 401
    try:
        # SaaS sync always uses the GitHub OAuth token stored for the signed-in
        # user; a request-body or settings PAT is never consulted.
        token = riser_auth.get_user_access_token(user_id)
    except Exception as exc:  # noqa: BLE001
        state.log(f'[repo-sync] OAuth token lookup failed for user {user_id}: {exc}')
        return jsonify({'error': 'GitHub token unavailable; please sign in again.'}), 401
    if not token:
        return jsonify({'error': 'GitHub token unavailable; please sign in again.'}), 401
    payload = request.get_json(silent=True) or {}
    scopes = _normalize_sync_scopes(payload)
    if not scopes:
        return jsonify({'error': 'Select at least one repository scope.'}), 400
    force_reanalyze = bool(payload.get('force_reanalyze'))
    try:
        g = Github(token)
        user = g.get_user()
        repos = _discover_github_repos(user, scopes)
        ordered = sorted(repos, key=lambda r: (r.updated_at or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), r.full_name.lower()), reverse=True)

        state.start_scan_generation()
        state.log(f'[repo-sync] discovered {len(ordered)} repos via OAuth token (scopes: {", ".join(scopes)}{", force" if force_reanalyze else ""})')
        tag_fp = state.tag_fingerprint()
        previous = {str(repo.get('id')): repo for repo in state.repos}
        profiles, dirty = _build_repo_profiles(
            ordered, tag_fp, previous, force_reanalyze=force_reanalyze
        )

        with state.lock:
            state.repos = profiles
            state.recompute_stats()
        state.flush_scan_cache()

        for profile in dirty:
            riser_jobs.enqueue(
                user_id,
                'repo_analyze',
                {'repo_id': profile.get('id')},
                f"analyze {profile.get('full_name')}",
            )
        # One-time Markdown backfill for repos analyzed before doc vectors existed.
        docs_queued = 0
        for profile in profiles:
            if docs_queued >= 6:
                break
            if not (profile.get('cache_hit') and profile.get('status') == 'ready'):
                continue
            try:
                has_docs = riser_store.repo_docs_commit(user_id, profile.get('id')) is not None
            except Exception:
                has_docs = False
            if has_docs:
                continue
            riser_jobs.enqueue(
                user_id,
                'repo_docs',
                {'repo_id': profile.get('id'), 'force_docs': False},
                f"docs {profile.get('full_name')}",
            )
            docs_queued += 1
        with state.lock:
            state.scan_in_progress = bool(dirty)
            if not dirty:
                state.scan_finished_at = datetime.datetime.now(datetime.timezone.utc)
        if not dirty:
            state.log('[repo-sync] every repo matched the content hash and tag list')
        return jsonify(scan_status_payload())
    except Exception as e:
        state.log(f'[repo-sync] fatal error: {e}')
        return jsonify({'error': str(e), 'status': 'error'}), 500


@app.route('/api/github/scan', methods=['POST'])
def scan_github():
    if riser_config.IS_SAAS:
        return saas_scan_github()
    payload = request.get_json(silent=True) or {}
    token = payload.get('token')
    if not token:
        return jsonify({'error': 'GitHub token is required.'}), 400
    scopes = _normalize_sync_scopes(payload)
    if not scopes:
        return jsonify({'error': 'Select at least one repository scope.'}), 400
    force_reanalyze = bool(payload.get('force_reanalyze'))

    try:
        g = Github(token)
        user = g.get_user()
        repos = _discover_github_repos(user, scopes)
        ordered = sorted(repos, key=lambda r: (r.updated_at or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc), r.full_name.lower()), reverse=True)

        generation = state.start_scan_generation()
        state.log(f'[repo-sync] discovered {len(ordered)} repos via GitHub token (scopes: {", ".join(scopes)}{", force" if force_reanalyze else ""}); beginning in-memory sync')

        analyzer = RepoAnalyzer(token, payload.get('ollama_url'), payload.get('ollama_model'))
        tag_fp = state.tag_fingerprint()
        previous = {str(repo.get('id')): repo for repo in state.repos}
        profiles, dirty = _build_repo_profiles(
            ordered, tag_fp, previous, force_reanalyze=force_reanalyze
        )

        with state.lock:
            state.repos = profiles
            state.recompute_stats()
        state.flush_scan_cache()

        for profile in dirty:
            future = executor.submit(analyzer.analyze, profile, generation)
            state.track_future(future, generation)

        if not dirty:
            with state.lock:
                state.scan_in_progress = False
                state.scan_finished_at = datetime.datetime.now(datetime.timezone.utc)
            state.log('[repo-sync] every repo matched the content hash and tag list')

        return jsonify(scan_status_payload())
    except Exception as e:
        state.log(f'[repo-sync] fatal error: {e}')
        return jsonify({'error': str(e), 'status': 'error'}), 500


@app.route('/api/tags', methods=['GET', 'POST'])
def tags_collection():
    if request.method == 'GET':
        query = request.args.get('q', '').strip().lower()
        tags = list(state.tags)
        if query:
            tags = [tag for tag in tags if query in str(tag.get('name', '')).lower()]
        return jsonify({'tags': tags})

    payload = request.get_json(silent=True) or {}
    name = str(payload.get('name', '')).strip()
    if not name:
        return jsonify({'error': 'Tag name is required.'}), 400
    tag_id = str(payload.get('id') or re.sub(r'\s+', '-', name.lower()))
    tag = {'id': tag_id, 'name': name, 'color': payload.get('color', '#60a5fa')}
    state.tags = [t for t in state.tags if t.get('id') != tag_id]
    state.tags.append(tag)
    state.save_tag_cache()
    return jsonify({'tag': tag, 'tags': state.tags})


@app.route('/api/tags/assign', methods=['POST'])
def assign_tags():
    payload = request.get_json(silent=True) or {}
    action = str(payload.get('action') or 'assign').strip().lower()
    tag_ids = [str(tag_id) for tag_id in (payload.get('tag_ids') or []) if str(tag_id).strip()]
    known = {str(tag.get('id')) for tag in state.tags}
    tag_ids = [tag_id for tag_id in tag_ids if tag_id in known]
    if action not in ('assign', 'unassign'):
        return jsonify({'error': 'Action must be assign or unassign.'}), 400
    for bucket, raw_ids in (('repos', payload.get('repo_ids') or []), ('chats', payload.get('chat_ids') or [])):
        for raw_id in raw_ids:
            key = str(raw_id)
            current = set(state.tag_assignments.setdefault(bucket, {}).get(key, []) or [])
            if action == 'assign':
                current.update(tag_ids)
            else:
                current.difference_update(tag_ids)
            state.tag_assignments[bucket][key] = sorted(current)
    state.save_tag_cache()
    return jsonify({'status': 'success', 'assignments': state.tag_assignments})


@app.route('/api/tags/<tag_id>', methods=['PUT', 'DELETE'])
def tag_detail(tag_id):
    if request.method == 'DELETE':
        state.tags = [tag for tag in state.tags if str(tag.get('id')) != str(tag_id)]
        for bucket in ('repos', 'chats'):
            for key, assigned in list(state.tag_assignments.get(bucket, {}).items()):
                state.tag_assignments[bucket][key] = [item for item in assigned if str(item) != str(tag_id)]
        state.save_tag_cache()
        return jsonify({'status': 'success', 'deleted': tag_id})

    payload = request.get_json(silent=True) or {}
    for tag in state.tags:
        if str(tag.get('id')) == str(tag_id):
            tag['name'] = str(payload.get('name', tag.get('name'))).strip() or tag.get('name')
            tag['color'] = payload.get('color', tag.get('color'))
            state.save_tag_cache()
            return jsonify({'tag': tag})
    return jsonify({'error': 'Tag not found.'}), 404


def _retag_one(chat_id, generation):
    with state.work_gate:
        with state.lock:
            if generation != state.chat_retag_generation:
                return
            chat = next((item for item in state.conversations if str(item.get('id')) == str(chat_id)), None)
            text = (chat or {}).get('text') or ''
        tags = None
        if chat is not None:
            try:
                tags = LayaDecisionService().score(text)
            except Exception as exc:
                state.log(f'[laya] retag failed for {chat_id}: {exc}')
        finished = False
        with state.lock:
            if generation != state.chat_retag_generation:
                return
            if chat is not None and tags is not None:
                chat['tags'] = tags
                valid = {str(tag.get('id')) for tag in state.tags}
                manual = state.tag_assignments.setdefault('chats', {}).get(str(chat_id), []) or []
                state.tag_assignments['chats'][str(chat_id)] = [item for item in manual if str(item) in valid]
            state.chat_retag_done += 1
            finished = state.chat_retag_done >= state.chat_retag_total
            if finished:
                state.chat_retag_in_progress = False
        if finished:
            state.save_tag_cache()
            state.log(f'[laya] retagged {state.chat_retag_total} conversations')


@app.route('/api/chats/overview', methods=['GET'])
def chats_overview():
    return jsonify(chat_overview_payload())


@app.route('/api/chats/retag', methods=['POST'])
def retag_chats():
    if riser_config.IS_SAAS:
        with state.lock:
            chat_ids = [chat.get('id') for chat in state.conversations]
            state.chat_retag_total = len(chat_ids)
            state.chat_retag_done = 0
            state.chat_retag_in_progress = bool(chat_ids)
        if chat_ids:
            riser_jobs.enqueue(get_current_user(), 'chat_retag', {'chat_ids': chat_ids}, f'retag {len(chat_ids)} chats')
        payload = chat_overview_payload()
        payload['status'] = 'started'
        return jsonify(payload)
    with state.lock:
        state.chat_retag_generation += 1
        generation = state.chat_retag_generation
        chat_ids = [chat.get('id') for chat in state.conversations]
        state.chat_retag_total = len(chat_ids)
        state.chat_retag_done = 0
        state.chat_retag_in_progress = bool(chat_ids)
    if not chat_ids:
        return jsonify(chat_overview_payload())
    for chat_id in chat_ids:
        executor.submit(_retag_one, chat_id, generation)
    payload = chat_overview_payload()
    payload['status'] = 'started'
    return jsonify(payload)


@app.route('/api/chats/<chat_id>', methods=['GET'])
def chat_detail(chat_id):
    chat = next((item for item in state.conversations if str(item.get('id')) == str(chat_id)), None)
    if chat is None:
        return jsonify({'error': 'Chat not found.'}), 404
    visible = [tag.get('name') for tag in state.tags if chat_matches_tag(chat, tag)]
    messages = chat.get('messages') or [{'role': 'user', 'text': chat.get('text') or ''}]
    media = chat.get('media') or []
    return jsonify({
        'id': chat.get('id'),
        'title': chat.get('title'),
        'source': chat.get('source'),
        'created_on': chat.get('created_on'),
        'language': chat.get('language') or ChatAnalyzer._detect_language(chat.get('text') or ''),
        'summary': chat.get('summary'),
        'closure_reason': chat.get('closure_reason'),
        'text': chat.get('text'),
        'messages': messages,
        'media': media,
        'tags': chat.get('tags') or {},
        'visible_tags': visible,
        'manual_tags': list(state.tag_assignments.get('chats', {}).get(str(chat_id), []) or []),
        'is_mixed': bool(chat.get('is_mixed')),
        'shift_points': chat.get('shift_points') or [],
    })


def _repo_by_id(repo_id):
    return next((repo for repo in state.repos if str(repo.get('id')) == str(repo_id)), None)


def _link_in_repo(repo, fingerprint):
    return next((link for link in (repo.get('linked_chats') or []) if link.get('fingerprint') == fingerprint), None)


@app.route('/api/link_chats', methods=['POST'])
def link_chats():
    if riser_config.IS_SAAS:
        with state.lock:
            ready = [repo for repo in state.repos if repo.get('status') == 'ready']
            if not state.conversations:
                return jsonify({'error': 'Import conversations before linking.'}), 400
            if not ready:
                return jsonify({'error': 'No ready repositories to link.'}), 400
            state.link_generation += 1
            state.link_total = len(ready)
            state.link_done = 0
            state.link_in_progress = True
        riser_jobs.enqueue(get_current_user(), 'chat_link', {}, f'link chats across {len(ready)} repos')
        state.log(f'[linker] matching conversations to {len(ready)} repos')
        payload_out = scan_status_payload()
        payload_out['status'] = 'started'
        return jsonify(payload_out)
    payload = request.get_json(silent=True) or {}
    with state.lock:
        ready = [repo for repo in state.repos if repo.get('status') == 'ready']
        if state.link_in_progress:
            return jsonify(scan_status_payload())
        if not state.conversations:
            return jsonify({'error': 'Import conversations before linking.'}), 400
        if not ready:
            return jsonify({'error': 'No ready repositories to link.'}), 400
        state.link_generation += 1
        generation = state.link_generation
        state.link_total = len(ready)
        state.link_done = 0
        state.link_in_progress = True
    state.log(f'[linker] matching conversations to {len(ready)} repos')
    linker = ChatLinker(payload.get('ollama_url'), payload.get('ollama_model'))
    executor.submit(linker.run, generation)
    payload_out = scan_status_payload()
    payload_out['status'] = 'started'
    return jsonify(payload_out)


@app.route('/api/repos/<repo_id>/links/<fingerprint>', methods=['POST'])
def update_repo_link(repo_id, fingerprint):
    payload = request.get_json(silent=True) or {}
    action = str(payload.get('action') or '').strip().lower()
    if action not in ('unlink', 'pin', 'unpin'):
        return jsonify({'error': 'Action must be unlink, pin, or unpin.'}), 400
    with state.lock:
        repo = _repo_by_id(repo_id)
        if repo is None:
            return jsonify({'error': 'Repo not found.'}), 404
        links = list(repo.get('linked_chats') or [])
        link = _link_in_repo(repo, fingerprint)
        if link is None:
            return jsonify({'error': 'Link not found.'}), 404
        if action == 'unlink':
            rejected = set(repo.get('rejected_chat_fingerprints') or [])
            rejected.add(fingerprint)
            repo['rejected_chat_fingerprints'] = sorted(rejected)
            repo['linked_chats'] = [item for item in links if item.get('fingerprint') != fingerprint]
        else:
            link['pinned'] = action == 'pin'
        state.note_scan_dirty()
    state.flush_scan_cache()
    updated = _repo_by_id(repo_id)
    return jsonify({'status': 'success', 'repo': public_repo(updated) if updated else None})


def _github_repo_snapshot(token, full_name):
    """Latest metadata + default-branch commit SHA for one repository."""
    repo = Github(token).get_repo(full_name)
    commits = list(repo.get_commits()[:1])
    commit_sha = commits[0].sha if commits else None
    return repo, commit_sha


@app.route('/api/repos/<repo_id>/resync', methods=['POST'])
def resync_repo(repo_id):
    payload = request.get_json(silent=True) or {}
    if riser_config.IS_SAAS:
        user_id = get_current_user()
        token = riser_auth.get_user_access_token(user_id) if user_id else None
        if not token:
            return jsonify({'error': 'GitHub token unavailable; please sign in again.'}), 401
    else:
        user_id = None
        token = payload.get('token')
        if not token:
            return jsonify({'error': 'GitHub token is required.'}), 400
    repo = _repo_by_id(repo_id)
    if repo is None:
        return jsonify({'error': 'Repo not found.'}), 404
    try:
        github_repo, commit_sha = _github_repo_snapshot(token, repo.get('full_name'))
    except Exception as exc:  # noqa: BLE001
        return jsonify({'error': f'GitHub metadata refresh failed: {exc}'}), 502
    pushed = getattr(github_repo, 'pushed_at', None)
    pushed_iso = pushed.isoformat() if isinstance(pushed, datetime.datetime) else None
    size = getattr(github_repo, 'size', 0)
    if not isinstance(size, int):
        size = 0
    fingerprint = content_fingerprint(repo.get('id'), pushed, size)
    changed = fingerprint != repo.get('content_hash') or not repo.get('commit_sha')
    needs_analysis = changed or repo.get('status') != 'ready'
    with state.lock:
        repo.update({
            'full_name': getattr(github_repo, 'full_name', repo.get('full_name')),
            'name': getattr(github_repo, 'name', repo.get('name')),
            'size': size,
            'pushed_at': pushed_iso,
            'updated_at': getattr(github_repo, 'updated_at', repo.get('updated_at')),
            'last_update': getattr(github_repo, 'updated_at', repo.get('last_update')),
            'days_abandoned': _abandoned_days({'pushed_at': pushed_iso, 'last_update': getattr(github_repo, 'updated_at', None)}),
            'content_hash': fingerprint,
        })
        if needs_analysis:
            repo['status'] = 'pending'
    state.flush_scan_cache()
    if needs_analysis:
        # The old ZIP in the RAM cache may predate the new commit.
        try:
            state.repo_cache.delete(repo.get('full_name'))
        except Exception:
            pass
        if riser_config.IS_SAAS:
            job_id = riser_jobs.enqueue(
                user_id, 'repo_analyze',
                {'repo_id': repo.get('id'), 'force_docs': True},
                f"resync {repo.get('full_name')}",
            )
        else:
            analyzer = RepoAnalyzer(token, payload.get('ollama_url'), payload.get('ollama_model'))
            future = executor.submit(analyzer.analyze, repo)
            state.track_future(future, state.scan_generation)
            job_id = None
        return jsonify({'status': 'queued', 'changed': True, 'job': 'repo_analyze', 'job_id': job_id})
    if riser_config.IS_SAAS:
        job_id = riser_jobs.enqueue(
            user_id, 'repo_docs',
            {'repo_id': repo.get('id'), 'commit_sha': commit_sha, 'force_docs': True},
            f"refresh docs {repo.get('full_name')}",
        )
        return jsonify({'status': 'queued', 'changed': False, 'job': 'repo_docs', 'job_id': job_id})
    return jsonify({'status': 'unchanged', 'changed': False})


@app.route('/api/repos/<repo_id>/reanalyze', methods=['POST'])
def reanalyze_repo(repo_id):
    payload = request.get_json(silent=True) or {}
    if riser_config.IS_SAAS:
        user_id = get_current_user()
        token = riser_auth.get_user_access_token(user_id) if user_id else None
        if not token:
            return jsonify({'error': 'GitHub token unavailable; please sign in again.'}), 401
    else:
        user_id = None
        token = payload.get('token')
        if not token:
            return jsonify({'error': 'GitHub token is required.'}), 400
    repo = _repo_by_id(repo_id)
    if repo is None:
        return jsonify({'error': 'Repo not found.'}), 404
    with state.lock:
        repo['status'] = 'pending'
    state.flush_scan_cache()
    if riser_config.IS_SAAS:
        job_id = riser_jobs.enqueue(
            user_id, 'repo_analyze', {'repo_id': repo.get('id')},
            f"re-evaluate {repo.get('full_name')}",
        )
    else:
        analyzer = RepoAnalyzer(token, payload.get('ollama_url'), payload.get('ollama_model'))
        future = executor.submit(analyzer.analyze, repo)
        state.track_future(future, state.scan_generation)
        job_id = None
    return jsonify({'status': 'queued', 'job': 'repo_analyze', 'job_id': job_id})


@app.route('/api/time_travel/<repo_id>', methods=['POST'])
def time_travel(repo_id):
    if riser_config.IS_SAAS:
        token = riser_auth.get_user_access_token(get_current_user())
    else:
        token = (request.get_json(silent=True) or {}).get('token')
    prompt = TimeTravelService.generate_master_prompt(repo_id, token)
    return jsonify({'prompt': prompt})


# ---------------------------------------------------------------------------
# SaaS: authentication guard, OAuth, admin, search, chunked upload, job queue.
# ---------------------------------------------------------------------------
def _mask_settings(settings, is_admin):
    out = dict(settings or {})
    for key in riser_config.SECRET_SETTINGS:
        if out.get(key):
            out[key] = 'configured'
    if riser_config.IS_SAAS and not is_admin:
        for key in riser_config.INFRASTRUCTURE_SETTINGS:
            out.pop(key, None)
    return out


_PUBLIC_PATHS = {'/', '/healthz', '/api/bootstrap', '/api/admin/login'}


@app.before_request
def saas_auth_guard():
    if not riser_config.IS_SAAS:
        return None
    g.user_id = session.get('user_id')
    g.is_admin = bool(session.get('is_admin'))
    if g.user_id is not None:
        set_current_user(g.user_id)
    path = request.path
    if path in _PUBLIC_PATHS or path.startswith('/static/') or path.startswith('/auth/'):
        return None
    if g.user_id is None and not g.is_admin:
        if path.startswith('/api/') or path.startswith('/admin'):
            return jsonify({'error': 'authentication required'}), 401
        return redirect(url_for('index'))
    if path.startswith('/api/admin/') and path != '/api/admin/login' and not g.is_admin:
        return jsonify({'error': 'admin token required'}), 403
    return None


@app.teardown_request
def _clear_current_user(_exc):
    _current_user_local.user_id = None


# -- SaaS background worker handlers -------------------------------------
def _saas_repo_analyze(job):
    user_id = int(job['user_id'])
    set_current_user(user_id)
    repo_id = job['payload'].get('repo_id')
    repo = next((r for r in state.repos if str(r.get('id')) == str(repo_id)), None)
    if repo is None:
        return
    token = riser_auth.get_user_access_token(user_id)
    if not token:
        # The OAuth token can be missing after a sign-out or a failed decrypt.
        # Fail the card instead of issuing unauthenticated GitHub requests.
        state.log(f'[repo-sync] no GitHub OAuth token for user {user_id}; re-run the sync after signing in')
        with state.lock:
            repo['status'] = 'error'
            remaining = any(r.get('status') in ('pending', 'analyzing') for r in state.repos)
            if not remaining:
                state.scan_in_progress = False
                state.scan_finished_at = datetime.datetime.now(datetime.timezone.utc)
        state.flush_scan_cache()
        riser_jobs.update_progress(job['id'], 1.0, 'GitHub token unavailable; sign in again')
        return
    analyzer = RepoAnalyzer(token, None, None)
    force_docs = bool(job['payload'].get('force_docs'))
    analyzer.analyze(repo, generation=None, force_docs=force_docs, defer_docs=True)
    state.flush_scan_cache()
    commit_sha = repo.get('commit_sha')
    try:
        docs_current = (
            commit_sha
            and riser_store.repo_docs_commit(user_id, repo.get('id')) == commit_sha
        )
    except Exception:
        docs_current = False
    if commit_sha and not docs_current:
        riser_jobs.enqueue(
            user_id,
            'repo_docs',
            {'repo_id': repo.get('id'), 'commit_sha': commit_sha, 'force_docs': force_docs},
            f"docs {repo.get('full_name')}",
        )
    with state.lock:
        remaining = any(r.get('status') in ('pending', 'analyzing') for r in state.repos)
        if not remaining:
            state.scan_in_progress = False
            state.scan_finished_at = datetime.datetime.now(datetime.timezone.utc)
    riser_jobs.update_progress(job['id'], 1.0, f"analyzed {repo.get('full_name')}")


def _saas_repo_docs(job):
    """Refresh only a repo's Markdown doc vectors (manual resync/backfill)."""
    user_id = int(job['user_id'])
    set_current_user(user_id)
    repo = next((r for r in state.repos if str(r.get('id')) == str(job['payload'].get('repo_id'))), None)
    if repo is None:
        raise RuntimeError(f"repo {job['payload'].get('repo_id')} not loaded in worker state")
    token = riser_auth.get_user_access_token(user_id)
    if not token:
        raise RuntimeError('GitHub token unavailable; sign in again')
    force = bool(job['payload'].get('force_docs'))
    if job['payload'].get('commit_sha'):
        repo['commit_sha'] = job['payload']['commit_sha']
    if not repo.get('commit_sha'):
        try:
            _, commit_sha = _github_repo_snapshot(token, repo.get('full_name'))
            if commit_sha:
                repo['commit_sha'] = commit_sha
        except Exception as exc:  # noqa: BLE001
            state.log(f'[repo-docs] {repo.get("full_name")}: commit lookup failed: {exc}')
    commit_sha = repo.get('commit_sha')
    if (
        not force
        and commit_sha
        and riser_store.repo_docs_commit(user_id, repo.get('id')) == commit_sha
    ):
        riser_jobs.update_progress(job['id'], 1.0, 'doc vectors already current')
        return
    analyzer = RepoAnalyzer(token, None, None)
    zip_content = analyzer.fetch_zip(repo.get('full_name'))
    if not zip_content:
        raise RuntimeError('ZIP unavailable')
    try:
        count = analyzer.vectorize_markdown(repo, zip_content, force=True)
        state.flush_scan_cache()
        riser_jobs.update_progress(job['id'], 1.0, f'vectorized {count} doc chunks')
    except Exception as exc:  # noqa: BLE001
        state.log(f'[repo-docs] resync failed for {repo.get("full_name")}: {exc}')
        raise


def _vectorize_chats(user_id, chat_ids, job_id):
    embedder = get_embedding_service(lambda: state.settings)
    ensure_tag_embeddings(embedder)
    state.save_tag_cache()
    tags = list(state.tags)
    aligned_names = [str(t.get('name') or t.get('id')) for t in tags if t.get('embedding')]
    tag_embeddings = [t.get('embedding') for t in tags if t.get('embedding')]
    threshold = confidence_ratio()
    total = max(1, len(chat_ids))
    for index, chat_id in enumerate(chat_ids):
        chat = riser_store.get_chat(user_id, chat_id)
        if chat is None:
            continue
        summary = f"{chat.get('title') or ''}. {chat.get('summary') or ''}"
        chunks = riser_tagging.chunk_text(chat.get('text') or '', summary=summary)
        chunk_embeddings = _embed_in_batches(embedder, chunks)
        shift = riser_tagging.detect_topic_shifts(
            chunks, chunk_embeddings, tag_embeddings, aligned_names, threshold=threshold
        )
        scores = riser_tagging.score_chunks_for_tags(chunk_embeddings, tag_embeddings, aligned_names)
        riser_store.replace_chunks(
            user_id, chat_id,
            [{'text': c, 'embedding': e} for c, e in zip(chunks, chunk_embeddings)],
        )
        chat['tags'] = scores
        chat['is_mixed'] = shift['is_mixed']
        chat['shift_points'] = shift['shift_points']
        riser_store.upsert_chat(user_id, chat)
        riser_jobs.update_progress(job_id, (index + 1) / total, f"vectorized {index + 1}/{total}")
    tenant = current_saas_state()
    with tenant.lock:
        tenant.conversations = riser_store.list_chats(user_id)


def _saas_chat_vectorize(job):
    user_id = int(job['user_id'])
    set_current_user(user_id)
    _vectorize_chats(user_id, job['payload'].get('chat_ids') or [], job['id'])


def _saas_chat_retag(job):
    user_id = int(job['user_id'])
    set_current_user(user_id)
    chat_ids = job['payload'].get('chat_ids') or [c['id'] for c in state.conversations]
    _vectorize_chats(user_id, chat_ids, job['id'])


def _saas_chat_link(job):
    user_id = int(job['user_id'])
    set_current_user(user_id)
    generation = state.link_generation
    linker = ChatLinker(None, None)
    linker.run(generation)
    state.flush_scan_cache()
    riser_jobs.update_progress(job['id'], 1.0, 'linked conversations')


# -- SaaS admin login / logout -------------------------------------------
@app.route('/api/admin/login', methods=['POST'])
def admin_login():
    payload = request.get_json(silent=True) or {}
    token = str(payload.get('token') or '').strip()
    if not token or not riser_auth.verify_admin_token(token):
        return jsonify({'error': 'invalid admin token'}), 401
    session.clear()
    session['is_admin'] = True
    return jsonify({'status': 'success', 'is_admin': True})


@app.route('/api/admin/logout', methods=['POST'])
def admin_logout():
    session.clear()
    return jsonify({'status': 'success'})


@app.route('/api/admin/settings', methods=['GET', 'POST'])
def admin_settings():
    if request.method == 'GET':
        return jsonify({'settings': _mask_settings(riser_store.get_admin_settings(), True)})
    payload = request.get_json(silent=True) or {}
    updates = {}
    for key in riser_config.DEFAULT_SETTINGS:
        if key in payload:
            updates[key] = payload[key]
    for key in riser_config.SECRET_SETTINGS:
        if updates.get(key) == 'configured':
            updates.pop(key, None)
    if 'primary_llm_provider' in updates:
        provider = str(updates['primary_llm_provider']).strip().lower()
        updates['primary_llm_provider'] = provider if provider in ('ollama', 'deepseek') else 'ollama'
    if 'confidence' in updates:
        updates['confidence'] = max(0, min(100, int(updates['confidence'])))
    riser_store.set_admin_settings(updates)
    for tenant in list(_saas_states.values()):
        tenant.invalidate_settings()
    return jsonify({'status': 'success', 'settings': _mask_settings(riser_store.get_admin_settings(), True)})


# -- GitHub OAuth --------------------------------------------------------
@app.route('/auth/github')
def auth_github():
    state_param = secrets.token_urlsafe(16)
    session['oauth_state'] = state_param
    if not riser_auth.oauth_configured():
        return jsonify({'error': 'GitHub OAuth is not configured.'}), 503
    return redirect(riser_auth.oauth_authorize_url(state_param))


@app.route('/auth/github/callback')
def auth_github_callback():
    code = request.args.get('code')
    state_param = request.args.get('state')
    if not code or not state_param or state_param != session.get('oauth_state'):
        return jsonify({'error': 'invalid OAuth state'}), 401
    try:
        token_payload = riser_auth.exchange_code(code)
        access_token = token_payload.get('access_token') or ''
        refresh_token = token_payload.get('refresh_token') or ''
        if not access_token:
            return jsonify({'error': 'GitHub token exchange failed.'}), 502
        profile = riser_auth.fetch_github_user(access_token)
        user = riser_auth.upsert_user(profile, access_token, refresh_token)
    except Exception as exc:  # noqa: BLE001
        return jsonify({'error': f'OAuth failed: {exc}'}), 502
    session.clear()
    session['user_id'] = int(user['id'])
    session['is_admin'] = False
    return redirect(url_for('index'))


@app.route('/auth/logout')
def auth_logout():
    session.clear()
    return redirect(url_for('index'))


# -- Hybrid search -------------------------------------------------------
@app.route('/api/search', methods=['GET'])
def search_corpus():
    query_text = (request.args.get('q') or '').strip()
    mode = (request.args.get('mode') or 'semantic').strip()
    if not query_text:
        return jsonify({'results': {'chats': [], 'repos': [], 'repo_docs': []}})
    if riser_config.IS_SAAS:
        user_id = get_current_user()
        vector = None
        if mode == 'semantic':
            embedder = get_embedding_service(lambda: state.settings)
            vector = embedder.embed_one(query_text, background=False)
            chats = riser_store.search_chats(user_id, query_text, limit=20, vector=vector)
            repo_docs = riser_store.search_repo_docs(user_id, query_text, limit=12, vector=vector)
            repos = []
        else:
            chats = riser_store.search_chats(user_id, query_text, limit=20)
            repo_docs = riser_store.search_repo_docs(user_id, query_text, limit=12)
            repos = riser_store.search_repos(user_id, query_text, limit=10)
        return jsonify({'results': {'chats': chats, 'repos': repos, 'repo_docs': repo_docs}})
    # Local fallback: keyword match over in-memory conversations.
    lowered = query_text.lower()
    chats = [
        {
            'id': chat.get('id'),
            'title': chat.get('title'),
            'summary': chat.get('summary'),
            'source': chat.get('source'),
            'created_on': chat.get('created_on'),
            'closure_reason': chat.get('closure_reason'),
            'match': 'keyword',
        }
        for chat in state.conversations
        if lowered in ((chat.get('title') or '') + ' ' + (chat.get('text') or '') + ' ' + (chat.get('summary') or '')).lower()
    ][:20]
    return jsonify({'results': {'chats': chats, 'repos': [], 'repo_docs': []}})


# -- Job queue progress --------------------------------------------------
@app.route('/api/jobs', methods=['GET'])
def list_jobs():
    if riser_config.IS_SAAS:
        user_id = get_current_user() if not getattr(g, 'is_admin', False) else None
        if user_id is None and getattr(g, 'is_admin', False):
            rows = riser_pg.query(
                "SELECT id, user_id, kind, status, attempts, error, progress, note, created_at, "
                "started_at, completed_at FROM job_queue ORDER BY created_at DESC LIMIT 50"
            )
            return jsonify({'jobs': rows})
        return jsonify({'jobs': riser_jobs.statuses(user_id, limit=20)})
    return jsonify({'jobs': []})


# -- Cloudflare-safe chunked upload --------------------------------------
_upload_sessions = {}
_upload_sessions_lock = threading.Lock()


@app.route('/api/upload/init', methods=['POST'])
def upload_init():
    payload = request.get_json(silent=True) or {}
    filename = secure_filename(str(payload.get('filename') or 'export.json'))
    source_type = str(payload.get('source_type') or '').strip() or None
    upload_id = uuid.uuid4().hex
    with _upload_sessions_lock:
        _upload_sessions[upload_id] = {
            'filename': filename,
            'source_type': source_type,
            'chunks': {},
        }
    return jsonify({'upload_id': upload_id})


@app.route('/api/upload/chunk', methods=['POST'])
def upload_chunk():
    upload_id = request.form.get('upload_id') or ''
    chunk_index = request.form.get('chunk_index') or ''
    with _upload_sessions_lock:
        session_record = _upload_sessions.get(upload_id)
    if session_record is None:
        return jsonify({'error': 'unknown upload session'}), 404
    file = request.files.get('file')
    if not file:
        return jsonify({'error': 'chunk file missing'}), 400
    try:
        index = int(chunk_index)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid chunk index'}), 400
    with _upload_sessions_lock:
        session_record['chunks'][index] = file.read()
    return jsonify({'status': 'received', 'chunk': index})


@app.route('/api/upload/complete', methods=['POST'])
def upload_complete():
    payload = request.get_json(silent=True) or {}
    upload_id = payload.get('upload_id') or ''
    with _upload_sessions_lock:
        session_record = _upload_sessions.pop(upload_id, None)
    if session_record is None:
        return jsonify({'error': 'unknown upload session'}), 404
    ordered = [session_record['chunks'][i] for i in sorted(session_record['chunks'])]
    if not ordered:
        return jsonify({'error': 'no chunks uploaded'}), 400
    blob = b''.join(ordered)
    try:
        parsed = ChatAnalyzer.parse_and_analyze(blob.decode('utf-8', errors='ignore'), None, None)
        source_type = session_record['source_type']
        for chat in parsed:
            chat['source_file'] = session_record['filename']
            if source_type:
                chat['source'] = source_type if str(chat.get('source')).lower() in ('chatgpt', 'gemini') else chat.get('source')
        if parsed:
            state.replace_source_conversations(session_record['filename'], parsed)
        return jsonify({'status': 'success', 'count': len(parsed), 'files': current_chat_files()})
    finally:
        del blob  # release the temporary buffer immediately
        del ordered


# -- Embedding routing status --------------------------------------------
@app.route('/api/embedding/status', methods=['GET'])
def embedding_status():
    if riser_config.IS_SAAS:
        embedder = get_embedding_service(lambda: state.settings)
        return jsonify({'status': embedder.status()})
    return jsonify({'status': {'model': riser_config.EMBEDDING_MODEL, 'endpoints': []}})


# -- Bootstrap for the mode-aware frontend -------------------------------
@app.route('/api/bootstrap', methods=['GET'])
def bootstrap():
    payload = {
        'mode': riser_config.APP_MODE,
        'is_saas': riser_config.IS_SAAS,
        'authenticated': bool(session.get('user_id')) or bool(session.get('is_admin')),
        'is_admin': bool(session.get('is_admin')),
        'user_id': int(session['user_id']) if session.get('user_id') else None,
        'github_login': None,
        'oauth_configured': riser_auth.oauth_configured() if riser_config.IS_SAAS else False,
        'settings': {},
        'tags': [],
    }
    if riser_config.IS_SAAS:
        if session.get('user_id'):
            user = riser_auth.get_user(int(session['user_id']))
            payload['github_login'] = (user or {}).get('login')
            payload['settings'] = _mask_settings(state.settings, bool(session.get('is_admin')))
            payload['tags'] = state.tags
        elif session.get('is_admin'):
            payload['settings'] = _mask_settings(riser_store.get_admin_settings(), True)
    else:
        payload['settings'] = public_settings_view()
        payload['tags'] = state.tags
    return jsonify(payload)


# ---------------------------------------------------------------------------
# SaaS startup: schema, admin token, worker.
# ---------------------------------------------------------------------------
_saas_worker = None


def _start_saas_runtime():
    global _saas_worker
    if not riser_config.IS_SAAS:
        return
    riser_pg.ensure_schema()
    token = riser_auth.ensure_admin_token()
    if token:
        print(f'[riser] master admin token (token-only login, no username): {token}')
        print('[riser] store this token; it is only shown once.')
    _saas_worker = riser_jobs.Worker(
        {
            'repo_analyze': _saas_repo_analyze,
            'repo_docs': _saas_repo_docs,
            'chat_vectorize': _saas_chat_vectorize,
            'chat_retag': _saas_chat_retag,
            'chat_link': _saas_chat_link,
        }
    )
    _saas_worker.start()
    print('[riser] saas mode: PostgreSQL job queue worker started')


_start_saas_runtime()


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, threaded=True)
