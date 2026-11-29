"""One independent News account with revocable, path-scoped sessions."""
import hmac
import os
import secrets
import unicodedata

from fastapi import Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from backend import site_access
from backend.db import connect
from backend.security import password_hash, password_matches, token_hash

BASE = "/blog/news"
COOKIE = "news_session"
LOCK = "SELECT pg_advisory_xact_lock(20661120)"
SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS news_account (
    id integer PRIMARY KEY CHECK (id=1),
    login text NOT NULL CHECK (length(login) BETWEEN 1 AND 100),
    password_hash text NOT NULL
);
CREATE TABLE IF NOT EXISTS news_sessions (
    token_hash text PRIMARY KEY,
    csrf_token text NOT NULL,
    expires_at timestamptz NOT NULL
);
ALTER TABLE news_sessions ADD COLUMN IF NOT EXISTS credential_version text NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS news_login_attempts (
    action text NOT NULL CHECK (action IN ('login','account')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS news_login_attempts_recent ON news_login_attempts(action,created_at);
"""


def initialize_news_auth():
    with connect() as db:
        db.execute(LOCK)
        db.execute(SCHEMA_SQL)


def session(request: Request):
    token = request.cookies.get(COOKIE, "")
    with connect() as db:
        row = db.execute("SELECT * FROM news_sessions WHERE token_hash=%s AND expires_at>clock_timestamp()",
                         (token_hash(token),)).fetchone()
    if not row:
        raise HTTPException(401, "Войдите в раздел «News», чтобы продолжить.")
    site_access.validate_session(row)
    if request.method not in {"GET", "HEAD"} and not hmac.compare_digest(
            request.headers.get("x-csrf-token", "").encode(), row["csrf_token"].encode()):
        raise HTTPException(403, "Сессия обновилась. Перезагрузите страницу.")
    return row


def authorize_mutation(db, auth):
    """Recheck after the shared login/logout/account/generation mutation lock."""
    db.execute(LOCK)
    row = db.execute("SELECT csrf_token FROM news_sessions WHERE token_hash=%s AND expires_at>clock_timestamp()",
                     (auth["token_hash"],)).fetchone()
    if not row:
        raise HTTPException(401, "Войдите в раздел «News», чтобы продолжить.")
    site_access.validate_session(auth)
    if not hmac.compare_digest(row["csrf_token"].encode(), auth["csrf_token"].encode()):
        raise HTTPException(403, "Сессия обновилась. Перезагрузите страницу.")


class LoginBody(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=1024)

    @field_validator("password")
    @classmethod
    def valid_password_text(cls, value):
        # JSON can encode lone surrogate code points that UTF-8 cannot hash.
        if value is not None and any(unicodedata.category(char) == "Cs" for char in value):
            raise ValueError("Недопустимые символы в пароле")
        return value

    @field_validator("login")
    @classmethod
    def clean_login(cls, value):
        if any(unicodedata.category(char).startswith("C") for char in value):
            raise ValueError("Недопустимые символы в логине")
        value = value.strip()
        if not value:
            raise ValueError("Укажите логин")
        return value


class AccountBody(LoginBody):
    current_password: str = Field(min_length=1, max_length=1024)
    password: str | None = Field(default=None, min_length=12, max_length=1024)

    @field_validator("current_password")
    @classmethod
    def valid_current_password(cls, value):
        return cls.valid_password_text(value)


def _throttle(db, action):
    db.execute("DELETE FROM news_login_attempts WHERE created_at<clock_timestamp()-interval '15 minutes'")
    count = db.execute("SELECT count(*) AS n FROM news_login_attempts WHERE action=%s", (action,)).fetchone()["n"]
    if count >= 10:
        raise HTTPException(429, "Слишком много попыток. Повторите через 15 минут.")


def install_news_auth_routes(app, secure_cookie=None):
    secure = os.getenv("COOKIE_SECURE", "true").lower() == "true" if secure_cookie is None else secure_cookie

    def clear_cookie(response):
        response.delete_cookie(COOKIE, path=BASE, httponly=True, secure=secure, samesite="strict")

    @app.post(BASE + "/api/login")
    def login(body: LoginBody, request: Request, response: Response):
        with connect() as db:
            db.execute(LOCK)
            _throttle(db, "login")
            account = db.execute("SELECT login,password_hash FROM news_account WHERE id=1").fetchone()
            current = site_access.load()
            valid_password = bool(account) and password_matches(body.password, current.password_hash or account["password_hash"])
            valid = bool(account) and hmac.compare_digest(body.login.encode(), account["login"].encode()) and valid_password
            if valid:
                db.execute("DELETE FROM news_login_attempts WHERE action=%s", ("login",))
                # Expire the previous browser session without deleting its history.
                db.execute("UPDATE news_sessions SET expires_at=clock_timestamp() WHERE token_hash=%s",
                           (token_hash(request.cookies.get(COOKIE, "")),))
                token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                db.execute("INSERT INTO news_sessions(token_hash,csrf_token,expires_at,credential_version) VALUES (%s,%s,clock_timestamp()+interval '12 hours',%s)",
                           (token_hash(token), csrf, current.version))
            else:
                db.execute("INSERT INTO news_login_attempts(action) VALUES (%s)", ("login",))
        # Leave the transaction before rejecting so the throttle is committed.
        if not valid:
            raise HTTPException(401, "Неверный логин или пароль.")
        response.set_cookie(COOKIE, token, max_age=43200, path=BASE, httponly=True, secure=secure, samesite="strict")
        return {"login": account["login"], "csrf_token": csrf}

    @app.post(BASE + "/api/logout")
    def logout(response: Response, auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            db.execute("DELETE FROM news_sessions WHERE token_hash=%s", (auth["token_hash"],))
        clear_cookie(response)
        return {"ok": True}

    @app.get(BASE + "/api/account")
    def account(auth=Depends(session)):
        with connect() as db:
            row = db.execute("SELECT login FROM news_account WHERE id=1").fetchone()
        result = {"login": row["login"], "csrf_token": auth["csrf_token"]}
        if auth.get("credential_version"):
            result["site_password_active"] = True
        return result

    @app.post(BASE + "/api/account")
    def update_account(body: AccountBody, response: Response, auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            _throttle(db, "account")
            row = db.execute("SELECT login,password_hash FROM news_account WHERE id=1").fetchone()
            current = site_access.load()
            if current.version and body.password is not None:
                site_access.reject_separate_password()
            if not current.version and body.password is None:
                raise HTTPException(422, "Введите новый пароль.")
            valid = bool(row) and password_matches(body.current_password, current.password_hash or row["password_hash"])
            if valid:
                if current.version:
                    db.execute("UPDATE news_account SET login=%s WHERE id=1", (body.login,))
                else:
                    db.execute("UPDATE news_account SET login=%s,password_hash=%s WHERE id=1",
                               (body.login, password_hash(body.password)))
                db.execute("UPDATE news_sessions SET expires_at=clock_timestamp()")
                db.execute("DELETE FROM news_login_attempts WHERE action=%s", ("account",))
            else:
                db.execute("INSERT INTO news_login_attempts(action) VALUES (%s)", ("account",))
        if not valid:
            raise HTTPException(403, "Текущий пароль указан неверно.")
        clear_cookie(response)
        return {"ok": True, "reauthenticate": True}


class SetupBody(LoginBody):
    password: str = Field(min_length=12, max_length=1024)


def install_owner_setup(app, base, owner_session, authorize_owner):
    @app.get(base + '/api/news-access')
    def status(auth=Depends(owner_session)):
        with connect() as db:
            row = db.execute('SELECT login FROM news_account WHERE id=1').fetchone()
        return {'configured': bool(row), 'login': row['login'] if row else '', 'url': BASE + '/'}

    @app.post(base + '/api/news-access')
    def setup(body: SetupBody, auth=Depends(owner_session)):
        with connect() as db:
            authorize_owner(db, auth)
            db.execute(LOCK)
            site_access.reject_separate_password()
            encoded = password_hash(body.password)
            if db.execute("SELECT id FROM news_jobs WHERE status IN ('queued','running')").fetchone():
                raise HTTPException(409, 'Дождитесь завершения создания статьи.')
            db.execute("INSERT INTO news_account(id,login,password_hash) VALUES (1,%s,%s) ON CONFLICT (id) DO UPDATE SET login=EXCLUDED.login,password_hash=EXCLUDED.password_hash", (body.login, encoded))
            db.execute('UPDATE news_sessions SET expires_at=clock_timestamp()')
            db.execute('DELETE FROM news_login_attempts')
        return {'configured': True, 'login': body.login, 'url': BASE + '/'}
