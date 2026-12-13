"""DB-independent tests for the SaaS features: chunking, MIXED detection,
embedding routing (primary -> fallback), provider switching and chunked upload.
"""
import datetime
import io
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from riser import tagging
from riser.embeddings import EmbeddingService


class ChunkingTests(unittest.TestCase):
    def test_short_text_is_a_single_chunk(self):
        chunks = tagging.chunk_text("A short conversation.", summary="")
        self.assertEqual(len(chunks), 1)

    def test_long_conversation_splits_into_bounded_chunks(self):
        text = " ".join(f"Sentence number {i} about the project." for i in range(600))
        chunks = tagging.chunk_text(text, summary="")
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk) // 4, 820)

    def test_summary_chunk_is_prepended(self):
        chunks = tagging.chunk_text("x " * 3000, summary="Four word title. Summary here.")
        self.assertTrue(chunks[0].startswith("Four word title"))


class CosineTests(unittest.TestCase):
    def test_identical_vectors(self):
        self.assertAlmostEqual(tagging.cosine([1.0, 0.0], [1.0, 0.0]), 1.0, places=6)

    def test_orthogonal_vectors(self):
        self.assertAlmostEqual(tagging.cosine([1.0, 0.0], [0.0, 1.0]), 0.0, places=6)

    def test_different_lengths_return_zero(self):
        self.assertEqual(tagging.cosine([1.0], [1.0, 2.0]), 0.0)


class MixedDetectionTests(unittest.TestCase):
    def test_dominant_tag_change_flags_mixed(self):
        chunks = ["debugging chunk", "brainstorming chunk"]
        tag_names = ["debugging", "brainstorming"]
        tag_embeddings = [[1.0, 0.0], [0.0, 1.0]]
        # Related-but-shifted embeddings: dominant tag flips, no sharp drop.
        chunk_embeddings = [[0.8, 0.6], [0.6, 0.8]]
        result = tagging.detect_topic_shifts(
            chunks, chunk_embeddings, tag_embeddings, tag_names, threshold=0.5
        )
        self.assertTrue(result["is_mixed"])
        self.assertEqual(result["shift_points"][0]["kind"], "tag_change")
        self.assertEqual(result["shift_points"][0]["from_tag"], "debugging")
        self.assertEqual(result["shift_points"][0]["to_tag"], "brainstorming")

    def test_semantic_drop_flags_mixed(self):
        chunks = ["chunk A", "chunk B"]
        tag_names = ["debugging"]
        tag_embeddings = [[1.0, 0.0]]
        chunk_embeddings = [[1.0, 0.0], [0.0, 1.0]]
        result = tagging.detect_topic_shifts(
            chunks, chunk_embeddings, tag_embeddings, tag_names,
            threshold=0.5, semantic_drop_threshold=0.3,
        )
        self.assertTrue(result["is_mixed"])
        self.assertEqual(result["shift_points"][0]["kind"], "semantic_drop")

    def test_single_topic_is_not_mixed(self):
        chunks = ["chunk A", "chunk B"]
        tag_names = ["debugging"]
        tag_embeddings = [[1.0, 0.0]]
        chunk_embeddings = [[0.95, 0.05], [0.9, 0.1]]
        result = tagging.detect_topic_shifts(
            chunks, chunk_embeddings, tag_embeddings, tag_names, threshold=0.5
        )
        self.assertFalse(result["is_mixed"])


class EmbeddingRoutingTests(unittest.TestCase):
    def _settings(self):
        return {
            "primary_embedding_url": "http://primary:11434",
            "embedding_fallback_url": "http://fallback:11434",
            "embedding_model": "bge-m3",
        }

    def test_falls_back_when_primary_is_down(self):
        svc = EmbeddingService(self._settings)
        responses = {
            "http://primary:11434/api/embed": Mock(status_code=500),
            "http://primary:11434/api/embeddings": Mock(status_code=500),
            "http://fallback:11434/api/embed": Mock(
                status_code=200, json=Mock(return_value={"embeddings": [[1.0, 2.0]]})
            ),
        }

        def fake_post(url, json=None, timeout=None):
            return responses[url]

        with patch("riser.embeddings.requests.post", side_effect=fake_post):
            self.assertEqual(svc.embed(["hello"]), [[1.0, 2.0]])

    def test_primary_used_when_healthy(self):
        svc = EmbeddingService(self._settings)
        calls = []
        ok = Mock(status_code=200, json=Mock(return_value={"embeddings": [[1.0]]}))

        def fake_post(url, json=None, timeout=None):
            calls.append(url)
            return ok

        with patch("riser.embeddings.requests.post", side_effect=fake_post):
            svc.embed(["hello"])
        self.assertEqual(calls, ["http://primary:11434/api/embed"])

    def test_offline_primary_enters_cooldown(self):
        svc = EmbeddingService(self._settings)

        def down(url, json=None, timeout=None):
            raise OSError("connection refused")

        with patch("riser.embeddings.requests.post", side_effect=down):
            with self.assertRaises(Exception):
                svc.embed(["hello"])
        self.assertFalse(svc._is_available("http://primary:11434"))

    def test_fallback_url_is_the_default_when_unconfigured(self):
        svc = EmbeddingService(lambda: {"embedding_model": "bge-m3"})
        self.assertIn("11434", svc.fallback_url())


