"""Independent News credentials and session boundaries; entirely offline."""
import copy
import json
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend import news_auth
from backend.security import password_matches, token_hash
from tests.test_blog_auth import Database, Result


class NewsDatabase(Database):
    def __init__(self):
        super().__init__()
        self.raw_queries = []

    def execute(self, sql, params=None):
        sql = ' '.join(sql.split())
        self.raw_queries.append((sql, params))
        if sql.startswith('SELECT login FROM news_account'):
            return Result({'login': self.account['login']} if self.account else None)
        if sql.startswith('INSERT INTO news_account') and 'DO UPDATE' in sql:
            self.account = {'login': params[0], 'password_hash': params[1]}
            return Result()
        return super().execute(sql.replace('news_', 'blog_').replace('20661120', '20642114'), params)


class NewsAuthTests(unittest.TestCase):
    def setUp(self):
        self.db = NewsDatabase()
        self.owner_live = True
        patcher = patch('backend.news_auth.connect', return_value=self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        news_auth.initialize_news_auth()
        app = FastAPI()

        @app.exception_handler(RequestValidationError)
        async def invalid(request, exc):
            return JSONResponse({'detail': 'Проверьте поля.'}, status_code=422)

        def owner(request: Request):
            if request.cookies.get('owner') != 'fixture-owner-session' or not self.owner_live:
                raise HTTPException(401)
            if request.method == 'POST' and request.headers.get('x-csrf-token') != 'fixture-owner-csrf':
                raise HTTPException(403)
            return {'owner': True}

        def authorize_owner(db, auth):
            if not self.owner_live:
                raise HTTPException(401)

        news_auth.install_news_auth_routes(app, secure_cookie=True)
        news_auth.install_owner_setup(app, '/mexico_agents', owner, authorize_owner)
        self.client = TestClient(app, base_url='https://testserver')
        self.addCleanup(self.client.close)

    def owner_headers(self):
        self.client.cookies.set('owner', 'fixture-owner-session')
        return {'x-csrf-token': 'fixture-owner-csrf'}

    def setup_account(self, password='fixture-news-pass', login='news-owner'):
        return self.client.post('/mexico_agents/api/news-access',
                                json={'login': login, 'password': password}, headers=self.owner_headers())

    def login(self, password='fixture-news-pass', login='news-owner'):
        return self.client.post('/blog/news/api/login', json={'login': login, 'password': password})

    def test_no_bootstrap_or_public_first_claim(self):
        self.assertIsNone(self.db.account)
        self.assertEqual(401, self.login().status_code)
        self.assertEqual(401, self.client.get('/mexico_agents/api/news-access').status_code)
        self.assertEqual(401, self.client.post('/mexico_agents/api/news-access', json={
            'login': 'intruder', 'password': 'fixture-intruder-pass'}).status_code)
        self.assertEqual(404, self.client.post('/blog/news/api/register', json={}).status_code)
        status = self.client.get('/mexico_agents/api/news-access', headers=self.owner_headers())
        self.assertEqual({'configured': False, 'login': '', 'url': '/blog/news/'}, status.json())

    def test_setup_requires_owner_csrf_and_twelve_character_password(self):
        self.owner_headers()
        self.assertEqual(403, self.client.post('/mexico_agents/api/news-access', json={
            'login': 'news-owner', 'password': 'x' * 12}).status_code)
        self.assertEqual(422, self.setup_account('x' * 11).status_code)
        response = self.setup_account('x' * 12, '  news-owner  ')
        self.assertEqual(200, response.status_code)
        self.assertEqual('news-owner', self.db.account['login'])
        self.assertTrue(password_matches('x' * 12, self.db.account['password_hash']))
        self.assertNotIn('password', response.json())
        self.assertNotIn('password_hash', response.text)
        self.assertIn('CHECK (id=1)', news_auth.SCHEMA_SQL)

    def test_other_section_cookies_do_not_authenticate_news_or_setup(self):
        self.setup_account()
        self.client.cookies.delete('owner')
        for cookie in ('blog_session', 'ya_session', 'mexico_agents_session', 'mexico_agents_guest_session'):
            self.client.cookies.set(cookie, 'foreign-session')
        self.assertEqual(401, self.client.get('/blog/news/api/account').status_code)
        self.assertEqual(401, self.client.get('/mexico_agents/api/news-access').status_code)

    def test_login_uses_own_scoped_cookie_and_never_exposes_hash(self):
        self.setup_account()
        response = self.login()
        self.assertEqual(200, response.status_code)
        for value in ('news_session=', 'Path=/blog/news', 'HttpOnly', 'Secure', 'SameSite=strict', 'Max-Age=43200'):
            self.assertIn(value, response.headers['set-cookie'])
        token = self.client.cookies.get('news_session')
        self.assertIn(token_hash(token), self.db.sessions)
        self.assertNotIn(token, self.db.sessions)
        account = self.client.get('/blog/news/api/account')
        self.assertEqual('news-owner', account.json()['login'])
        self.assertNotIn(self.db.account['password_hash'], account.text)
        self.assertNotIn('password_hash', account.text)

    def test_settings_require_csrf_current_password_and_revoke_all_news_sessions(self):
        self.setup_account()
        response = self.login()
        csrf = {'x-csrf-token': response.json()['csrf_token']}
        original = copy.deepcopy(self.db.account)
        body = {'login': 'next-news', 'current_password': 'fixture-news-pass', 'password': 'y' * 12}
        self.assertEqual(403, self.client.post('/blog/news/api/account', json=body).status_code)
        self.assertEqual(422, self.client.post('/blog/news/api/account', json={**body, 'password': 'y' * 11}, headers=csrf).status_code)
        self.assertEqual(403, self.client.post('/blog/news/api/account', json={**body, 'current_password': 'wrong'}, headers=csrf).status_code)
        self.assertEqual(original, self.db.account)
        self.db.sessions['second'] = {'token_hash': 'second', 'csrf_token': 'second', 'live': True}
        self.assertEqual(200, self.client.post('/blog/news/api/account', json=body, headers=csrf).status_code)
        self.assertTrue(all(not row['live'] for row in self.db.sessions.values()))
        self.assertEqual(401, self.client.get('/blog/news/api/account').status_code)
        self.assertEqual(401, self.login().status_code)
        self.assertEqual(200, self.login(password='y' * 12, login='next-news').status_code)

    def test_owner_recovery_is_single_account_and_preserves_other_data(self):
        self.setup_account()
        self.login()
        self.db.attempts[:] = ['login', 'account']
        response = self.setup_account(password='recovered-fixture-pass', login='recovered-news')
        self.assertEqual(200, response.status_code)
        self.assertEqual('recovered-news', self.db.account['login'])
        self.assertTrue(all(not row['live'] for row in self.db.sessions.values()))
        self.assertEqual([], self.db.attempts)
        self.assertEqual(200, self.login(password='recovered-fixture-pass', login='recovered-news').status_code)
        for sql, _ in self.db.raw_queries:
            for forbidden in ('workspace', 'blog_', 'ya_', 'UPDATE sessions ', 'DELETE FROM sessions '):
                self.assertNotIn(forbidden, sql)

    def test_owner_cannot_reset_credentials_during_generation_or_after_revocation(self):
        self.setup_account()
        self.login()
        original = copy.deepcopy(self.db.account)
        self.db.active_blog_job = True
        self.assertEqual(409, self.setup_account(password='different-fixture-pass').status_code)
        self.assertEqual(original, self.db.account)
        self.assertTrue(all(row['live'] for row in self.db.sessions.values()))
        self.owner_live = False
        self.assertEqual(401, self.setup_account().status_code)

    def test_stale_news_authorization_is_rechecked_under_mutation_lock(self):
        self.setup_account()
        self.login()
        auth = copy.deepcopy(next(iter(self.db.sessions.values())))
        self.db.sessions[auth['token_hash']]['live'] = False
        with self.assertRaises(HTTPException) as caught:
            news_auth.authorize_mutation(self.db, auth)
        self.assertEqual(401, caught.exception.status_code)
        self.db.sessions[auth['token_hash']]['live'] = True
        self.db.sessions[auth['token_hash']]['csrf_token'] = 'rotated'
        with self.assertRaises(HTTPException) as caught:
            news_auth.authorize_mutation(self.db, auth)
        self.assertEqual(403, caught.exception.status_code)

    def test_logout_deletes_only_current_news_session(self):
        self.setup_account()
        response = self.login()
        self.db.sessions['second'] = {'token_hash': 'second', 'csrf_token': 'second', 'live': True}
        logged_out = self.client.post('/blog/news/api/logout', headers={'x-csrf-token': response.json()['csrf_token']})
        self.assertEqual(200, logged_out.status_code)
        self.assertEqual(['second'], list(self.db.sessions))
        self.assertIn('Path=/blog/news', logged_out.headers['set-cookie'])
        self.assertIn('Max-Age=0', logged_out.headers['set-cookie'])

    def test_login_failure_throttle_and_successful_clear(self):
        self.setup_account()
        self.assertEqual(401, self.login(password='wrong').status_code)
        self.assertEqual(200, self.login().status_code)
        self.assertEqual([], self.db.attempts)
        for _ in range(10):
            self.assertEqual(401, self.login(password='wrong').status_code)
        with patch('backend.news_auth.password_matches') as matches:
            self.assertEqual(429, self.login().status_code)
        matches.assert_not_called()

    def test_invalid_credentials_are_rejected_without_echoing_request_secrets(self):
        for changes in ({'login': 'a\nname'}, {'login': ' '}, {'login': 'x' * 101},
                        {'password': 'x' * 1025}, {'password': 'fixture-\ud800'}):
            body = {'login': 'next-news', 'password': 'valid-fixture-pass', **changes}
            response = self.client.post('/mexico_agents/api/news-access', content=json.dumps(body),
                                        headers={**self.owner_headers(), 'content-type': 'application/json'})
            self.assertEqual(422, response.status_code)
            self.assertEqual({'detail': 'Проверьте поля.'}, response.json())
            self.assertIsNone(self.db.account)


if __name__ == '__main__':
    unittest.main()
