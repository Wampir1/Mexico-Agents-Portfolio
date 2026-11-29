"""Read untrusted RSS/originals with a fixed UTC window and a serializable audit.

Nothing in a feed or article is executed. Dates without an explicit timezone,
RSS summaries, paywall teasers and inaccessible originals cannot become sources.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import ipaddress
import json
import re
import socket
import unicodedata
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import feedparser
import httpx

UTC = timezone.utc
FEED_BYTES = 2_000_000
ARTICLE_BYTES = 3_000_000
CONCURRENCY = 8
RUN_TIMEOUT = 240
REQUEST_TIMEOUT = 25
MAX_FEED_ENTRIES = 150
USER_AGENT = "Mexico_Agents/1.0 (+RSS article reader)"
ARTICLE_SELECTORS = "[itemprop='articleBody'],.entry-content,.article-body,.article__body,.story-body,.article-content,.post-content,article"
ACCESS_MARKERS = re.compile(r"(?:subscribe\s+to\s+(?:continue|read|keep\s+reading)|sign\s+in\s+to\s+(?:continue|read)|suscribete\s+para\s+(?:seguir|leer|continuar)|registrate\s+para\s+(?:seguir|leer|continuar)|contenido\s+exclusivo\s+para\s+suscriptores|подпишитесь.{0,40}читать)")


class SourceError(Exception):
    """Only stable public reason codes may leave the collector."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass
class FetchResult:
    url: str
    body: bytes
    content_type: str = ""


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise SourceError("unsafe_url")
    if parts.username is not None or parts.password is not None:
        raise SourceError("unsafe_url")
    try:
        port = parts.port
    except ValueError as exc:
        raise SourceError("unsafe_url") from exc
    if port not in {None, 80, 443}:
        raise SourceError("unsafe_url")
    host = parts.hostname.lower().rstrip(".")
    if any(char.isspace() for char in host) or "\\" in url or len(url) > 4096:
        raise SourceError("unsafe_url")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise SourceError("unsafe_url")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and (not address.is_global or address.is_multicast or address.is_reserved):
        raise SourceError("unsafe_url")
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None or (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443) else f"{host}:{port}"
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}]
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", urlencode(query), ""))


def _publisher_host_matches(article_url: str, feed_url: str) -> bool:
    feed_host = urlsplit(feed_url).hostname.lower().rstrip(".")
    article_host = urlsplit(article_url).hostname.lower().rstrip(".")
    feed_host = feed_host.removeprefix("www.")
    article_host = article_host.removeprefix("www.")
    return article_host == feed_host or article_host.endswith("." + feed_host)


async def _public_addresses(host: str, port: int) -> list[str]:
    try:
        literal = ipaddress.ip_address(host)
        addresses = [str(literal)]
    except ValueError:
        try:
            records = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM), timeout=5)
        except (OSError, TimeoutError) as exc:
            raise SourceError("dns_error") from exc
        addresses = sorted({record[4][0] for record in records}, key=lambda value: (ipaddress.ip_address(value).version, value))
    if not addresses or any(not ipaddress.ip_address(value).is_global or ipaddress.ip_address(value).is_multicast
                            or ipaddress.ip_address(value).is_reserved for value in addresses):
        raise SourceError("unsafe_url")
    return addresses


