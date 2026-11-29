"""Offline generation HTTP contracts; no app startup, secrets or real database."""
import copy
import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient


# Only the mandatory import-time password file is replaced. StaticFiles gets a
# real empty directory; lifespan is never entered by these endpoint tests.
with tempfile.TemporaryDirectory() as frontend:
    (Path(frontend) / "assets").mkdir()
    with patch.dict(os.environ, {"FRONTEND_DIST": frontend}), \
            patch.object(Path, "read_text", return_value="offline-unused-password-hash"):
        api = importlib.import_module("backend.main")


SEARCH_ID = UUID("00000000-0000-0000-0000-000000000001")
GENERATION_ID = UUID("00000000-0000-0000-0000-000000000002")
CARD = {"id": "read-original", "url": "https://publisher.example/original",
        "title": "Краткая карточка", "bullets": ["Краткое резюме"], "technical": False}
SOURCE = {"id": CARD["id"], "url": CARD["url"], "title": "Full original title",
          "text": "Full original content, deliberately absent from the card."}


class Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return copy.deepcopy(self.row)


class MemoryDatabase:
    def __init__(self):
        self.queries = []
        self.workspace = {"id": 1, "cards": [copy.deepcopy(CARD)], "selected_id": CARD["id"],
                          "results": {}, "search_job_id": SEARCH_ID, "current_job_id": GENERATION_ID}
        self.active = None
        self.report = {"job_id": SEARCH_ID, "started_at": "2026-10-14T10:00:00+00:00",
                       "window_start": "2026-10-14T02:00:00+00:00",
                       "audit": {"articles": [copy.deepcopy(SOURCE)], "originals": [SOURCE],
                                 "feeds": [{"status": "ok"}], "skipped": []},
                       "selection": {"cards": [copy.deepcopy(CARD)], "explanation": ""}}
        self.latest = {"id": GENERATION_ID, "kind": "generate", "status": "succeeded",
                       "payload": {"technical": False, "search_job_id": str(SEARCH_ID)}}
        self.generation = {"job_id": GENERATION_ID, "search_job_id": SEARCH_ID,
                           "source_id": CARD["id"], "source_url": CARD["url"],
                           "metadata": {"model": "gpt-6.2-sol", "attempts": []}}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.queries.append((sql, params))
        if sql.startswith("SELECT * FROM workspace"):
            return Result(self.workspace)
        if sql.startswith("SELECT csrf_token FROM sessions"):
            return Result({"csrf_token": "offline-csrf"})
        if sql.startswith("SELECT id FROM jobs WHERE status"):
            return Result(self.active)
        if sql.startswith("SELECT audit,selection FROM search_runs"):
            return Result(self.report)
        if sql.startswith("SELECT * FROM jobs WHERE id="):
            return Result(self.latest if params[0] == self.workspace["current_job_id"] and params[0] is not None else None)
        if sql.startswith("SELECT job_id,started_at,window_start,audit,selection FROM search_runs"):
            return Result(self.report if params[0] == SEARCH_ID else None)
        if sql.startswith("SELECT job_id,search_job_id,source_id,source_url,metadata FROM generation_runs"):
            return Result(self.generation)
        if sql.startswith(("SET TRANSACTION", "SELECT pg_advisory_xact_lock", "INSERT INTO jobs", "UPDATE workspace")):
            return Result(None)
        raise AssertionError(f"Unexpected database operation: {sql}")


