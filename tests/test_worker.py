"""Worker lease tests use an in-memory SQL stand-in; no database or secrets."""
import asyncio
import json
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from backend import worker
from tests.source_fixtures import START, config


class Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class MemoryDatabase:
    """Record writes and model the actual thirty-second lease."""
    def __init__(self, final_valid=None):
        self.queries = []
        self.lock = threading.Lock()
        self.deadline = time.monotonic() + 30
        self.renewals = 0
        self.final_valid = final_valid
        self.expire_on_lock = False
        self.expire_on_write = None
        self.rollbacks = 0
        self.status = "running"

    def rollback(self):
        self.rollbacks += 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        with self.lock:
            self.queries.append((sql, params))
            if sql == "SELECT id FROM jobs WHERE id=%s FOR UPDATE":
                if self.expire_on_lock:
                    self.deadline = time.monotonic() - 1
                return Result({"id": "fixture-job"})
            if self.expire_on_write and sql.startswith(self.expire_on_write):
                self.deadline = time.monotonic() - 1
            if sql.startswith("UPDATE jobs SET lease_until="):
                self.renewals += 1
                if time.monotonic() > self.deadline:
                    return Result(None)
                self.deadline = time.monotonic() + 30
                return Result({"id": "fixture-job"})
            if sql.startswith("UPDATE jobs SET phase="):
                if time.monotonic() > self.deadline:
                    return Result(None)
                self.deadline = time.monotonic() + 30
                return Result({"id": "fixture-job"})
            if sql.startswith("SELECT status,lease_until"):
                valid = self.final_valid if self.final_valid is not None else time.monotonic() <= self.deadline
                return Result({"status": self.status, "valid": valid})
            if sql.startswith(("UPDATE jobs SET status='succeeded'", "UPDATE jobs SET status='failed'")):
                return Result({"id": "fixture-job"} if time.monotonic() <= self.deadline else None)
            return Result(None)