class ProviderSwitchingTests(unittest.TestCase):
    def setUp(self):
        from app import state

        self.state = state
        self._provider = state.settings.get("primary_llm_provider")

    def tearDown(self):
        self.state.settings["primary_llm_provider"] = self._provider or "ollama"

    def test_deepseek_provider_is_openai_compatible(self):
        from app import LLMService

        self.state.settings["primary_llm_provider"] = "deepseek"
        self.state.settings["deepseek_api_key"] = "sk-test"
        self.state.settings["deepseek_model"] = "deepseek-chat"
        resp = Mock(
            status_code=200,
            json=Mock(return_value={"choices": [{"message": {"content": "SOLVED"}}]}),
        )
        with patch("app.requests.post", return_value=resp) as mock_post:
            result = LLMService.ask("classify mood", None, None)
        self.assertEqual(result, "SOLVED")
        self.assertIn("chat/completions", mock_post.call_args.args[0])

    def test_missing_deepseek_key_falls_back(self):
        from app import LLMService

        self.state.settings["primary_llm_provider"] = "deepseek"
        self.state.settings["deepseek_api_key"] = ""
        result = LLMService.ask("Analyze the developer's mood from these commits.", None, None)
        self.assertEqual(result, "DONE")

    def test_ollama_provider_still_used_by_default(self):
        from app import LLMService

        self.state.settings["primary_llm_provider"] = "ollama"
        resp = Mock(
            status_code=200,
            json=Mock(return_value={"response": "backend"}),
        )
        with patch("app.requests.post", return_value=resp) as mock_post:
            LLMService.ask("tag this", "http://localhost:11434", "llama3.1")
        self.assertIn("/api/generate", mock_post.call_args.args[0])


class ChunkedUploadTests(unittest.TestCase):
    def setUp(self):
        from app import SCAN_CACHE_PATH, TAGS_CACHE_PATH, state

        self._tags_backup = TAGS_CACHE_PATH.read_bytes() if TAGS_CACHE_PATH.exists() else None
        self._scan_backup = SCAN_CACHE_PATH.read_bytes() if SCAN_CACHE_PATH.exists() else None
        state.conversations = []
        state.tag_assignments = {"repos": {}, "chats": {}}

    def tearDown(self):
        from app import SCAN_CACHE_PATH, TAGS_CACHE_PATH

        if self._tags_backup is None:
            TAGS_CACHE_PATH.unlink(missing_ok=True)
        else:
            TAGS_CACHE_PATH.write_bytes(self._tags_backup)
        if self._scan_backup is None:
            SCAN_CACHE_PATH.unlink(missing_ok=True)
        else:
            SCAN_CACHE_PATH.write_bytes(self._scan_backup)

    def test_chunk_reassembly_and_parse(self):
        from app import app as flask_app, ChatAnalyzer, state

        parsed = [
            {
                "id": "chat-1",
                "title": "Four word title here",
                "source": "ChatGPT",
                "text": "hello",
                "summary": "A summary.",
                "language": "en",
                "closure_reason": "SOLVED",
                "created_on": "2025-01-01",
                "messages": [{"role": "user", "text": "hello"}],
                "tags": {},
            }
        ]
        with patch.object(ChatAnalyzer, "parse_and_analyze", return_value=parsed) as mock_parse:
            client = flask_app.test_client()
            init = client.post(
                "/api/upload/init",
                json={"filename": "export.json", "source_type": "ChatGPT"},
            )
            upload_id = init.get_json()["upload_id"]

            parts = [b'{"chunk":', b"1,", b'"end":true}']
            for index, part in enumerate(parts):
                response = client.post(
                    "/api/upload/chunk",
                    data={
                        "upload_id": upload_id,
                        "chunk_index": str(index),
                        "file": (io.BytesIO(part), "chunk.bin"),
                    },
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 200)

            complete = client.post("/api/upload/complete", json={"upload_id": upload_id})
            self.assertEqual(complete.status_code, 200)
            self.assertEqual(complete.get_json()["count"], 1)
            # The reassembled buffer was parsed exactly once.
            self.assertEqual(mock_parse.call_count, 1)
            self.assertEqual(mock_parse.call_args.args[0], b'{"chunk":1,"end":true}'.decode())
            # The parsed chat landed in state under its source file.
            self.assertTrue(any(c["id"] == "chat-1" for c in state.conversations))


