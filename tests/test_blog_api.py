"""Isolated API/session/lease contracts with in-memory fake connections."""
import copy
import unittest
from unittest.mock import MagicMock, patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.blog import BASE, SCHEMA_SQL, initialize_blog, install_blog_routes
from backend import blog_worker


class Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return copy.deepcopy(self.row)


class Database:
    def __init__(self):
        self.jobs = []
        self.queries = []
        self.session_live = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.queries.append((sql, params))
        if sql.startswith("SELECT id,status,phase,error,title,html,text,created_at"):
            rows = [j for j in self.jobs if j["session_hash"] == params[0]]
            row = copy.deepcopy(rows[-1]) if rows else None
            if row:
                row.pop("session_hash")
            return Result(row)
        if sql.startswith("SELECT id FROM blog_jobs WHERE session_hash"):
            return Result(next((j for j in self.jobs if j["session_hash"] == params[0]
                                and j["status"] in ("queued", "running")), None))
        if sql.startswith("INSERT INTO blog_jobs"):
            self.jobs.append(dict(id=params[0], session_hash=params[1], title=params[2], status="queued",
                                  phase="В очереди", error=None, html="", text="", created_at="2026-10-15T10:00:00Z"))
            return Result(None)
        if sql.startswith("DELETE FROM blog_jobs"):
            self.jobs = [j for j in self.jobs if j["session_hash"] != params[0]]
            return Result(None)
        raise AssertionError(sql)


class BlogApiTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.auth = {"token_hash": "session-a", "csrf_token": "csrf-a"}

        def session(request: Request):
            if request.headers.get("authorization") != "offline-auth":
                raise HTTPException(401, "Войдите в кабинет")
            if request.method != "GET" and request.headers.get("x-csrf-token") != self.auth["csrf_token"]:
                raise HTTPException(403, "CSRF")
            return self.auth

        def authorize(db, auth):
            if not db.session_live:
                raise HTTPException(401, "Отозванная сессия")

        app = FastAPI()
        install_blog_routes(app, session, authorize)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        p = patch("backend.blog.connect", return_value=self.db)
        p.start()
        self.addCleanup(p.stop)
        self.headers = {"authorization": "offline-auth", "x-csrf-token": "csrf-a"}

    def generate(self, title="Тема"):
        return self.client.post(BASE + "/generate", json={"title": title}, headers=self.headers)

    def test_authentication_and_csrf_required(self):
        self.assertEqual(401, self.client.get(BASE + "/state").status_code)
        self.assertEqual(401, self.client.post(BASE + "/generate", json={"title": "Тема"}).status_code)
        self.assertEqual(403, self.client.post(BASE + "/generate", json={"title": "Тема"},
                                              headers={"authorization": "offline-auth"}).status_code)
        self.assertEqual([], self.db.jobs)

    def test_private_document_redirects_before_returning_generator_html(self):
        response = self.client.get('/blog/', follow_redirects=False)
        self.assertEqual(303, response.status_code)
        self.assertEqual('/blog/login', response.headers['location'])
        self.assertNotIn('article-title', response.text)
        login = self.client.get('/blog/login')
        self.assertEqual(200, login.status_code)
        self.assertIn('login-form', login.text)
        self.assertNotIn('article-title', login.text)
        private = self.client.get('/blog/', headers=self.headers)
        self.assertEqual(200, private.status_code)
        self.assertIn('article-title', private.text)
        self.assertIn('account-form', private.text)

    def test_document_aliases_and_private_source_are_not_public(self):
        response = self.client.get('/blog/index.html', follow_redirects=False)
        self.assertEqual(308, response.status_code)
        self.assertEqual('/blog/', response.headers['location'])
        self.assertEqual(404, self.client.get('/private/blog/index.html').status_code)
        response = self.client.get('/blog/login', headers=self.headers, follow_redirects=False)
        self.assertEqual(303, response.status_code)
        self.assertEqual('/blog/', response.headers['location'])

    def test_generate_state_reload_and_duplicate_prevention(self):
        response = self.generate("  Тема  ")
        self.assertEqual(202, response.status_code)
        state = self.client.get(BASE + "/state", headers=self.headers).json()
        self.assertEqual("Тема", state["job"]["title"])
        self.assertEqual(response.json()["job_id"], state["job"]["id"])
        self.assertEqual("csrf-a", state["csrf_token"])
        self.assertNotIn("session_hash", state["job"])
        self.assertEqual(state, self.client.get(BASE + "/state", headers=self.headers).json())
        self.assertEqual(409, self.generate().status_code)
        self.assertEqual(1, len(self.db.jobs))

    def test_title_validation_and_no_write(self):
        for title in ("", " \n ", "x" * 301):
            self.assertEqual(422, self.generate(title).status_code)
        self.assertEqual([], self.db.jobs)

    def test_session_scope_and_reset_preserve_other_session(self):
        self.generate("Первый")
        self.auth["token_hash"] = "session-b"
        self.assertIsNone(self.client.get(BASE + "/state", headers=self.headers).json()["job"])
        self.generate("Второй")
        self.assertEqual("Второй", self.client.get(BASE + "/state", headers=self.headers).json()["job"]["title"])
        self.assertEqual(200, self.client.post(BASE + "/reset", headers=self.headers).status_code)
        self.assertIsNone(self.client.get(BASE + "/state", headers=self.headers).json()["job"])
        self.auth["token_hash"] = "session-a"
        self.assertEqual("Первый", self.client.get(BASE + "/state", headers=self.headers).json()["job"]["title"])
        self.assertTrue(all("workspace" not in sql and "search_runs" not in sql for sql, _ in self.db.queries))

    def test_stale_authenticated_mutation_cannot_enqueue_or_reset(self):
        self.generate()
        self.db.session_live = False
        self.assertEqual(401, self.generate().status_code)
        self.assertEqual(401, self.client.post(BASE + "/reset", headers=self.headers).status_code)
        self.assertEqual(1, len(self.db.jobs))

    def test_blog_schema_only_and_logout_cascade(self):
        self.assertIn("REFERENCES blog_sessions(token_hash) ON DELETE CASCADE", SCHEMA_SQL)
        self.assertNotIn("workspace", SCHEMA_SQL)
        db = MagicMock()
        with patch("backend.blog.connect", return_value=db):
            initialize_blog()
        self.assertEqual(SCHEMA_SQL, db.__enter__.return_value.execute.call_args_list[-1].args[0])


