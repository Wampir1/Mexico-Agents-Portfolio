"""Offline logout/login reset contracts, including stale in-flight requests."""
import copy
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.security import token_hash
from tests.test_generation_api import api, CARD, GENERATION_ID, MemoryDatabase, Result


class LogoutDatabase(MemoryDatabase):
    def __init__(self):
        super().__init__()
        self.sessions = {token_hash("offline-session-token"): {"token_hash": token_hash("offline-session-token"),
                                                            "csrf_token": "offline-csrf", "credential_version": ""}}
        self.workspace["results"] = {"en": {"html": "<h1>Saved EN</h1>", "technical": False},
                                     "sp": {"html": "<h1>Saved SP</h1>", "technical": False}}
        self.history = [copy.deepcopy(self.report), copy.deepcopy(self.generation)]

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        if normalized.startswith(("SELECT * FROM sessions", "SELECT csrf_token FROM sessions", "SELECT credential_version FROM sessions")):
            self.queries.append((normalized, params))
            return Result(self.sessions.get(params[0]))
        if normalized.startswith("UPDATE jobs SET status='failed'"):
            self.queries.append((normalized, params))
            if self.latest["status"] in ("queued", "running"):
                self.latest.update(status="failed", lease_until=None, error="Обработка отменена при выходе из кабинета.")
            self.active = None
            return Result(None)
        if normalized.startswith("UPDATE workspace SET cards='[]',selected_id=NULL"):
            self.queries.append((normalized, params))
            self.workspace.update(cards=[], selected_id=None, results={}, search_job_id=None, current_job_id=None)
            return Result(None)
        if normalized.startswith("DELETE FROM sessions"):
            self.queries.append((normalized, params))
            self.sessions.pop(params[0], None)
            return Result(None)
        if normalized.startswith("INSERT INTO sessions"):
            self.queries.append((normalized, params))
            self.sessions[params[0]] = {"token_hash": params[0], "csrf_token": params[1], "credential_version": params[-1] if len(params) > 2 else ""}
            return Result(None)
        if normalized.startswith("SELECT count(*) AS n FROM login_attempts"):
            self.queries.append((normalized, params))
            return Result({"n": 0})
        if normalized.startswith("DELETE FROM login_attempts"):
            self.queries.append((normalized, params))
            return Result(None)
        if normalized.startswith("SELECT jobs.* FROM jobs JOIN workspace"):
            self.queries.append((normalized, params))
            return Result(self.latest if params[0] == self.workspace["current_job_id"] else None)
        return super().execute(sql, params)


class LogoutTests(unittest.TestCase):
    def setUp(self):
        self.database = LogoutDatabase()
        self.connection = patch("backend.main.connect", side_effect=lambda: self.database)
        self.connection.start()
        self.addCleanup(self.connection.stop)
        previous = dict(api.app.dependency_overrides)
        api.app.dependency_overrides.clear()
        self.addCleanup(lambda: api.app.dependency_overrides.update(previous))
        self.client = TestClient(api.app, base_url="https://testserver")
        self.client.cookies.set(api.COOKIE, "offline-session-token", path=api.BASE)
        self.addCleanup(self.client.close)
        self.headers = {"origin": api.ORIGIN, "x-csrf-token": "offline-csrf"}

    def logout(self):
        response = self.client.post(api.BASE + "/api/logout", headers=self.headers)
        self.assertEqual(200, response.status_code, response.text)
        self.assertIn("Max-Age=0", response.headers["set-cookie"])
        return response

    def login(self):
        with patch("backend.main.password_matches", return_value=True), \
                patch("backend.main.secrets.token_urlsafe", side_effect=["new-offline-token", "new-csrf"]):
            response = self.client.post(api.BASE + "/api/login", json={"login": api.LOGIN, "password": "offline"},
                                        headers={"origin": api.ORIGIN})
        self.assertEqual(200, response.status_code, response.text)

    def test_reload_preserves_current_articles_and_reports_until_explicit_logout(self):
        for _ in range(2):
            response = self.client.get(api.BASE + "/api/state")
            self.assertEqual(200, response.status_code)
            state = response.json()
            self.assertEqual(CARD["id"], state["workspace"]["selected_id"])
            self.assertEqual({"en", "sp"}, set(state["workspace"]["results"]))
            self.assertIsNotNone(state["job"])
            self.assertIsNotNone(state["search_report"])
            self.assertIsNotNone(state["generation_report"])

    def test_logout_then_login_returns_empty_fields_and_hides_retained_history(self):
        original_history = copy.deepcopy(self.database.history)
        self.logout()
        self.assertEqual(401, self.client.get(api.BASE + "/api/state").status_code)
        self.login()
        state = self.client.get(api.BASE + "/api/state").json()
        self.assertEqual([], state["workspace"]["cards"])
        self.assertEqual({}, state["workspace"]["results"])
        self.assertIsNone(state["workspace"]["selected_id"])
        self.assertIsNone(state["workspace"]["search_job_id"])
        self.assertIsNone(state["workspace"]["current_job_id"])
        for key in ("job", "search_report", "generation_report"):
            self.assertIsNone(state[key])
        self.assertEqual(404, self.client.get(api.BASE + f"/api/jobs/{GENERATION_ID}").status_code)
        self.assertEqual(original_history, self.database.history)
        self.assertEqual("succeeded", self.database.latest["status"])
        self.assertFalse(any(sql.startswith("DELETE FROM " + table) for sql, _ in self.database.queries
                             for table in ("jobs", "search_runs", "generation_runs")))

    def test_queued_and_running_jobs_are_cancelled_before_workspace_is_cleared(self):
        for status in ("queued", "running"):
            with self.subTest(status=status):
                self.database = LogoutDatabase()
                self.client.cookies.set(api.COOKIE, "offline-session-token", path=api.BASE)
                self.database.latest.update(status=status, lease_until="future")
                self.database.active = {"id": GENERATION_ID}
                self.logout()
                self.assertEqual("failed", self.database.latest["status"])
                self.assertIsNone(self.database.latest["lease_until"])
                self.assertIsNone(self.database.active)
                writes = [sql for sql, _ in self.database.queries if sql.startswith("UPDATE")]
                self.assertTrue(writes[0].startswith("UPDATE jobs"))
                self.assertTrue(writes[1].startswith("UPDATE workspace"))

    def test_requests_authenticated_before_logout_cannot_enqueue_after_mutation_lock(self):
        stale = next(iter(self.database.sessions.values())).copy()
        self.logout()
        for kind, card in (("search", None), ("generate", CARD["id"])):
            with self.subTest(kind=kind):
                self.database.queries.clear()
                with self.assertRaises(HTTPException) as rejected:
                    api.enqueue(kind, stale, card)
                self.assertEqual(401, rejected.exception.status_code)
                self.assertTrue(self.database.queries[0][0].startswith("SELECT pg_advisory_xact_lock"))
                self.assertFalse(any(sql.startswith(("INSERT", "UPDATE")) for sql, _ in self.database.queries))


if __name__ == "__main__":
    unittest.main()
