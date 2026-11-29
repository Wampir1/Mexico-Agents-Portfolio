"""Offline blog transport and length control. No paid APIs, credentials or DB."""
import copy
import json
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx

from backend.blog import (BlogTitle,
                          GenerationCancelled, GenerationError, build_payload, generate_blog)
from backend.generation import MAX_RESPONSE_BYTES, MODEL, RETRY_MESSAGE
from backend.blog_length import count_words, split_document
from tests.test_generation import body as provider_body


def document(words=500, social="<p><strong>Для социальных сетей</strong></p><p>Первоначальный анонс.</p>"):
    return social + '<h1>Тема</h1><h2>Введение</h2><p>' + ' '.join(['слово'] * (words - 2)) + '</p><h2>Заключение</h2>'


def response(html=None, status=200, body=None, raw=None):
    html = document() if html is None else html
    body = body if body is not None else provider_body({"html": html}, usage={"total_tokens": 20}, id="offline-response")
    result = MagicMock(status_code=status)
    result.iter_bytes.return_value = [raw if raw is not None else json.dumps(body).encode()]
    manager = MagicMock()
    manager.__enter__.return_value = result
    return manager


@contextmanager
def mocked(responses):
    with patch("backend.blog._read_key", return_value="offline-fixture-key") as key, \
            patch("backend.generation.httpx.HTTPTransport") as transport, \
            patch("backend.generation.httpx.Client") as factory:
        client = factory.return_value.__enter__.return_value
        client.stream.side_effect = responses
        yield client, factory, transport, key