class GitHubSyncSaasTests(unittest.TestCase):
    """SaaS GitHub sync must use the signed-in user's OAuth token, never a PAT."""

    def setUp(self):
        from app import SCAN_CACHE_PATH, app as flask_app, state

        self.flask_app = flask_app
        self.state = state
        self._cache_backup = SCAN_CACHE_PATH.read_bytes() if SCAN_CACHE_PATH.exists() else None
        self._saved = {
            "repos": state.repos,
            "stats": dict(state.stats),
            "scan_log": list(state.scan_log),
            "scan_in_progress": state.scan_in_progress,
            "scan_started_at": state.scan_started_at,
            "scan_finished_at": state.scan_finished_at,
            "scan_generation": state.scan_generation,
        }
        state.repos = []

    def tearDown(self):
        from app import SCAN_CACHE_PATH

        for name, value in self._saved.items():
            setattr(self.state, name, value)
        if self._cache_backup is None:
            SCAN_CACHE_PATH.unlink(missing_ok=True)
        else:
            SCAN_CACHE_PATH.write_bytes(self._cache_backup)

    def _client(self, user_id=None):
        client = self.flask_app.test_client()
        if user_id is not None:
            with client.session_transaction() as session:
                session["user_id"] = user_id
        return client

    def _fake_github(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        repo = SimpleNamespace(
            id=101,
            name="demo",
            full_name="octocat/demo",
            description="a demo repository",
            size=42,
            updated_at=now,
            pushed_at=now,
        )
        fake_user = Mock()
        fake_user.get_repos.return_value = [repo]
        fake_github = Mock()
        fake_github.get_user.return_value = fake_user
        return fake_github

    def test_authenticated_oauth_user_syncs_without_pat(self):
        fake_github = self._fake_github()
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="oauth-token"
        ) as token_lookup, patch("app.Github", return_value=fake_github) as github_ctor, patch(
            "app.riser_jobs.enqueue"
        ) as enqueue, patch.object(
            self.state, "flush_scan_cache"
        ):
            response = self._client(7).post("/api/github/scan", json={})

        self.assertEqual(response.status_code, 200)
        token_lookup.assert_called_once_with(7)
        github_ctor.assert_called_once_with("oauth-token")
        # The worker job carries the repo id only; the token is re-resolved from
        # the user's stored OAuth credential when the job runs.
        enqueue.assert_called_once_with(
            7, "repo_analyze", {"repo_id": 101}, "analyze octocat/demo"
        )
        self.assertEqual(response.get_json()["repo_count"], 1)

    def test_saas_sync_without_oauth_token_asks_user_to_sign_in(self):
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value=None
        ), patch("app.Github") as github_ctor:
            response = self._client(7).post("/api/github/scan", json={})

        self.assertEqual(response.status_code, 401)
        self.assertIn("sign in again", response.get_json()["error"])
        github_ctor.assert_not_called()

    def test_local_mode_still_requires_a_pat(self):
        with patch("app.riser_config.IS_SAAS", False):
            response = self._client().post("/api/github/scan", json={})

        self.assertEqual(response.status_code, 400)
        self.assertIn("token is required", response.get_json()["error"])

    def test_frontend_pat_guard_only_runs_in_local_mode(self):
        source = (Path(__file__).resolve().parents[1] / "static/js/app.js").read_text(
            encoding="utf-8"
        )
        start = source.index("async scanRepos(")
        body = source[start:source.index("async uploadChats", start)]
        self.assertIn("if (this.isSaas)", body)
        self.assertIn("sign in with GitHub", body)
        self.assertLess(
            body.index("if (this.isSaas)"),
            body.index("localStorage.getItem('ghToken')"),
        )


