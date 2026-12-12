# Project Riser

Project Riser is a local resurrection suite for abandoned repos and archived AI conversations. It keeps repository ZIPs, code analysis, and chat bodies in memory while persisting only the lightweight metadata needed to resume work across restarts. The app is designed for developer recovery workflows: scan GitHub repos, surface the titles immediately, then refresh cards as deeper analysis completes; link old chats to a repo; and generate a Time Travel prompt for re-entry.

## Screenshots

<p align="center">
  <a href="docs/screenshots/01-repository-graveyard.png">
    <img src="docs/screenshots/01-repository-graveyard.png" alt="Repository graveyard grid with repo cards, tags, effort, mood, and linked conversation counts" width="760">
  </a>
</p>

<p align="center"><em><strong>Repository graveyard</strong> — repository cards stream in before analysis finishes, showing tags, effort, mood, and linked conversations.</em></p>

<p align="center">
  <a href="docs/screenshots/02-chat-corpus.png">
    <img src="docs/screenshots/02-chat-corpus.png" alt="Chat corpus with source and closure summary, day heatmap, tag reverse counts, and four-word conversation titles" width="760">
  </a>
</p>

<p align="center"><em><strong>Chat corpus</strong> — source and closure summary, GitHub-style day heatmap, tag reverse counts, and strict 4-word titles with one-sentence summaries.</em></p>

<p align="center">
  <a href="docs/screenshots/03-graveyard-analytics.png">
    <img src="docs/screenshots/03-graveyard-analytics.png" alt="Graveyard analytics dashboard with Coma Index, Mood X-Ray, T-shirt effort sizing, and AI corpus match score" width="760">
  </a>
</p>

<p align="center"><em><strong>Graveyard analytics</strong> — Coma Index, Mood X-Ray, T-shirt effort sizing, and AI corpus match score.</em></p>

_Screenshots use synthetic demo data; no real repositories, tokens, or chat exports are included._

## What it is

Project Riser is a privacy-first local tool for:
- syncing repository metadata from GitHub without cloning repos to disk
- scanning ZIPs in RAM and extracting smells, TODOs, env keys, endpoints, and tech stack hints
- analyzing chat exports from ChatGPT and Gemini for closure, complexity, and topic shifts
- ranking repo/chat matches through a lightweight taxonomy and confidence filter
- generating summaries, mood/effort estimates, and a resurrection prompt for the current codebase

The system deliberately avoids persisting raw ZIP bytes, full chat bodies, or generated output files in the repository. It keeps the heavy operational state in RAM and stores a compact JSON cache containing repo metadata, tag definitions, and settings.

## Dual mode

Project Riser runs in two modes selected by `APP_MODE`:

- **`local`** (default) — the original single-user, PAT-based, JSON-cache workflow.
- **`saas`** — multi-tenant, production mode: PostgreSQL (with `pgvector`) persistence,
  GitHub OAuth (`repo` scope), token-only admin login, embedding-based tagging via
  `bge-m3`, hybrid chat search, a database-backed job queue, and Cloudflare-safe
  chunked uploads. Deploy through cloud-zephyr with `provisionLocalPostgres: true`;
  see `.env.example` for the environment variables.

## How it works

The app uses a dual-engine model:
- Laya / System 1: tag scoring over the user-managed taxonomy for repos and chats
  (in `saas` mode this is replaced by `bge-m3` embedding cosine similarity)
- Ollama or DeepSeek / System 2: summaries, mood, effort, and closure logic for the analysis pipeline

Repository sync lists every repo card before any ZIP download. A content hash of `pushed_at`, size, and repo id, plus a fingerprint of the tag list, decides whether a card is reused from `data/scan_cache.json`. Only changed repos are analyzed, a few at a time, in memory. The header shows a percent complete, and a scan log records which Laya backend is in use. Cards stay in place, so Time Travel and tag selection keep working while other repos are still running. Disk writes of the analysis snapshot are batched.

## Repository graveyard

The repo graveyard includes:
- hash cache so an unchanged repo and an unchanged tag list skip reprocessing
- FIFO in-memory zip cache for active repo context
- custom vs boilerplate heuristics for code footprint analysis
- secret, TODO, smell, env, schema, endpoint, and mental-debt extraction from ZIP contents
- abandonment scoring based on age and code signals
- adjustable description length for repo summaries
- Time Travel prompt generation for resuming work on an abandoned project

