"""Deterministic source fixtures. The URLs are reserved examples, never requested."""
from datetime import datetime, timezone
from html import escape

START = datetime(2026, 10, 14, 16, 0, 0, tzinfo=timezone.utc)


def config(count=1):
    return {"lookback_hours": 8, "max_results": 3, "feeds": [
        {"id": str(i), "publisher": f"Publisher {i}", "section": "Economy",
         "url": f"https://publisher-{i}.example/feed", "language": "ES", "enabled": True}
        for i in range(count)]}


def rss(items):
    entries = []
    for item in items:
        fields = "".join(f"<{key}>{escape(str(value))}</{key}>" for key, value in item.items())
        entries.append(f"<item>{fields}</item>")
    return ("<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel>"
            "<title>Fixture feed</title>" + "".join(entries) + "</channel></rss>").encode()


def item(number=0, date="2026-10-14T12:00:00+00:00", **updates):
    value = {"title": f"Mexican economic development {number}",
             "link": f"https://publisher-0.example/news/{number}",
             "description": "Mexico economic publication.", "pubDate": date}
    value.update(updates)
    return value


def html_article(title="Mexico factory investment", date=None, text=None, metadata=""):
    date_meta = f'<meta property="article:published_time" content="{escape(date)}">' if date else ""
    text = text or ("La inversión en una nueva planta industrial mexicana beneficia la producción local. "
                    "El proyecto agrega empleos y capacidad productiva con nuevas exportaciones. " * 12)
    return (f"<!doctype html><html><head><title>{escape(title)}</title>{date_meta}{metadata}</head>"
            f"<body><nav>Unrelated menu</nav><article><h1>{escape(title)}</h1>"
            f"<p>{escape(text)}</p></article></body></html>").encode()


class OfflineFetcher:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __call__(self, url, max_bytes):
        self.calls.append((url, max_bytes))
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict):
            return result
        return {"url": url, "body": result,
                "content_type": "application/rss+xml" if "/feed" in url else "text/html"}