class SyncScopeTests(unittest.TestCase):
    def _repo(self, repo_id, private=False):
        return SimpleNamespace(id=repo_id, full_name=f"octo/repo-{repo_id}", private=private)

    def test_missing_scopes_means_all(self):
        from app import SYNC_SCOPES, _normalize_sync_scopes

        self.assertEqual(_normalize_sync_scopes({}), list(SYNC_SCOPES))

    def test_unknown_scopes_are_dropped_and_empty_is_kept_empty(self):
        from app import _normalize_sync_scopes

        self.assertEqual(
            _normalize_sync_scopes({"scopes": ["public", "bogus", "shared"]}),
            ["public", "shared"],
        )
        self.assertEqual(_normalize_sync_scopes({"scopes": []}), [])

    def test_public_and_private_split_owned_repos(self):
        from app import _discover_github_repos

        public = self._repo(1)
        private = self._repo(2, private=True)
        user = Mock()

        def get_repos(**kwargs):
            affiliation = kwargs.get("affiliation")
            return {
                "owner": [public, private],
                "organization_member": [self._repo(3)],
                "collaborator": [self._repo(4), public],
            }[affiliation]

        user.get_repos.side_effect = get_repos

        self.assertEqual([r.id for r in _discover_github_repos(user, ["public"])], [1])
        self.assertEqual([r.id for r in _discover_github_repos(user, ["private"])], [2])
        self.assertEqual(
            [r.id for r in _discover_github_repos(user, ["organizations", "shared"])],
            [3, 4, 1],
        )
        # A collaborator copy of an owned repo is de-duplicated.
        self.assertEqual(
            [r.id for r in _discover_github_repos(user, ["public", "shared"])],
            [1, 4],
        )

    def test_empty_scope_selection_is_rejected(self):
        from app import app as flask_app

        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="oauth-token"
        ), patch("app.Github") as github_ctor:
            client = flask_app.test_client()
            with client.session_transaction() as session:
                session["user_id"] = 7
            response = client.post("/api/github/scan", json={"scopes": []})

        self.assertEqual(response.status_code, 400)
        self.assertIn("scope", response.get_json()["error"].lower())
        github_ctor.assert_not_called()


class AbandonedDaysTests(unittest.TestCase):
    def _repo(self, pushed_days, updated_days, repo_id=101):
        now = datetime.datetime.now(datetime.timezone.utc)
        return SimpleNamespace(
            id=repo_id,
            name="demo",
            full_name="octo/demo",
            description="A demo repo",
            size=10,
            pushed_at=now - datetime.timedelta(days=pushed_days),
            updated_at=now - datetime.timedelta(days=updated_days),
        )

    def test_pushed_at_wins_over_metadata_updated_at(self):
        from app import _abandoned_days

        now = datetime.datetime.now(datetime.timezone.utc)
        repo = {
            "pushed_at": (now - datetime.timedelta(days=2)).isoformat(),
            "last_update": (now - datetime.timedelta(days=30)).isoformat(),
        }
        self.assertIn(_abandoned_days(repo), (1, 2))

    def test_naive_timestamp_is_treated_as_utc(self):
        from app import _abandoned_days

        now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        repo = {"pushed_at": (now - datetime.timedelta(days=3)).isoformat()}
        self.assertEqual(_abandoned_days(repo), 3)

    def test_missing_timestamp_never_falls_back_to_30(self):
        from app import _abandoned_days

        self.assertEqual(_abandoned_days({}), 0)

    def test_build_profiles_uses_pushed_at_and_refreshes_cached_days(self):
        from app import _build_repo_profiles, content_fingerprint

        repo = self._repo(pushed_days=1, updated_days=30)
        fingerprint = content_fingerprint(repo.id, repo.pushed_at, repo.size)
        previous = {
            str(repo.id): {
                "id": repo.id,
                "full_name": repo.full_name,
                "name": repo.name,
                "status": "ready",
                "content_hash": fingerprint,
                "tag_fingerprint": "tag-fp",
                "days_abandoned": 30,
            }
        }

        profiles, dirty = _build_repo_profiles([repo], "tag-fp", previous)

        self.assertEqual(dirty, [])
        self.assertIn(profiles[0]["days_abandoned"], (0, 1))
        self.assertEqual(profiles[0]["pushed_at"], repo.pushed_at.isoformat())