async def fetch_url(client: httpx.AsyncClient, url: str, max_bytes: int) -> FetchResult:
    """Pin each request to a vetted IP; preserve TLS SNI and HTTP Host.

    DNS validation alone would leave a rebinding race. Every redirect is validated
    and resolved again; proxies from the environment are disabled on the client.
    """
    current = canonical_url(url)
    async with asyncio.timeout(REQUEST_TIMEOUT):
        for _ in range(6):
            parsed = urlsplit(current)
            host = parsed.hostname
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            addresses = await _public_addresses(host, port)
            pinned = httpx.URL(current).copy_with(host=addresses[0])
            try:
                async with client.stream("GET", pinned, headers={
                    "Host": parsed.netloc, "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.1",
                }, extensions={"sni_hostname": host}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise SourceError("redirect_error")
                        current = canonical_url(urljoin(current, location))
                        continue
                    if response.status_code >= 400:
                        raise SourceError(f"http_{response.status_code}")
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and int(length) > max_bytes:
                        raise SourceError("response_too_large")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            raise SourceError("response_too_large")
                    return FetchResult(current, bytes(data), response.headers.get("content-type", ""))
            except httpx.TimeoutException as exc:
                raise SourceError("request_timeout") from exc
            except httpx.HTTPError as exc:
                raise SourceError("network_error") from exc
        raise SourceError("redirect_limit")


def parse_publication_date(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
        except (ValueError, TypeError, OverflowError):
            return None
    if result.tzinfo is None or result.utcoffset() is None:
        return None
    return result.astimezone(UTC)


def _normalized(text: str) -> str:
    return " ".join("".join(character for character in unicodedata.normalize("NFKD", text.casefold())
                           if not unicodedata.combining(character)).split())


def prohibited_reason(text: str) -> str | None:
    value = _normalized(text)
    # Surnames intentionally suffice: spelling variants and euphemistic omissions
    # of given names must not let a prohibited person through.
    if re.search(r"(?<!\w)(?:trumps?|donald\s+tramp|трамп(?:а|у|ом|е|ы|ов|ам|ами|ах)?|putin|путин(?:а|у|ом|е|ы|ов|ам|ами|ах)?|zelensk(?:y|yy|iy|i|yi|ii|ij)|зеленс[кь]\w*)(?!\w)", value):
        return "prohibited_name"
    if re.search(r"(?<!\w)(?:iran\w*|иран\w*|tehran\w*|teheran\w*|тегеран\w*)(?!\w)", value):
        return "prohibited_iran"
    if re.search(r"(?<!\w)(?:wars?|warfare|wartime|guerra\w*|belic\w*|воин[ауыое]\w*|воина\w*|военн\w*|armed\s+(?:conflicts?|clashes|confrontations)|military\s+(?:operation|conflict|offensive|confrontation)\w*|operacion\w*\s+militar\w*|(?:conflict[oa]s?|enfrentamientos?)\s+armad\w*|вооруженн\w*\s+(?:конфликт|столкновен|противостояни)\w*|invasion\w*|invasiones|вторжен\w*|hostilities|hostilidades|airstrikes?|ataques?\s+aereos?|missile\s+(?:attacks?|strikes?)|ракетн\w*\s+удар\w*|bombard\w*|бомбард\w*)(?!\w)", value):
        return "prohibited_war"
    sanctions = re.search(r"(?<!\w)(?:sanctions?|sancion\w*|санкци\w*)(?!\w)", value)
    russia = re.search(r"(?<!\w)(?:russia\w*|rusia|rus[oa]s?|росси\w*|русск\w*|moscow|moscu|москв\w*|kremlin|кремл\w*)(?!\w)", value)
    if sanctions and russia:
        return "prohibited_russia_sanctions"
    return None


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def extract_original(body: bytes, url: str | None = None) -> dict:
    soup = BeautifulSoup(body, "lxml")
    title_tag = soup.find("h1")
    document_title = _clean_text(title_tag.get_text(" ")) if title_tag else ""
    publication = None
    date_source = None
    article_body = None
    structured_title = None
    structured_articles = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            payload = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue
        # Walk @graph, not arbitrary embedded recommendation lists. A related
        # Article must never supply the primary publication date or articleBody.
        roots = payload if isinstance(payload, list) else [payload]
        nodes = []
        for root in roots:
            if isinstance(root, dict):
                nodes.append(root)
                nodes.extend(root.get("@graph", []) if isinstance(root.get("@graph"), list) else [])
        for node in nodes:
            if not isinstance(node, dict):
                continue
            types = node.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if not isinstance(types, list) or not any(str(kind).endswith(("Article", "NewsArticle", "BlogPosting")) for kind in types):
                continue
            structured_articles.append(node)
    def relevance(node):
        urls = [node.get("url"), node.get("@id")]
        main_page = node.get("mainEntityOfPage")
        urls.append(main_page.get("@id") if isinstance(main_page, dict) else main_page)
        matching = False
        for candidate in urls:
            if url and isinstance(candidate, str):
                try:
                    matching = matching or canonical_url(candidate) == canonical_url(url)
                except SourceError:
                    pass
        types = node.get("@type", [])
        headline = node.get("headline", "")
        title_matches = isinstance(headline, str) and bool(document_title) and _normalized(headline) == _normalized(document_title)
        return (matching, title_matches, "NewsArticle" in types)
    if structured_articles:
        node = max(structured_articles, key=relevance)
        explicit_url = node.get("url") or node.get("mainEntityOfPage") or node.get("@id")
        identity = relevance(node)
        if url and not any(identity[:2]) and (explicit_url or len(structured_articles) > 1):
            node = {}  # Ambiguous/unrelated structured metadata is not a date.
        if node.get("isAccessibleForFree") is False:
            raise SourceError("original_paywall")
        # Read only the selected primary Article; date/body must share its scope.
        parsed = parse_publication_date(node.get("datePublished"))
        if parsed:
            publication, date_source = parsed, "original_jsonld_datePublished"
        if isinstance(node.get("articleBody"), str):
            article_body = node["articleBody"]
        if isinstance(node.get("headline"), str):
            structured_title = node["headline"]
    for name in ("article:published_time", "og:published_time", "datePublished", "pubdate", "publication_date", "parsely-pub-date"):
        meta = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name}) or soup.find("meta", attrs={"itemprop": name})
        parsed = parse_publication_date(meta.get("content")) if meta else None
        if publication is None and parsed:
            publication, date_source = parsed, f"original_meta_{name}"
    if publication is None:
        time_tag = soup.find("time", attrs={"itemprop": "datePublished"})
        parsed = parse_publication_date(time_tag.get("datetime")) if time_tag else None
        if parsed:
            publication, date_source = parsed, "original_time_datePublished"
    title = document_title or structured_title
    if not title:
        title = _clean_text(soup.title.get_text(" ")) if soup.title else ""
    if re.search(r"(?:access denied|just a moment|verify.{0,20}human|sign in|log in|iniciar sesion|acceso denegado)", _normalized(title or "")):
        raise SourceError("original_unreadable")
    primary_containers = soup.select(ARTICLE_SELECTORS)
    if not primary_containers and publication and title_tag:
        primary_containers = soup.select("main")
    # Check restrictions before removing subscription/paywall UI. Otherwise a
    # long preview followed by a blocking subscribe banner could look complete.
    if any(ACCESS_MARKERS.search(_normalized(container.get_text(" "))) for container in primary_containers):
        raise SourceError("original_paywall")
    # Remove unrelated sidebars/recommendations before selecting article content.
    for tag in soup.select("script,style,nav,header,footer,aside,form,noscript,iframe,button,[hidden],[aria-hidden='true']"):
        tag.decompose()
    for tag in soup.find_all(True):
        if tag.attrs is None:  # A parent may already have been decomposed.
            continue
        marker = " ".join(tag.get("class", [])) + " " + str(tag.get("id", ""))
        if re.search(r"(?:^|[-_\s])(?:related|recommended|recommendations|share|social|newsletter|comments|sidebar|advertisement|ads|menu|navigation|paywall|subscription|cookie)(?:$|[-_\s])", marker, re.I):
            tag.decompose()
    candidates = soup.select(ARTICLE_SELECTORS)
    if not candidates and publication and title_tag:
        candidates = soup.select("main")
    texts = []
    for candidate in candidates:
        # Keep short headings, captions, list/table cells and inline text too:
        # a prohibited name in H4 or a short paragraph is still source content.
        text = _clean_text(candidate.get_text(" "))
        if text:
            texts.append(text)
    if article_body:
        texts.append(_clean_text(BeautifulSoup(article_body, "lxml").get_text(" ")))
    text = max(texts, key=len, default="")
    # Conservative minimum avoids navigation pages and short locked teasers.
    if len(text) < 400 or len(text.split()) < 65:
        raise SourceError("original_unreadable")
    if len(text) > 250_000:
        raise SourceError("article_too_large")
    # Explicit access restrictions are not evidence that a complete original was read.
    if ACCESS_MARKERS.search(_normalized(text)):
        raise SourceError("original_paywall")
    return {"title": title, "text": text, "published_at": publication, "date_source": date_source}


