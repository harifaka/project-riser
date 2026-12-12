"""Authentication for the ``saas`` mode: token-only admin login and GitHub OAuth.

* Admin login mirrors cloud-zephyr: a single master token (no username). It is
  generated on first boot when ``ADMIN_TOKEN`` is unset, then persisted as a
  SHA-256 hash in ``admin_settings`` (the plaintext is logged once).
* Regular users sign in with GitHub OAuth requesting the ``repo`` scope
  (private repositories are required). Tokens are encrypted at rest with a
  Fernet key derived from ``SECRET_KEY``.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from typing import Optional

import requests

from . import config, crypto, pg

ADMIN_TOKEN_SETTING = "admin_token_hash"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _constant_time_equal(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def ensure_admin_token() -> str:
    """Return the master admin token, generating and persisting it if needed."""
    pg.ensure_schema()
    if config.ADMIN_TOKEN:
        token = config.ADMIN_TOKEN
        _persist_admin_hash(_token_hash(token))
        return token

    row = pg.fetch_one(
        "SELECT value FROM admin_settings WHERE key = %s", (ADMIN_TOKEN_SETTING,)
    )
    if row and row.get("value"):
        # The plaintext is not recoverable; the env var must be re-supplied.
        return ""  # caller treats an empty token as "unknown"

    token = secrets.token_urlsafe(32)
    _persist_admin_hash(_token_hash(token))
    return token


def _persist_admin_hash(hash_value: str) -> None:
    pg.execute(
        "INSERT INTO admin_settings (key, value, updated_at) VALUES (%s, %s, now()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (ADMIN_TOKEN_SETTING, hash_value),
    )


def verify_admin_token(token: str) -> bool:
    if not token:
        return False
    row = pg.fetch_one(
        "SELECT value FROM admin_settings WHERE key = %s", (ADMIN_TOKEN_SETTING,)
    )
    stored = (row or {}).get("value") or ""
    return bool(stored) and _constant_time_equal(stored, _token_hash(token))


def current_admin_hash() -> str:
    row = pg.fetch_one(
        "SELECT value FROM admin_settings WHERE key = %s", (ADMIN_TOKEN_SETTING,)
    )
    return (row or {}).get("value") or ""


# --------------------------------------------------------------------------
# GitHub OAuth
# --------------------------------------------------------------------------
GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"


def oauth_configured() -> bool:
    return bool(config.GITHUB_OAUTH_CLIENT_ID and config.GITHUB_OAUTH_CLIENT_SECRET)


def _redirect_uri() -> str:
    return config.GITHUB_OAUTH_REDIRECT_URI or "/auth/github/callback"


def oauth_authorize_url(state: str) -> str:
    from urllib.parse import urlencode

    params = urlencode(
        {
            "client_id": config.GITHUB_OAUTH_CLIENT_ID,
            "redirect_uri": _redirect_uri(),
            "scope": "repo",
            "state": state,
        }
    )
    return f"{GITHUB_AUTHORIZE_URL}?{params}"


def exchange_code(code: str) -> dict:
    response = requests.post(
        GITHUB_TOKEN_URL,
        data={
            "client_id": config.GITHUB_OAUTH_CLIENT_ID,
            "client_secret": config.GITHUB_OAUTH_CLIENT_SECRET,
            "code": code,
            "redirect_uri": _redirect_uri(),
        },
        headers={"Accept": "application/json"},
        timeout=20,
    )
    response.raise_for_status()
    return response.json() or {}


def fetch_github_user(access_token: str) -> dict:
    response = requests.get(
        GITHUB_USER_URL,
        headers={"Authorization": f"token {access_token}", "Accept": "application/json"},
        timeout=20,
    )
    response.raise_for_status()
    return response.json() or {}


def upsert_user(github_profile: dict, access_token: str, refresh_token: str = "") -> dict:
    """Insert or update a user row; returns the row (with tokens never exposed)."""
    pg.ensure_schema()
    secret = config.SECRET_KEY
    encrypted_access = crypto.encrypt_text(secret, access_token) if access_token else ""
    encrypted_refresh = crypto.encrypt_text(secret, refresh_token) if refresh_token else ""

    github_id = int(github_profile.get("id") or 0)
    login = str(github_profile.get("login") or "")
    existing = pg.fetch_one("SELECT id FROM users WHERE github_id = %s", (github_id,))

    if existing:
        user_id = int(existing["id"])
        pg.execute(
            "UPDATE users SET login=%s, name=%s, email=%s, avatar_url=%s, "
            "access_token_encrypted=%s, refresh_token_encrypted=%s, last_login_at=now() "
            "WHERE id=%s",
            (
                login,
                str(github_profile.get("name") or "") or None,
                str(github_profile.get("email") or "") or None,
                str(github_profile.get("avatar_url") or "") or None,
                encrypted_access or None,
                encrypted_refresh or None,
                user_id,
            ),
        )
    else:
        row = pg.fetch_one(
            "INSERT INTO users (github_id, login, name, email, avatar_url, "
            "access_token_encrypted, refresh_token_encrypted, last_login_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s, now()) RETURNING id",
            (
                github_id,
                login,
                str(github_profile.get("name") or "") or None,
                str(github_profile.get("email") or "") or None,
                str(github_profile.get("avatar_url") or "") or None,
                encrypted_access or None,
                encrypted_refresh or None,
            ),
        )
        user_id = int(row["id"])

    return {"id": user_id, "login": login, "github_id": github_id}


def get_user_access_token(user_id: int) -> str:
    row = pg.fetch_one(
        "SELECT access_token_encrypted FROM users WHERE id = %s", (user_id,)
    )
    if not row or not row.get("access_token_encrypted"):
        return ""
    return crypto.decrypt_text(config.SECRET_KEY, row["access_token_encrypted"])


def get_user(user_id: int) -> Optional[dict]:
    row = pg.fetch_one(
        "SELECT id, github_id, login, name, email, avatar_url, is_admin, "
        "created_at, last_login_at FROM users WHERE id = %s",
        (user_id,),
    )
    return row


def token_expiry_is_near(user_id: int) -> bool:
    row = pg.fetch_one(
        "SELECT token_expires_at FROM users WHERE id = %s", (user_id,)
    )
    if not row or not row.get("token_expires_at"):
        return False
    expires = row["token_expires_at"]
    return expires is not None and expires.timestamp() - time.time() < 300
