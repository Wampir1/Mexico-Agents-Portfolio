"""Offline contracts for the single independent blog account."""
import copy
import json
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend import blog_auth
from backend.security import password_hash, password_matches, token_hash


class Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return copy.deepcopy(self.row)


class Database:
    def __init__(self):
        self.account = None
        self.sessions = {}
        self.attempts = []
        self.queries = []
        self.active_blog_job = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.queries.append((sql, params))
        if sql == blog_auth.LOCK or sql.startswith(("CREATE TABLE", "ALTER TABLE")):
            return Result()
        if sql.startswith("INSERT INTO blog_account"):
            if self.account is None:
                self.account = dict(login=params[0], password_hash=params[1])
        elif sql.startswith("SELECT login,password_hash FROM blog_account"):
            return Result(self.account)
        elif sql.startswith("SELECT login FROM blog_account"):
            return Result({"login": self.account["login"]} if self.account else None)
        elif sql.startswith("UPDATE blog_account"):
            self.account["login"] = params[0]
            if "password_hash=%s" in sql:
                self.account["password_hash"] = params[1]
        elif sql == "DELETE FROM blog_login_attempts":
            self.attempts.clear()
        elif sql.startswith("SELECT id FROM blog_jobs"):
            return Result({"id": "active"} if self.active_blog_job else None)
        elif sql.startswith("DELETE FROM blog_login_attempts WHERE created_at"):
            pass  # No passage of time in these short tests.
        elif sql.startswith("SELECT count(*) AS n FROM blog_login_attempts"):
            return Result({"n": self.attempts.count(params[0])})
        elif sql.startswith("INSERT INTO blog_login_attempts"):
            self.attempts.append(params[0])
        elif sql.startswith("DELETE FROM blog_login_attempts WHERE action"):
            self.attempts = [a for a in self.attempts if a != params[0]]
        elif sql.startswith("INSERT INTO blog_sessions"):
            self.sessions[params[0]] = dict(token_hash=params[0], csrf_token=params[1], credential_version=params[2] if len(params) > 2 else "", live=True)
        elif sql.startswith("UPDATE blog_sessions SET expires_at"):
            for key, row in self.sessions.items():
                if params is None or key == params[0]:
                    row["live"] = False
        elif sql.startswith(("SELECT * FROM blog_sessions", "SELECT csrf_token", "SELECT credential_version FROM blog_sessions")):
            row = self.sessions.get(params[0])
            return Result(row if row and row["live"] else None)
        elif sql.startswith("DELETE FROM blog_sessions"):
            self.sessions.pop(params[0], None)
        else:
            raise AssertionError(sql)
        return Result()


class BlogAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.initial_hash = password_hash("offline-original-password")

    def setUp(self):
        self.db = Database()
        patcher = patch("backend.blog_auth.connect", return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        blog_auth.initialize_blog_auth("initial", self.initial_hash)
        app = FastAPI()

        @app.exception_handler(RequestValidationError)
        async def invalid(request, exc):
            return JSONResponse({"detail": "Проверьте заполненные поля запроса."}, status_code=422)

        blog_auth.install_blog_auth_routes(app, secure_cookie=True)
        self.owner_live = True
        def owner_session(request: Request):
            if not self.owner_live or request.cookies.get('owner') != 'owner-test-session':
                raise HTTPException(401)
            if request.method == 'POST' and request.headers.get('x-csrf-token') != 'owner-test-csrf':
                raise HTTPException(403)
            return {'owner': True}
        def authorize_owner(db, auth):
            if not self.owner_live:
                raise HTTPException(401)
        blog_auth.install_blog_recovery_routes(app, '/mexico_agents', owner_session, authorize_owner)
        self.client = TestClient(app, base_url="https://testserver")
        self.addCleanup(self.client.close)
        self.headers = {}

    def login(self, login="initial", password="offline-original-password"):
        response = self.client.post("/blog/api/login", json={"login": login, "password": password})
        if response.status_code == 200:
            self.headers = {"x-csrf-token": response.json()["csrf_token"]}
        return response

    def update(self, **changes):
        body = {"login": "new-login", "password": "offline-new-password", "current_password": "offline-original-password"}
        body.update(changes)
        return self.client.post("/blog/api/account", json=body, headers=self.headers)

    def test_bootstrap_only_once_single_account_and_no_mexico_writes(self):
        original = copy.deepcopy(self.db.account)
        blog_auth.initialize_blog_auth("other", password_hash("ignored-new-password"))
        self.assertEqual(original, self.db.account)
        self.assertIn("CHECK (id=1)", blog_auth.SCHEMA_SQL)
        for sql, _ in self.db.queries:
            self.assertNotIn("workspace", sql)
            self.assertNotIn("CREATE TABLE IF NOT EXISTS sessions (", sql)
            self.assertNotIn("UPDATE sessions ", sql)
        self.assertNotIn("offline-original-password", self.db.account["password_hash"])

    def test_protected_account_login_cookie_and_no_hash_exposure(self):
        self.assertEqual(401, self.client.get("/blog/api/account").status_code)
        response = self.login()
        self.assertEqual(200, response.status_code)
        cookie = response.headers["set-cookie"]
        for value in ("blog_session=", "Path=/blog", "HttpOnly", "Secure", "SameSite=strict", "Max-Age=43200"):
            self.assertIn(value, cookie)
        account = self.client.get("/blog/api/account")
        self.assertEqual("initial", account.json()["login"])
        self.assertNotIn("password_hash", account.text)
        self.assertNotIn(self.initial_hash, account.text)
        token = self.client.cookies.get(blog_auth.COOKIE)
        self.assertIn(token_hash(token), self.db.sessions)
        self.assertNotIn(token, self.db.sessions)

    def test_mexico_cookie_does_not_authenticate_blog(self):
        self.client.cookies.set("mexico_agents_session", "some-token", path="/")
        self.assertEqual(401, self.client.get("/blog/api/account").status_code)

    def test_wrong_login_throttle_persists_and_stops_before_password_hash(self):
        for _ in range(10):
            self.assertEqual(401, self.login(password="wrong").status_code)
        self.assertEqual(10, len(self.db.attempts))
        with patch("backend.blog_auth.password_matches") as matches:
            self.assertEqual(429, self.login().status_code)
        matches.assert_not_called()

    def test_successful_login_clears_failed_login_attempts(self):
        self.assertEqual(401, self.login(password="wrong").status_code)
        self.assertEqual(200, self.login().status_code)
        self.assertEqual([], self.db.attempts)

    def test_mutations_require_csrf_and_logout_invalidates_current_only(self):
        self.login()
        self.assertEqual(403, self.client.post("/blog/api/logout").status_code)
        # Raw Latin-1 header bytes exercise Starlette's non-ASCII header decoding.
        self.assertEqual(403, self.client.post("/blog/api/logout", headers=[
            (b"x-csrf-token", b"\xff")]).status_code)
        self.assertEqual(403, self.client.post("/blog/api/account", json={
            "login": "next", "password": "next-password", "current_password": "offline-original-password"}).status_code)
        self.db.sessions["other"] = dict(token_hash="other", csrf_token="other", live=True)
        response = self.client.post("/blog/api/logout", headers=self.headers)
        self.assertEqual(200, response.status_code)
        self.assertEqual(401, self.client.get("/blog/api/account").status_code)
        self.assertEqual(["other"], list(self.db.sessions))
        self.assertIn("Max-Age=0", response.headers["set-cookie"])

    def test_wrong_current_password_and_change_throttle(self):
        self.login()
        original = copy.deepcopy(self.db.account)
        for _ in range(10):
            self.assertEqual(403, self.update(current_password="wrong").status_code)
        self.assertEqual(429, self.update().status_code)
        self.assertEqual(original, self.db.account)
        self.assertTrue(all(row["live"] for row in self.db.sessions.values()))

    def test_credentials_update_expires_every_session_preserves_rows_then_new_login(self):
        self.login()
        self.db.sessions["other"] = dict(token_hash="other", csrf_token="other", live=True)
        response = self.update(login="  новое-имя  ")
        self.assertEqual(200, response.status_code)
        self.assertEqual({"ok": True, "reauthenticate": True}, response.json())
        self.assertEqual("новое-имя", self.db.account["login"])
        self.assertTrue(password_matches("offline-new-password", self.db.account["password_hash"]))
        self.assertEqual(2, len(self.db.sessions))
        self.assertTrue(all(not row["live"] for row in self.db.sessions.values()))
        self.assertEqual(401, self.client.get("/blog/api/account").status_code)
        self.assertEqual(401, self.login().status_code)
        self.assertEqual(200, self.login(login="новое-имя", password="offline-new-password").status_code)
        self.assertEqual("новое-имя", self.client.get("/blog/api/account").json()["login"])

    def test_field_limits_control_characters_and_safe_validation(self):
        self.login()
        for changes in ({"login": " \t "}, {"login": "a\nname"}, {"login": "a\x00name"},
                        {"login": "x" * 101}, {"password": "short"}, {"password": "x" * 1025},
                        {"current_password": "x" * 1025}, {"password": "valid-length-\ud800"},
                        {"current_password": "invalid-\ud800"}):
            with self.subTest(changes=changes):
                # httpx uses strict UTF-8 JSON; explicit JSON ASCII escapes let
                # the API validate malformed Unicode from an adversarial client.
                body = {"login": "new-login", "password": "offline-new-password", "current_password": "offline-original-password"}
                body.update(changes)
                response = self.client.post("/blog/api/account", content=json.dumps(body),
                                            headers={**self.headers, "content-type": "application/json"})
                self.assertEqual(422, response.status_code)
                self.assertEqual({"detail": "Проверьте заполненные поля запроса."}, response.json())

    def owner(self):
        self.client.cookies.set('owner', 'owner-test-session')
        return {'x-csrf-token': 'owner-test-csrf'}

    def test_password_boundary_eleven_rejected_twelve_accepted(self):
        self.login()
        self.assertEqual(422, self.update(password='a' * 11).status_code)
        self.assertEqual(200, self.update(password='a' * 12).status_code)

    def test_recovery_requires_owner_and_csrf_not_blog_or_guest(self):
        for action in ('', '/password', '/reveal'):
            response = self.client.get('/mexico_agents/api/blog-access') if not action else self.client.post('/mexico_agents/api/blog-access' + action)
            self.assertEqual(401, response.status_code)
        self.login()
        self.client.cookies.set('mexico_agents_guest_session', 'guest-test')
        self.assertEqual(401, self.client.get('/mexico_agents/api/blog-access').status_code)
        self.owner()
        self.assertEqual(403, self.client.post('/mexico_agents/api/blog-access/password').status_code)

    def test_recovery_revokes_sessions_keeps_login_and_reveals_once(self):
        self.login()
        headers = self.owner()
        self.db.attempts.append('login')
        result = self.client.post('/mexico_agents/api/blog-access/password', headers=headers)
        self.assertEqual(200, result.status_code)
        self.assertEqual({'login': 'initial', 'can_reveal': True}, result.json())
        self.assertTrue(all(not row['live'] for row in self.db.sessions.values()))
        self.assertEqual([], self.db.attempts)
        self.assertEqual(401, self.client.get('/blog/api/account').status_code)
        result = self.client.post('/mexico_agents/api/blog-access/reveal', headers=headers)
        secret = result.json()['password']
        self.assertEqual(12, len(secret))
        self.assertTrue(password_matches(secret, self.db.account['password_hash']))
        self.assertEqual(409, self.client.post('/mexico_agents/api/blog-access/reveal', headers=headers).status_code)
        self.assertEqual(200, self.login(password=secret).status_code)
        for sql, _ in self.db.queries:
            self.assertNotIn('UPDATE workspace', sql)
            self.assertNotIn('UPDATE blog_jobs', sql)
            self.assertNotIn('DELETE FROM blog_jobs', sql)

    def test_recovery_handoff_expires_and_cannot_survive_new_credentials(self):
        headers = self.owner()
        with patch('backend.blog_auth.time.monotonic', return_value=1):
            self.client.post('/mexico_agents/api/blog-access/password', headers=headers)
        with patch('backend.blog_auth.time.monotonic', return_value=3602):
            self.assertFalse(self.client.get('/mexico_agents/api/blog-access').json()['can_reveal'])
            self.assertEqual(409, self.client.post('/mexico_agents/api/blog-access/reveal', headers=headers).status_code)
        self.client.post('/mexico_agents/api/blog-access/password', headers=headers)
        self.db.account['password_hash'] = self.initial_hash
        self.assertFalse(self.client.get('/mexico_agents/api/blog-access').json()['can_reveal'])

    def test_recovery_during_generation_is_rejected_without_password_change(self):
        headers = self.owner()
        original = copy.deepcopy(self.db.account)
        self.db.active_blog_job = True
        self.assertEqual(409, self.client.post('/mexico_agents/api/blog-access/password', headers=headers).status_code)
        self.assertEqual(original, self.db.account)

    def test_stale_session_recheck_after_lock_and_csrf_rotation(self):
        self.login()
        auth = copy.deepcopy(next(iter(self.db.sessions.values())))
        self.db.sessions[auth["token_hash"]]["live"] = False
        with self.assertRaises(HTTPException) as caught:
            blog_auth.authorize_mutation(self.db, auth)
        self.assertEqual(401, caught.exception.status_code)
        self.db.sessions[auth["token_hash"]]["live"] = True
        self.db.sessions[auth["token_hash"]]["csrf_token"] = "rotated"
        with self.assertRaises(HTTPException) as caught:
            blog_auth.authorize_mutation(self.db, auth)
        self.assertEqual(403, caught.exception.status_code)
        self.assertEqual(blog_auth.LOCK, self.db.queries[-2][0])
        auth["csrf_token"] = "неверный"
        with self.assertRaises(HTTPException) as caught:
            blog_auth.authorize_mutation(self.db, auth)
        self.assertEqual(403, caught.exception.status_code)


if __name__ == "__main__":
    unittest.main()
