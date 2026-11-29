"""Offline source linkage, generation persistence, formatting and real heartbeat."""
import copy
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from backend import worker
from backend.article_output import article_output
from backend.generation import GenerationCancelled, GenerationError, RETRY_MESSAGE
from backend.selection import SearchError
from tests.source_fixtures import START
from tests.test_worker import MemoryDatabase, Result


SOURCE = {"id": "chosen-original", "url": "https://publisher.example/original",
          "published_at": "2026-10-14T10:00:00+00:00", "title": "Original headline",
          "text": "Complete saved original, including facts absent from the Russian summary."}
CARD = {"id": SOURCE["id"], "url": SOURCE["url"], "title": "Краткий русский заголовок",
        "bullets": ["Это только резюме"], "technical": False}
PAIR = {"en": "<h2>English</h2><p>Text <em>DemoDesk</em>.</p>",
        "sp": "<h2>Español</h2><p>Texto <em>DemoDesk</em>.</p>",
        "metadata": {"model": "gpt-6.2-sol", "attempts": [{"number": 1, "outcome": "succeeded"}]}}


class GenerationDatabase(MemoryDatabase):
    def __init__(self, final_valid=None):
        super().__init__(final_valid=final_valid)
        self.run = {"audit": {"articles": [copy.deepcopy(SOURCE)],
                              "originals": [{**SOURCE, "text": "Unselected audit text"}]},
                    "selection": {"cards": [copy.deepcopy(CARD)]}}

    def execute(self, sql, params=None):
        if " ".join(sql.split()).startswith("SELECT audit,selection FROM search_runs"):
            with self.lock:
                self.queries.append((" ".join(sql.split()), params))
            return Result(copy.deepcopy(self.run))
        return super().execute(sql, params)


