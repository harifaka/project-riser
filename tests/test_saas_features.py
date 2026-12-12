"""DB-independent tests for the SaaS features: chunking, MIXED detection,
embedding routing (primary -> fallback), provider switching and chunked upload.
"""
import datetime
import io
import unittest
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
        start = source.index("async scanRepos()")
        body = source[start:source.index("async uploadChats", start)]
        self.assertIn("if (this.isSaas)", body)
        self.assertIn("sign in with GitHub", body)
        self.assertLess(
            body.index("if (this.isSaas)"),
            body.index("localStorage.getItem('ghToken')"),
        )


if __name__ == "__main__":
    unittest.main()
