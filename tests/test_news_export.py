"""News-to-Formats boundary: synthetic sessions, drafts and bridge responses only."""
import copy
import json
import os
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend import news_auth, news_export, site_access
from backend.security import token_hash


JOB = UUID('00000000-0000-0000-0000-000000000071')
OTHER = UUID('00000000-0000-0000-0000-000000000072')
TOKEN, CSRF = 'offline-news-token', 'offline-news-csrf'
KEY = 'offline-formats-bridge-key'
DOC = 'https://docs.google.com/document/d/example-doc-id/edit'
BASE = '/blog/news/api/export'


def remote(status=200, body=None):
    value = MagicMock(status_code=status)
    value.json.return_value = {'status': 'queued'} if body is None else body
    return value


class Result:
    def __init__(self, row=None):
        self.row = copy.deepcopy(row)

    def fetchone(self):
        return copy.deepcopy(self.row)


class Database:
    def __init__(self):
        self.queries = []
        self.auth = {'token_hash': token_hash(TOKEN), 'csrf_token': CSRF, 'credential_version': ''}
        self.live = True
        self.revoke_on_lock = False
        self.jobs = {JOB: {'id': JOB, 'session_hash': self.auth['token_hash'], 'status': 'succeeded'},
                     OTHER: {'id': OTHER, 'session_hash': 'other-news-session', 'status': 'succeeded'}}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = ' '.join(sql.split())
        self.queries.append((sql, params))
        if sql == news_auth.LOCK:
            if self.revoke_on_lock:
                self.live = False
            return Result()
        if sql.startswith(('SELECT * FROM news_sessions', 'SELECT csrf_token FROM news_sessions')):
            return Result(self.auth if self.live and params[0] == self.auth['token_hash'] else None)
        if sql == "SELECT id FROM news_jobs WHERE id=%s AND session_hash=%s AND status='succeeded'":
            row = self.jobs.get(params[0])
            return Result({'id': row['id']} if row and row['session_hash'] == params[1] and row['status'] == 'succeeded' else None)
        raise AssertionError('Unexpected database access: ' + sql)


