"""Other section isolation, current credentials and one bounded writing request."""
import copy
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import other, other_auth, other_worker, site_access
from backend.generation import GenerationCancelled, GenerationError
from backend.security import password_hash, token_hash
from tests.test_generation import body, mocked, response


OWNER, LEGACY, COMMON = 'fixture-owner', 'legacy-other-fixture', 'common-other-fixture'


class Result:
    def __init__(self, row=None):
        self.row = copy.deepcopy(row)

    def fetchone(self):
        return copy.deepcopy(self.row)


class Database:
    def __init__(self):
        self.sessions = {}
        self.jobs = {}
        self.queries = []
        self.failures = 0
        self.revoke_on_lock = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = ' '.join(sql.split())
        self.queries.append((sql, params))
        if sql == other_auth.LOCK:
            if self.revoke_on_lock:
                for row in self.sessions.values():
                    row['live'] = False
            return Result()
        if sql.startswith(('CREATE TABLE', 'ALTER TABLE')):
            return Result()
        if sql.startswith('SELECT count(*) AS n FROM other_login_attempts'):
            return Result({'n': self.failures})
        if sql.startswith('DELETE FROM other_login_attempts WHERE created_at'):
            return Result()
        if sql == 'DELETE FROM other_login_attempts':
            self.failures = 0
            return Result()
        if sql.startswith('INSERT INTO other_login_attempts'):
            self.failures += 1
            return Result()
        if sql.startswith(('SELECT * FROM other_sessions', 'SELECT csrf_token FROM other_sessions')):
            row = self.sessions.get(params[0])
            return Result(row if row and row['live'] else None)
        if sql.startswith('INSERT INTO other_sessions'):
            self.sessions[params[0]] = {'token_hash': params[0], 'csrf_token': params[1],
                                      'credential_version': params[2], 'live': True}
            return Result()
        if sql.startswith('UPDATE other_sessions SET expires_at'):
            for key, row in self.sessions.items():
                if params is None or key == params[0]:
                    row['live'] = False
            return Result()
        if sql.startswith('DELETE FROM other_sessions'):
            key = params[0]
            self.sessions.pop(key, None)
            self.jobs = {job: row for job, row in self.jobs.items() if row['session_hash'] != key}
            return Result()
        if sql.startswith('SELECT id FROM other_jobs WHERE session_hash'):
            return Result(next((row for row in self.jobs.values() if row['session_hash'] == params[0]
                               and row['status'] in {'queued', 'running'}), None))
        if sql.startswith('SELECT ') and ' FROM other_jobs WHERE session_hash=' in sql:
            rows = [row for row in self.jobs.values() if row['session_hash'] == params[0]]
            row = copy.deepcopy(rows[-1]) if rows else None
            fields = sql.split(' FROM other_jobs')[0].removeprefix('SELECT ').split(',')
            return Result({field: row[field] for field in fields} if row and fields != ['*'] else row)
        if sql.startswith('INSERT INTO other_jobs'):
            self.jobs[params[0]] = {'id': params[0], 'session_hash': params[1], 'source': params[2],
                'status': 'queued', 'phase': 'В очереди', 'error': None, 'html': '', 'text': '',
                'metadata': {'private-fixture': 'not-public'}, 'created_at': '2026-11-23T10:00:00Z'}
            return Result()
        if sql.startswith('DELETE FROM other_jobs WHERE session_hash='):
            self.jobs = {key: row for key, row in self.jobs.items() if row['session_hash'] != params[0]}
            return Result()
        raise AssertionError('Unexpected database operation: ' + sql)


class OtherAuthApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.legacy_hash = password_hash(LEGACY)
        cls.common_hash = password_hash(COMMON)

    def setUp(self):
        self.db = Database()
        self.current = site_access.Credential()
        credential = patch('backend.site_access.load', side_effect=lambda: self.current)
        self.credential = credential.start()
        self.addCleanup(credential.stop)
        for module in ('backend.other', 'backend.other_auth'):
            connection = patch(module + '.connect', return_value=self.db)
            connection.start()
            self.addCleanup(connection.stop)
        self.app = FastAPI()
        @self.app.exception_handler(RequestValidationError)
        async def invalid(request, exc):
            return JSONResponse({'detail': 'Проверьте поля.'}, status_code=422)
        other_auth.install_other_auth_routes(self.app, OWNER, self.legacy_hash, secure_cookie=True)
        other.install_other_routes(self.app, other_auth.session, other_auth.authorize_mutation)
        self.client = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(self.client.close)
        self.headers = {}

    def login(self, password=LEGACY, login=OWNER, client=None):
        client = self.client if client is None else client
        result = client.post(other_auth.BASE + '/api/login', json={'login': login, 'password': password})
        if result.status_code == 200 and client is self.client:
            self.headers = {'x-csrf-token': result.json()['csrf_token']}
        return result

    def generate(self, source='ТЗ на короткий материал.', headers=None):
        return self.client.post(other_auth.BASE + '/api/generate', content=json.dumps({'source': source}),
            headers={**(self.headers if headers is None else headers), 'content-type': 'application/json'})

    def state(self):
        return self.client.get(other_auth.BASE + '/api/state')

    def test_same_owner_login_uses_legacy_mexico_password_only_until_common_activation(self):
        result = self.login()
        self.assertEqual(200, result.status_code, result.text)
        self.assertEqual(OWNER, result.json()['login'])
        for value in ('other_session=', 'Path=/blog/other', 'HttpOnly', 'Secure', 'SameSite=strict'):
            self.assertIn(value, result.headers['set-cookie'])
        self.assertNotIn(self.legacy_hash, result.text)
        self.current = site_access.Credential('a' * 32, self.common_hash)
        self.assertEqual(401, self.login(LEGACY).status_code)
        self.assertEqual(401, self.login(COMMON, 'wrong-owner').status_code)
        self.assertEqual(200, self.login(COMMON).status_code)
        row = self.db.sessions[token_hash(self.client.cookies.get(other_auth.COOKIE))]
        self.assertEqual('a' * 32, row['credential_version'])
        self.assertNotIn(COMMON, json.dumps(row))

    def test_rotated_or_unreadable_common_credential_never_restores_legacy_session_or_password(self):
        self.assertEqual(200, self.login().status_code)
        old_rows = copy.deepcopy(self.db.sessions)
        self.current = site_access.Credential('a' * 32, self.common_hash)
        self.assertEqual(401, self.state().status_code)
        self.assertEqual(old_rows, self.db.sessions)
        self.credential.side_effect = HTTPException(503, 'Настройка недоступна.')
        self.assertEqual(503, self.login().status_code)
        self.assertEqual(503, self.state().status_code)

    def test_password_rotation_during_login_cannot_issue_a_session_under_new_version(self):
        self.credential.side_effect = [site_access.Credential(), site_access.Credential('a' * 32, self.common_hash)]
        result = self.login()
        self.assertEqual(401, result.status_code, result.text)
        self.assertEqual({}, self.db.sessions)
        self.assertFalse(any(sql.startswith('INSERT INTO other_sessions') for sql, _ in self.db.queries))

    def test_login_throttle_stops_before_password_hash_and_other_cookies_do_not_grant_access(self):
        self.db.failures = 10
        with patch('backend.other_auth.password_matches') as verify:
            self.assertEqual(429, self.login().status_code)
        verify.assert_not_called()
        for name in ('mexico_agents_session', 'mexico_agents_guest_session', 'blog_session', 'ya_session', 'news_session'):
            self.client.cookies.set(name, 'other-section-token')
        self.assertEqual(401, self.state().status_code)
        self.assertEqual(401, self.generate().status_code)
        self.assertEqual(404, self.client.post(other_auth.BASE + '/api/register', json={}).status_code)
        self.assertEqual(404, self.client.post(other_auth.BASE + '/api/account', json={}).status_code)

    def test_single_active_job_reloads_private_result_without_exposing_metadata_or_brand(self):
        self.login()
        self.assertEqual(403, self.generate(headers={}).status_code)
        result = self.generate('  Полное пользовательское ТЗ.  ')
        self.assertEqual(202, result.status_code, result.text)
        job_id = UUID(result.json()['job_id'])
        self.assertEqual(409, self.generate().status_code)
        self.db.jobs[job_id].update(status='succeeded', html='<p>Материал готов.</p>', text='Материал готов.')
        first, again = self.state(), self.state()
        self.assertEqual(200, first.status_code)
        self.assertEqual(first.json(), again.json())
        job = first.json()['job']
        self.assertEqual('Полное пользовательское ТЗ.', job['source'])
        self.assertEqual('<p>Материал готов.</p>', job['html'])
        self.assertNotIn('metadata', job)
        self.assertNotIn('session_hash', job)
        self.assertNotIn('private-fixture', first.text)
        self.assertNotIn('brand', first.json())
        for source in (' ', 'x' * 60001, '\ud800'):
            self.assertEqual(422, self.generate(source).status_code)

    def test_reset_and_logout_clear_only_current_session_jobs_and_recheck_csrf(self):
        self.login()
        self.generate('Первый материал')
        first_job = next(iter(self.db.jobs))
        second = TestClient(self.app, base_url='https://testserver')
        self.addCleanup(second.close)
        auth = self.login(client=second).json()
        headers = {'x-csrf-token': auth['csrf_token']}
        self.assertEqual(202, second.post(other_auth.BASE + '/api/generate', json={'source': 'Другой материал'}, headers=headers).status_code)
        self.assertEqual(403, self.client.post(other_auth.BASE + '/api/reset').status_code)
        self.assertEqual(200, self.client.post(other_auth.BASE + '/api/reset', headers=self.headers).status_code)
        self.assertNotIn(first_job, self.db.jobs)
        self.assertEqual('Другой материал', second.get(other_auth.BASE + '/api/state').json()['job']['source'])
        self.assertEqual(200, self.client.post(other_auth.BASE + '/api/logout', headers=self.headers).status_code)
        self.assertEqual(401, self.state().status_code)
        self.assertEqual(200, second.get(other_auth.BASE + '/api/state').status_code)
        self.assertTrue(all('workspace' not in sql and 'news_jobs' not in sql and 'blog_jobs' not in sql for sql, _ in self.db.queries))

    def test_stale_authenticated_mutations_cannot_queue_or_reset_after_lock(self):
        self.login()
        self.db.revoke_on_lock = True
        self.assertEqual(401, self.generate().status_code)
        self.assertEqual({}, self.db.jobs)
        for row in self.db.sessions.values():
            row['live'] = True
        self.assertEqual(401, self.client.post(other_auth.BASE + '/api/reset', headers=self.headers).status_code)