class BlogTransportTests(unittest.TestCase):
    def test_full_brief_includes_input_and_all_requirements(self):
        title = 'Правило «двух экранов»: анализ старшего графика'
        payload = build_payload(title)
        brief = payload["input"][1]["content"]
        self.assertIn(json.dumps(title, ensure_ascii=False), brief)
        for text in ("крупного брокера Форекс", "Без панибратства", "Без воды", "Интересно", "Не длинно",
                     "маркированными и нумерованными", "без встроенных таблиц", "100%", "Введением и Заключением",
                     "Заголовок статьи должен быть именно таким", "Для социальных сетей", "На картинку", "Пост",
                     "от 2 до 4 слов", "О том, как …", "в нашей новой статье"):
            self.assertIn(text, brief)
        self.assertNotIn("двух экранов", build_payload("Другая тема")["input"][1]["content"])
        self.assertNotIn("tools", payload)

    def test_title_trim_and_limits(self):
        self.assertEqual("Тема", BlogTitle(title="  Тема  ").title)
        for title in ("", " \n ", "x" * 301):
            with self.subTest(title=title), self.assertRaises(ValueError):
                BlogTitle(title=title)
        self.assertEqual(300, len(BlogTitle(title="x" * 300).title))

    def test_primary_in_range_stops_after_one_request(self):
        with mocked([response()]) as (client, factory, transport, key):
            article = generate_blog("Тема")
        self.assertEqual(document(), article["html"])
        self.assertEqual([500], article['metadata']['length']['counts'])
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual(MODEL, article["metadata"]["model"])
        self.assertEqual(180, factory.call_args.kwargs["timeout"].read)
        self.assertFalse(factory.call_args.kwargs["follow_redirects"])
        self.assertEqual(0, transport.call_args.kwargs["retries"])
        key.assert_called_once()

    def test_four_attempt_budget_keeps_identical_brief_and_same_model(self):
        with mocked([response(status=503), response(status=503), response()]) as (client, _, _, _):
            article = generate_blog("Тема")
        self.assertEqual(["gpt-6.2-sol"] * 3,
                         [call.kwargs["json"]["model"] for call in client.stream.call_args_list])
        payloads = [copy.deepcopy(call.kwargs["json"]) for call in client.stream.call_args_list]
        self.assertTrue(all(payload == payloads[0] for payload in payloads))
        self.assertEqual(MODEL, article["metadata"]["model"])

    def test_exhaustion_four_attempts_safe_message(self):
        with mocked([response(status=429)] * 4) as (client, _, _, _):
            with self.assertRaises(GenerationError) as caught:
                generate_blog("Тема")
        self.assertEqual(RETRY_MESSAGE, str(caught.exception))
        self.assertEqual(4, client.stream.call_count)
        self.assertEqual([1, 2, 3, 4], [a["model_attempt"] for a in caught.exception.metadata["attempts"]])

    def test_sanitization_keeps_social_prefix_h1_h2_lists_and_text(self):
        html = ('<p><strong onclick="bad()">Для социальных сетей</strong></p><p><em>На картинку</em></p>'
                '<p>Два экрана</p><p><em>Пост</em></p><p>Анонс.</p><h1>Тема</h1><h3>Введение</h3>'
                '<ul><li>Пункт</li></ul><ol><li>Шаг</li></ol><p>' + ' '.join(['слово'] * 497) +
                '</p><script>secret()</script><iframe>bad</iframe>')
        with mocked([response(html)]):
            article = generate_blog("Тема")
        self.assertTrue(article["html"].startswith('<p><strong>Для социальных сетей</strong></p>'))
        self.assertIn("<em>На картинку</em>", article["html"])
        self.assertIn("<h1>Тема</h1><h2>Введение</h2>", article["html"])
        self.assertIn("<ul><li>Пункт</li></ul><ol><li>Шаг</li></ol>", article["html"])
        self.assertNotIn("onclick", article["html"])
        self.assertNotIn("secret", article["text"])
        self.assertNotIn("bad", article["text"])

    def test_empty_invalid_oversized_output_are_technical_failures(self):
        for first, outcome in ((response("<script>invisible</script>"), "format_error"),
                               (response(raw=b"invalid-json"), "format_error"),
                               (response(raw=b"x" * (MAX_RESPONSE_BYTES + 1)), "response_too_large")):
            with self.subTest(outcome=outcome), mocked([first, response()]) as (client, _, _, _):
                article = generate_blog("Тема")
            self.assertEqual(2, client.stream.call_count)
            self.assertEqual(outcome, article["metadata"]["attempts"][0]["outcome"])

    def test_network_failures_are_safe_and_bounded(self):
        with mocked([httpx.ConnectError("offline-fixture-key"), httpx.ReadTimeout("private title"), response()]) as (_, _, _, _):
            article = generate_blog("private title")
        self.assertEqual(["network_error", "timeout", "succeeded"],
                         [a["outcome"] for a in article["metadata"]["attempts"]])
        self.assertNotIn("offline-fixture-key", json.dumps(article["metadata"]))
        self.assertNotIn("private title", json.dumps(article["metadata"]))

    def test_provider_safety_does_not_retry(self):
        with mocked([response(body={"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "private"}]}]})]) as (client, _, _, _):
            with self.assertRaises(GenerationError) as caught:
                generate_blog("Тема")
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual("blocked", caught.exception.metadata["attempts"][0]["outcome"])

    def test_lost_session_or_lease_before_work_reads_no_secret(self):
        with mocked([]) as (client, _, _, key):
            with self.assertRaises(GenerationCancelled):
                generate_blog("Тема", still_active=lambda: False)
        client.stream.assert_not_called()
        key.assert_not_called()

    def test_lost_lease_after_success_never_publishes_or_retries(self):
        active = MagicMock(side_effect=[True, True, True, False])
        with mocked([response()]) as (client, _, _, _):
            with self.assertRaises(GenerationCancelled):
                generate_blog("Тема", still_active=active)
        self.assertEqual(1, client.stream.call_count)


class BlogLengthTests(unittest.TestCase):
    def test_inline_markup_blocks_hyphens_entities_and_numbers(self):
        self.assertEqual(8, count_words('<h2>Введение</h2><p>ри<strong>ск</strong> риск-менеджмент '
                                      'из-за 1,5 2.25&nbsp;EUR/USD</p>'))
        self.assertEqual(0, count_words('<p>— … % !</p>'))

    def test_social_and_title_are_excluded_including_large_social_prefix(self):
        social = '<p>' + ' '.join(['анонс'] * 700) + '</p>'
        parts = split_document(document(400, social), 'Длинное название из нескольких слов')
        self.assertEqual(400, parts.word_count)
        self.assertEqual(social, parts.social_html)
        self.assertTrue(parts.article_html.startswith('<h1>Длинное название из нескольких слов</h1>'))

    def test_exact_inclusive_boundaries_stop_immediately(self):
        for words in (400, 600):
            with self.subTest(words=words), mocked([response(document(words))]) as (client, _, _, _):
                result = generate_blog('Тема')
            self.assertEqual(words, result['metadata']['length']['word_count'])
            self.assertEqual(1, client.stream.call_count)

    def test_short_and_long_articles_get_absolute_target_and_original_social(self):
        for words, direction in ((350, 'Увеличь'), (700, 'Сократи'), (399, 'Увеличь'), (601, 'Сократи')):
            social = '<p><strong>Для социальных сетей</strong></p><p>Уникальный исходный анонс.</p>'
            with self.subTest(words=words), mocked([response(document(words, social)),
                    response(document(500, '<p>Изменённый анонс, который нельзя показывать.</p>'))]) as (client, _, _, _):
                result = generate_blog('Тема')
            self.assertEqual(social + document(500, ''), result['html'])
            self.assertEqual([words, 500], result['metadata']['length']['counts'])
            payload = client.stream.call_args_list[1].kwargs['json']
            self.assertIn(direction, payload['input'][1]['content'])
            self.assertIn(f'сейчас {words} слов', payload['input'][1]['content'])
            self.assertIn('500', payload['input'][1]['content'])
            self.assertNotIn('Уникальный исходный анонс', json.dumps(payload, ensure_ascii=False))
            self.assertNotIn('Изменённый анонс', result['text'])

    def test_rechecks_each_revision_and_can_succeed_on_fifth(self):
        counts = [350, 700, 390, 610, 399, 400]
        phases = []
        with mocked([response(document(n)) for n in counts]) as (client, _, _, _):
            result = generate_blog('Тема', on_progress=lambda phase: phases.append(phase))
        self.assertEqual(counts, result['metadata']['length']['counts'])
        self.assertEqual(5, result['metadata']['length']['revisions'])
        self.assertEqual(6, client.stream.call_count)
        self.assertIn('Правка 5 из 5: 399 слов', phases[-1])

    def test_five_unsuccessful_revisions_fail_without_publishing_outside_range(self):
        with mocked([response(document(350))] * 6) as (client, _, _, _):
            with self.assertRaises(GenerationError) as caught:
                generate_blog('Тема')
        self.assertIn('После 5 правок', str(caught.exception))
        self.assertIn('350 слов', str(caught.exception))
        self.assertFalse(caught.exception.metadata['length']['compliant'])
        self.assertEqual(6, client.stream.call_count)

    def test_revision_technical_retry_keeps_same_model_and_revision_not_initial_draft(self):
        with mocked([response(document(350)), response(status=503), response(status=503),
                     response(document(500, ''))]) as (client, _, _, _):
            result = generate_blog('Тема')
        calls = client.stream.call_args_list
        self.assertEqual([0, 1, 1, 1], [a['revision'] for a in result['metadata']['attempts']])
        self.assertEqual(calls[1].kwargs['json'], calls[2].kwargs['json'])
        self.assertEqual(calls[2].kwargs['json'], calls[3].kwargs['json'])
        self.assertEqual(MODEL, result['metadata']['model'])
        self.assertEqual([350, 500], result['metadata']['length']['counts'])

    def test_cancel_before_revision_sends_no_extra_request(self):
        def phase(text):
            return not text.startswith('Правка')
        with mocked([response(document(350))]) as (client, _, _, _):
            with self.assertRaises(GenerationCancelled):
                generate_blog('Тема', on_progress=phase)
        self.assertEqual(1, client.stream.call_count)

    def test_technical_retries_cannot_reset_the_five_revision_budget(self):
        responses = [item for _ in range(6) for item in
                     [response(status=503), response(status=503), response(status=503), response(document(350))]]
        with mocked(responses) as (client, _, _, _):
            with self.assertRaises(GenerationError) as caught:
                generate_blog('Тема')
        self.assertEqual(24, client.stream.call_count)
        self.assertEqual([350] * 6, caught.exception.metadata['length']['counts'])
        self.assertEqual(5, caught.exception.metadata['length']['revisions'])

    def test_missing_boundary_is_technical_failure_then_retry(self):
        with mocked([response('<p>Неотделимая статья без заголовка.</p>'), response()]) as (client, _, _, _):
            result = generate_blog('Тема')
        self.assertEqual(2, client.stream.call_count)
        self.assertEqual('format_error', result['metadata']['attempts'][0]['outcome'])


if __name__ == "__main__":
    unittest.main()