class GenerationWorkerTests(unittest.TestCase):
    def setUp(self):
        self.database = GenerationDatabase()
        self.job = {"id": "generation-job", "kind": "generate", "created_at": START,
                    "payload": {"card_id": SOURCE["id"], "search_job_id": "associated-search-job",
                                "technical": False}}
        self.connect = patch("backend.worker.connect", side_effect=lambda: self.database)
        self.connect.start()
        self.addCleanup(self.connect.stop)

    def writes(self, prefix):
        return [(sql, params) for sql, params in self.database.queries if sql.startswith(prefix)]

    def assert_no_results(self):
        self.assertFalse(self.writes("UPDATE workspace"))
        self.assertFalse(any("results=" in sql for sql, _ in self.writes("UPDATE generation_runs")))
        self.assertFalse(self.writes("UPDATE jobs SET status='succeeded'"))

    def test_execute_reads_linked_original_and_saves_both_languages_with_source_and_metadata(self):
        def generate(source, still_active):
            self.assertTrue(still_active())
            self.assertEqual(SOURCE, source)
            self.assertNotEqual(CARD["title"], source["title"])
            return copy.deepcopy(PAIR)

        with patch("backend.worker.generate_articles", side_effect=generate) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assertEqual(("associated-search-job",), self.writes("SELECT audit,selection")[0][1])
        insert = self.writes("INSERT INTO generation_runs")[0][1]
        self.assertEqual((self.job["id"], "associated-search-job", SOURCE["id"], SOURCE["url"]), insert)
        params = self.writes("UPDATE generation_runs")[0][1]
        self.assertEqual(PAIR["metadata"], params[0].obj)
        results = params[1].obj
        self.assertEqual({"en", "sp"}, set(results))
        for language in results:
            self.assertEqual(SOURCE["url"], results[language]["source_url"])
            self.assertFalse(results[language]["technical"])
            self.assertIn("DemoDesk", results[language]["text"])
        workspace_sql, workspace_params = self.writes("UPDATE workspace")[0]
        self.assertIn("selected_id=%s AND search_job_id=%s", workspace_sql)
        self.assertEqual((SOURCE["id"], "associated-search-job", self.job["id"]), workspace_params[1:])
        phases = [params[0] for sql, params in self.writes("UPDATE jobs SET phase=")]
        self.assertEqual(["Готовлю исходный материал", "Пишу статью и перевод", "Сохраняю результат"], phases)
        for index, (sql, _) in enumerate(self.database.queries):
            if sql.startswith("SELECT status,lease_until"):
                self.assertEqual("SELECT id FROM jobs WHERE id=%s FOR UPDATE", self.database.queries[index - 1][0])
                self.assertIn("lease_until>clock_timestamp()", sql)
                self.assertNotIn("FOR UPDATE", sql)

    def test_missing_read_original_or_source_url_mismatch_never_calls_model(self):
        for condition in ("missing_run", "no_source", "blank_original", "no_card", "url_mismatch"):
            with self.subTest(condition=condition):
                self.database = GenerationDatabase()
                if condition == "missing_run":
                    self.database.run = None
                elif condition == "no_source":
                    self.database.run["audit"]["articles"] = []
                elif condition == "blank_original":
                    self.database.run["audit"]["articles"][0]["text"] = "  "
                elif condition == "no_card":
                    self.database.run["selection"]["cards"] = []
                else:
                    self.database.run["audit"]["articles"][0]["url"] = "https://publisher.example/other"
                with patch("backend.worker.generate_articles") as model, self.assertRaises(SearchError):
                    worker.execute(self.job)
                model.assert_not_called()
                self.assertFalse(self.writes("INSERT INTO generation_runs"))
                self.assert_no_results()

    def test_expired_final_lock_saves_neither_article_pair_nor_workspace(self):
        def generate(*args, **kwargs):
            self.database.final_valid = False
            return copy.deepcopy(PAIR)

        with patch("backend.worker.generate_articles", side_effect=generate) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assert_no_results()
        self.assertFalse(self.writes("UPDATE generation_runs"))

    def test_logout_during_model_request_discards_response_and_blocks_another_attempt(self):
        def generate(source, still_active):
            self.database.status = "failed"
            self.assertFalse(still_active())
            return copy.deepcopy(PAIR)

        with patch("backend.worker.generate_articles", side_effect=generate) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assert_no_results()
        self.assertFalse(self.writes("UPDATE generation_runs"))

    def test_lost_lease_after_response_never_saves_or_advances_phase(self):
        lease = MagicMock()
        lease.lost.is_set.return_value = False

        def generate(source, still_active):
            self.assertTrue(still_active())
            lease.lost.is_set.return_value = True
            return copy.deepcopy(PAIR)

        with patch("backend.worker.Lease") as factory, patch("backend.worker.generate_articles", side_effect=generate):
            factory.return_value.__enter__.return_value = lease
            worker.execute(self.job)
        self.assert_no_results()
        self.assertFalse(self.writes("UPDATE generation_runs"))
        phases = [params[0] for sql, params in self.writes("UPDATE jobs SET phase=")]
        self.assertNotIn("Сохраняю результат", phases)

    def test_active_callback_rejects_expired_job_before_another_model_attempt(self):
        def cancelled_model(source, still_active):
            self.database.deadline = time.monotonic() - 1
            self.assertFalse(still_active())
            raise GenerationCancelled("Обработка прервана.", {"attempts": [{"outcome": "timeout"}]})

        with patch("backend.worker.generate_articles", side_effect=cancelled_model) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assert_no_results()
        self.assertFalse(self.writes("UPDATE generation_runs"))
        self.assertFalse(self.writes("UPDATE jobs SET status='failed'"))

    def test_failed_generation_keeps_metadata_source_link_and_selected_workspace(self):
        metadata = {"attempts": [{"model": "gpt-6.2-sol", "outcome": "timeout"},
                                 {"model": "gpt-6.2-sol", "outcome": "http_error", "http_status": 503}]}
        with patch("backend.worker.generate_articles", side_effect=GenerationError(RETRY_MESSAGE, metadata)):
            worker.execute(self.job)
        self.assertEqual(metadata, self.writes("UPDATE generation_runs")[0][1][0].obj)
        self.assertEqual(SOURCE["url"], self.writes("INSERT INTO generation_runs")[0][1][3])
        self.assertEqual(RETRY_MESSAGE, self.writes("UPDATE jobs SET status='failed'")[0][1][0])
        self.assert_no_results()

    def test_expired_failure_does_not_overwrite_terminal_job_or_audit(self):
        def generate(*args, **kwargs):
            self.database.final_valid = False
            raise GenerationError()

        with patch("backend.worker.generate_articles", side_effect=generate) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assertFalse(self.writes("UPDATE generation_runs"))
        self.assertFalse(self.writes("UPDATE jobs SET status='failed'"))
        self.assert_no_results()

    def test_actual_heartbeat_renews_during_31_second_generation(self):
        def slow_generation(source, still_active):
            self.assertTrue(still_active())
            time.sleep(31.2)  # Genuine lease boundary, without a provider request.
            self.assertTrue(still_active())
            return copy.deepcopy(PAIR)

        with patch("backend.worker.generate_articles", side_effect=slow_generation) as model:
            worker.execute(self.job)
        model.assert_called_once()
        self.assertGreaterEqual(self.database.renewals, 1)
        self.assertTrue(self.writes("UPDATE workspace"))
        self.assertTrue(self.writes("UPDATE jobs SET status='succeeded'"))
        renew_sql = self.writes("UPDATE jobs SET lease_until=")[0][0]
        self.assertIn("status='running' AND lease_until>clock_timestamp()", renew_sql)

    def test_expiry_during_workspace_write_rolls_back_results_and_success_status(self):
        self.database.expire_on_write = "UPDATE workspace SET results="
        with patch("backend.worker.generate_articles", return_value=copy.deepcopy(PAIR)):
            worker.execute(self.job)
        self.assertTrue(self.writes("UPDATE generation_runs SET metadata="))
        self.assertTrue(self.writes("UPDATE workspace SET results="))
        self.assertEqual(1, self.database.rollbacks)
        finish = self.writes("UPDATE jobs SET status='succeeded'")[0][0]
        self.assertIn("status='running' AND lease_until>clock_timestamp() RETURNING id", finish)

    def test_expiry_during_failure_metadata_write_rolls_back_audit_and_failed_status(self):
        self.database.expire_on_write = "UPDATE generation_runs SET metadata="
        with patch("backend.worker.generate_articles", side_effect=GenerationError()):
            worker.execute(self.job)
        self.assertTrue(self.writes("UPDATE generation_runs SET metadata="))
        self.assertFalse(self.writes("UPDATE workspace"))
        self.assertEqual(1, self.database.rollbacks)
        finish = self.writes("UPDATE jobs SET status='failed'")[0][0]
        self.assertIn("status='running' AND lease_until>clock_timestamp() RETURNING id", finish)

    def test_heartbeat_loss_during_final_writes_rolls_back_even_before_deadline(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.database = GenerationDatabase()
                lease = MagicMock()
                lease.lost = threading.Event()
                original_execute = self.database.execute
                trigger = "UPDATE generation_runs SET metadata=" if failed else "UPDATE workspace SET results="

                def execute(sql, params=None):
                    result = original_execute(sql, params)
                    if sql.startswith(trigger):
                        lease.lost.set()
                    return result

                with patch("backend.worker.Lease") as factory, \
                        patch.object(self.database, "execute", side_effect=execute), \
                        patch("backend.worker.generate_articles", return_value=copy.deepcopy(PAIR),
                              side_effect=GenerationError() if failed else None):
                    factory.return_value.__enter__.return_value = lease
                    worker.execute(self.job)
                self.assertEqual(1, self.database.rollbacks)
                self.assertGreater(self.database.deadline, time.monotonic())
                self.assertFalse(self.writes("UPDATE jobs SET status='succeeded'"))
                self.assertFalse(self.writes("UPDATE jobs SET status='failed'"))


class ArticleOutputTests(unittest.TestCase):
    def test_untrusted_html_retains_only_display_markup_and_readable_plain_text(self):
        html = ('<script>unsafe()</script><style>body{display:none}</style>'
                '<iframe src="https://other.example">hidden</iframe>'
                '<h2 onclick="unsafe()">Headline</h2><div><p style="color:red">'
                'A <em onmouseover="unsafe()">quote</em> – <strong>DemoDesk</strong>.</p></div>'
                '<h3>Section</h3><h4>Details</h4><ul><li>First</li><li>Second</li></ul>'
                '<a href="javascript:unsafe()">Readable link text</a><img src="x" onerror="unsafe()">')
        result = article_output(html, SOURCE)
        self.assertEqual(SOURCE["url"], result["source_url"])
        self.assertEqual(SOURCE["published_at"], result["published_at"])
        self.assertFalse(result["technical"])
        for forbidden in ("script", "style", "iframe", "onclick", "onmouseover", "onerror", "javascript:", "<img", "<div", "unsafe", "hidden"):
            self.assertNotIn(forbidden, result["html"])
        for tag in ("h1", "h2", "p", "em", "strong", "ul", "li"):
            self.assertIn("<" + tag + ">", result["html"])
        self.assertIn('<h1>Headline</h1>', result['html'])
        self.assertIn('<h2>Section</h2>', result['html'])
        self.assertIn('<h2>Details</h2>', result['html'])
        self.assertNotIn('<h3', result['html'])
        self.assertNotIn('<h4', result['html'])
        self.assertIn("A quote – DemoDesk.", result["text"])
        self.assertIn("First\n\nSecond", result["text"])
        self.assertIn("Readable link text", result["text"])
        self.assertNotIn("<", result["text"])


if __name__ == "__main__":
    unittest.main()
