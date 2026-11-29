"""Blog-only word counting; keep the original social announcement separate."""
import re
from dataclasses import dataclass
from html import escape

from bs4 import BeautifulSoup

MIN_WORDS = 400
MAX_WORDS = 600
TARGET_WORDS = 500
MAX_REVISIONS = 5
# Hyphenated words, apostrophes and decimal numbers are single words.
WORDS = re.compile(r"[^\W_]+(?:[’'‑-][^\W_]+)*(?:[.,]\d+)?", re.UNICODE)


def count_words(body_html):
    soup = BeautifulSoup(body_html, "html.parser")
    # Separate blocks without splitting words that contain inline emphasis.
    for tag in soup.find_all(["h2", "p", "li", "ul", "ol", "br"]):
        tag.insert_before(" ")
        tag.insert_after(" ")
    return len(WORDS.findall(soup.get_text()))


@dataclass(frozen=True)
class BlogDocument:
    social_html: str
    title: str
    body_html: str
    word_count: int

    @property
    def article_html(self):
        return f"<h1>{escape(self.title, quote=False)}</h1>" + self.body_html


def split_document(safe_html, title):
    """Input must already be sanitized. H1 separates social text and article."""
    soup = BeautifulSoup(safe_html, "html.parser")
    heading = soup.find("h1")
    if heading is None or heading.parent is not soup:
        raise ValueError("Article boundary missing")
    nodes = list(soup.contents)
    index = next(i for i, node in enumerate(nodes) if node is heading)
    body = "".join(str(node) for node in nodes[index + 1:])
    return BlogDocument("".join(str(node) for node in nodes[:index]), title, body, count_words(body))
