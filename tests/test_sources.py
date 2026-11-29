"""Offline RSS/original tests with an explicit frozen UTC search start."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.sources import (CONCURRENCY, SourceError, _public_addresses, canonical_url, collect_sources,
                             extract_original, fetch_url, parse_publication_date, prohibited_reason)
from tests.source_fixtures import START, OfflineFetcher, config, html_article, item, rss


class DateAndFilterTests(unittest.TestCase):
    def test_iso_and_rfc_dates_are_normalized_to_utc(self):
        expected = datetime(2026, 10, 14, 12, tzinfo=timezone.utc)
        for raw in ("2026-10-14T06:00:00-06:00", "2026-10-14T12:00:00Z",
                    "Wed, 14 Oct 2026 15:00:00 +0300"):
            with self.subTest(raw=raw):
                self.assertEqual(expected, parse_publication_date(raw))

    def test_timezone_less_missing_invalid_dates_are_not_trusted(self):
        for raw in (None, "", "2026-10-14", "2026-10-14T12:00:00",
                    "Wed, 14 Oct 2026 12:00:00", "tomorrow", "2026-99-99T12:00:00Z"):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_publication_date(raw))

    def test_prohibited_names_in_spanish_english_and_russian(self):
        variants = ("Donald Trump", "DONALD TRUMP'S policy", "Donal Trump", "Дональда Трампа",
                    "Vladimir Putin", "Vladímir Putin", "Владимира Путина",
                    "Volodymyr Zelensky", "Volodímir Zelenski", "Zelenskyy", "Zelenskiy",
                    "Владимир Зеленский", "Владимира Зеленского", "Володимира Зеленського")
        for text in variants:
            with self.subTest(text=text):
                self.assertEqual("prohibited_name", prohibited_reason(text))

    def test_prohibited_topics_in_spanish_english_and_russian(self):
        cases = {"The war affects exports": "prohibited_war",
                 "Un conflicto armado": "prohibited_war",
                 "El impacto de la guerra": "prohibited_war",
                 "Вооружённые конфликты влияют на цены": "prohibited_war",
                 "Новости о войне": "prohibited_war",
                 "Events in Iran": "prohibited_iran", "Noticias de Irán": "prohibited_iran",
                 "События в Иране": "prohibited_iran", "Teherán economy": "prohibited_iran",
                 "Sanctions against Russia": "prohibited_russia_sanctions",
                 "Sanciones contra Rusia": "prohibited_russia_sanctions",
                 "Санкции против России": "prohibited_russia_sanctions"}
        for text, reason in cases.items():
            with self.subTest(text=text):
                self.assertEqual(reason, prohibited_reason(text))

    def test_benign_words_do_not_match_prohibited_names_or_armed_topics(self):
        benign = ("Bank sanctions for local regulatory violations",
                  "Sanciones administrativas a bancos mexicanos", "Конфликт интересов в банке",
                  "Un conflicto laboral afecta la fábrica", "The computing sector reports growth",
                  "El servicio protege contra trampas financieras", "A trumpet manufacturer expands",
                  "A trampoline manufacturer invests in Mexico")
        for text in benign:
            with self.subTest(text=text):
                self.assertIsNone(prohibited_reason(text))

    def test_url_tracking_removed_without_losing_substantive_query(self):
        self.assertEqual("https://publisher.example/story?id=9",
                         canonical_url("https://PUBLISHER.example/story?id=9&utm_source=rss&fbclid=1#section"))
        for url in ("file:///etc/passwd", "javascript:alert(1)",
                    "https://user:password@publisher.example/story", "https://publisher.example:8080/story"):
            with self.subTest(url=url), self.assertRaises(SourceError):
                canonical_url(url)

    def test_nested_recommendation_cannot_supply_original_date_or_body(self):
        related = {"@type": "NewsArticle", "datePublished": "2026-10-14T12:00:00Z",
                   "articleBody": "RELATED STORY CONTENT. " * 100}
        metadata = '<script type="application/ld+json">' + json.dumps(
            {"@type": "WebPage", "related": [related]}) + '</script>'
        page = html_article(metadata=metadata)
        original = extract_original(page, "https://publisher-0.example/news/0")
        self.assertIsNone(original["published_at"])
        self.assertNotIn("RELATED STORY CONTENT", original["text"])
        with self.assertRaises(SourceError):
            extract_original(("<html><h1>Main headline</h1>" + metadata + "</html>").encode(),
                             "https://publisher-0.example/news/0")

    def test_primary_jsonld_selected_by_url_or_headline_not_related_length(self):
        main = {"@type": "NewsArticle", "headline": "Mexico factory investment",
                "url": "https://publisher-0.example/news/0", "datePublished": "2026-10-14T12:00:00Z",
                "articleBody": "PRIMARY VERIFIED CONTENT with Mexican factory investments and new jobs. " * 15}
        related = {"@type": "NewsArticle", "headline": "Other long story",
                   "url": "https://publisher-0.example/other", "datePublished": "2026-10-14T18:00:00Z",
                   "articleBody": "RELATED UNVERIFIED CONTENT. " * 100}
        for payload in ([related, main], {"@graph": [related, main]}):
            with self.subTest(payload=type(payload).__name__):
                page = ("<html><body><h1>Mexico factory investment</h1>"
                        '<script type="application/ld+json">' + json.dumps(payload) + "</script></body></html>").encode()
                original = extract_original(page, "https://publisher-0.example/news/0")
                self.assertEqual(datetime(2026, 10, 14, 12, tzinfo=timezone.utc), original["published_at"])
                self.assertIn("PRIMARY VERIFIED CONTENT", original["text"])
                self.assertNotIn("RELATED UNVERIFIED CONTENT", original["text"])

    def test_foreign_singleton_jsonld_id_cannot_supply_date_or_body(self):
        foreign = {"@type": "NewsArticle", "@id": "https://other.example/news/7",
                   "datePublished": "2026-10-14T12:00:00Z", "articleBody": "FOREIGN ARTICLE CONTENT. " * 100}
        metadata = '<script type="application/ld+json">' + json.dumps(foreign) + '</script>'
        original = extract_original(html_article(metadata=metadata), "https://publisher-0.example/news/0")
        self.assertIsNone(original["published_at"])
        self.assertNotIn("FOREIGN ARTICLE CONTENT", original["text"])


class SafeFetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_non_public_literal_addresses_are_rejected_without_network(self):
        for host in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "224.0.0.1", "240.0.0.1"):
            with self.subTest(host=host), self.assertRaises(SourceError):
                await _public_addresses(host, 443)

    async def test_request_uses_vetted_ip_with_original_host_and_tls_sni(self):
        response = MagicMock(status_code=200, headers={"content-type": "text/html"})

        async def bytes_iterator():
            yield b"<html>offline response</html>"

        response.aiter_bytes = bytes_iterator
        stream = MagicMock()
        stream.__aenter__ = AsyncMock(return_value=response)
        stream.__aexit__ = AsyncMock(return_value=False)
        client = MagicMock()
        client.stream.return_value = stream
        with patch("backend.sources._public_addresses", new=AsyncMock(return_value=["8.8.8.8"])) as addresses:
            result = await fetch_url(client, "https://publisher.example/news/0", 1000)
        addresses.assert_awaited_once_with("publisher.example", 443)
        request = client.stream.call_args
        self.assertEqual("8.8.8.8", request.args[1].host)
        self.assertEqual("publisher.example", request.kwargs["headers"]["Host"])
        self.assertEqual("publisher.example", request.kwargs["extensions"]["sni_hostname"])
        self.assertEqual("https://publisher.example/news/0", result.url)


class SourceCollectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_heading_and_inline_name_remain_in_read_original(self):
        for markup in ('<h4>Donald Trump</h4>', '<h5>Иран</h5>', '<p>Putin</p>', '<span>guerra</span>'):
            with self.subTest(markup=markup):
                page = html_article().replace(b'</article>', markup.encode() + b'</article>')
                result, _ = await self.collect_one(item(), page)
                self.assertEqual([], result['articles'])
                self.assertTrue(result['skipped'][0]['reason'].startswith('prohibited_'))
                self.assertEqual(1, len(result['originals']))
                self.assertFalse(result['originals'][0]['eligible'])

    async def test_long_teaser_with_paywall_banner_is_not_readable_original(self):
        page = html_article().replace(b'</article>', b'<div class="paywall">Subscribe to continue reading</div></article>')
        result, _ = await self.collect_one(item(), page)
        self.assertEqual([], result['articles'])
        self.assertEqual('original_paywall', result['skipped'][0]['reason'])

    async def collect_one(self, entry, page=None):
        settings = config()
        routes = {settings["feeds"][0]["url"]: rss([entry]), entry["link"]: page or html_article()}
        fetcher = OfflineFetcher(routes)
        result = await collect_sources(START, settings, fetcher=fetcher)
        return result, fetcher

    async def test_eight_hour_boundaries_are_inclusive_and_window_never_expands(self):
        for date, allowed, reason in ((START - timedelta(hours=8), True, None),
                                      (START, True, None),
                                      (START - timedelta(hours=8, seconds=1), False, "date_old"),
                                      (START + timedelta(seconds=1), False, "date_future")):
            with self.subTest(date=date):
                result, fetcher = await self.collect_one(item(date=date.isoformat()))
                self.assertEqual(int(allowed), len(result["articles"]))
                self.assertEqual((START - timedelta(hours=8)).isoformat(), result["window_start"])
                self.assertEqual(START.isoformat(), result["window_end"])
                if reason:
                    self.assertEqual(reason, result["skipped"][0]["reason"])
                    self.assertEqual(1, len(fetcher.calls))  # Known old/future RSS avoids original download.

    async def test_start_with_local_offset_is_stored_as_utc(self):
        start_local = START.astimezone(timezone(timedelta(hours=3)))
        settings = config()
        fetcher = OfflineFetcher({settings["feeds"][0]["url"]: rss([])})
        result = await collect_sources(start_local, settings, fetcher=fetcher)
        self.assertEqual(START.isoformat(), result["started_at"])
        with self.assertRaises(ValueError):
            await collect_sources(START.replace(tzinfo=None), settings, fetcher=fetcher)

    async def test_original_publication_overrides_rss_and_update_does_not(self):
        for date, allowed, reason in (("2026-10-14T08:00:00Z", True, None),
                                      ("2026-10-14T07:59:59Z", False, "date_old"),
                                      ("2026-10-14T16:00:01Z", False, "date_future")):
            with self.subTest(date=date):
                result, _ = await self.collect_one(item(), html_article(date=date))
                self.assertEqual(int(allowed), len(result["articles"]))
                if allowed:
                    self.assertEqual("2026-10-14T08:00:00+00:00", result["articles"][0]["published_at"])
                    self.assertTrue(result["articles"][0]["date_source"].startswith("original_"))
                else:
                    self.assertEqual(reason, result["skipped"][0]["reason"])
        page = html_article(metadata='<script type="application/ld+json">'
                            '{"@type":"NewsArticle","dateModified":"2026-10-14T12:00:00Z"}</script>')
        result, _ = await self.collect_one(item(date=""), page)
        self.assertEqual([], result["articles"])
        self.assertEqual("date_missing", result["skipped"][0]["reason"])

    async def test_missing_or_untrusted_rss_date_requires_original_date(self):
        for date in ("", "bad date", "2026-10-14T12:00:00"):
            with self.subTest(date=date):
                result, _ = await self.collect_one(item(date=date))
                self.assertEqual([], result["articles"])
                self.assertEqual("date_missing", result["skipped"][0]["reason"])
                recovered, _ = await self.collect_one(item(date=date), html_article(date="2026-10-14T12:00:00Z"))
                self.assertEqual(1, len(recovered["articles"]))

    async def test_original_unavailable_or_unreadable_never_becomes_source(self):
        pages = (SourceError("http_403"), b"<html><article><p>Short RSS teaser.</p></article></html>",
                 b"<html><form>Log in to read</form></html>",
                 {"url": item()["link"], "body": b"not HTML", "content_type": "application/pdf"})
        for page in pages:
            with self.subTest(page=type(page).__name__):
                result, _ = await self.collect_one(item(description="RSS summary " * 100), page)
                self.assertEqual([], result["articles"])
                self.assertTrue(result["skipped"])

    async def test_filter_checks_original_body_and_rss_summary_before_selection(self):
        entry = item(description="New policy mentioned by Donald Trump")
        result, fetcher = await self.collect_one(entry)
        self.assertEqual([], result["articles"])
        self.assertEqual("prohibited_name", result["skipped"][0]["reason"])
        self.assertEqual(1, len(fetcher.calls))
        result, _ = await self.collect_one(item(), html_article(text="Sanctions against Russia. " * 80))
        self.assertEqual([], result["articles"])
        self.assertEqual("prohibited_russia_sanctions", result["skipped"][0]["reason"])
        self.assertEqual(1, len(result["originals"]))
        self.assertFalse(result["originals"][0]["eligible"])
        self.assertIn("Sanctions against Russia", result["originals"][0]["text"])

    async def test_all_fifteen_feeds_attempted_and_one_failure_is_isolated(self):
        settings = config(15)
        routes = {feed["url"]: rss([]) for feed in settings["feeds"]}
        routes[settings["feeds"][3]["url"]] = SourceError("http_503")
        article_entry = item(link="https://publisher-7.example/news/0")
        routes[settings["feeds"][7]["url"]] = rss([article_entry])
        routes[article_entry["link"]] = html_article()
        fetcher = OfflineFetcher(routes)
        result = await collect_sources(START, settings, fetcher=fetcher)
        self.assertEqual(15, len(result["feeds"]))
        self.assertEqual({feed["url"] for feed in settings["feeds"]},
                         {url for url, _ in fetcher.calls if url.endswith("/feed")})
        self.assertEqual("error", result["feeds"][3]["status"])
        self.assertEqual("http_503", result["feeds"][3]["error"])
        self.assertEqual(14, sum(feed["status"] == "ok" for feed in result["feeds"]))
        self.assertEqual(1, len(result["articles"]))
        source = result["articles"][0]
        self.assertGreater(len(source["text"]), 400)
        self.assertEqual(article_entry["link"], source["url"])
        self.assertTrue(source["read_at"])

    async def test_same_tracking_url_downloaded_once_and_same_text_not_selected_twice(self):
        settings = config()
        first, same_url, same_text = item(0), item(1), item(2)
        same_url["link"] = first["link"] + "?utm_source=other"
        fetcher = OfflineFetcher({settings["feeds"][0]["url"]: rss([first, same_url, same_text]),
                                  first["link"]: html_article(), same_text["link"]: html_article()})
        result = await collect_sources(START, settings, fetcher=fetcher)
        self.assertEqual(1, len(result["articles"]))
        self.assertEqual({"duplicate_url", "duplicate_text"}, {row["reason"] for row in result["skipped"]})
        self.assertEqual(3, len(fetcher.calls))

    async def test_foreign_original_and_redirect_cannot_inherit_feed_publisher(self):
        foreign = item(link="https://other.example/news/0")
        result, fetcher = await self.collect_one(foreign)
        self.assertEqual([], result["articles"])
        self.assertEqual("original_host_mismatch", result["skipped"][0]["reason"])
        self.assertEqual(1, len(fetcher.calls))
        redirected = {"url": "https://other.example/news/0", "body": html_article(),
                      "content_type": "text/html"}
        result, _ = await self.collect_one(item(), redirected)
        self.assertEqual([], result["articles"])
        self.assertEqual("original_host_mismatch", result["skipped"][0]["reason"])

    async def test_fetch_concurrency_is_bounded(self):
        settings = config(15)
        active = peak = 0

        async def delayed_fetch(url, max_bytes):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.001)
            active -= 1
            return {"url": url, "body": rss([]), "content_type": "application/rss+xml"}

        result = await collect_sources(START, settings, fetcher=delayed_fetch)
        self.assertLessEqual(peak, CONCURRENCY)
        self.assertGreater(peak, 1)
        self.assertEqual(15, len(result["feeds"]))


if __name__ == "__main__":
    unittest.main()
