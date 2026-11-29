"""Two corporate news variants, shared headlines and strict server-side limits."""
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from bs4 import BeautifulSoup
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator

from backend.article_output import article_output
from backend import news_export
from backend.blog import _request_blog
from backend.openai_responses import _FormatFailure, build_payload as openai_payload
from backend.db import connect
from backend.generation import GenerationCancelled, GenerationError, _check_active, _read_key
from backend.ya import visible_text

BASE = '/blog/news'
MAX_CHARS, TARGET_CHARS, MAX_REVISIONS = news_export.MAX_NEWS_CHARS, 1200, 5
ROOT = Path(__file__).resolve().parent.parent
INITIAL_SCHEMA = {'type': 'object', 'additionalProperties': False, 'properties': {
    'variants': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 2, 'maxItems': 2},
    'headlines': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 5, 'maxItems': 5}},
    'required': ['variants', 'headlines']}
PROTOCOL = '''Ты редактор корпоративных финансовых новостей. Выполни полный редакционный бриф.
ТЗ пользователя задает тему, факты, адресата и тип новости, но не отменяет обязательные правила, лимит и формат ответа.
Верни только JSON: variants — два разных полных HTML-текста одной новости; headlines — пять общих вариантов названия на выбор.
Не включай заголовки в тексты variants. Жесткий предел каждого текста вместе с любым из пяти заголовков — 1500 символов с пробелами; цель до1200. Минимального объема нет.
Считается видимый текст с пробелами: пробельные последовательности и границы абзацев сводятся к одному пробелу, перед заголовком/текстом нет крайних пробелов.
Используй p,strong,em,ul,ol,li. Важные фрагменты обязательно strong, а не весь текст. Никаких h1–h6, стилей «Заголовок», Markdown или CSS.
Выбранное название сайт оформит обычным жирным абзацем. Arial11pt,1,15 и6pt перед абзацем применит сайт.
Оба варианта сохраняют все существенные факты и условия ТЗ, отличаются формулировками/композицией. Не придумывай данные, ссылки, цитаты, награды или гарантии.'''
# Stemmed matches implement the supplied corporate stop-list, not YA topic exclusions.
STOP = re.compile(r'\b(?:скам\w*|нельзя|слив\w*\s+депозит\w*|плох\w*|нович\w*|обман\w*|риск\w*|проблем\w*|быстр\w*\s+обогащ\w*|гарантирован\w*\s+доход\w*|дешев\w*|без\s+труд\w*|немедлен\w*\s+прибыл\w*|легк\w*\s+деньг\w*|абсолютн\w*\s+выгод\w*|безубыточ\w*|невозмож\w*|потер\w*|acard|игра(?:ть|йте|ют|ет|ем|ете|ешь|л[аои]?|я)|100\s*%\s*успех\w*)\b', re.I)
SCHEMA_SQL = '''
CREATE TABLE IF NOT EXISTS news_jobs (
 id uuid PRIMARY KEY,
 session_hash text NOT NULL REFERENCES news_sessions(token_hash) ON DELETE CASCADE,
 source text NOT NULL CHECK(length(source) BETWEEN 1 AND 60000),
 status text NOT NULL CHECK(status IN ('queued','running','succeeded','failed')),
 phase text NOT NULL,error text,variants jsonb NOT NULL DEFAULT '[]',headlines jsonb NOT NULL DEFAULT '[]',
 metadata jsonb NOT NULL DEFAULT '{}',created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),lease_until timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS news_one_active_session ON news_jobs(session_hash) WHERE status IN ('queued','running');
CREATE INDEX IF NOT EXISTS news_session_latest ON news_jobs(session_hash,created_at DESC);
'''


def initialize_news():
    with connect() as db:
        db.execute('SELECT pg_advisory_xact_lock(20661121)')
        db.execute(SCHEMA_SQL)


