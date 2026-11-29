"""Formatting safety and plain copy only; no editorial assessment."""
from bs4 import BeautifulSoup

ALLOWED = {'h1', 'h2', 'h3', 'h4', 'p', 'em', 'strong', 'ul', 'ol', 'li'}


def article_output(html, source):
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.find_all(['script', 'style', 'iframe', 'object', 'template']):
        tag.decompose()
    for tag in list(soup.find_all(True)):
        if tag.name not in ALLOWED:
            tag.unwrap()
        else:
            tag.attrs = {}
    # Apply the user's heading format without changing article wording.
    # Accept legacy headings too, so previously saved material still works.
    for index, tag in enumerate(soup.find_all(['h1', 'h2', 'h3', 'h4'])):
        tag.name = 'h1' if index == 0 else 'h2'
    # Add block boundaries without breaking inline emphasis or punctuation.
    plain = BeautifulSoup(str(soup), 'html.parser')
    for tag in plain.find_all(['h1', 'h2', 'p', 'li']):
        tag.insert_before('\n')
        tag.insert_after('\n')
    text = '\n\n'.join(line.strip() for line in plain.get_text().splitlines() if line.strip())
    return {'html': str(soup), 'text': text, 'source_url': source['url'],
            'published_at': source['published_at'], 'technical': False}