class WorkerLeaseTests(unittest.TestCase):
    def setUp(self):
        self.job = {"id": "fixture-job", "kind": "search", "created_at": START}
        self.settings = config(15)
        self.audit = {"articles": [], "originals": [], "feeds": [{"status": "ok"}], "skipped": []}
        self.selection = {"cards": [], "skipped": [], "explanation": "Нет значимых событий."}

    def test_logout_after_first_phase_cannot_restore_search_link_or_call_model(self):
        database = MemoryDatabase()
        original_execute = database.execute

        def execute(sql, params=None):
            result = original_execute(sql, params)
            if sql.startswith("UPDATE jobs SET phase="):
                database.status = "failed"  # Logout committed after progress.
            return result

        with patch("backend.worker.connect", return_value=database), \
                patch.object(database, "execute", side_effect=execute), \
                patch("backend.worker.Path.read_text", return_value=json.dumps(self.settings)), \
                patch("backend.worker.collect_sources") as collect, \
                patch("backend.worker.select_cards") as model:
            worker.execute(self.job)
        collect.assert_not_called()
        model.assert_not_called()
        self.assertFalse(any(sql.startswith(("UPDATE workspace", "INSERT INTO search_runs"))
                             for sql, _ in database.queries))

    def test_actual_heartbeat_renews_during_long_collection_and_original_window_is_preserved(self):
        database = MemoryDatabase()

        async def slow_collection(started, settings):
            self.assertEqual(START, started)
            await asyncio.sleep(31.2)  # Crosses the actual 30-second lease and 5-second heartbeat.
            return self.audit

        with patch("backend.worker.connect", return_value=database), \
                patch("backend.worker.Path.read_text", return_value=json.dumps(self.settings)), \
                patch("backend.worker.collect_sources", side_effect=slow_collection), \
                patch("backend.worker.select_cards", return_value=self.selection) as model:
            worker.execute(self.job)
        self.assertGreaterEqual(database.renewals, 1)
        model.assert_called_once_with([])
        self.assertTrue(any(sql.startswith("UPDATE workspace SET cards=") for sql, _ in database.queries))
        renew_sql = next(sql for sql, _ in database.queries if sql.startswith("UPDATE jobs SET lease_until="))
        self.assertIn("status='running' AND lease_until>clock_timestamp()", renew_sql)
        insert = next(params for sql, params in database.queries if sql.startswith("INSERT INTO search_runs"))
        self.assertEqual(START, insert[1])
        self.assertEqual(8 * 3600, (insert[1] - insert[2]).total_seconds())

    def test_expired_job_at_final_lock_does_not_save_selection_or_cards(self):
        database = MemoryDatabase()

        async def collect(*args):
            return self.audit

        def select(*args):
            database.final_valid = False
            return self.selection

        with patch("backend.worker.connect", return_value=database), \
                patch("backend.worker.Path.read_text", return_value=json.dumps(self.settings)), \
                patch("backend.worker.collect_sources", side_effect=collect), \
                patch("backend.worker.select_cards", side_effect=select):
            worker.execute(self.job)
        forbidden = ("UPDATE search_runs SET selection=", "UPDATE workspace SET cards=",
                     "UPDATE jobs SET status='succeeded'")
        self.assertFalse(any(sql.startswith(forbidden) for sql, _ in database.queries))

    def test_lost_lease_after_collection_does_not_call_model_or_save_audit(self):
        database = MemoryDatabase()

        async def collect(*args):
            return self.audit

        with patch("backend.worker.connect", return_value=database), \
                patch("backend.worker.Path.read_text", return_value=json.dumps(self.settings)), \
                patch("backend.worker.collect_sources", side_effect=collect), \
                patch("backend.worker.select_cards") as model, patch("backend.worker.Lease") as lease_factory:
            lease_factory.return_value.__enter__.return_value.lost.is_set.return_value = True
            worker.execute(self.job)
        model.assert_not_called()
        self.assertFalse(any(sql.startswith("UPDATE search_runs SET audit=") for sql, _ in database.queries))
        self.assertFalse(any(sql.startswith("UPDATE workspace SET cards=") for sql, _ in database.queries))

    def test_failed_renewal_marks_lease_lost_and_cannot_resurrect_expired_job(self):
        for exception in (False, True):
            with self.subTest(exception=exception):
                database = MagicMock()
                database.__enter__.return_value = database
                database.execute.return_value.fetchone.return_value = None
                if exception:
                    database.execute.side_effect = RuntimeError("offline database failure")
                lease = worker.Lease("fixture-job")
                lease.stop = MagicMock()
                lease.stop.wait.return_value = False
                with patch("backend.worker.connect", return_value=database):
                    lease.renew()
                self.assertTrue(lease.lost.is_set())
                database.execute.assert_called_once()
                self.assertIn("FOR UPDATE", database.execute.call_args.args[0])

    def test_expiry_during_row_lock_prevents_progress_and_renewal(self):
        for operation in ("progress", "renew"):
            with self.subTest(operation=operation):
                database = MemoryDatabase()
                database.expire_on_lock = True
                with patch("backend.worker.connect", return_value=database):
                    if operation == "progress":
                        self.assertFalse(worker.progress("fixture-job", "phase"))
                    else:
                        lease = worker.Lease("fixture-job")
                        lease.stop = MagicMock()
                        lease.stop.wait.return_value = False
                        lease.renew()
                        self.assertTrue(lease.lost.is_set())
                self.assertEqual(2, len(database.queries))
                self.assertEqual("SELECT id FROM jobs WHERE id=%s FOR UPDATE", database.queries[0][0])
                self.assertIn("lease_until>clock_timestamp()", database.queries[1][0])
                self.assertNotIn("FOR UPDATE", database.queries[1][0])
                self.assertFalse(any(sql.startswith("UPDATE jobs") for sql, _ in database.queries))

    def test_expiry_while_writing_search_workspace_rolls_back_entire_final_transaction(self):
        database = MemoryDatabase()
        database.expire_on_write = "UPDATE workspace SET cards="

        async def collect(*args):
            return self.audit

        with patch("backend.worker.connect", return_value=database), \
                patch("backend.worker.Path.read_text", return_value=json.dumps(self.settings)), \
                patch("backend.worker.collect_sources", side_effect=collect), \
                patch("backend.worker.select_cards", return_value=self.selection):
            worker.execute(self.job)
        self.assertEqual(1, database.rollbacks)
        finish = next(sql for sql, _ in database.queries if sql.startswith("UPDATE jobs SET status='succeeded'"))
        self.assertIn("status='running' AND lease_until>clock_timestamp() RETURNING id", finish)


if __name__ == "__main__":
    unittest.main()
