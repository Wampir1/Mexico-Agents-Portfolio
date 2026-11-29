"""Other uses the Mexico owner's credentials, with independent scoped sessions."""
import hmac
import os
import secrets
import unicodedata

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from backend import site_access
from backend.db import connect
from backend.security import password_matches, token_hash

BASE = '/blog/other'
COOKIE = 'other_session'
LOCK = 'SELECT pg_advisory_xact_lock(20661123)'
SCHEMA_SQL = '''
CREATE TABLE IF NOT EXISTS other_sessions (
    token_hash text PRIMARY KEY,
    csrf_token text NOT NULL,
    expires_at timestamptz NOT NULL,
    credential_version text NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS other_login_attempts (
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS other_login_attempts_recent ON other_login_attempts(created_at);
'''


def initialize_other_auth():
    with connect() as db:
        db.execute(LOCK)
        db.execute(SCHEMA_SQL)


def session(request: Request):
    token = request.cookies.get(COOKIE, '')
    with connect() as db:
        row = db.execute('SELECT * FROM other_sessions WHERE token_hash=%s AND expires_at>clock_timestamp()',
                         (token_hash(token),)).fetchone()
    if not row:
        raise HTTPException(401, 'Войдите в раздел «Прочее», чтобы продолжить.')
    site_access.validate_session(row)
    if request.method not in {'GET', 'HEAD'} and not hmac.compare_digest(
            request.headers.get('x-csrf-token', '').encode(), row['csrf_token'].encode()):
        raise HTTPException(403, 'Сессия обновилась. Перезагрузите страницу.')
    return row


def authorize_mutation(db, auth):
    db.execute(LOCK)
    row = db.execute('SELECT * FROM other_sessions WHERE token_hash=%s AND expires_at>clock_timestamp()',
                     (auth['token_hash'],)).fetchone()
    if not row:
        raise HTTPException(401, 'Войдите в раздел «Прочее», чтобы продолжить.')
    site_access.validate_session(row)
    if not hmac.compare_digest(row['csrf_token'].encode(), auth['csrf_token'].encode()):
        raise HTTPException(403, 'Сессия обновилась. Перезагрузите страницу.')


class LoginBody(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)

    @field_validator('login')
    @classmethod
    def clean_login(cls, value):
        if any(unicodedata.category(c).startswith('C') for c in value):
            raise ValueError('Недопустимые символы в логине')
        value = value.strip()
        if not value:
            raise ValueError('Укажите логин')
        return value

    @field_validator('password')
    @classmethod
    def valid_password(cls, value):
        if any(unicodedata.category(c) == 'Cs' for c in value):
            raise ValueError('Недопустимые символы в пароле')
        return value


def install_other_auth_routes(app, owner_login, legacy_hash, secure_cookie=None):
    secure = os.getenv('COOKIE_SECURE', 'true').lower() == 'true' if secure_cookie is None else secure_cookie

    @app.post(BASE + '/api/login')
    def login(body: LoginBody, request: Request, response: Response):
        with connect() as db:
            db.execute(LOCK)
            db.execute("DELETE FROM other_login_attempts WHERE created_at<clock_timestamp()-interval '15 minutes'")
            count = db.execute('SELECT count(*) AS n FROM other_login_attempts').fetchone()['n']
            if count >= 10:
                raise HTTPException(429, 'Слишком много попыток. Повторите через 15 минут.')
            current = site_access.load()
            valid_password = password_matches(body.password, current.password_hash or legacy_hash)
            valid = hmac.compare_digest(body.login.encode(), owner_login.encode()) and valid_password
            if valid:
                if site_access.load() != current:
                    raise HTTPException(401, 'Данные доступа обновились. Войдите снова.')
                db.execute('DELETE FROM other_login_attempts')
                # A fresh login starts a separate draft; old materials are never
                # attached to a new browser session or another application's cookie.
                db.execute('UPDATE other_sessions SET expires_at=clock_timestamp() WHERE token_hash=%s',
                           (token_hash(request.cookies.get(COOKIE, '')),))
                token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                db.execute("INSERT INTO other_sessions(token_hash,csrf_token,expires_at,credential_version) VALUES (%s,%s,clock_timestamp()+interval '12 hours',%s)",
                           (token_hash(token), csrf, current.version))
            else:
                db.execute('INSERT INTO other_login_attempts DEFAULT VALUES')
        # Commit failed-attempt accounting before returning an authentication error.
        if not valid:
            raise HTTPException(401, 'Неверный логин или пароль.')
        response.set_cookie(COOKIE, token, max_age=43200, path=BASE,
                            httponly=True, secure=secure, samesite='strict')
        return {'login': owner_login, 'csrf_token': csrf}

    @app.post(BASE + '/api/logout')
    def logout(response: Response, auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            # The cascading delete also invalidates any active draft/lease.
            db.execute('DELETE FROM other_sessions WHERE token_hash=%s', (auth['token_hash'],))
        response.delete_cookie(COOKIE, path=BASE, httponly=True, secure=secure, samesite='strict')
        return {'ok': True}