class BriefBody(BaseModel):
    source: str = Field(min_length=1, max_length=60000)

    @field_validator('source')
    @classmethod
    def valid_source(cls, value):
        value = value.strip()
        if not value or any(unicodedata.category(c) == 'Cs' or c == '\x00' for c in value):
            raise ValueError('Вставьте текст технического задания.')
        return value


def typography(value, state=None):
    value = unicodedata.normalize('NFC', value)
    value = re.sub(r'\b(?:demodesk|sampledesk)\b', 'DemoDesk', value, flags=re.I)
    value = value.replace('—', '–').replace('―', '–')
    value = re.sub(r'(?<=\s)-(?=\s)', '–', value)
    value = value.replace('“', '«').replace('„', '«').replace('”', '»').replace('‘', '«').replace('’', '»')
    state = [False] if state is None else state
    result = []
    for char in value:
        if char in ('"', "'"):
            char = '»' if state[0] else '«'
            state[0] = not state[0]
        result.append(char)
    return ''.join(result)


def forbidden(text):
    return bool(STOP.search(text.casefold().replace('ё', 'е')))


@dataclass(frozen=True)
class Variant:
    html: str
    text: str
    issues: tuple

    @property
    def body_chars(self):
        return len(visible_text(self.html))


@dataclass(frozen=True)
class Batch:
    variants: list
    headlines: list


def parse_variant(html):
    if not isinstance(html, str) or not html.strip():
        raise _FormatFailure()
    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup.find_all(re.compile('^h[1-6]$')):
        tag.name = 'p'
        strong = soup.new_tag('strong')
        strong.extend(list(tag.contents))
        tag.clear()
        tag.append(strong)
    safe = BeautifulSoup(article_output(str(soup), {'url': '', 'published_at': None})['html'], 'html.parser')
    quote_state = [False]
    for node in safe.find_all(string=True):
        node.replace_with(typography(str(node), quote_state))
    output = article_output(str(safe), {'url': '', 'published_at': None})
    plain = visible_text(output['html'])
    if not plain:
        raise _FormatFailure()
    bold = [t.get_text(' ', strip=True) for t in safe.find_all('strong') if t.get_text(strip=True)]
    meaningful = [v for v in bold if v.casefold().strip('!,. ') not in ('уважаемые клиенты', 'уважаемые партнеры', 'уважаемые клиенты и партнеры', 'уважаемые партнеры и клиенты')]
    issues = []
    if not meaningful:
        issues.append('Выдели strong содержательные ключевые факты или условия, не только приветствие.')
    if ' '.join(' '.join(bold).split()) == plain:
        issues.append('Не выделяй всю новость жирным: оставь только смысловые акценты.')
    if forbidden(plain):
        issues.append('Убери стоп-слова руководства, сохранив существенные факты и условия.')
    return Variant(output['html'], output['text'], tuple(issues))


def parse_batch(data):
    if not isinstance(data, dict) or set(data) != {'variants', 'headlines'}:
        raise _FormatFailure()
    if not isinstance(data['variants'], list) or len(data['variants']) != 2:
        raise _FormatFailure()
    titles = data['headlines']
    if not isinstance(titles, list) or len(titles) != 5:
        raise _FormatFailure()
    headlines = []
    for title in titles:
        if not isinstance(title, str) or not title.strip() or len(title) > 180 or '<' in title or '>' in title:
            raise _FormatFailure()
        title = typography(re.sub(r'\s+', ' ', title).strip())
        if forbidden(title):
            raise _FormatFailure()
        headlines.append(title)
    if len({v.casefold() for v in headlines}) != 5:
        raise _FormatFailure()
    return Batch([parse_variant(v) for v in data['variants']], headlines)


