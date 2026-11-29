"""Send an explicitly approved News draft to the private Formats queue."""

import os
import re
from pathlib import Path
from uuid import UUID

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag
from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from backend.db import connect

FORMATS = "http://formats-web:8000/internal/news-exports"
MAX_NEWS_CHARS = 1500
STATUSES = {"queued", "writing", "exporting", "done", "failed"}
BLOCKS = {"p", "div", "li", "ul", "ol", "section", "article", "blockquote",
          "h1", "h2", "h3", "h4", "h5", "h6"}
DROP = {"script", "style", "iframe", "object", "embed", "svg", "math", "form",
        "input", "button", "textarea", "select", "template", "link", "meta", "base", "noscript"}
DOC_URL = re.compile(r"https://docs\.google\.com/document/d/([a-zA-Z0-9_-]{1,200})(?:/edit)?(?:\?[^\s#]*)?(?:#[^\s]*)?")


class ExportJob(BaseModel):
    job_id: UUID


class Draft(ExportJob):
    title: str = Field(default="", max_length=1500)
    html: str = Field(min_length=1, max_length=24000)

    @field_validator("title", "html")
    @classmethod
    def valid_text(cls, value):
        value.encode("utf-8")
        if any(ord(char) < 32 and char not in "\t\n\r" for char in value):
            raise ValueError("Invalid control character")
        return value


def enabled():
    return bool(os.getenv("NEWS_FORMATS_BRIDGE_KEY_FILE"))


def approved_draft(title, html):
    """Keep visible wording and inline emphasis while removing unsafe markup."""
    title = " ".join(title.split())
    paragraphs, runs = [], []
    document = BeautifulSoup(html, "html.parser")

    def finish_paragraph():
        if runs:
            runs[-1]["text"] = runs[-1]["text"].rstrip(" ")
            if not runs[-1]["text"]:
                runs.pop()
        if runs:
            paragraphs.append({"runs": runs.copy()})
            runs.clear()

    stack = [(child, False, False) for child in reversed(document.contents)]
    while stack:
        node, bold, italic = stack.pop()
        if node is None:
            finish_paragraph()
        elif type(node) is NavigableString:
            text = re.sub(r"\s+", " ", str(node))
            if not runs or runs[-1]["text"].endswith(" "):
                text = text.lstrip(" ")
            if text:
                if runs and (runs[-1]["bold"], runs[-1]["italic"]) == (bold, italic):
                    runs[-1]["text"] += text
                else:
                    runs.append({"text": text, "bold": bold, "italic": italic})
        elif isinstance(node, Tag) and node.name not in DROP:
            if node.name == "br":
                finish_paragraph()
                continue
            bold = bold or node.name in {"strong", "b"}
            italic = italic or node.name in {"em", "i"}
            if node.name in BLOCKS:
                finish_paragraph()
                stack.append((None, False, False))
            stack.extend((child, bold, italic) for child in reversed(node.contents))
    finish_paragraph()

    if not paragraphs:
        raise HTTPException(422, "Добавьте текст новости.")
    count = len(" ".join(filter(None, [title] + [
        "".join(run["text"] for run in row["runs"]) for row in paragraphs
    ])))
    if count > MAX_NEWS_CHARS:
        raise HTTPException(422, f"Новость с заголовком занимает {count} символов. Максимум 1500.")
    return {"title": title, "paragraphs": paragraphs}


def bridge(method, request_id, payload=None, *, retry=False):
    if not enabled():
        raise HTTPException(404, "Создание документов не подключено.")
    try:
        key = Path(os.environ["NEWS_FORMATS_BRIDGE_KEY_FILE"]).read_text(encoding="utf-8").strip()
        if not key:
            raise ValueError()
        endpoint = FORMATS if payload is not None else f"{FORMATS}/{request_id}"
        if retry:
            endpoint += "/retry"
        with httpx.Client(timeout=httpx.Timeout(8, connect=3), follow_redirects=False, trust_env=False) as client:
            response = client.request(method, endpoint, headers={"Authorization": "Bearer " + key},
                                      **({"json": payload} if payload is not None else {}))
    except (OSError, ValueError, httpx.HTTPError):
        raise HTTPException(503, "Сервис документов временно недоступен. Повторите позже.") from None

    if response.status_code == 404 and method == "GET":
        return None
    if response.status_code == 404 and retry:
        raise HTTPException(404, "Документ для этого задания еще не создан.")
    if response.status_code == 409:
        message = "Повторная доставка доступна после ошибки Google." if retry else (
            "Для этого задания уже выбран текст документа. Для новой версии запустите новое задание News."
        )
        raise HTTPException(409, message)
    if response.status_code in {424, 503}:
        raise HTTPException(503, "Создание документа пока недоступно. Проверьте подключение Google в «Объединении форматов».")
    if response.status_code not in {200, 201, 202}:
        raise HTTPException(502, "Не удалось получить ответ сервиса документов.")
    try:
        body = response.json()
        status = body.get("status")
        if not isinstance(status, str) or status not in STATUSES:
            raise ValueError()
        result = {"status": status}
        if status == "done":
            url = body.get("url")
            match = DOC_URL.fullmatch(url) if isinstance(url, str) else None
            if not match:
                raise ValueError()
            result["url"] = "https://docs.google.com/document/d/" + match[1] + "/edit"
        if status == "failed":
            retryable = body.get("retryable") is True
            result["retryable"] = retryable
            result["error"] = (
                "Материалы готовы. Не удалось доставить документ в Google. Можно повторить доставку."
                if retryable else "Не удалось подготовить форматы. Для новой попытки запустите новое задание News."
            )
        return result
    except (AttributeError, ValueError):
        raise HTTPException(502, "Сервис документов вернул неверный статус.") from None


def own_news(job_id, auth, authorize_mutation=None):
    if not enabled():
        raise HTTPException(404, "Создание документов не подключено.")
    with connect() as db:
        if authorize_mutation:
            authorize_mutation(db, auth)
        row = db.execute(
            "SELECT id FROM news_jobs WHERE id=%s AND session_hash=%s AND status='succeeded'",
            (job_id, auth["token_hash"]),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Готовая новость не найдена в этой сессии.")


def install_routes(app, base, session, authorize_mutation):
    @app.post(base + "/api/export", status_code=202)
    def submit(body: Draft, auth=Depends(session)):
        own_news(body.job_id, auth, authorize_mutation)
        draft = approved_draft(body.title, body.html)
        return bridge("POST", body.job_id, {"request_id": str(body.job_id), **draft})

    @app.get(base + "/api/export")
    def status(job_id: UUID, auth=Depends(session)):
        own_news(job_id, auth)
        return bridge("GET", job_id)

    @app.post(base + "/api/export/retry", status_code=202)
    def retry(body: ExportJob, auth=Depends(session)):
        own_news(body.job_id, auth, authorize_mutation)
        return bridge("POST", body.job_id, retry=True)
