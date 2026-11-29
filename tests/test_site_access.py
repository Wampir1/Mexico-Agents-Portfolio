"""Site-wide credential activation: synthetic files/DB only, no real secrets."""
import copy
import json
import os
import re
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend import blog_auth, news_auth, site_access, ya_auth
from backend.security import password_hash, password_matches, token_hash
from tests.test_blog_auth import Database as BlogDatabase
from tests.test_generation_api import api, CARD, Result
from tests.test_logout import LogoutDatabase


INACTIVE = {'version': '', 'password_hash': ''}
OLD_OWNER = 'owner-fixture-password'
COMMON = 'common-fixture-password'
ROTATED = 'rotated-fixture-password'
MODULES = {'blog': blog_auth, 'ya': ya_auth, 'news': news_auth}


class SiteDatabase(LogoutDatabase):
    """Route the four auth table families to separate in-memory namespaces."""
    def __init__(self, encoded):
        super().__init__()
        self.sections = {name: BlogDatabase() for name in MODULES}
        for name, db in self.sections.items():
            db.account = {'login': name + '-owner', 'password_hash': encoded[name]}
        self.login_failures = 0

    def execute(self, sql, params=None):
        normalized = ' '.join(sql.split())
        for name, db in self.sections.items():
            if re.search(r'\b' + name + r'_(?:account|sessions|login_attempts|jobs)\b', normalized):
                self.queries.append((normalized, params))
                return db.execute(normalized.replace(name + '_', 'blog_'), params)
        if normalized.startswith('SELECT pg_advisory_xact_lock('):
            self.queries.append((normalized, params))
            return Result(None)
        if normalized.startswith('SELECT count(*) AS n FROM login_attempts'):
            return Result({'n': self.login_failures})
        if normalized == 'DELETE FROM login_attempts':
            self.login_failures = 0
            return Result(None)
        if normalized.startswith('INSERT INTO login_attempts'):
            self.login_failures += 1
            return Result(None)
        return super().execute(sql, params)


class SiteAccessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.owner_hash = password_hash(OLD_OWNER)
        cls.section_hashes = {name: password_hash('legacy-' + name + '-password') for name in MODULES}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'site-access.json'
        self.write(INACTIVE)
        environment = patch.dict(os.environ, {'SITE_ACCESS_FILE': str(self.path)})
        environment.start()
        self.addCleanup(environment.stop)

    def write(self, record):
        self.path.write_text(record if isinstance(record, str) else json.dumps(record), encoding='utf-8')

    def active(self):
        record = {'version': 'a' * 32, 'password_hash': self.owner_hash}
        self.write(record)
        return record

    def test_loader_accepts_only_valid_inactive_or_immutable_scrypt_credential(self):
        self.assertEqual(site_access.Credential(), site_access.load())
        record = self.active()
        credential = site_access.load()
        self.assertEqual(record['version'], credential.version)
        self.assertEqual(record['password_hash'], credential.password_hash)
        with self.assertRaises(FrozenInstanceError):
            credential.version = 'b' * 32
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(site_access.Credential(), site_access.load())

    def test_configured_missing_unreadable_or_malformed_file_never_falls_back(self):
        valid = {'version': 'a' * 32, 'password_hash': self.owner_hash}
        bad = [None, [], {}, {**INACTIVE, 'extra': 'private-fixture'},
               {'version': 'a' * 31, 'password_hash': self.owner_hash},
               {'version': 'A' * 32, 'password_hash': self.owner_hash},
               {'version': 7, 'password_hash': self.owner_hash},
               {'version': '', 'password_hash': self.owner_hash},
               {'version': 'a' * 32, 'password_hash': ''},
               {'version': 'a' * 32, 'password_hash': self.owner_hash.replace('$16384$', '$32768$')},
               {'version': 'a' * 32, 'password_hash': 'private-fixture'},
               {'version': 'a' * 32, 'password_hash': True},
               '{"version":"","version":"","password_hash":""}',
               '{"version":"","password_hash":"","password_hash":""}', 'not-json-private-fixture']
        for record in bad:
            with self.subTest(record=record):
                self.write(record)
                with self.assertRaises(HTTPException) as caught:
                    site_access.load()
                self.assertEqual(503, caught.exception.status_code)
                self.assertNotIn('private-fixture', str(caught.exception))
        self.path.unlink()
        with self.assertRaises(HTTPException) as caught:
            site_access.load()
        self.assertEqual(503, caught.exception.status_code)
        self.write(valid)
        with patch('backend.site_access.Path.read_text', side_effect=PermissionError('private-fixture')):
            with self.assertRaises(HTTPException) as caught:
                site_access.load()
        self.assertEqual(503, caught.exception.status_code)
        self.assertNotIn('private-fixture', str(caught.exception))

    def test_version_validation_rejects_stale_sessions_without_mutating_rows(self):
        record = self.active()
        for version in ('', 'b' * 32, None):
            row = {'token_hash': 'fixture-token', 'credential_version': version, 'csrf_token': 'fixture-csrf'}
            original = copy.deepcopy(row)
            with self.subTest(version=version), self.assertRaises(HTTPException) as caught:
                site_access.validate_session(row)
            self.assertEqual(401, caught.exception.status_code)
            self.assertEqual(original, row)
        site_access.validate_session({'credential_version': record['version']})
        self.write(INACTIVE)
        site_access.validate_session({})

    def test_atomic_save_stores_only_hash_and_version_and_failure_preserves_prior_file(self):
        site_access.save(COMMON)
        original = self.path.read_bytes()
        record = site_access.load()
        self.assertRegex(record.version, r'^[0-9a-f]{32}$')
        self.assertTrue(password_matches(COMMON, record.password_hash))
        self.assertNotIn(COMMON.encode(), original)
        self.assertEqual({'version', 'password_hash'}, set(json.loads(original)))
        with patch('backend.site_access.os.replace', side_effect=OSError('private-fixture')):
            with self.assertRaises(HTTPException) as caught:
                site_access.save(ROTATED)
        self.assertEqual(503, caught.exception.status_code)
        self.assertNotIn('private-fixture', str(caught.exception))
        self.assertEqual(original, self.path.read_bytes())
        self.assertEqual([self.path], list(self.path.parent.iterdir()))
        site_access.save(ROTATED)
        self.assertNotEqual(record.version, site_access.load().version)
        self.assertTrue(password_matches(ROTATED, site_access.load().password_hash))

    def setup_apps(self):
        self.db = SiteDatabase(self.section_hashes)
        for target, value in (('backend.main.connect', self.db), ('backend.main.PASSWORD_HASH', self.owner_hash),
                              ('backend.main.LOGIN', 'fixture-owner')):
            started = patch(target, return_value=value) if target.endswith('.connect') else patch(target, value)
            started.start()
            self.addCleanup(started.stop)
        for name in MODULES:
            started = patch('backend.' + name + '_auth.connect', return_value=self.db)
            started.start()
            self.addCleanup(started.stop)
        previous = dict(api.app.dependency_overrides)
        api.app.dependency_overrides.clear()
        self.addCleanup(lambda: (api.app.dependency_overrides.clear(), api.app.dependency_overrides.update(previous)))
        self.owner = TestClient(api.app, base_url='https://testserver')
        self.addCleanup(self.owner.close)
        self.owner.cookies.set(api.COOKIE, 'offline-session-token', path=api.BASE, domain='testserver.local')
        self.owner_headers = {'origin': api.ORIGIN, 'x-csrf-token': 'offline-csrf'}
        self.clients = {}
        for name, module in MODULES.items():
            app = FastAPI()
            @app.exception_handler(RequestValidationError)
            async def invalid(request, exc):
                return JSONResponse({'detail': 'Проверьте поля.'}, status_code=422)
            getattr(module, 'install_' + name + '_auth_routes')(app, secure_cookie=True)
            client = TestClient(app, base_url='https://testserver')
            self.addCleanup(client.close)
            self.clients[name] = client

    def change(self, current=OLD_OWNER, password=COMMON, confirm=None, headers=None):
        return self.owner.post(api.BASE + '/api/site-access',
            content=json.dumps({'current_password': current, 'password': password, 'confirm': password if confirm is None else confirm}),
            headers={**(self.owner_headers if headers is None else headers), 'content-type': 'application/json'})

    def owner_login(self, password=COMMON):
        result = self.owner.post(api.BASE + '/api/login', json={'login': 'fixture-owner', 'password': password},
                                 headers={'origin': api.ORIGIN})
        if result.status_code == 200:
            self.owner_headers['x-csrf-token'] = result.json()['csrf_token']
        return result

    def login(self, name, password=COMMON, login=None):
        module = MODULES[name]
        return self.clients[name].post(module.BASE + '/api/login',
            json={'login': login or name + '-owner', 'password': password})

    def test_owner_status_and_activation_need_csrf_current_password_matching_twelve_characters(self):
        self.setup_apps()
        status = self.owner.get(api.BASE + '/api/site-access')
        self.assertEqual({'active': False, 'logins': {'mexico': 'fixture-owner', 'blog': 'blog-owner',
                         'ya': 'ya-owner', 'news': 'news-owner'}}, status.json())
        original = self.path.read_bytes()
        for headers in ({'origin': api.ORIGIN}, {'origin': 'https://attacker.example', 'x-csrf-token': 'offline-csrf'}):
            self.assertEqual(403, self.change(headers=headers).status_code)
        self.assertEqual(401, self.change(current='wrong-fixture').status_code)
        for password, confirm in (('a' * 11, 'a' * 11), (COMMON, ROTATED), ('a' * 1025, 'a' * 1025),
                                  ('\ud800' + 'a' * 12, '\ud800' + 'a' * 12)):
            result = self.change(password=password, confirm=confirm)
            self.assertEqual(422, result.status_code)
            self.assertNotIn('current_password', result.text)
            self.assertNotIn(COMMON, result.text)
        self.assertEqual(original, self.path.read_bytes())
        result = self.change(password='a' * 12)
        self.assertEqual(200, result.status_code, result.text)
        self.assertEqual({'active': True}, result.json())
        self.assertIn('Max-Age=0', result.headers['set-cookie'])
        self.assertTrue(password_matches('a' * 12, site_access.load().password_hash))

    def test_activation_requires_existing_section_logins_and_unset_feature_has_no_public_route(self):
        self.setup_apps()
        original = self.path.read_bytes()
        for name in MODULES:
            account = self.db.sections[name].account
            self.db.sections[name].account = None
            result = self.change()
            self.assertEqual(409, result.status_code)
            self.assertEqual(original, self.path.read_bytes())
            self.db.sections[name].account = account
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(404, self.owner.get(api.BASE + '/api/site-access').status_code)
        stranger = TestClient(api.app, base_url='https://testserver')
        self.addCleanup(stranger.close)
        for cookie in ('mexico_agents_guest_session', 'blog_session', 'ya_session', 'news_session'):
            stranger.cookies.set(cookie, 'fixture-other-token')
        self.assertEqual(401, stranger.get(api.BASE + '/api/site-access').status_code)
        self.assertEqual(401, stranger.post(api.BASE + '/api/site-access', json={
            'current_password': OLD_OWNER, 'password': COMMON, 'confirm': COMMON},
            headers={'origin': api.ORIGIN, 'x-csrf-token': 'offline-csrf'}).status_code)

    def test_common_password_preserves_logins_and_hashes_and_revokes_old_sessions_without_deleting_materials(self):
        self.setup_apps()
        for name in MODULES:
            self.assertEqual(200, self.login(name, 'legacy-' + name + '-password').status_code)
        old_sessions = copy.deepcopy(self.db.sessions)
        old_sections = {name: copy.deepcopy(db.sessions) for name, db in self.db.sections.items()}
        old_accounts = {name: copy.deepcopy(db.account) for name, db in self.db.sections.items()}
        history = copy.deepcopy((self.db.workspace, self.db.history, self.db.latest))
        self.assertEqual(200, self.change().status_code)
        self.assertEqual(old_sessions, self.db.sessions)
        self.assertEqual(old_sections, {name: db.sessions for name, db in self.db.sections.items()})
        self.assertEqual(old_accounts, {name: db.account for name, db in self.db.sections.items()})
        self.assertEqual(history, (self.db.workspace, self.db.history, self.db.latest))
        self.owner.cookies.set(api.COOKIE, 'offline-session-token', path=api.BASE, domain='testserver.local')
        self.assertEqual(401, self.owner.get(api.BASE + '/api/state').status_code)
        for name, module in MODULES.items():
            self.assertEqual(401, self.clients[name].get(module.BASE + '/api/account').status_code)
            self.assertEqual(401, self.login(name, 'legacy-' + name + '-password').status_code)
            self.assertEqual(401, self.login(name, COMMON, 'wrong-owner').status_code)
            result = self.login(name)
            self.assertEqual(200, result.status_code, (name, result.text))
            row = self.db.sections[name].sessions[token_hash(self.clients[name].cookies.get(module.COOKIE))]
            self.assertEqual(site_access.load().version, row['credential_version'])
            account = self.clients[name].get(module.BASE + '/api/account')
            self.assertEqual({'login': name + '-owner', 'csrf_token': row['csrf_token'], 'site_password_active': True}, account.json())
        self.assertEqual(401, self.owner_login(OLD_OWNER).status_code)
        self.assertEqual(200, self.owner_login().status_code)
        self.assertEqual(200, self.owner.get(api.BASE + '/api/site-access').status_code)

    def test_rotation_rejects_stale_mutations_and_old_common_password_without_deleting_session_rows(self):
        self.setup_apps()
        self.assertEqual(200, self.change().status_code)
        self.assertEqual(200, self.owner_login().status_code)
        owner_auth = copy.deepcopy(self.db.sessions[token_hash(self.owner.cookies.get(api.COOKIE))])
        section_auth = {}
        for name, module in MODULES.items():
            self.assertEqual(200, self.login(name).status_code)
            section_auth[name] = copy.deepcopy(self.db.sections[name].sessions[token_hash(self.clients[name].cookies.get(module.COOKIE))])
        before = copy.deepcopy(self.db.sessions)
        self.assertEqual(200, self.change(current=COMMON, password=ROTATED).status_code)
        self.assertEqual(before, self.db.sessions)
        with self.assertRaises(HTTPException) as caught:
            api.enqueue('generate', owner_auth, CARD['id'])
        self.assertEqual(401, caught.exception.status_code)
        for name, module in MODULES.items():
            with self.subTest(name=name), self.assertRaises(HTTPException) as caught:
                module.authorize_mutation(self.db, section_auth[name])
            self.assertEqual(401, caught.exception.status_code)
            self.assertIn(section_auth[name]['token_hash'], self.db.sections[name].sessions)
            self.assertEqual(401, self.login(name, COMMON).status_code)
            self.assertEqual(200, self.login(name, ROTATED).status_code)
        self.assertEqual(401, self.owner_login(COMMON).status_code)
        self.assertEqual(200, self.owner_login(ROTATED).status_code)

    def test_active_common_password_blocks_separate_password_changes_but_allows_login_change(self):
        self.setup_apps()
        self.assertEqual(200, self.change().status_code)
        self.assertEqual(200, self.owner_login().status_code)
        for name, module in MODULES.items():
            result = self.login(name)
            self.assertEqual(200, result.status_code)
            headers = {'x-csrf-token': result.json()['csrf_token']}
            before = copy.deepcopy(self.db.sections[name].account)
            result = self.clients[name].post(module.BASE + '/api/account', headers=headers,
                json={'login': name + '-renamed', 'current_password': COMMON, 'password': 'separate-fixture-password'})
            self.assertEqual(409, result.status_code, result.text)
            self.assertEqual(before, self.db.sections[name].account)
            result = self.clients[name].post(module.BASE + '/api/account', headers=headers,
                json={'login': name + '-renamed', 'current_password': COMMON})
            self.assertEqual(200, result.status_code, result.text)
            self.assertEqual(before['password_hash'], self.db.sections[name].account['password_hash'])
            self.assertEqual(name + '-renamed', self.db.sections[name].account['login'])
            self.assertEqual(401, self.login(name).status_code)
            self.assertEqual(200, self.login(name, login=name + '-renamed').status_code)
        for path, body in (('/api/blog-access/password', None), ('/api/blog-access/reveal', None),
                           ('/api/ya-access', {'login': 'different-owner', 'password': 'separate-fixture-password'}),
                           ('/api/news-access', {'login': 'different-owner', 'password': 'separate-fixture-password'})):
            result = self.owner.post(api.BASE + path, json=body, headers=self.owner_headers)
            self.assertEqual(409, result.status_code, (path, result.text))

    def test_unavailable_credential_never_restores_legacy_login_or_session_access(self):
        self.setup_apps()
        self.assertEqual(200, self.change().status_code)
        self.assertEqual(200, self.owner_login().status_code)
        for name in MODULES:
            self.assertEqual(200, self.login(name).status_code)
        self.write('private-fixture-malformed-json')
        self.assertEqual(503, self.owner_login(OLD_OWNER).status_code)
        self.assertEqual(503, self.owner.get(api.BASE + '/api/state').status_code)
        for name, module in MODULES.items():
            self.assertEqual(503, self.login(name, 'legacy-' + name + '-password').status_code)
            self.assertEqual(503, self.clients[name].get(module.BASE + '/api/account').status_code)
        self.assertNotIn('private-fixture', self.owner.get(api.BASE + '/api/site-access').text)

    def test_failed_owner_write_keeps_password_version_sessions_and_materials(self):
        self.setup_apps()
        before = copy.deepcopy((self.db.sessions, self.db.workspace, self.db.history))
        original = self.path.read_bytes()
        with patch('backend.site_access.os.replace', side_effect=OSError('private-fixture')):
            result = self.change()
        self.assertEqual(503, result.status_code)
        self.assertEqual(original, self.path.read_bytes())
        self.assertEqual(before, (self.db.sessions, self.db.workspace, self.db.history))
        self.assertNotIn('private-fixture', result.text)
        self.assertEqual(200, self.owner.get(api.BASE + '/api/state').status_code)