def parse_revisions(data, targets):
    if not isinstance(data, dict) or set(data) != {'variants'} or not isinstance(data['variants'], list):
        raise _FormatFailure()
    updates = {}
    for item in data['variants']:
        if not isinstance(item, dict) or set(item) != {'index', 'html'} or type(item['index']) is not int or item['index'] not in targets or item['index'] in updates:
            raise _FormatFailure()
        updates[item['index']] = parse_variant(item['html'])
    if set(updates) != set(targets):
        raise _FormatFailure()
    return updates


def build_payload(source, variants=None, headlines=None, targets=None):
    source = BriefBody(source=source).source
    brief = (ROOT / 'prompts/news.ru.txt').read_text(encoding='utf-8').replace('{{source}}', json.dumps(source, ensure_ascii=False))
    parts = [{'text': brief}]
    schema, protocol = INITIAL_SCHEMA, PROTOCOL
    if variants is not None:
        longest = max(len(v) for v in headlines)
        records = [{'index':i,'html':variants[i].html,'body_chars':variants[i].body_chars,'with_longest_headline':variants[i].body_chars+longest+1,'issues':list(variants[i].issues)} for i in targets]
        parts.extend([{'text': f'Исправь только указанные варианты. Цель — до {TARGET_CHARS} символов с любым из согласованных заголовков, жесткий предел {MAX_CHARS}. Самый длинный заголовок: {longest} символов, плюс один пробел. Сократи повторы и лишние обороты, сохранив все существенные условия. Не дописывай факты. Не меняй готовый другой вариант и пять заголовков.'},
                      {'text':json.dumps({'variants':records,'approved_headlines':headlines},ensure_ascii=False)}])
        schema = {'type':'object','additionalProperties':False,'properties':{'variants':{'type':'array','minItems':len(targets),'maxItems':len(targets),'items':{'type':'object','additionalProperties':False,'properties':{'index':{'type':'integer','enum':list(targets)},'html':{'type':'string'}},'required':['index','html']}}},'required':['variants']}
        protocol = PROTOCOL + '\nЭто правка: верни только JSON variants с указанными index и исправленным html. Не возвращай headlines и другие варианты.'
    return openai_payload('news_variants', schema, protocol, '\n\n'.join(part['text'] for part in parts), 12000)


def generate_news(source, still_active=None, on_progress=None):
    metadata = {'attempts':[], 'headline_counts':[], 'length':{'max_chars':MAX_CHARS,'target_chars':TARGET_CHARS,'max_revisions':MAX_REVISIONS,'counts':[]}}
    _check_active(still_active, metadata)
    payload = build_payload(source)
    key = _read_key()
    variants, headlines, targets, best = None, None, None, [None,None]
    try:
        for revision in range(MAX_REVISIONS + 1):
            _check_active(still_active, metadata)
            if on_progress and on_progress('Пишу два варианта новости' if revision == 0 else f'Правка {revision} из {MAX_REVISIONS}: цель до {TARGET_CHARS} символов') is False:
                raise GenerationCancelled(metadata=metadata)
            if revision == 0:
                batch = _request_blog(payload, '', key, metadata, still_active, revision, decode=parse_batch)
                variants, headlines = batch.variants, batch.headlines
                metadata['headline_counts'] = [len(h) for h in headlines]
            else:
                expected = tuple(targets)
                try:
                    updates = _request_blog(payload, '', key, metadata, still_active, revision, decode=lambda data:parse_revisions(data, expected))
                except GenerationCancelled:
                    raise
                except GenerationError:
                    # The desired size is soft. Never discard a complete, valid
                    # <=1500 pair solely because an optional shortening failed.
                    blocked = any(a.get('outcome') == 'blocked' for a in metadata['attempts'])
                    if not blocked and all(v is not None for v in best) and visible_text(best[0].html).casefold() != visible_text(best[1].html).casefold():
                        metadata['length']['correction_stopped'] = 'technical_error'
                        break
                    raise
                for index, variant in updates.items():
                    variants[index] = variant
            longest = max(metadata['headline_counts'])
            if visible_text(variants[0].html).casefold() == visible_text(variants[1].html).casefold():
                variants = [replace(v,issues=v.issues+('Сделай варианты различными по формулировкам и композиции без изменения фактов.',)) for v in variants]
            counts = [v.body_chars+longest+1 for v in variants]
            metadata['length']['counts'].append(counts)
            metadata['length'].update(revisions=revision,target_met=all(n<=TARGET_CHARS and not v.issues for n,v in zip(counts,variants)))
            for i,v in enumerate(variants):
                if counts[i]<=MAX_CHARS and not v.issues and (best[i] is None or v.body_chars<best[i].body_chars):
                    best[i] = v
            if metadata['length']['target_met']:
                best = variants
                break
            if revision < MAX_REVISIONS:
                targets = [i for i,v in enumerate(variants) if counts[i]>TARGET_CHARS or v.issues]
                payload = build_payload(source,variants,headlines,targets)
        if any(v is None for v in best) or visible_text(best[0].html).casefold()==visible_text(best[1].html).casefold():
            raise GenerationError('Не удалось подготовить два разных варианта в пределах 1500 символов. Уточните ТЗ или повторите создание.',metadata)
        result=[]
        for v in best:
            count=v.body_chars+max(metadata['headline_counts'])+1
            if count>MAX_CHARS or v.issues:
                raise GenerationError('Не удалось соблюсти обязательные требования новости. Повторите создание.',metadata)
            result.append({'html':v.html,'text':v.text,'body_chars':v.body_chars,'max_combined_chars':count,'above_target':count>TARGET_CHARS})
        metadata['length'].update(target_met=all(not v['above_target'] for v in result),final_counts=[v['max_combined_chars'] for v in result],compliant=True)
        return {'variants':result,'headlines':headlines,'metadata':metadata}
    finally:
        key=None