class RepoSummaryFallbackTests(unittest.TestCase):
    def test_unusable_llm_summary_keeps_github_description(self):
        from app import _summary_with_fallback

        summary = _summary_with_fallback(
            "No code extracted.", {"description": "A real GitHub description."}, "octo/demo"
        )
        self.assertEqual(summary, "A real GitHub description.")

    def test_missing_description_uses_clean_name_heuristic(self):
        from app import _summary_with_fallback

        summary = _summary_with_fallback("", {}, "octo/fast-frame")
        self.assertIn("fast frame", summary.lower())
        self.assertNotIn("No code", summary)

    def test_zip_analysis_without_snippets_does_not_overwrite_description(self):
        import zipfile
        from app import RepoAnalyzer, state

        repo_data = {
            "id": 101,
            "full_name": "octo/demo",
            "description": "A real GitHub description.",
            "pushed_at": (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
            ).isoformat(),
            "content_hash": "abc",
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("app.py", "print('hello')\n" * 5)

        analyzer = RepoAnalyzer("token", None, None)
        with patch("app.LLMService.ask", return_value="No code extracted."), patch(
            "app.LayaDecisionService.score", return_value={}
        ), patch.object(RepoAnalyzer, "_finish_repo") as finish:
            analyzer._analyze_zip(repo_data, None, "octo/demo", buffer.getvalue())

        fields = finish.call_args.args[2]
        self.assertEqual(fields["description"], "A real GitHub description.")
        self.assertIn(fields["days_abandoned"], (1, 2))
        self.assertEqual(fields["status"], "ready")


class RepoCardPayloadTests(unittest.TestCase):
    def setUp(self):
        from app import state

        self.state = state
        self._saved = {
            "repos": state.repos,
            "stats": dict(state.stats),
            "scan_log": list(state.scan_log),
            "scan_in_progress": state.scan_in_progress,
        }
        state.repos = []

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(self.state, name, value)

    def test_scan_payload_keeps_name_status_and_description_for_every_card(self):
        from app import _build_repo_profiles, content_fingerprint, scan_status_payload

        now = datetime.datetime.now(datetime.timezone.utc)
        pending = SimpleNamespace(
            id=1, name="pending-repo", full_name="octo/pending-repo",
            description="Pending description", size=10,
            pushed_at=now - datetime.timedelta(days=1),
            updated_at=now - datetime.timedelta(days=20),
        )
        ready = SimpleNamespace(
            id=2, name="ready-repo", full_name="octo/ready-repo",
            description="Ready description", size=20,
            pushed_at=now - datetime.timedelta(days=40),
            updated_at=now - datetime.timedelta(days=40),
        )
        previous = {
            "2": {
                "id": 2,
                "name": "ready-repo",
                "full_name": "octo/ready-repo",
                "status": "ready",
                "content_hash": content_fingerprint(ready.id, ready.pushed_at, ready.size),
                "tag_fingerprint": "tag-fp",
                "description": "Ready description",
            }
        }

        profiles, _ = _build_repo_profiles([pending, ready], "tag-fp", previous)
        self.state.repos = profiles
        payload = scan_status_payload()
        cards = {str(card["id"]): card for card in payload["repos"]}

        self.assertEqual(cards["1"]["status"], "pending")
        self.assertEqual(cards["2"]["status"], "ready")
        for card in cards.values():
            self.assertTrue(card["name"])
            self.assertTrue(card["full_name"])
            self.assertIn(card["status"], ("pending", "analyzing", "ready", "error"))
            self.assertTrue(card["description"])
            self.assertIn("days_abandoned", card)


class FrontendRegressionTests(unittest.TestCase):
    def _source(self):
        return (Path(__file__).resolve().parents[1] / "static/js/app.js").read_text(
            encoding="utf-8"
        )

    def test_render_merges_partial_poll_payload_and_normalizes_status(self):
        source = self._source()
        start = source.index("normalizeRepo(repo)")
        body = source[start:source.index("openLinks(repoId)", start)]
        self.assertIn("const previous = containerId === 'repoContainer'", body)
        self.assertIn("const merged = { ...previous }", body)
        self.assertIn("status.toUpperCase()", body)
        self.assertIn("try {", body)
        self.assertIn("Unable to render repo card", body)

    def test_static_assets_revalidate_after_a_deploy(self):
        from app import app as flask_app

        self.assertEqual(flask_app.config["SEND_FILE_MAX_AGE_DEFAULT"], 0)

    def test_template_cache_busts_static_assets(self):
        template = (
            Path(__file__).resolve().parents[1] / "templates/index.html"
        ).read_text(encoding="utf-8")
        self.assertIn("app.js?v={{ asset_version }}", template)
        self.assertIn("style.css?v={{ asset_version }}", template)
        from app import _asset_version

        self.assertTrue(_asset_version().isdigit())

    def test_sync_scope_modal_hooks_exist(self):
        source = self._source()
        template = (
            Path(__file__).resolve().parents[1] / "templates/index.html"
        ).read_text(encoding="utf-8")
        for scope in ("public", "private", "organizations", "shared"):
            self.assertIn(f'value="{scope}"', template)
        self.assertIn('id="syncScopeAll"', template)
        self.assertIn("openSyncScopeModal", template)
        self.assertIn("openSyncScopeModal()", source)
        self.assertIn("startScopedSync()", source)
        self.assertIn("scopes: selectedScopes", source)
        self.assertIn("localStorage.setItem('syncScopes'", source)


class MarkdownVectorTests(unittest.TestCase):
    def _zip(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("README.md", "# Project\n\nA useful readme.")
            archive.writestr("AGENTS.md", "# Agent rules\n\nAlways test.")
            archive.writestr("docs/ROADMAP.MD", "# Roadmap\n\nPhase one.")
            archive.writestr("node_modules/pkg/README.md", "excluded")
            archive.writestr("vendor/lib.md", "excluded")
            archive.writestr("dist/build.md", "excluded")
            archive.writestr("src/app.py", "print('code')")
        return buffer.getvalue()

    def test_extracts_markdown_and_skips_dependency_folders(self):
        from app import extract_markdown_docs

        docs = extract_markdown_docs(self._zip())
        paths = {doc["file_path"] for doc in docs}
        self.assertIn("AGENTS.md", paths)
        self.assertIn("README.md", paths)
        self.assertIn("docs/ROADMAP.MD", paths)
        self.assertFalse(any("node_modules" in path for path in paths))
        self.assertFalse(any(path.startswith("vendor/") for path in paths))
        self.assertFalse(any(path.startswith("dist/") for path in paths))
        self.assertNotIn("src/app.py", paths)

    def test_is_markdown_path_rejects_non_markdown_and_noise(self):
        from app import _is_markdown_path

        self.assertTrue(_is_markdown_path("AGENTS.md"))
        self.assertTrue(_is_markdown_path("docs/Guide.Md"))
        self.assertFalse(_is_markdown_path("src/app.py"))
        self.assertFalse(_is_markdown_path("node_modules/x/README.md"))
        self.assertFalse(_is_markdown_path(".git/COMMIT_EDITMSG.md"))

    def test_embeddings_are_requested_in_small_batches(self):
        from app import _embed_in_batches

        embedder = Mock()
        embedder.embed.side_effect = lambda texts, background=True: [[0.0] * 1024 for _ in texts]
        result = _embed_in_batches(embedder, ["text"] * 17)
        self.assertEqual(len(result), 17)
        self.assertEqual([len(call.args[0]) for call in embedder.embed.call_args_list], [1] * 17)

    def test_unchanged_commit_skips_embeddings_unless_forced(self):
        from app import RepoAnalyzer

        analyzer = RepoAnalyzer("token", None, None)
        repo_data = {"id": 5, "full_name": "octo/demo", "commit_sha": "abc1234"}
        embedder = Mock()
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.get_current_user", return_value=7
        ), patch("app.riser_store.repo_docs_commit", return_value="abc1234"), patch(
            "app.get_embedding_service", return_value=embedder
        ), patch("app.riser_store.replace_repo_docs") as store_docs:
            count = analyzer.vectorize_markdown(repo_data, self._zip(), force=False)
            self.assertEqual(count, 0)
            embedder.embed.assert_not_called()
            store_docs.assert_not_called()

            embedder.embed.return_value = [[0.1] * 1024 for _ in range(3)]
            count = analyzer.vectorize_markdown(repo_data, self._zip(), force=True)
            self.assertGreater(count, 0)
            self.assertTrue(embedder.embed.called)
            self.assertTrue(store_docs.called)
            self.assertEqual(store_docs.call_args.args[2][0]["embedding"][0], 0.1)


class RepoControlEndpointTests(unittest.TestCase):
    def setUp(self):
        from app import state

        self.state = state
        self._repos = state.repos
        self.repo = {
            "id": 5,
            "name": "demo",
            "full_name": "octo/demo",
            "status": "ready",
            "content_hash": "old-hash",
            "commit_sha": "aaa1111",
            "description": "demo repo",
            "pushed_at": "2026-12-01T00:00:00+00:00",
            "updated_at": "2026-12-01T00:00:00+00:00",
            "tags": {},
        }
        state.repos = [dict(self.repo)]

    def tearDown(self):
        self.state.repos = self._repos

    def _client(self):
        from app import app as flask_app

        client = flask_app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = 7
        return client

    def _snapshot(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        github_repo = SimpleNamespace(
            full_name="octo/demo",
            name="demo",
            pushed_at=now,
            size=42,
            updated_at=now,
        )
        return github_repo, "bbb2222"

    def test_resync_changed_repo_queues_analysis(self):
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="token"
        ), patch("app._github_repo_snapshot", return_value=self._snapshot()), patch(
            "app.riser_jobs.enqueue", return_value=17
        ) as enqueue, patch.object(self.state, "flush_scan_cache"):
            response = self._client().post("/api/repos/5/resync")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["changed"])
        self.assertEqual(body["job"], "repo_analyze")
        self.assertEqual(enqueue.call_args.args[1], "repo_analyze")
        self.assertTrue(enqueue.call_args.args[2]["force_docs"])

    def test_resync_unchanged_repo_refreshes_docs_only(self):
        from app import content_fingerprint

        now = datetime.datetime.now(datetime.timezone.utc)
        snapshot = self._snapshot()
        snapshot[0].pushed_at = now
        self.state.repos[0]["content_hash"] = content_fingerprint(5, now, 42)
        self.state.repos[0]["commit_sha"] = "bbb2222"
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="token"
        ), patch("app._github_repo_snapshot", return_value=snapshot), patch(
            "app.riser_jobs.enqueue", return_value=18
        ) as enqueue, patch.object(self.state, "flush_scan_cache"):
            response = self._client().post("/api/repos/5/resync")

        body = response.get_json()
        self.assertFalse(body["changed"])
        self.assertEqual(body["job"], "repo_docs")
        self.assertEqual(enqueue.call_args.args[1], "repo_docs")

    def test_reanalyze_forces_analysis_job(self):
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="token"
        ), patch("app.riser_jobs.enqueue", return_value=19) as enqueue, patch.object(
            self.state, "flush_scan_cache"
        ):
            response = self._client().post("/api/repos/5/reanalyze")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["job"], "repo_analyze")
        self.assertEqual(enqueue.call_args.args[1], "repo_analyze")
        self.assertEqual(enqueue.call_args.args[2], {"repo_id": 5})

    def test_worker_defers_markdown_vectors_to_a_docs_job(self):
        import app as app_module

        self.state.repos[0]["commit_sha"] = "bbb2222"
        job = {"id": 33, "user_id": 7, "payload": {"repo_id": 5, "force_docs": False}}
        with patch("app.riser_config.IS_SAAS", True), patch(
            "app.riser_auth.get_user_access_token", return_value="token"
        ), patch.object(app_module.RepoAnalyzer, "analyze") as analyze, patch(
            "app.riser_store.repo_docs_commit", return_value=None
        ), patch("app.riser_jobs.enqueue", return_value=34) as enqueue, patch.object(
            self.state, "flush_scan_cache"
        ), patch("app.riser_jobs.update_progress"):
            app_module._saas_repo_analyze(job)

        self.assertTrue(analyze.call_args.kwargs["defer_docs"])
        self.assertEqual(enqueue.call_args.args[1], "repo_docs")
        self.assertEqual(enqueue.call_args.args[2]["commit_sha"], "bbb2222")


