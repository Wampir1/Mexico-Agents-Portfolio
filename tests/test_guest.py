"""Guest lifetime, fail-closed configuration and safe credential handoff."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import guest, guest_cleanup
from backend.security import password_hash, password_matches


class GuestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for module in (guest, guest_cleanup):
            p = patch.object(module, 'ACCESS_DIR', self.root);p.start();self.addCleanup(p.stop)
        self.deadline = datetime.now(timezone.utc) + timedelta(days=7)
        self.write('lifecycle', {'expires_at': self.deadline.isoformat()})
        self.write('credentials', {'login': 'colleague', 'password_hash': password_hash('technical-fixture-password'), 'version': 'v1'})

    def write(self, name, data):
        (self.root / (name + '.json')).write_text(json.dumps(data), encoding='utf-8')

    def test_owner_ignores_guest_expiration(self):
        with patch.object(guest, 'GUEST_MODE', False):
            (self.root / 'lifecycle.json').unlink()
            self.assertTrue(guest.access_open())

    def test_guest_requires_future_aware_deadline_and_credential_file(self):
        with patch.object(guest, 'GUEST_MODE', True):
            self.assertTrue(guest.access_open())
            self.write('lifecycle', {'expires_at': (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()})
            self.assertFalse(guest.access_open())
            self.write('lifecycle', {'expires_at': '2030-01-01T00:00:00'})
            self.assertFalse(guest.access_open())
            self.write('lifecycle', {'expires_at': self.deadline.isoformat()})
            (self.root / 'credentials.json').unlink()
            self.assertFalse(guest.access_open())
            with self.assertRaises(HTTPException) as error:guest.credentials()
            self.assertEqual(410, error.exception.status_code)

    def test_lease_bound_to_deadline_and_owner_unchanged(self):
        with patch.object(guest, 'GUEST_MODE', True):
            self.assertIn(self.deadline.isoformat(), guest.lease_sql())
            self.assertIn('LEAST', guest.lease_sql())
        with patch.object(guest, 'GUEST_MODE', False):
            self.assertEqual("clock_timestamp()+interval '30 seconds'", guest.lease_sql())

    def test_guest_credentials_remain_separate_while_brand_matches_owner(self):
        with patch.object(guest, 'GUEST_MODE', True):
            self.assertEqual('colleague', guest.credentials()[0])
            self.assertEqual('DemoDesk', guest.runtime_config(guest.GUEST_BASE, 'colleague')['brand'])
        with patch.object(guest, 'GUEST_MODE', False):
            self.assertEqual('DemoDesk', guest.runtime_config('/mexico_agents', 'owner')['brand'])

    def test_cleanup_refuses_owner_and_keeps_credentials_before_deadline(self):
        with patch.object(guest_cleanup, 'GUEST_MODE', False), patch.object(guest_cleanup, 'connect') as db:
            with self.assertRaises(RuntimeError):guest_cleanup.cleanup_once()
            db.assert_not_called()
        with patch.object(guest_cleanup, 'GUEST_MODE', True), patch.dict('os.environ', {'DATABASE_HOST': 'mexico-guest-db', 'DATABASE_NAME': 'mexico_agents_guest'}):
            self.assertFalse(guest_cleanup.cleanup_once())
            self.assertTrue((self.root / 'credentials.json').exists())

    def test_expired_cleanup_deletes_both_secret_files_even_if_database_is_down(self):
        self.write('handoff', {'password': 'technical-fixture-password'})
        self.write('lifecycle', {'expires_at': '2000-01-01T00:00:00+00:00'})
        with patch.object(guest_cleanup, 'GUEST_MODE', True), patch.dict('os.environ', {'DATABASE_HOST': 'mexico-guest-db', 'DATABASE_NAME': 'mexico_agents_guest'}), patch.object(guest_cleanup, 'connect', side_effect=RuntimeError()):
            with self.assertRaises(RuntimeError):guest_cleanup.cleanup_once()
        self.assertFalse((self.root/'credentials.json').exists())
        self.assertFalse((self.root/'handoff.json').exists())

    def owner_client(self):
        app = FastAPI()
        def auth():return {'token_hash': 'fixture', 'csrf_token': 'fixture'}
        guest.install_owner_routes(app, '/mexico_agents', auth, lambda db, auth: None)
        return TestClient(app)

    def test_handoff_is_owner_only_once_and_reset_does_not_extend_deadline(self):
        self.write('handoff', {'password': 'technical-fixture-password'})
        original = (self.root/'lifecycle.json').read_text()
        with patch.object(guest, 'GUEST_MODE', False), patch.dict('os.environ', {'GUEST_ENABLED':'true'}), patch.object(guest, 'connect', return_value=MagicMock()):
            with self.owner_client() as client:
                state = client.get('/mexico_agents/api/guest-access').json()
                self.assertNotIn('password', state)
                self.assertEqual(200, client.post('/mexico_agents/api/guest-access/reveal').status_code)
                self.assertEqual(409, client.post('/mexico_agents/api/guest-access/reveal').status_code)
                reset = client.post('/mexico_agents/api/guest-access/password').json()
        record = json.loads((self.root/'credentials.json').read_text())
        self.assertTrue(password_matches(reset['password'], record['password_hash']))
        self.assertNotIn(reset['password'], (self.root/'credentials.json').read_text())
        self.assertNotEqual('v1', record['version'])
        self.assertEqual(original, (self.root/'lifecycle.json').read_text())

    def test_guest_exposes_no_owner_management_routes(self):
        with patch.object(guest, 'GUEST_MODE', True), patch.dict('os.environ', {'GUEST_ENABLED':'true'}):
            with self.owner_client() as client:
                self.assertEqual(404, client.get('/mexico_agents/api/guest-access').status_code)

    def test_cleanup_stays_alive_after_deletion_for_daemon_restart_policy(self):
        with patch.object(guest_cleanup, 'cleanup_once', return_value=True) as cleanup, patch.object(guest_cleanup.time, 'sleep', side_effect=[None, SystemExit]):
            with self.assertRaises(SystemExit):guest_cleanup.main()
        cleanup.assert_called_once()

    def test_guest_uses_same_full_brief_and_retry_rules_with_own_brand(self):
        from backend import generation
        from tests.test_generation import mocked, response, source
        with mocked([response(status=503), response(status=503), response()]) as (client, _, _, _):
            generation.generate_articles(source())
        payloads = [call.kwargs['json'] for call in client.stream.call_args_list]
        self.assertEqual(payloads[0], payloads[1])
        self.assertEqual(payloads[1], payloads[2])
        brief = payloads[0]['input'][0]['content']
        self.assertIn('Spell the brand exactly “DemoDesk”', brief)
        self.assertIn('a DemoDesk analyst', brief)
        self.assertNotIn('SampleDesk', brief)
