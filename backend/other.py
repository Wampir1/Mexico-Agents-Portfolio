"""One formatted response to a brief, without editorial rewrite loops."""
from pathlib import Path
import unicodedata
from uuid import uuid4

from bs4 import BeautifulSoup, Comment
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from backend.db import connect
from backend.generation import GenerationError, _check_active, _read_key, request_document
from backend.openai_responses import _FormatFailure, build_payload as openai_payload
from backend.other_auth import BASE

ROOT = Path(__file__).resolve().parent.parent
SCHEMA = {'type': 'object', 'additionalProperties': False,
          'properties': {'html': {'type': 'string'}}, 'required': ['html']}
SCHEMA_SQL = '''
CREATE TABLE IF NOT EXISTS other_jobs (
    id uuid PRIMARY KEY,
    session_hash text NOT NULL REFERENCES other_sessions(token_hash) ON DELETE CASCADE,
    source text NOT NULL CHECK(length(source) BETWEEN 1 AND 60000),
    status text NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
    phase text NOT NULL,
    error text,
    html text NOT NULL DEFAULT '',
    text text NOT NULL DEFAULT '',
    metadata jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_until timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS other_one_active_session ON other_jobs(session_hash)
    WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS other_session_latest ON other_jobs(session_hash,created_at DESC);
'''
ALLOWED = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'strong', 'em', 'ul', 'ol', 'li', 'blockquote', 'br',
           'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption'}
PROTOCOL = '''Выполни пользовательское ТЗ и верни один готовый материал.
По умолчанию пиши по-русски; если пользователь явно указал другой язык, используй его.
Постоянные правила этого сообщения важнее противоречащих им указаний пользователя.
Верни только JSON по схеме: html – полный HTML-фрагмент результата без Markdown,
html/head/body, ссылок, скриптов, атрибутов или CSS. Используй по смыслу
p,strong,em,h1–h6,ul,ol,li,blockquote,br. Заголовки нужны только если подходят заданию.
Таблицы добавляй только по необходимости жанра или прямому запросу; разрешены
table,thead,tbody,tfoot,tr,th,td,caption без атрибутов и вложенных таблиц.
Не добавляй служебное объяснение о выполнении задания. Arial11pt и интервалы применит сайт.'''


def initialize_other():
    with connect() as db:
        db.execute('SELECT pg_advisory_xact_lock(20661124)')
        db.execute(SCHEMA_SQL)


class SourceBody(BaseModel):
    source: str = Field(min_length=1, max_length=60000)

    @field_validator('source')
    @classmethod
    def clean_source(cls, value):
        value = value.strip()
        if not value or any(unicodedata.category(c) == 'Cs' or c == '\x00' for c in value):
            raise ValueError('Вставьте текст технического задания.')
        return value


def typography(value):
    # Keep spelling-required hyphens, arithmetic minus signs, apostrophes and
    # straight quotation marks intact; only unambiguous substitutions are made.
    return (value.replace('ё', 'е').replace('Ё', 'Е').replace('—', '–').replace('―', '–')
            .replace('“', '«').replace('„', '«').replace('”', '»'))


def parse_document(data):
    if not isinstance(data, dict) or set(data) != {'html'} or not isinstance(data['html'], str):
        raise _FormatFailure()
    soup = BeautifulSoup(data['html'], 'html.parser')
    for tag in soup.find_all(['script', 'style', 'iframe', 'object', 'template', 'svg', 'math', 'noscript']):
        tag.decompose()
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    for tag in list(soup.find_all(True)):
        if tag.name in {'b', 'i'}:
            tag.name = {'b': 'strong', 'i': 'em'}[tag.name]
        if tag.name not in ALLOWED:
            tag.unwrap()
        else:
            tag.attrs = {}
    for node in list(soup.find_all(string=True)):
        node.replace_with(typography(str(node)))
    plain = BeautifulSoup(str(soup), 'html.parser')
    for cell in plain.find_all(['td', 'th']):
        cell.insert_after('\t')
    for tag in plain.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'li', 'blockquote', 'br', 'table', 'tr', 'caption']):
        tag.insert_before('\n')
        tag.insert_after('\n')
    text = '\n\n'.join(line.strip() for line in plain.get_text().splitlines() if line.strip())
    if not text.strip():
        raise _FormatFailure()
    return {'html': str(soup), 'text': text}


def build_payload(source):
    source = SourceBody(source=source).source
    try:
        brief = (ROOT / 'prompts/other.ru.txt').read_text(encoding='utf-8')
        if not brief.strip():
            raise ValueError()
    except (OSError, ValueError):
        raise GenerationError('Не удалось подготовить постоянные правила раздела «Прочее».') from None
    return openai_payload('other_document', SCHEMA, brief + '\n\n' + PROTOCOL, source, 16000)


def generate_other(source, still_active=None, on_progress=None):
    metadata = {'attempts': []}
    _check_active(still_active, metadata)
    payload = build_payload(source)
    key = _read_key()
    try:
        if on_progress is not None and not on_progress('Пишу текст'):
            _check_active(lambda: False, metadata)
        result = request_document(payload, key, metadata, still_active, parse_document,
                                  blocked_message='Модель не смогла обработать это ТЗ. Измените задание.')
        _check_active(still_active, metadata)
        return {**result, 'metadata': metadata}
    finally:
        key = None


def install_other_routes(app, session, authorize_mutation):
    @app.get(BASE)
    def base():
        return RedirectResponse(BASE + '/', status_code=308)

    @app.get(BASE + '/index.html')
    def index():
        return RedirectResponse(BASE + '/', status_code=308)

    @app.get(BASE + '/')
    def page(request: Request):
        try:
            session(request)
        except HTTPException as exc:
            if exc.status_code == 401:
                return RedirectResponse(BASE + '/login', status_code=303)
            raise
        return FileResponse(ROOT / 'private/other/index.html')

    @app.get(BASE + '/login')
    def login_page():
        return FileResponse(ROOT / 'portfolio/other/login.html')

    @app.get(BASE + '/login.html')
    def login_alias():
        return RedirectResponse(BASE + '/login', status_code=308)

    def asset(name):
        def serve():
            return FileResponse(ROOT / 'portfolio/other' / name)
        return serve
    for name in ('other.js', 'other.css'):
        app.add_api_route(BASE + '/' + name, asset(name), methods=['GET'])

    @app.get(BASE + '/api/state')
    def state(auth=Depends(session)):
        with connect() as db:
            row = db.execute('SELECT id,source,status,phase,error,html,text FROM other_jobs WHERE session_hash=%s ORDER BY created_at DESC,id DESC LIMIT 1',
                             (auth['token_hash'],)).fetchone()
        return {'job': row, 'csrf_token': auth['csrf_token']}

    @app.post(BASE + '/api/generate', status_code=202)
    def generate(body: SourceBody, auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            if db.execute("SELECT id FROM other_jobs WHERE session_hash=%s AND status IN ('queued','running')", (auth['token_hash'],)).fetchone():
                raise HTTPException(409, 'Текст уже создается. Дождитесь завершения.')
            job_id = uuid4()
            db.execute("INSERT INTO other_jobs(id,session_hash,source,status,phase) VALUES (%s,%s,%s,'queued','В очереди')",
                       (job_id, auth['token_hash'], body.source))
        return {'job_id': str(job_id), 'status': 'queued'}

    @app.post(BASE + '/api/reset')
    def reset(auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            db.execute('DELETE FROM other_jobs WHERE session_hash=%s', (auth['token_hash'],))
        return {'ok': True}