class BlogLeaseTests(unittest.TestCase):
    def test_lease_and_session_rechecked_after_row_lock(self):
        db = MagicMock()
        db.execute.side_effect = [Result({"id": "job"}), Result({"status": "running", "valid": False, "session_valid": True})]
        self.assertFalse(blog_worker.lock_active(db, "job"))
        self.assertIn("FOR UPDATE", db.execute.call_args_list[0].args[0])
        self.assertIn("clock_timestamp()", db.execute.call_args_list[1].args[0])
        self.assertIn("sessions", db.execute.call_args_list[1].args[0])

    def test_missing_or_expired_session_cannot_commit(self):
        for row in (None, {"status": "running", "valid": True, "session_valid": False},
                    {"status": "failed", "valid": True, "session_valid": True}):
            db = MagicMock()
            db.__enter__.return_value = db
            db.execute.side_effect = [Result({"id": "job"}), Result(row)]
            with patch("backend.blog_worker.connect", return_value=db):
                self.assertFalse(blog_worker.finish("job", result={"html": "x", "text": "x", "metadata": {}}))
            self.assertEqual(2, db.execute.call_count)

    def test_reset_deleted_job_prevents_any_write(self):
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.return_value = Result(None)
        with patch("backend.blog_worker.connect", return_value=db):
            self.assertFalse(blog_worker.progress("deleted-job"))
            self.assertFalse(blog_worker.finish("deleted-job", error="safe"))
        self.assertTrue(all(not call.args[0].lstrip().startswith("UPDATE") for call in db.execute.call_args_list))

    def test_finish_checks_session_and_lease_in_final_write(self):
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.side_effect = [Result({"id": "job"}),
                                 Result({"status": "running", "valid": True, "session_valid": True}),
                                 Result({"lease_until": "original-lease"}), Result(None)]
        with patch("backend.blog_worker.connect", return_value=db):
            self.assertFalse(blog_worker.finish("job", error="safe"))
        final = db.execute.call_args.args[0]
        self.assertIn("lease_until>clock_timestamp()", final)
        self.assertIn("expires_at>clock_timestamp()", final)

    def test_lease_expires_during_write_rolls_back_result(self):
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.side_effect = [Result({"id": "job"}),
                                 Result({"status": "running", "valid": True, "session_valid": True}),
                                 Result({"lease_until": "original-lease"}), Result({"id": "job"}),
                                 Result({"valid": False})]
        with patch("backend.blog_worker.connect", return_value=db):
            self.assertFalse(blog_worker.finish("job", result={"html": "<p>Текст</p>", "text": "Текст", "metadata": {}}))
        db.rollback.assert_called_once()
        self.assertEqual(("original-lease", "job", "succeeded"), db.execute.call_args.args[1])
        self.assertIn("clock_timestamp()", db.execute.call_args.args[0])

    def test_finish_commits_only_while_original_lease_and_session_valid(self):
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.side_effect = [Result({"id": "job"}),
                                 Result({"status": "running", "valid": True, "session_valid": True}),
                                 Result({"lease_until": "original-lease"}), Result({"id": "job"}),
                                 Result({"valid": True})]
        with patch("backend.blog_worker.connect", return_value=db):
            self.assertTrue(blog_worker.finish("job", result={"html": "<p>Текст</p>", "text": "Текст", "metadata": {}}))
        db.rollback.assert_not_called()


if __name__ == "__main__":
    unittest.main()