class ForceReanalyzeTests(unittest.TestCase):
    def test_global_force_flag_bypasses_the_cache(self):
        from app import app as flask_app, state

        saved = state.repos
        state.repos = []
        fake_user = Mock()
        fake_user.get_repos.return_value = []
        fake_github = Mock()
        fake_github.get_user.return_value = fake_user
        try:
            with patch("app.riser_config.IS_SAAS", True), patch(
                "app.riser_auth.get_user_access_token", return_value="token"
            ), patch("app.Github", return_value=fake_github), patch(
                "app._build_repo_profiles", return_value=([], [])
            ) as build, patch.object(state, "flush_scan_cache"):
                client = flask_app.test_client()
                with client.session_transaction() as session:
                    session["user_id"] = 7
                response = client.post(
                    "/api/github/scan",
                    json={"scopes": ["public"], "force_reanalyze": True},
                )
        finally:
            state.repos = saved

        self.assertEqual(response.status_code, 200)
        self.assertTrue(build.call_args.kwargs["force_reanalyze"])

    def test_build_profiles_marks_cached_ready_repo_dirty_when_forced(self):
        from app import _build_repo_profiles, content_fingerprint

        now = datetime.datetime.now(datetime.timezone.utc)
        repo = SimpleNamespace(
            id=8, name="demo", full_name="octo/demo", description="demo",
            size=10, pushed_at=now, updated_at=now,
        )
        fingerprint = content_fingerprint(8, now, 10)
        previous = {
            "8": {
                "id": 8, "name": "demo", "full_name": "octo/demo", "status": "ready",
                "content_hash": fingerprint, "tag_fingerprint": "tag-fp",
            }
        }

        cached, dirty_cached = _build_repo_profiles([repo], "tag-fp", previous)
        self.assertFalse(dirty_cached)
        self.assertTrue(cached[0]["cache_hit"])

        forced, dirty_forced = _build_repo_profiles(
            [repo], "tag-fp", previous, force_reanalyze=True
        )
        self.assertEqual(len(dirty_forced), 1)
        self.assertFalse(forced[0]["cache_hit"])
        self.assertEqual(forced[0]["status"], "pending")