def _window_reason(date: datetime | None, start: datetime) -> str | None:
    if date is None:
        return "date_missing"
    if date > start:
        return "date_future"
    if date < start - timedelta(hours=8):
        return "date_old"
    return None


def _title_tokens(title: str) -> set[str]:
    stop = {"de", "la", "el", "en", "los", "las", "del", "por", "para", "con", "una", "un", "que", "the", "and", "for", "with", "from", "this", "mexico"}
    return {word for word in re.findall(r"\w+", _normalized(title)) if len(word) > 2 and word not in stop}


def deduplicate_articles(articles: list[dict]) -> tuple[list[dict], list[dict]]:
    kept, skipped = [], []
    for article in sorted(articles, key=lambda item: (item["published_at"], item["url"]), reverse=True):
        reason = None
        tokens = _title_tokens(article["title"])
        normalized = _normalized(article["text"])
        words = normalized.split()
        shingles = {" ".join(words[index:index + 5]) for index in range(max(0, len(words) - 4))}
        for existing in kept:
            if article["url"] == existing["url"]:
                reason = "duplicate_url"
            elif normalized == _normalized(existing["text"]):
                reason = "duplicate_text"
            else:
                other_words = _normalized(existing["text"]).split()
                other = {" ".join(other_words[index:index + 5]) for index in range(max(0, len(other_words) - 4))}
                if shingles and other and len(shingles & other) / min(len(shingles), len(other)) >= .85:
                    reason = "duplicate_text"
                other_tokens = _title_tokens(existing["title"])
                if len(tokens) >= 6 and len(other_tokens) >= 6 and len(tokens & other_tokens) / len(tokens | other_tokens) >= .85:
                    reason = reason or "duplicate_event"
            if reason:
                break
        if reason:
            skipped.append({"feed_id": article["feed_id"], "url": article["url"], "reason": reason})
        else:
            kept.append(article)
    return kept, skipped