## Chat corpus

The chat pipeline accepts ChatGPT JSON and Gemini HTML/JSON exports and keeps the original content in RAM. On import it stores a strict summary format: a 4-word title, a single-sentence description, a detected language hint, a closure label (`SOLVED`, `CONTEXT_LOST`, `TIMEOUT`), a calendar day when the export has one, and Laya scores for every current tag.

The Chat tab can be read while tagging runs. It shows a source and closure summary, a GitHub-style day heatmap, and a reverse count of how many conversations match each tag at the confidence threshold. Opening a conversation shows the summary and the stored text. Re-importing the same export file or folder replaces that source's earlier conversations instead of duplicating them. **Retag conversations** rescores every loaded conversation against the current tag list and does not start a GitHub sync. Manual tag assignments stay unless that tag was removed.

## Taxonomy and linking

The app maintains a single global taxonomy. Settings opens a tag-list modal for create, rename, and delete, and a separate Laya modal for backend (`auto`, `transformers`, `ollama`, `keyword`), model id, and the confidence slider. Repo and chat cards can be multi-selected and bulk-assigned. Laya scores each conversation and each analyzed repo against that tag list. `auto` tries the optional transformers zero-shot model, then Ollama JSON scores, then keyword overlap.

**Link conversations** matches loaded chats to ready repositories by how the project behaves, not by its current name. A cheap pass keeps pairs whose Laya scores and wording overlap above the confidence threshold. Only those candidates go to the LLM, in batches of the configured chunk size, for a match score and a one-sentence reason. One repo can keep several conversations, and one conversation can match more than one repo. The results are stored on the repo as ids, scores, reasons, and a fingerprint of the title, date, and text prefix, then written with the batched scan cache. The chat body stays in memory. Unlink keeps a conversation off that repo on later runs. Pin keeps a link even if the next run would drop it.

Each repo card shows how many conversations are linked. Opening the list shows the title, reason, and score, with Open, Pin, and Unlink. Time Travel builds the past-memory section from those linked plans. If nothing is linked, the prompt says so and does not pull in an unrelated chat. GitHub sync does not start this matching pass.

## Analytics

The dashboard includes:
- Coma Index
- Mood X-Ray
- T-shirt effort sizing
- AI corpus match score
- repo-level analytics based on real tag overlap rather than a static mock heuristic

## Operations

The interface includes:
- GitHub PAT, Ollama URL, model, and RAM cache size
- a percent bar and collapsible scan log during repo sync
- a percent bar while conversation retagging is running
- Laya calibration and the tag editor, each behind its own settings button

## Setup

Two supported paths: Docker (recommended) or a local Python environment. Both expect a running Ollama service with a model such as `llama3.1`, and both expose the app at http://localhost:5000.

### Option A: Docker (recommended)

Requirements: Docker with Compose v2, plus an Ollama service running on the host.

1. Pull a model in Ollama:
   ```bash
   ollama pull llama3.1
   ```
2. Build and start the stack from the project root:
   ```bash
   docker-compose up --build
   ```
   With Compose v2 the equivalent command is `docker compose up --build`.
3. Open http://localhost:5000 and enter your GitHub PAT and Ollama connection details.

The compose file publishes port 5000 and mounts `data/`, `uploads/`, and `output/` into the container. It also maps `host.docker.internal:host-gateway`, so the container reaches an Ollama server running on your machine at `http://host.docker.internal:11434`. The `deploy.resources.reservations.devices` block is optional NVIDIA GPU passthrough for the transformers backend: keep it when Docker has the NVIDIA Container Toolkit, and remove the `deploy:` block when the host has no NVIDIA GPU so Compose can schedule the container.

### Option B: Local Python

Requirements: Python 3.10+ and a local Ollama service.

1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv .venv

   # Windows
   .venv\Scripts\activate

   # macOS / Linux
   source .venv/bin/activate

   pip install -r requirements.txt
   ```
2. Optionally install the separate Laya model stack:
   ```bash
   pip install -r requirements-laya.txt
   ```
3. Start Ollama and make sure a model is available:
   ```bash
   ollama pull llama3.1
   ollama serve
   ```
4. Run the app:
   ```bash
   python app.py
   ```
5. Open http://localhost:5000 and provide your GitHub PAT and Ollama connection details.

The application is designed to stay local. It does not clone repos to disk, does not write chat exports to uploads/, and does not dump generated analysis artifacts into output/.