class AnalysisMetadataTests(unittest.TestCase):
    def test_zip_analysis_records_model_commit_and_timestamp(self):
        from app import RepoAnalyzer

        repo_data = {
            "id": 11,
            "full_name": "octo/demo",
            "description": "A demo repo.",
            "pushed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "content_hash": "abc",
            "commit_sha": "deadbee",
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("app.py", "print('hello')\n" * 5)

        with patch("app.LLMService.ask", return_value="DONE"), patch(
            "app.LayaDecisionService.score", return_value={}
        ), patch("app._analysis_model_label", return_value="ollama/test-model"), patch.object(
            RepoAnalyzer, "_finish_repo"
        ) as finish:
            RepoAnalyzer("token", None, None)._analyze_zip(
                repo_data, None, "octo/demo", buffer.getvalue()
            )

        fields = finish.call_args.args[2]
        self.assertEqual(fields["analyzed_model"], "ollama/test-model")
        self.assertEqual(fields["commit_sha"], "deadbee")
        self.assertIn("analyzed_at", fields)


class DashboardFrontendTests(unittest.TestCase):
    def setUp(self):
        self.source = (Path(__file__).resolve().parents[1] / "static/js/app.js").read_text(
            encoding="utf-8"
        )
        self.template = (
            Path(__file__).resolve().parents[1] / "templates/index.html"
        ).read_text(encoding="utf-8")
        self.css = (Path(__file__).resolve().parents[1] / "static/css/style.css").read_text(
            encoding="utf-8"
        )

    def test_initial_load_hydrates_cache_then_polls(self):
        start = self.source.index("init()")
        body = self.source[start:self.source.index("async bootstrap", start)]
        self.assertIn("this.setLoading(true)", body)
        self.assertIn("this.hydrateSnapshot()", body)
        self.assertIn("this.pollData()", body)
        self.assertIn("this.bootstrap().then", body)

    def test_snapshot_is_scoped_and_cleared_on_sign_out(self):
        self.assertIn("riser:dashboard:v1:", self.source)
        self.assertIn("saveSnapshot(stats", self.source)
        self.assertIn("clearSnapshot()", self.source)
        signout = self.source[self.source.index("signOut()"):]
        self.assertIn("this.clearSnapshot()", signout[:300])

    def test_card_footer_and_repo_actions_exist(self):
        self.assertIn("card-footer", self.source)
        self.assertIn("card-icon-actions", self.source)
        self.assertIn("resyncRepo(id)", self.source)
        self.assertIn("reanalyzeRepo(id)", self.source)
        self.assertIn("action === 'resync'", self.source)
        self.assertIn("/${encodeURIComponent(id)}/${action}`", self.source)
        self.assertIn("display: flex", self.css)
        self.assertIn("flex-direction: column", self.css)
        self.assertIn("-webkit-line-clamp: 3", self.css)
        self.assertIn("margin-top: auto", self.css)

    def test_force_reanalyze_and_scope_layout_hooks(self):
        self.assertIn('id="syncForceReanalyze"', self.template)
        self.assertIn("force_reanalyze", self.source)
        self.assertIn("scope-list", self.template)
        self.assertIn("align-items: flex-start", self.css)

    def test_dark_scrollbars_are_styled(self):
        self.assertIn("::-webkit-scrollbar-thumb", self.css)
        self.assertIn("scrollbar-color", self.css)
        self.assertIn("scrollbar-width", self.css)

    def test_repo_doc_search_badge_is_rendered(self):
        self.assertIn("results.repo_docs", self.source)
        self.assertIn("Repo Doc", self.source)


if __name__ == "__main__":
    unittest.main()