async def collect_sources(started_at: datetime, config: dict, *, fetcher=None) -> dict:
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("started_at must have an explicit timezone")
    start = started_at.astimezone(UTC)
    semaphore = asyncio.Semaphore(CONCURRENCY)
    audit = {"started_at": start.isoformat(), "window_start": (start - timedelta(hours=8)).isoformat(),
             "window_end": start.isoformat(), "articles": [], "originals": [], "feeds": [], "skipped": []}
    seen_urls = set()
    async with httpx.AsyncClient(timeout=httpx.Timeout(15, connect=5), follow_redirects=False, trust_env=False,
                                 limits=httpx.Limits(max_connections=CONCURRENCY, max_keepalive_connections=CONCURRENCY)) as client:
        async def fetch(url, limit):
            async with semaphore:
                result = await (fetcher(url, limit) if fetcher else fetch_url(client, url, limit))
                if isinstance(result, dict):
                    result = FetchResult(**result)
                if len(result.body) > limit:
                    raise SourceError("response_too_large")
                canonical_url(result.url)
                return result

        async def read_article(entry, feed, state):
            url = None
            original_record = None
            try:
                url = canonical_url(entry.get("link", ""))
                if not _publisher_host_matches(url, feed["url"]):
                    raise SourceError("original_host_mismatch")
                if url in seen_urls:
                    raise SourceError("duplicate_url")
                seen_urls.add(url)
                rss_date = parse_publication_date(entry.get("published"))
                rss_reason = _window_reason(rss_date, start)
                if rss_reason in {"date_old", "date_future"}:
                    raise SourceError(rss_reason)
                title = BeautifulSoup(entry.get("title", ""), "lxml").get_text(" ")
                # RSS text may reject a source; it can never substitute an original.
                rss_text = " ".join([title, entry.get("summary", ""), *[part.get("value", "") for part in entry.get("content", [])]])
                reason = prohibited_reason(BeautifulSoup(rss_text, "lxml").get_text(" "))
                if reason:
                    raise SourceError(reason)
                state["originals_attempted"] += 1
                result = await fetch(url, ARTICLE_BYTES)
                if not _publisher_host_matches(result.url, feed["url"]):
                    raise SourceError("original_host_mismatch")
                if result.content_type and not any(value in result.content_type.lower() for value in ("text/html", "application/xhtml")):
                    raise SourceError("original_not_html")
                original = extract_original(result.body, result.url)
                date = original["published_at"] or rss_date
                final_url = canonical_url(result.url)
                original_record = {"id": hashlib.sha256(final_url.encode()).hexdigest()[:24],
                    "url": final_url, "requested_url": url, "feed_id": str(feed["id"]),
                    "publisher": feed["publisher"], "language": feed.get("language", ""),
                    "title": original["title"] or title, "text": original["text"],
                    "published_at": date.isoformat() if date else None,
                    "date_source": original["date_source"] or ("rss_published" if rss_date else None),
                    "rss_published_at": rss_date.isoformat() if rss_date else None,
                    "read_at": datetime.now(UTC).isoformat(), "eligible": False}
                audit["originals"].append(original_record)
                state["articles_read"] += 1
                reason = _window_reason(date, start)
                if reason:
                    raise SourceError(reason)
                reason = prohibited_reason(original["title"] + " " + original["text"])
                if reason:
                    raise SourceError(reason)
                original_record["eligible"] = True
                audit["articles"].append(original_record)
            except asyncio.CancelledError:
                audit["skipped"].append({"feed_id": str(feed["id"]), "url": url, "reason": "run_timeout"})
                raise
            except (SourceError, TimeoutError) as exc:
                state["skipped"] += 1
                if original_record is not None:
                    original_record["skip_reason"] = exc.reason if isinstance(exc, SourceError) else "request_timeout"
                audit["skipped"].append({"feed_id": str(feed["id"]), "url": url,
                                          "reason": exc.reason if isinstance(exc, SourceError) else "request_timeout"})
            except Exception:
                state["skipped"] += 1
                audit["skipped"].append({"feed_id": str(feed["id"]), "url": url, "reason": "article_parse_error"})

        async def read_feed(feed):
            state = {"id": str(feed["id"]), "publisher": feed["publisher"], "status": "running",
                     "entries": 0, "originals_attempted": 0, "articles_read": 0, "skipped": 0}
            audit["feeds"].append(state)
            try:
                result = await fetch(feed["url"], FEED_BYTES)
                parsed = feedparser.parse(result.body)
                if not parsed.entries and (parsed.bozo or not parsed.get("version")):
                    raise SourceError("feed_parse_error")
                state["entries"] = len(parsed.entries)
                state["parse_warning"] = bool(parsed.bozo)
                if len(parsed.entries) > MAX_FEED_ENTRIES:
                    audit["skipped"].append({"feed_id": str(feed["id"]), "reason": "feed_entry_limit",
                                              "count": len(parsed.entries) - MAX_FEED_ENTRIES})
                await asyncio.gather(*(read_article(entry, feed, state) for entry in parsed.entries[:MAX_FEED_ENTRIES]))
                state["status"] = "ok"
            except asyncio.CancelledError:
                state.update(status="error", error="run_timeout")
                raise
            except (SourceError, TimeoutError) as exc:
                state.update(status="error", error=exc.reason if isinstance(exc, SourceError) else "request_timeout")
            except Exception:
                state.update(status="error", error="feed_parse_error")

        try:
            async with asyncio.timeout(RUN_TIMEOUT):
                await asyncio.gather(*(read_feed(feed) for feed in config["feeds"] if feed.get("enabled", True)))
        except TimeoutError:
            audit["timed_out"] = True
    audit["articles"], duplicates = deduplicate_articles(audit["articles"])
    audit["skipped"].extend(duplicates)
    duplicate_lookup = {(item["feed_id"], item["url"]): item["reason"] for item in duplicates}
    for original in audit["originals"]:
        reason = duplicate_lookup.get((original["feed_id"], original["url"]))
        if reason:
            original.update(eligible=False, skip_reason=reason)
    order = {str(feed["id"]): index for index, feed in enumerate(config["feeds"])}
    audit["feeds"].sort(key=lambda state: order[state["id"]])
    return audit
