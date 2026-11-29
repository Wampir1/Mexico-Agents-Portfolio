"""News-only model contracts and bounded editing; no network, keys or database."""
import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from bs4 import BeautifulSoup
from pydantic import ValidationError

from backend import news
from backend.generation import MODEL
from tests.test_blog import mocked, response
from tests.test_generation import body as provider_body

HEADLINES = [
    'DemoDesk обновил сервис',
    'Больше возможностей для клиентов',
    'Новый этап развития платформы',
    'Удобный доступ к сервисам',
    'Обновленный интерфейс уже доступен',
]
LONGEST = max(map(len, HEADLINES))
BRIEF = 'DemoDesk представил обновленный сервис. Доступ открыт всем клиентам. Условия счетов не меняются.'


def body_html(size, label='А'):
    lead = f'DemoDesk обновил сервис {label}.'
    length = size - len(lead) - 1
    if length < 1:
        raise AssertionError('Fixture body too short for meaningful bold text.')
    tail = ('Новые возможности для клиентов. ' * (length // 10 + 1))[:length]
    if tail[-1].isspace():
        tail = tail[:-1] + 'а'
    return f'<p><strong>{lead}</strong></p><p>{tail}</p>'


def variant_html(combined_size, label='А', headlines=HEADLINES):
    return body_html(combined_size - max(map(len, headlines)) - 1, label)


def initial(first=1100, second=1150, headlines=HEADLINES):
    return {'variants': [variant_html(first, 'А', headlines), variant_html(second, 'Б', headlines)],
            'headlines': list(headlines)}


def revision(sizes, headlines=HEADLINES):
    return {'variants': [{'index': index, 'html': variant_html(size, 'А' if index == 0 else 'Б', headlines)}
                         for index, size in sizes.items()]}


def provider(data):
    return provider_body(data)


def answer(data):
    return response(body=provider(data))


@contextmanager
def model_replies(replies):
    with mocked(replies) as values, patch('backend.news._read_key', return_value='offline-news-fixture-key') as key:
        yield values[0], key


class NewsGenerationTests(unittest.TestCase):
    def test_counts_visible_characters_and_each_possible_selected_headline(self):
        data = initial(1200, 1199)
        with model_replies([answer(data)]) as (client, key):
            result = news.generate_news(BRIEF)
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual(HEADLINES, result['headlines'])
        self.assertEqual(list(map(len, HEADLINES)), result['metadata']['headline_counts'])
        self.assertEqual([[1200, 1199]], result['metadata']['length']['counts'])
        self.assertTrue(result['metadata']['length']['target_met'])
        for index, item in enumerate(result['variants']):
            self.assertEqual((1200, 1199)[index], item['max_combined_chars'])
            self.assertEqual(item['body_chars'], len(news.visible_text(item['html'])))
            for title in HEADLINES:
                self.assertLessEqual(item['body_chars'] + len(title) + 1, 1200)
        key.assert_called_once()

    def test_short_news_are_not_padded_to_an_artificial_minimum(self):
        with model_replies([answer(initial(170, 180))]) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual([170, 180], result['metadata']['length']['final_counts'])
        self.assertEqual(1, client.stream.call_count)
        self.assertTrue(result['metadata']['length']['compliant'])

    def test_hard_limit_includes_title_even_when_body_is_below_1500(self):
        data = initial(1501, 1100)
        self.assertLess(news.parse_variant(data['variants'][0]).body_chars, 1500)
        with model_replies([answer(data), answer(revision({0: 1180}))]) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual([[1501, 1100], [1180, 1100]], result['metadata']['length']['counts'])
        self.assertEqual(2, client.stream.call_count)
        self.assertEqual(news.parse_variant(data['variants'][1]).html, result['variants'][1]['html'])

    def test_only_over_target_variant_is_revised_with_same_brief_and_preserved_titles(self):
        data = initial(1201, 1199)
        with model_replies([answer(data), answer(revision({0: 1190}))]) as (client, _):
            result = news.generate_news(BRIEF)
        first = client.stream.call_args_list[0].kwargs['json']
        corrected = client.stream.call_args_list[1].kwargs['json']
        self.assertTrue(corrected['input'][1]['content'].startswith(first['input'][1]['content'] + '\n\n'))
        records = json.loads(corrected['input'][1]['content'].rsplit('\n\n', 1)[1])
        self.assertEqual([0], [item['index'] for item in records['variants']])
        self.assertEqual(HEADLINES, records['approved_headlines'])
        self.assertNotIn('headlines', corrected['text']['format']['schema']['properties'])
        self.assertEqual(HEADLINES, result['headlines'])
        self.assertEqual(news.parse_variant(data['variants'][1]).html, result['variants'][1]['html'])

    def test_two_long_variants_are_corrected_together(self):
        with model_replies([answer(initial(1850, 1700)), answer(revision({0: 1150, 1: 1180}))]) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual([[1850, 1700], [1150, 1180]], result['metadata']['length']['counts'])
        self.assertEqual([1150, 1180], result['metadata']['length']['final_counts'])
        self.assertEqual(2, client.stream.call_count)
        self.assertTrue(all(not item['above_target'] for item in result['variants']))

    def test_hard_boundary_1500_is_acceptable_after_soft_target_rounds(self):
        replies = [answer(initial(1500, 1150))] + [answer(revision({0: 1500})) for _ in range(5)]
        with model_replies(replies) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual(6, client.stream.call_count)
        self.assertEqual([1500, 1150], result['metadata']['length']['final_counts'])
        self.assertEqual(5, result['metadata']['length']['revisions'])
        self.assertFalse(result['metadata']['length']['target_met'])
        self.assertTrue(result['variants'][0]['above_target'])
        self.assertFalse(result['variants'][1]['above_target'])

    def test_hard_boundary_1501_never_publishes_after_five_corrections(self):
        replies = [answer(initial(1501, 1150))] + [answer(revision({0: 1501})) for _ in range(5)]
        with model_replies(replies) as (client, _):
            with self.assertRaises(news.GenerationError) as caught:
                news.generate_news(BRIEF)
        self.assertEqual(6, client.stream.call_count)
        self.assertEqual(6, len(caught.exception.metadata['length']['counts']))
        self.assertFalse(caught.exception.metadata['length'].get('compliant', False))

    def test_soft_target_returns_best_hard_valid_versions_not_later_oversize(self):
        data = initial(1300, 1400)
        replies = [answer(data)] + [answer(revision({0: 1700, 1: 1800})) for _ in range(5)]
        with model_replies(replies) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual(6, client.stream.call_count)
        self.assertEqual([1300, 1400], result['metadata']['length']['final_counts'])
        self.assertTrue(all(item['above_target'] for item in result['variants']))
        self.assertFalse(result['metadata']['length']['target_met'])
        for index, item in enumerate(result['variants']):
            self.assertEqual(news.parse_variant(data['variants'][index]).html, item['html'])

    def test_best_candidate_is_kept_independently_for_each_variant(self):
        data = initial(1490, 1400)
        replies = [answer(data), answer(revision({0: 1499, 1: 1250}))]
        replies.extend(answer(revision({0: 1600, 1: 1700})) for _ in range(4))
        with model_replies(replies):
            result = news.generate_news(BRIEF)
        self.assertEqual([1490, 1250], result['metadata']['length']['final_counts'])
        self.assertEqual(news.parse_variant(data['variants'][0]).html, result['variants'][0]['html'])

    def test_revision_cannot_overwrite_an_already_compliant_variant(self):
        unexpected = {'variants': [{'index': 1, 'html': variant_html(1150, 'В')}]}
        replies = [answer(initial(1400, 1100)), answer(unexpected), answer(revision({0: 1180}))]
        with model_replies(replies) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual(3, client.stream.call_count)
        self.assertEqual(['succeeded', 'format_error', 'succeeded'],
                         [a['outcome'] for a in result['metadata']['attempts']])
        self.assertEqual([1180, 1100], result['metadata']['length']['final_counts'])

    def test_four_attempts_same_model_reuses_identical_payload_and_stops_on_success(self):
        replies = [response(status=503), response(status=503), response(status=503), answer(initial())]
        with model_replies(replies) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual(4, client.stream.call_count)
        self.assertEqual(["gpt-6.2-sol"] * 4,
                         [a['model'] for a in result['metadata']['attempts']])
        payloads = [call.kwargs['json'] for call in client.stream.call_args_list]
        self.assertTrue(all(p == payloads[0] for p in payloads))
        self.assertNotIn('offline-news-fixture-key', json.dumps(result['metadata']))

    def test_total_request_budget_is_24_for_draft_and_five_paired_corrections(self):
        replies = []
        for revision_index in range(6):
            replies.extend([response(status=503), response(status=503), response(status=503),
                            answer(initial(1600, 1700) if revision_index == 0 else revision({0: 1600, 1: 1700}))])
        with model_replies(replies) as (client, _):
            with self.assertRaises(news.GenerationError) as caught:
                news.generate_news(BRIEF)
        self.assertEqual(24, client.stream.call_count)
        self.assertEqual(24, len(caught.exception.metadata['attempts']))
        calls = client.stream.call_args_list
        for start in range(0, 24, 4):
            self.assertTrue(all(call.kwargs['json'] == calls[start].kwargs['json'] for call in calls[start:start + 4]))

    def test_identical_variants_never_count_as_two_different_news(self):
        same = variant_html(1100, 'А')
        initial_reply = {'variants': [same, same], 'headlines': HEADLINES}
        correction = {'variants': [{'index': 0, 'html': same}, {'index': 1, 'html': same}]}
        with model_replies([answer(initial_reply)] + [answer(correction) for _ in range(5)]):
            with self.assertRaises(news.GenerationError):
                news.generate_news(BRIEF)

    def test_typography_preserves_yo_and_hyphens_while_removing_heading_styles(self):
        html = '<h3>Обновлённый сервис</h3><p>Платформа — это “новый <strong>личный кабинет</strong>”. Онлайн-сервис доступен.</p>'
        variant = news.parse_variant(html)
        self.assertIn('Обновлённый', variant.text)
        self.assertIn('–', variant.text)
        self.assertIn('«новый', variant.text)
        self.assertIn('кабинет»', variant.text)
        self.assertIn('Онлайн-сервис', variant.text)
        self.assertNotIn('—', variant.text)
        self.assertFalse(BeautifulSoup(variant.html, 'html.parser').find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6']))
        self.assertIn('<strong>', variant.html)
        self.assertEqual((), variant.issues)

    def test_brand_aliases_use_canonical_demodesk_spelling(self):
        for brand in ('DemoDesk', 'DEMODESK', 'demodesk', 'SampleDesk', 'SAMPLEDESK', 'sampledesk'):
            with self.subTest(brand=brand):
                variant = news.parse_variant(f'<p><strong>{brand}</strong></p><p>Обновил сервис.</p>')
                self.assertEqual('DemoDesk\n\nОбновил сервис.', variant.text)
                self.assertIn('<strong>DemoDesk</strong>', variant.html)

    def test_sanitization_and_count_do_not_publish_script_or_attributes(self):
        html = '<script>steal()</script><p><strong onclick="bad()">Новое приложение</strong></p><p>Доступно &amp; удобно.</p>'
        variant = news.parse_variant(html)
        self.assertNotIn('steal', variant.html)
        self.assertNotIn('onclick', variant.html)
        self.assertEqual(len('Новое приложение Доступно & удобно.'), variant.body_chars)
        self.assertEqual('Цена акции', news.visible_text('<p>Цена <em>акции</em></p>'))

    def test_missing_bold_salutation_only_and_all_bold_are_revised(self):
        for html in ('<p>Обновление сервиса.</p>',
                     '<p><strong>Уважаемые клиенты!</strong></p><p>Обновление сервиса.</p>',
                     '<p><strong>Обновление сервиса.</strong></p>'):
            with self.subTest(html=html):
                self.assertTrue(news.parse_variant(html).issues)
        self.assertFalse(news.parse_variant('<p><strong>Новое приложение</strong> доступно клиентам.</p>').issues)

    def test_stop_words_are_flagged_not_silently_deleted(self):
        for phrase in ('Проблемы сервиса', 'Для новичков', 'Гарантированный доход', 'Дёшево', '100% успех'):
            html = f'<p><strong>Обновление сервиса</strong></p><p>{phrase}.</p>'
            variant = news.parse_variant(html)
            self.assertTrue(variant.issues)
            self.assertIn(phrase, variant.text)

    def test_initial_shape_unique_headlines_and_revision_indexes_are_validated(self):
        for data in ({'variants': ['a'], 'headlines': HEADLINES},
                     {'variants': initial()['variants'], 'headlines': HEADLINES[:4]},
                     {'variants': initial()['variants'], 'headlines': [HEADLINES[0]] * 5},
                     {'variants': initial()['variants'], 'headlines': [*HEADLINES[:4], 'x' * 181]},
                     {'variants': initial()['variants'], 'headlines': [*HEADLINES[:4], '<b>Сервис</b>']}):
            with self.assertRaises(news._FormatFailure):
                news.parse_batch(data)
        for data in ({'variants': [{'index': True, 'html': variant_html(1100)}]},
                     {'variants': [{'index': 1, 'html': variant_html(1100)}]},
                     {'variants': [{'index': 0, 'html': variant_html(1100)}, {'index': 0, 'html': variant_html(1110)}]},
                     {'variants': []}):
            with self.assertRaises(news._FormatFailure):
                news.parse_revisions(data, [0])

    def test_cancellation_wins_over_soft_fallback_and_stops_requests(self):
        with patch('backend.news._read_key') as key:
            with self.assertRaises(news.GenerationCancelled):
                news.generate_news(BRIEF, still_active=lambda: False)
            key.assert_not_called()
        with model_replies([answer(initial(1300, 1400))]) as (client, _):
            with self.assertRaises(news.GenerationCancelled):
                news.generate_news(BRIEF, on_progress=lambda phase: not phase.startswith('Правка'))
        self.assertEqual(1, client.stream.call_count)

    def test_brief_limits_and_full_editorial_rules_are_transmitted(self):
        for source in (' ', 'x' * 60001, '\ud800', 'x\x00y'):
            with self.assertRaises(ValidationError):
                news.BriefBody(source=source)
        source = '  Условное ТЗ: акция DemoDesk.\nСохранить факты и сроки.  '
        payload = news.build_payload(source)
        brief = payload['input'][1]['content']
        self.assertIn(json.dumps(source.strip(), ensure_ascii=False), brief)
        for token in ('1500', '1200', 'DemoDesk', 'стоп', 'strong', '1500'):
            self.assertIn(token.casefold(), (brief + payload['input'][0]['content']).casefold())
        self.assertEqual(2, payload['text']['format']['schema']['properties']['variants']['minItems'])
        self.assertEqual(5, payload['text']['format']['schema']['properties']['headlines']['minItems'])

    def test_soft_target_keeps_valid_pair_when_optional_correction_transport_fails(self):
        replies = [answer(initial(1300, 1400))] + [response(status=503) for _ in range(4)]
        with model_replies(replies) as (client, _):
            result = news.generate_news(BRIEF)
        self.assertEqual(5, client.stream.call_count)
        self.assertEqual([1300, 1400], result['metadata']['length']['final_counts'])
        self.assertEqual('technical_error', result['metadata']['length']['correction_stopped'])
        self.assertTrue(result['metadata']['length']['compliant'])
        self.assertFalse(result['metadata']['length']['target_met'])

    def test_transport_failure_cannot_publish_a_pair_missing_a_hard_valid_variant(self):
        replies = [answer(initial(1600, 1100))] + [response(status=503) for _ in range(4)]
        with model_replies(replies) as (client, _):
            with self.assertRaises(news.GenerationError):
                news.generate_news(BRIEF)
        self.assertEqual(5, client.stream.call_count)

    def test_blocked_correction_is_not_treated_as_soft_transport_failure(self):
        blocked = {'status': 'incomplete', 'incomplete_details': {'reason': 'content_filter'}}
        with model_replies([answer(initial(1300, 1400)), response(body=blocked)]) as (client, _):
            with self.assertRaises(news.GenerationError) as caught:
                news.generate_news(BRIEF)
        self.assertEqual(2, client.stream.call_count)
        self.assertEqual('blocked', caught.exception.metadata['attempts'][-1]['outcome'])
        self.assertNotIn('correction_stopped', caught.exception.metadata['length'])

    def test_cancellation_inside_correction_is_not_swallowed_by_soft_fallback(self):
        with patch('backend.news._read_key', return_value='offline-news-fixture-key'), \
                patch('backend.news._request_blog', side_effect=[news.parse_batch(initial(1300, 1400)), news.GenerationCancelled()]):
            with self.assertRaises(news.GenerationCancelled):
                news.generate_news(BRIEF)

    def test_provider_safety_stop_does_not_retry_or_leak_provider_body(self):
        blocked = {'status': 'completed', 'output': [{'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'not-public-provider-body'}]}]}
        with model_replies([response(body=blocked)]) as (client, _):
            with self.assertRaises(news.GenerationError) as caught:
                news.generate_news(BRIEF)
        self.assertEqual(1, client.stream.call_count)
        self.assertEqual('blocked', caught.exception.metadata['attempts'][0]['outcome'])
        self.assertNotIn('not-public-provider-body', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