class DraftTests(unittest.TestCase):
    def test_safe_paragraphs_and_nested_bold_italic_preserve_user_edited_wording(self):
        draft = news_export.approved_draft('  Название\n темы  ',
            '<h3>Раздел</h3><p>Цена <b>акции <i>растет</i></b>.</p><div>Ёж — "цитата".<br>Третий абзац</div>')
        self.assertEqual('Название темы', draft['title'])
        self.assertEqual([
            {'runs': [{'text': 'Раздел', 'bold': False, 'italic': False}]},
            {'runs': [{'text': 'Цена ', 'bold': False, 'italic': False},
                      {'text': 'акции ', 'bold': True, 'italic': False},
                      {'text': 'растет', 'bold': True, 'italic': True},
                      {'text': '.', 'bold': False, 'italic': False}]},
            {'runs': [{'text': 'Ёж — "цитата".', 'bold': False, 'italic': False}]},
            {'runs': [{'text': 'Третий абзац', 'bold': False, 'italic': False}]},
        ], draft['paragraphs'])
        self.assertNotIn('heading', json.dumps(draft))

    def test_unsafe_markup_attributes_and_invisible_content_never_reach_payload(self):
        html = ('<script>private-script</script><style>private-style</style>'
                '<iframe>private-frame</iframe><svg><text>private-svg</text></svg>'
                '<form>private-form</form><p onclick="private-attribute" style="background:url(https://evil.example)">'
                'Текст <a href="javascript:private-link">ссылки</a><img src="https://evil.example/secret">'
                '<strong> и факт</strong><!-- private-comment --></p>')
        draft = news_export.approved_draft('', html)
        self.assertEqual('Текст ссылки и факт', ''.join(run['text'] for run in draft['paragraphs'][0]['runs']))
        encoded = json.dumps(draft, ensure_ascii=False)
        for marker in ('private-', 'evil.example', 'onclick', 'style', 'javascript:', '<img', '<script'):
            self.assertNotIn(marker, encoded)
        for paragraph in draft['paragraphs']:
            self.assertEqual({'runs'}, set(paragraph))
            for run in paragraph['runs']:
                self.assertEqual({'text', 'bold', 'italic'}, set(run))
                self.assertIs(type(run['bold']), bool)
                self.assertIs(type(run['italic']), bool)

    def test_inclusive_1500_limit_counts_selected_title_and_normalized_visible_spaces(self):
        for title in ('', 'Заголовок'):
            with self.subTest(title=title):
                allowed = 1500 - len(title) - bool(title)
                html = '<p><strong>а</strong>' + 'б' * (allowed - 1) + '</p>'
                self.assertEqual(title, news_export.approved_draft(title, html)['title'])
                with self.assertRaises(HTTPException) as caught:
                    news_export.approved_draft(title, html.replace('</p>', 'в</p>'))
                self.assertEqual(422, caught.exception.status_code)
        draft = news_export.approved_draft('  Один   заголовок  ', '<p>Цена&nbsp;акции</p><p>10 &amp; рост</p>')
        self.assertEqual('Один заголовок', draft['title'])
        self.assertEqual(['Цена акции', '10 & рост'], [''.join(r['text'] for r in p['runs']) for p in draft['paragraphs']])

    def test_empty_visible_content_is_rejected_and_deep_markup_does_not_recurse(self):
        for html in (' ', '<p><br></p>', '<script>only private-script</script>', '<!-- only comment -->'):
            with self.subTest(html=html), self.assertRaises(HTTPException) as caught:
                news_export.approved_draft('', html)
            self.assertEqual(422, caught.exception.status_code)
        draft = news_export.approved_draft('', '<b>' * 2000 + '<p>Текст</p>' + '</b>' * 2000)
        self.assertEqual([{'runs': [{'text': 'Текст', 'bold': True, 'italic': False}]}], draft['paragraphs'])


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        app = FastAPI()
        @app.exception_handler(RequestValidationError)
        async def invalid(request, exc):
            return JSONResponse({'detail': 'Проверьте поля.'}, status_code=422)
        news_export.install_routes(app, news_auth.BASE, news_auth.session, news_auth.authorize_mutation)
        self.client = TestClient(app, base_url='https://testserver')
        self.addCleanup(self.client.close)
        self.client.cookies.set(news_auth.COOKIE, TOKEN, path=news_auth.BASE)
        self.headers = {'x-csrf-token': CSRF}
        for target in ('backend.news_export.connect', 'backend.news_auth.connect'):
            value = patch(target, return_value=self.db)
            value.start()
            self.addCleanup(value.stop)
        env = patch.dict(os.environ, {'NEWS_FORMATS_BRIDGE_KEY_FILE': '/test/fixture-bridge-key', 'SITE_ACCESS_FILE': ''})
        env.start()
        self.addCleanup(env.stop)
        key = patch('backend.news_export.Path.read_text', return_value=KEY)
        self.key = key.start()
        self.addCleanup(key.stop)
        transport = patch('backend.news_export.httpx.Client')
        self.factory = transport.start()
        self.addCleanup(transport.stop)
        self.bridge = self.factory.return_value.__enter__.return_value
        self.bridge.request.return_value = remote()

    def submit(self, **updates):
        body = {'job_id': str(JOB), 'title': 'Название', 'html': '<p><strong>Факт</strong> и описание.</p>'}
        body.update(updates)
        return self.client.post(BASE, content=json.dumps(body), headers={**self.headers, 'content-type': 'application/json'})

    def status(self, job=JOB):
        return self.client.get(BASE, params={'job_id': str(job)})

    def retry(self, **updates):
        return self.client.post(BASE + '/retry', json={'job_id': str(JOB), **updates}, headers=self.headers)

    def test_authentication_csrf_and_other_section_cookies_cannot_export_or_poll(self):
        self.client.cookies.clear()
        for cookie in ('mexico_agents_session', 'mexico_agents_guest_session', 'blog_session', 'ya_session'):
            self.client.cookies.set(cookie, TOKEN)
        self.assertEqual(401, self.submit().status_code)
        self.assertEqual(401, self.status().status_code)
        self.assertEqual(401, self.retry().status_code)
        self.client.cookies.set(news_auth.COOKIE, TOKEN, path=news_auth.BASE)
        self.headers = {}
        self.assertEqual(403, self.submit().status_code)
        self.assertEqual(403, self.retry().status_code)
        self.bridge.request.assert_not_called()
        self.key.assert_not_called()

    def test_only_own_succeeded_job_can_be_submitted_polled_or_retried(self):
        for status in ('queued', 'running', 'failed', 'missing', 'foreign'):
            with self.subTest(status=status):
                self.db.jobs[JOB]['status'] = status if status not in {'missing', 'foreign'} else 'succeeded'
                job = OTHER if status == 'foreign' else UUID(int=73) if status == 'missing' else JOB
                self.assertEqual(404, self.submit(job_id=str(job)).status_code)
                self.assertEqual(404, self.status(job).status_code)
                self.assertEqual(404, self.retry(job_id=str(job)).status_code)
        self.bridge.request.assert_not_called()
        self.key.assert_not_called()

    def test_stale_session_after_mutation_lock_and_rotated_site_password_make_no_delivery(self):
        self.db.revoke_on_lock = True
        self.assertEqual(401, self.submit().status_code)
        self.db.live = True
        self.assertEqual(401, self.retry().status_code)
        self.db.revoke_on_lock = False
        self.db.live = True
        with patch('backend.site_access.load', return_value=site_access.Credential('a' * 32, 'offline-unused-hash')):
            self.assertEqual(401, self.submit().status_code)
            self.assertEqual(401, self.status().status_code)
        self.bridge.request.assert_not_called()

    def test_submit_passes_only_approved_draft_and_actual_news_uuid_without_database_mutations(self):
        html = '<p>Измененный <strong>пользователем</strong> текст.</p><script>private-script</script>'
        result = self.submit(html=html, request_id=str(OTHER), source='private-source', metadata={'key': 'private-key'})
        self.assertEqual(202, result.status_code, result.text)
        self.assertEqual({'status': 'queued'}, result.json())
        call = self.bridge.request.call_args
        self.assertEqual(('POST', news_export.FORMATS), call.args)
        self.assertEqual({'request_id': str(JOB), **news_export.approved_draft('Название', html)}, call.kwargs['json'])
        self.assertEqual({'Authorization': 'Bearer ' + KEY}, call.kwargs['headers'])
        for marker in ('private-script', 'private-source', 'private-key', TOKEN, CSRF):
            self.assertNotIn(marker, json.dumps(call.kwargs['json'], ensure_ascii=False))
        self.assertFalse(any(sql.startswith(('INSERT', 'UPDATE', 'DELETE', 'ALTER')) for sql, _ in self.db.queries))
        self.assertFalse(self.factory.call_args.kwargs['follow_redirects'])
        self.assertFalse(self.factory.call_args.kwargs['trust_env'])
        self.assertEqual(8, self.factory.call_args.kwargs['timeout'].read)
        self.assertEqual(3, self.factory.call_args.kwargs['timeout'].connect)

    def test_identical_resubmission_uses_same_job_id_and_changed_draft_preserves_conflict(self):
        self.bridge.request.side_effect = [remote(201), remote(200), remote(409, {'error': 'private-provider-error'})]
        self.assertEqual(202, self.submit().status_code)
        self.assertEqual(202, self.submit().status_code)
        first, second = self.bridge.request.call_args_list
        self.assertEqual(first.kwargs['json'], second.kwargs['json'])
        result = self.submit(html='<p>Другой отредактированный текст.</p>')
        self.assertEqual(409, result.status_code)
        self.assertNotIn('private-provider-error', result.text)
        self.assertEqual(str(JOB), self.bridge.request.call_args.kwargs['json']['request_id'])

    def test_status_is_durable_by_job_id_and_does_not_require_previous_process_state(self):
        self.bridge.request.return_value = remote(body={'status': 'done', 'url': DOC + '?private-query=fixture#section', 'private': 'not-public'})
        for _ in range(2):
            result = self.status()
            self.assertEqual(200, result.status_code)
            self.assertEqual({'status': 'done', 'url': DOC}, result.json())
        self.assertTrue(all(call.args == ('GET', news_export.FORMATS + '/' + str(JOB)) for call in self.bridge.request.call_args_list))
        self.assertTrue(all('json' not in call.kwargs for call in self.bridge.request.call_args_list))
        self.bridge.request.return_value = remote(404)
        self.assertIsNone(self.status().json())
        self.assertEqual(422, self.client.get(BASE).status_code)

    def test_all_queue_states_are_allowlisted_and_internal_errors_are_fixed(self):
        for status in ('queued', 'writing', 'exporting', 'done', 'failed'):
            with self.subTest(status=status):
                self.bridge.request.return_value = remote(body={'status': status, 'url': DOC, 'error': KEY, 'retryable': True, 'payload': TOKEN})
                result = self.status()
                self.assertEqual(200, result.status_code)
                public = result.json()
                self.assertEqual(status, public['status'])
                self.assertNotIn(KEY, result.text)
                self.assertNotIn(TOKEN, result.text)
                if status != 'done':
                    self.assertNotIn('url', public)
                if status == 'failed':
                    self.assertTrue(public['retryable'])
                    self.assertIn('повторить доставку', public['error'])
        self.bridge.request.return_value = remote(body={'status': 'failed', 'retryable': 'true', 'error': KEY})
        self.assertFalse(self.status().json()['retryable'])

    def test_delivery_retry_sends_only_existing_id_and_never_rewrites_or_regenerates(self):
        with patch('backend.news.generate_news') as generate, patch('backend.openai_responses.read_key') as model_key:
            self.assertEqual(202, self.retry(html='<p>Не отправлять этот новый текст.</p>', title='Не менять').status_code)
        call = self.bridge.request.call_args
        self.assertEqual(('POST', news_export.FORMATS + '/' + str(JOB) + '/retry'), call.args)
        self.assertNotIn('json', call.kwargs)
        generate.assert_not_called()
        model_key.assert_not_called()
        for status, expected in ((409, 409), (404, 404)):
            self.bridge.request.return_value = remote(status, {'error': 'private-provider-error'})
            result = self.retry()
            self.assertEqual(expected, result.status_code)
            self.assertNotIn('private-provider-error', result.text)

    def test_invalid_drafts_never_contact_formats_or_read_bridge_key(self):
        for changes in ({'job_id': 'not-uuid'}, {'html': ''}, {'html': '<script>only hidden</script>'},
                        {'html': '<p>' + 'а' * 1501 + '</p>'}, {'html': 'x' * 24001},
                        {'title': 'x' * 1501}, {'html': '\ud800'}, {'html': '<p>bad\x00text</p>'}):
            with self.subTest(changes=changes):
                self.assertEqual(422, self.submit(**changes).status_code)
        self.bridge.request.assert_not_called()
        self.key.assert_not_called()

    def test_disabled_missing_key_timeout_and_http_errors_are_safe_without_fallback(self):
        with patch.dict(os.environ, {'NEWS_FORMATS_BRIDGE_KEY_FILE': ''}):
            self.assertEqual(404, self.submit().status_code)
            self.assertEqual(404, self.status().status_code)
            self.assertEqual(404, self.retry().status_code)
        self.bridge.request.assert_not_called()
        with patch('backend.news_export.Path.read_text', side_effect=OSError(KEY)):
            self.assertEqual(503, self.submit().status_code)
        self.bridge.request.assert_not_called()
        for failure in (httpx.ReadTimeout(KEY), httpx.ConnectError(KEY)):
            self.bridge.request.side_effect = failure
            result = self.submit()
            self.assertEqual(503, result.status_code)
            self.assertNotIn(KEY, result.text)
        self.bridge.request.side_effect = None
        for remote_status, public_status in ((424, 503), (503, 503), (401, 502), (500, 502)):
            self.bridge.request.return_value = remote(remote_status, {'error': KEY})
            result = self.submit()
            self.assertEqual(public_status, result.status_code)
            self.assertNotIn(KEY, result.text)

    def test_only_canonical_google_document_urls_can_be_returned(self):
        invalid = ('http://docs.google.com/document/d/example-doc-id/edit',
                   'https://docs.google.com.evil.example/document/d/example-doc-id/edit',
                   'https://docs.google.com@evil.example/document/d/example-doc-id/edit',
                   'https://docs.google.com/spreadsheets/d/example-doc-id/edit',
                   'https://docs.google.com/document/d/../../evil', 'javascript:alert(1)', None)
        for url in invalid:
            with self.subTest(url=url):
                self.bridge.request.return_value = remote(body={'status': 'done', 'url': url})
                result = self.status()
                self.assertEqual(502, result.status_code)
                self.assertNotIn(str(url), result.text)
        for body in ({'status': 'unknown', 'error': KEY}, {'status': []}, [], None):
            self.bridge.request.return_value = remote(body=body)
            if body is None:
                self.bridge.request.return_value.json.return_value = None
            self.assertEqual(502, self.status().status_code)