class OtherGenerationTests(unittest.TestCase):
    def test_full_permanent_prompt_and_user_brief_use_single_sol_model_and_strict_schema(self):
        source = 'Напиши письмо. Пользовательское ТЗ полностью: ' + 'Ёж и рынок. ' * 1000
        payload = other.build_payload(source)
        brief = (Path(__file__).resolve().parents[1] / 'prompts/other.ru.txt').read_text(encoding='utf-8')
        self.assertIn(brief, payload['input'][0]['content'])
        self.assertEqual(source.strip(), payload['input'][1]['content'])
        self.assertEqual('gpt-6.2-sol', payload['model'])
        self.assertFalse(payload['store'])
        self.assertEqual({'effort': 'medium'}, payload['reasoning'])
        self.assertTrue(payload['text']['format']['strict'])
        self.assertEqual(other.SCHEMA, payload['text']['format']['schema'])
        self.assertNotIn('tools', payload)

    def test_sanitizer_preserves_useful_structure_while_normalizing_russian_typography(self):
        result = other.parse_document({'html': '<script>private-script</script><h3 onclick="bad()">Ёж — раздел</h3>'
            '<p>“ёлка” <strong>важно <em>ещё</em></strong>. Don\'t change риск-менеджмент.</p>'
            '<ul><li>Первый пункт</li></ul><blockquote>Цитата ― факт.</blockquote>'})
        self.assertIn('<h3>Еж – раздел</h3>', result['html'])
        self.assertIn('<strong>', result['html'])
        self.assertIn('<em>', result['html'])
        self.assertIn('<ul><li>', result['html'])
        self.assertIn('«елка»', result['text'])
        self.assertIn("Don't change риск-менеджмент.", result['text'])
        for marker in ('ё', 'Ё', '—', '―', 'private-script', 'onclick'):
            self.assertNotIn(marker, result['html'])

    def test_requested_table_and_english_wording_survive_sanitization_without_attributes(self):
        result = other.parse_document({'html': '<p>English summary.</p><table style="width:100%"><caption>Prices</caption>'
            '<tr><th onclick="bad()">Code</th><th>Price</th></tr><tr><td>EUR/USD</td><td>1.25</td></tr></table>'})
        self.assertIn('<table>', result['html'])
        self.assertIn('<caption>Prices</caption>', result['html'])
        self.assertIn('<td>EUR/USD</td><td>1.25</td>', result['html'])
        self.assertIn('English summary.', result['text'])
        self.assertIn('Code\tPrice', result['text'])
        self.assertIn('EUR/USD\t1.25', result['text'])
        self.assertNotIn('style=', result['html'])
        self.assertNotIn('onclick=', result['html'])

    def test_first_usable_short_response_stops_without_editorial_length_or_variant_rewrites(self):
        with mocked([response(body({'html': '<p>Ёж — готов.</p>'}))]) as (client, _, _, _), \
                patch('backend.other._read_key', return_value='offline-other-key'):
            result = other.generate_other('Напиши короткую заметку.')
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual('Еж – готов.', result['text'])
        self.assertEqual(1, len(result['metadata']['attempts']))
        self.assertNotIn('length', result['metadata'])

    def test_four_technical_attempts_keep_same_request_and_never_switch_provider(self):
        with mocked([response(status=503)] * 3 + [response(body({'html': '<p>Готово.</p>'}))]) as (client, _, _, _), \
                patch('backend.other._read_key', return_value='offline-other-key'):
            result = other.generate_other('Полное ТЗ')
        calls = client.stream.call_args_list
        self.assertEqual(4, len(calls))
        self.assertTrue(all(call.kwargs['json'] == calls[0].kwargs['json'] for call in calls))
        self.assertEqual(['gpt-6.2-sol'] * 4, [a['model'] for a in result['metadata']['attempts']])
        with mocked([response(status=503)] * 4) as (client, _, _, _), patch('backend.other._read_key', return_value='offline-other-key'):
            with self.assertRaises(GenerationError):
                other.generate_other('Полное ТЗ')
        self.assertEqual(4, client.stream.call_count)

    def test_empty_html_is_technical_failure_but_refusal_stops_without_retry(self):
        with mocked([response(body({'html': '<script>hidden-only</script>'})), response(body({'html': '<p>Готово.</p>'}))]) as (client, _, _, _), \
                patch('backend.other._read_key', return_value='offline-other-key'):
            result = other.generate_other('ТЗ')
        self.assertEqual(2, client.stream.call_count)
        self.assertEqual('format_error', result['metadata']['attempts'][0]['outcome'])
        refused = {'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'private-refusal'}]}]}
        with mocked([response(refused)]) as (client, _, _, _), patch('backend.other._read_key', return_value='offline-other-key'):
            with self.assertRaises(GenerationError) as caught:
                other.generate_other('ТЗ')
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual('blocked', caught.exception.metadata['attempts'][0]['outcome'])
        self.assertNotIn('private-refusal', str(caught.exception))

    def test_invalid_brief_and_cancelled_session_never_read_key_or_call_model(self):
        for source in (' ', 'x' * 60001, '\ud800'):
            with self.subTest(source=source[:20]), self.assertRaises(ValidationError):
                other.SourceBody(source=source)
        with mocked([]) as (client, _, _, _), patch('backend.other._read_key') as key:
            with self.assertRaises(GenerationCancelled):
                other.generate_other('ТЗ', still_active=lambda: False)
        key.assert_not_called()
        client.stream.assert_not_called()


class OtherPrivacyTests(unittest.TestCase):
    def test_guest_application_never_registers_other_routes(self):
        from backend import guest
        main = Path(__file__).resolve().parents[1] / 'backend/main.py'
        with tempfile.TemporaryDirectory() as frontend:
            (Path(frontend) / 'assets').mkdir()
            spec = importlib.util.spec_from_file_location('backend._other_guest_fixture', main)
            module = importlib.util.module_from_spec(spec)
            with patch.dict(sys.modules, {spec.name: module}), patch.object(guest, 'GUEST_MODE', True), \
                    patch.dict(os.environ, {'FRONTEND_DIST': frontend}):
                spec.loader.exec_module(module)
            self.assertFalse(any(getattr(route, 'path', '').startswith('/blog/other') for route in module.app.routes))

class OtherWorkerTests(unittest.TestCase):
    def test_claim_uses_only_other_jobs_and_current_site_credential_version(self):
        current = site_access.Credential('a' * 32, 'offline-unused-hash')
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.side_effect = [Result(), Result({'id': 'other-job'})]
        with patch('backend.other_worker.connect', return_value=db), patch('backend.site_access.load', return_value=current):
            self.assertEqual({'id': 'other-job'}, other_worker.claim())
        cleanup, claim = db.execute.call_args_list
        self.assertEqual((other_worker.INTERRUPTED, current.version), cleanup.args[1])
        self.assertEqual((current.version,), claim.args[1])
        self.assertIn('SKIP LOCKED', claim.args[0])
        for call in (cleanup, claim):
            self.assertIn('other_sessions', call.args[0])
            self.assertIn('credential_version', call.args[0])
            self.assertNotIn('news_jobs', call.args[0])
            self.assertNotIn('blog_jobs', call.args[0])
            self.assertNotIn('workspace', call.args[0])

    def test_revoked_credentials_cannot_renew_or_commit_and_final_rotation_rolls_back(self):
        current = site_access.Credential('a' * 32, 'offline-unused-hash')
        db = MagicMock()
        db.__enter__.return_value = db
        stale = {'status': 'running', 'valid': True, 'session_valid': True, 'credential_version': ''}
        db.execute.side_effect = [Result({'id': 'other-job'}), Result(stale)]
        with patch('backend.other_worker.connect', return_value=db), patch('backend.site_access.load', return_value=current):
            self.assertFalse(other_worker.progress('other-job'))
        self.assertTrue(all(not call.args[0].lstrip().startswith('UPDATE') for call in db.execute.call_args_list))
        db = MagicMock()
        db.__enter__.return_value = db
        db.execute.side_effect = [Result({'id': 'other-job'}),
            Result({**stale, 'credential_version': current.version}), Result({'lease_until': 'original-lease'}),
            Result({'id': 'other-job'}), Result({'valid': True, 'credential_version': 'b' * 32})]
        result = {'html': '<p>Готово.</p>', 'text': 'Готово.', 'metadata': {'attempts': []}}
        with patch('backend.other_worker.connect', return_value=db), patch('backend.site_access.load', return_value=current):
            self.assertFalse(other_worker.finish('other-job', result=result))
        db.rollback.assert_called_once()
        self.assertIn('credential_version', db.execute.call_args.args[0])
        self.assertEqual(('original-lease', 'other-job', 'succeeded'), db.execute.call_args.args[1])

    def test_execute_passes_full_brief_and_lease_callbacks_but_never_publishes_cancelled_work(self):
        job = {'id': 'other-job', 'source': 'Полное ТЗ без карточек и чужих материалов.'}
        result = {'html': '<p>Готово.</p>', 'text': 'Готово.', 'metadata': {'attempts': []}}
        lease = MagicMock()
        lease.lost.is_set.return_value = False
        manager = MagicMock()
        manager.__enter__.return_value = lease
        with patch('backend.other_worker.Lease', return_value=manager), \
                patch('backend.other_worker.generate_other', return_value=result) as generate, \
                patch('backend.other_worker.finish') as finish:
            other_worker.execute(job)
        generate.assert_called_once_with(job['source'], still_active=lease.active, on_progress=lease.set_phase)
        finish.assert_called_once_with(job['id'], result=result)
        with patch('backend.other_worker.Lease', return_value=manager), \
                patch('backend.other_worker.generate_other', side_effect=GenerationCancelled()), \
                patch('backend.other_worker.finish') as finish:
            other_worker.execute(job)
        finish.assert_not_called()
        def lose_lease(*args, **kwargs):
            lease.lost.is_set.return_value = True
            return result
        with patch('backend.other_worker.Lease', return_value=manager), \
                patch('backend.other_worker.generate_other', side_effect=lose_lease), \
                patch('backend.other_worker.finish') as finish:
            other_worker.execute(job)
        finish.assert_not_called()
