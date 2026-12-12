"""Runtime configuration and shared defaults for Project Riser.

Environment variables are the single source of truth for secrets and
infrastructure wiring; the persisted (PostgreSQL) admin settings layer overrides
the non-secret defaults at runtime.
"""
from __future__ import annotations

import os


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


# ``local`` (default) preserves the original single-user JSON-cache workflow.
# ``saas`` enables multi-tenancy, PostgreSQL, GitHub OAuth and embeddings.
APP_MODE = (_env("APP_MODE", "local").lower()) or "local"
IS_SAAS = APP_MODE == "saas"

# Secret used to sign sessions and to derive the Fernet key that encrypts
# GitHub OAuth tokens (and other secrets) at rest.
SECRET_KEY = _env("SECRET_KEY")

# Master admin token. When unset in ``saas`` mode it is generated on first boot
# and persisted (hashed) in PostgreSQL; the plaintext is logged once.
ADMIN_TOKEN = _env("ADMIN_TOKEN")

# Shared home-server PostgreSQL (injected by cloud-zephyr when
# ``provisionLocalPostgres: true``). Required in ``saas`` mode.
DATABASE_URL = _env("DATABASE_URL")

# Embedding fallback (the shared ``zephyr-embed`` Ollama). Injected by
# cloud-zephyr for apps that join the ``zephyr-db`` network.
EMBEDDING_FALLBACK_URL = _env("EMBEDDING_FALLBACK_URL", "http://zephyr-embed:11434")
EMBEDDING_MODEL = _env("EMBEDDING_MODEL", "bge-m3")
EMBEDDING_DIM = 1024

# GitHub OAuth application credentials (``saas`` mode only).
GITHUB_OAUTH_CLIENT_ID = _env("GITHUB_OAUTH_CLIENT_ID")
GITHUB_OAUTH_CLIENT_SECRET = _env("GITHUB_OAUTH_CLIENT_SECRET")
# Absolute callback URL registered on the GitHub OAuth app. Falls back to a
# host-relative path (GitHub requires an absolute URL, so set this in prod).
GITHUB_OAUTH_REDIRECT_URI = _env("GITHUB_OAUTH_REDIRECT_URI")

# DeepSeek (OpenAI-compatible) defaults.
DEEPSEEK_BASE_URL = _env("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = _env("DEEPSEEK_MODEL", "deepseek-chat")

# The settings that are runtime-editable. ``primary_llm_provider`` switches the
# generative backend between the workstation Ollama and DeepSeek; the embedding
# model (bge-m3, 1024 dims) is shared between the primary and fallback URLs.
DEFAULT_SETTINGS = {
    # Generative / LLM backend.
    "primary_llm_provider": "ollama",  # "ollama" | "deepseek"
    "ollama_url": "http://localhost:11434",
    "ollama_model": "llama3.1",
    "deepseek_api_key": "",
    "deepseek_model": DEEPSEEK_MODEL,
    "deepseek_base_url": DEEPSEEK_BASE_URL,
    # Embedding backend.
    "primary_embedding_url": "",  # optional workstation Ollama
    "embedding_fallback_url": EMBEDDING_FALLBACK_URL,
    "embedding_model": EMBEDDING_MODEL,
    # Shared analysis knobs (kept from the local workflow).
    "cache_size": 5,
    "description_word_budget": 18,
    "chunk_size": 5,
    "confidence": 70,
    "laya_backend": "auto",
    "laya_model": "facebook/bart-large-mnli",
    "zip_processing_enabled": True,
}

# Settings that contain secrets and must never leave the server as plaintext.
SECRET_SETTINGS = {"deepseek_api_key"}

# Settings that regular (non-admin) users must not see or modify in ``saas``.
INFRASTRUCTURE_SETTINGS = {
    "primary_llm_provider",
    "ollama_url",
    "ollama_model",
    "deepseek_api_key",
    "deepseek_model",
    "deepseek_base_url",
    "primary_embedding_url",
    "embedding_fallback_url",
    "embedding_model",
    "cache_size",
    "zip_processing_enabled",
}