class GenerationApiTests(unittest.TestCase):
    def setUp(self):
        self.database = MemoryDatabase()
        self.connect = patch("backend.main.connect", side_effect=lambda: self.database)
        self.connect.start()
        self.addCleanup(self.connect.stop)
        previous = dict(api.app.dependency_overrides)
        api.app.dependency_overrides[api.session] = lambda: {"token_hash": "offline-token-hash", "csrf_token": "offline-csrf"}
        self.addCleanup(lambda: (api.app.dependency_overrides.clear(), api.app.dependency_overrides.update(previous)))
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)

    def select(self):
        return self.client.post(api.BASE + "/api/select", json={"card_id": CARD["id"]},
                                headers={"origin": api.ORIGIN})

    def test_public_config_omits_brand_but_authenticated_state_includes_it(self):
        config = self.client.get(api.BASE + "/config.js")
        self.assertEqual(200, config.status_code)
        public = json.loads(config.text.split("=", 1)[1].rstrip("; \n"))
        self.assertNotIn("brand", public)
        self.assertNotIn("DemoDesk", config.text)
        state = self.client.get(api.BASE + "/api/state")
        self.assertEqual(200, state.status_code)
        self.assertEqual("DemoDesk", state.json()["brand"])

    def test_enqueue_returns_202_with_saved_source_reference_and_no_full_article_payload(self):
        response = self.select()
        self.assertEqual(202, response.status_code, response.text)
        self.assertEqual("queued", response.json()["status"])
        UUID(response.json()["job_id"])
        sql, params = next((sql, params) for sql, params in self.database.queries if sql.startswith("INSERT INTO jobs"))
        self.assertEqual("generate", params[1])
        payload = params[2].obj
        self.assertEqual({"card_id": CARD["id"], "technical": False, "search_job_id": str(SEARCH_ID)}, payload)
        source_lookup = next(params for sql, params in self.database.queries if sql.startswith("SELECT audit,selection"))
        self.assertEqual((SEARCH_ID,), source_lookup)
        updates = [sql for sql, _ in self.database.queries if sql.startswith("UPDATE workspace")]
        self.assertEqual(1, len(updates))
        self.assertIn("selected_id=", updates[0])
        self.assertNotIn("cards=", updates[0])

    def test_active_job_returns_409_without_new_job_or_workspace_changes(self):
        for status in ("queued", "running"):
            with self.subTest(status=status):
                self.database.queries.clear()
                self.database.active = {"id": GENERATION_ID, "status": status}
                response = self.select()
                self.assertEqual(409, response.status_code)
                self.assertEqual(str(GENERATION_ID), response.json()["detail"]["job_id"])
                self.assertFalse(any(sql.startswith(("INSERT", "UPDATE")) for sql, _ in self.database.queries))

    def test_missing_or_mismatched_original_returns_400_without_writes(self):
        for condition in ("no_report", "no_article", "empty_text", "wrong_url", "not_selected", "stale_card"):
            with self.subTest(condition=condition):
                self.database = MemoryDatabase()
                if condition == "no_report":
                    self.database.report = None
                elif condition == "no_article":
                    self.database.report["audit"]["articles"] = []
                elif condition == "empty_text":
                    self.database.report["audit"]["articles"][0]["text"] = "  "
                elif condition == "wrong_url":
                    self.database.report["audit"]["articles"][0]["url"] = "https://publisher.example/other"
                elif condition == "not_selected":
                    self.database.report["selection"]["cards"] = []
                else:
                    self.database.workspace["cards"] = []
                response = self.select()
                self.assertEqual(400, response.status_code, response.text)
                self.assertFalse(any(sql.startswith(("INSERT", "UPDATE")) for sql, _ in self.database.queries))

    def test_latest_generation_keeps_original_search_report_without_exposing_source_text(self):
        response = self.client.get(api.BASE + "/api/state")
        self.assertEqual(200, response.status_code, response.text)
        state = response.json()
        self.assertEqual("generate", state["job"]["kind"])
        self.assertEqual(str(SEARCH_ID), state["search_report"]["job_id"])
        self.assertEqual(1, state["search_report"]["read_count"])
        self.assertNotIn("audit", state["search_report"])
        self.assertNotIn(SOURCE["text"], response.text)
        self.assertEqual(str(SEARCH_ID), state["generation_report"]["search_job_id"])
        self.assertEqual(CARD["url"], state["generation_report"]["source_url"])
        query = next(params for sql, params in self.database.queries if sql.startswith("SELECT job_id,started_at"))
        self.assertEqual((SEARCH_ID,), query)


if __name__ == "__main__":
    unittest.main()
