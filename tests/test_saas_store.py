"""PostgreSQL-backed store tests (multi-tenant isolation, search, encryption).

Skipped unless ``APP_MODE=saas`` and ``DATABASE_URL`` point at a live pgvector
database (run separately from the local-mode suite).
"""
import os
import unittest

APP_MODE = os.environ.get("APP_MODE", "local")
DATABASE_URL = os.environ.get("DATABASE_URL", "")

needs_db = unittest.skipUnless(
    APP_MODE == "saas" and DATABASE_URL,
    "requires APP_MODE=saas and DATABASE_URL",
)


@needs_db
class SaaSStoreIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from riser import pg

        pg.ensure_schema()
        for table in (
            "chat_chunks", "repo_chat_links", "tag_assignments", "chats",
            "repos", "tags", "job_queue", "users",
        ):
            pg.execute(f"DELETE FROM {table}")
        for uid, login in ((1, "alice"), (2, "bob")):
            pg.execute(
                "INSERT INTO users (id, github_id, login) VALUES (%s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (uid, uid, login),
            )

    def _repo(self, repo_id, full_name):
        return {
            "id": repo_id,
            "full_name": full_name,
            "name": full_name,
            "description": "a repo",
            "status": "ready",
            "tags": {"backend": 0.9},
            "linked_chats": [],
            "rejected_chat_fingerprints": [],
        }

    def _chat(self, chat_id, title, text):
        return {
            "id": chat_id,
            "source": "ChatGPT",
            "title": title,
            "summary": "summary",
            "language": "en",
            "closure_reason": "SOLVED",
            "created_on": "2025-01-01",
            "text": text,
            "messages": [{"role": "user", "text": text}],
            "tags": {},
            "is_mixed": False,
            "shift_points": [],
            "source_file": "export.json",
            "media": [],
        }

    def test_repos_are_isolated_per_user(self):
        from riser import store

        store.upsert_repos(1, [self._repo(101, "alice/repo-a")])
        store.upsert_repos(2, [self._repo(202, "bob/repo-b")])

        alice = store.load_repos(1)
        bob = store.load_repos(2)
        self.assertEqual([r["id"] for r in alice], [101])
        self.assertEqual([r["id"] for r in bob], [202])
        self.assertNotIn(101, [r["id"] for r in bob])
        self.assertNotIn(202, [r["id"] for r in alice])

    def test_chats_are_isolated_per_user(self):
        from riser import store

        store.upsert_chat(1, self._chat("c1", "alice chat", "alice body"))
        store.upsert_chat(2, self._chat("c2", "bob chat", "bob body"))

        self.assertEqual([c["id"] for c in store.list_chats(1)], ["c1"])
        self.assertEqual([c["id"] for c in store.list_chats(2)], ["c2"])

    def test_tags_and_assignments_are_isolated(self):
        from riser import store

        store.upsert_tag(1, {"id": "t1", "name": "healthcare", "notes": "health domain"})
        store.upsert_tag(2, {"id": "t2", "name": "economics", "notes": "money"})
        self.assertEqual([t["id"] for t in store.list_tags(1)], ["t1"])
        self.assertEqual([t["id"] for t in store.list_tags(2)], ["t2"])

        store.set_assignments(1, {"repos": {"101": ["t1"]}})
        store.set_assignments(2, {"repos": {"202": ["t2"]}})
        self.assertEqual(store.get_assignments(1)["repos"]["101"], ["t1"])
        self.assertNotIn("202", store.get_assignments(1)["repos"])

    def test_keyword_search_is_scoped(self):
        from riser import store

        store.upsert_chat(1, self._chat("c1", "recept app", "beszéltem recept applikációról"))
        store.upsert_chat(2, self._chat("c2", "recept app", "beszéltem recept applikációról"))

        results = store.search_chats(1, "recept", limit=10)
        self.assertEqual([r["id"] for r in results], ["c1"])

    def test_semantic_search_returns_ranked_chats(self):
        from riser import store

        store.upsert_chat(1, self._chat("c1", "recept app", "recept applikáció terv"))
        store.replace_chunks(
            1, "c1",
            [{"text": "recept app", "embedding": [1.0] + [0.0] * 1023}],
        )
        store.upsert_chat(1, self._chat("c2", "unrelated", "nothing to do with food"))

        query_vec = [1.0] + [0.0] * 1023
        results = store.search_chats(1, "recept", limit=10, vector=query_vec)
        self.assertEqual(results[0]["id"], "c1")
        self.assertEqual(results[0]["match"], "semantic")

    def test_delete_source_removes_chunks_and_links(self):
        from riser import store

        store.upsert_chat(1, self._chat("c1", "t", "body"))
        store.replace_chunks(1, "c1", [{"text": "body", "embedding": [1.0] + [0.0] * 1023}])
        store.delete_chats_by_source(1, "export.json")
        self.assertEqual(store.list_chats(1), [])
        self.assertEqual(store.list_chunks(1, "c1"), [])


if __name__ == "__main__":
    unittest.main()