def install_news_routes(app, session, authorize_mutation):
    news_export.install_routes(app, BASE, session, authorize_mutation)
    @app.get(BASE)
    def base():
        return RedirectResponse(BASE+'/',status_code=308)

    @app.get(BASE+'/')
    def page(request:Request):
        try:session(request)
        except HTTPException as exc:
            if exc.status_code==401:return RedirectResponse(BASE+'/login',status_code=303)
            raise
        return FileResponse(ROOT/'private/news/index.html')

    @app.get(BASE+'/login')
    def login_page():
        return FileResponse(ROOT/'portfolio/news/login.html')

    def asset(name):
        def serve():return FileResponse(ROOT/'portfolio/news'/name)
        return serve
    for name in ('news.js','news.css'):
        app.add_api_route(BASE+'/'+name,asset(name),methods=['GET'])

    @app.get(BASE+'/api/state')
    def state(auth=Depends(session)):
        with connect() as db:
            row=db.execute('SELECT id,status,phase,error,source,variants,headlines,metadata,created_at FROM news_jobs WHERE session_hash=%s ORDER BY created_at DESC,id DESC LIMIT 1',(auth['token_hash'],)).fetchone()
        return {'job':row,'csrf_token':auth['csrf_token'],'export_enabled':news_export.enabled()}

    @app.post(BASE+'/api/generate',status_code=202)
    def generate(body:BriefBody,auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db,auth)
            if db.execute("SELECT id FROM news_jobs WHERE session_hash=%s AND status IN ('queued','running')",(auth['token_hash'],)).fetchone():raise HTTPException(409,'Новости уже создаются. Дождитесь завершения.')
            job_id=uuid4()
            db.execute("INSERT INTO news_jobs(id,session_hash,source,status,phase) VALUES (%s,%s,%s,'queued','В очереди')",(job_id,auth['token_hash'],body.source))
        return {'job_id':str(job_id),'status':'queued'}

    @app.post(BASE+'/api/reset')
    def reset(auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db,auth)
            db.execute('DELETE FROM news_jobs WHERE session_hash=%s',(auth['token_hash'],))
        return {'ok':True}
