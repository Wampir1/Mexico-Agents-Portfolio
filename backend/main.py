import hmac
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from backend.db import connect, initialize
from backend.security import password_matches, token_hash
from backend import site_access
from backend.guest import (GUEST_MODE, GUEST_BASE, GUEST_COOKIE, access_open, require_access,
                           credentials, credential_record, lifecycle, runtime_config, install_owner_routes, expired_response)
from backend.blog import initialize_blog, install_blog_routes
from backend.blog_auth import (initialize_blog_auth, install_blog_auth_routes,
                               install_blog_recovery_routes,
                               session as blog_session, authorize_mutation as authorize_blog_mutation)

from backend.ya import initialize_ya, install_ya_routes
from backend.ya_auth import (initialize_ya_auth, install_ya_auth_routes,
                             session as ya_session, authorize_mutation as authorize_ya_mutation,
                             install_owner_setup)

from backend.news import initialize_news, install_news_routes
from backend.news_auth import (initialize_news_auth, install_news_auth_routes,
                               session as news_session, authorize_mutation as authorize_news_mutation,
                               install_owner_setup as install_news_owner_setup)
from backend.other import initialize_other, install_other_routes
from backend.other_auth import (initialize_other_auth, install_other_auth_routes,
                               session as other_session, authorize_mutation as authorize_other_mutation)

BASE = GUEST_BASE if GUEST_MODE else "/mexico_agents"
COOKIE = GUEST_COOKIE if GUEST_MODE else "mexico_agents_session"
STATIC = Path(os.getenv("FRONTEND_DIST", "/app/frontend/dist"))
PUBLIC_URL = os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8001/mexico_agents")
ORIGIN = "{0.scheme}://{0.netloc}".format(urlsplit(PUBLIC_URL))
SECURE_COOKIE = os.getenv("COOKIE_SECURE", "true").lower() == "true"
PASSWORD_HASH = "" if GUEST_MODE else Path(os.getenv("APP_PASSWORD_HASH_FILE", "/run/secrets/app_password_hash")).read_text().strip()
LOGIN = os.getenv("APP_LOGIN", "editor")


@asynccontextmanager
async def lifespan(app):
    initialize()
    with connect() as db:
        db.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS credential_version text NOT NULL DEFAULT ''")
    if not GUEST_MODE:
        initialize_blog_auth(LOGIN, PASSWORD_HASH)
        initialize_blog()
        initialize_ya_auth()
        initialize_ya()
        initialize_news_auth()
        initialize_news()
        initialize_other_auth()
        initialize_other()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    # Validation errors must never echo submitted passwords or request bodies.
    return JSONResponse({"detail": "Проверьте заполненные поля запроса."}, status_code=422)


@app.middleware("http")
async def security_headers(request, call_next):
    if GUEST_MODE and request.url.path != BASE + "/health" and not access_open():
        return expired_response(request)
    if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != ORIGIN:
        return JSONResponse({"detail": "Запрос отклонён. Обновите страницу кабинета."}, status_code=403)
    response = await call_next(request)
    if GUEST_MODE and request.url.path != BASE + "/health" and not access_open():
        return expired_response(request)
    response.headers.update({
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    })
    return response


def session(request: Request):
    require_access()
    token = request.cookies.get(COOKIE, "")
    with connect() as db:
        row = db.execute("SELECT * FROM sessions WHERE token_hash=%s AND expires_at>now()", (token_hash(token),)).fetchone()
    if not row:
        raise HTTPException(401, "Войдите в кабинет, чтобы продолжить.")
    if GUEST_MODE:
        current = credential_record()
        if row.get("credential_version") != current["version"]:
            raise HTTPException(401, "Данные доступа обновились. Войдите снова.")
    else:
        site_access.validate_session(row)
    if request.method != "GET" and not hmac.compare_digest(request.headers.get("x-csrf-token", ""), row["csrf_token"]):
        raise HTTPException(403, "Сессия обновилась. Перезагрузите страницу.")
    return row


class LoginBody(BaseModel):
    login: str = Field(max_length=100)
    password: str = Field(max_length=1024)


@app.post(BASE + "/api/login")
def login(body: LoginBody, request: Request, response: Response):
    require_access()
    with connect() as db:
        # Shared persistent throttle for the only account; serializes concurrent attempts.
        db.execute("SELECT pg_advisory_xact_lock(20642103)")
        db.execute("DELETE FROM login_attempts WHERE created_at < now()-interval '15 minutes'")
        count = db.execute("SELECT count(*) AS n FROM login_attempts").fetchone()["n"]
        if count >= 10:
            raise HTTPException(429, "Слишком много попыток входа. Повторите через 15 минут.")
        if GUEST_MODE:
            login_name, encoded = credentials()
        else:
            current = site_access.load()
            login_name, encoded = LOGIN, current.password_hash or PASSWORD_HASH
        valid_password = password_matches(body.password, encoded)
        valid = hmac.compare_digest(body.login.encode(), login_name.encode()) and valid_password
        if not valid:
            db.execute("INSERT INTO login_attempts DEFAULT VALUES")
        else:
            db.execute("DELETE FROM login_attempts")
            db.execute("DELETE FROM sessions WHERE expires_at<=now() OR token_hash=%s", (token_hash(request.cookies.get(COOKIE, "")),))
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            if GUEST_MODE:
                current = credential_record()
                # A password rotation between verification and insertion cannot
                # issue a session authenticated with the previous password.
                if current["password_hash"] != encoded:
                    raise HTTPException(401, "Данные доступа обновились. Войдите снова.")
                db.execute("INSERT INTO sessions(token_hash,csrf_token,expires_at,credential_version) VALUES (%s,%s,LEAST(now()+interval '12 hours',%s),%s)",
                           (token_hash(token), csrf, lifecycle(), current["version"]))
            else:
                db.execute("INSERT INTO sessions(token_hash,csrf_token,expires_at,credential_version) VALUES (%s,%s,now()+interval '12 hours',%s)",
                           (token_hash(token), csrf, current.version))
    if not valid:
        raise HTTPException(401, "Неверный логин или пароль.")
    response.set_cookie(COOKIE, token, max_age=43200, path=BASE, httponly=True, secure=SECURE_COOKIE, samesite="strict")
    return {"login": login_name, "csrf_token": csrf}


@app.post(BASE + "/api/logout")
def logout(response: Response, auth=Depends(session)):
    with connect() as db:
        authorize_mutation(db, auth)
        # Worker writes lock jobs before workspace. Cancel first using that same
        # order, so a response arriving after logout cannot restore old articles.
        db.execute("""UPDATE jobs SET status='failed',phase='Задание отменено при выходе',
            error='Обработка отменена при выходе из кабинета.',lease_until=NULL,
            updated_at=clock_timestamp() WHERE status IN ('queued','running')""")
        db.execute("""UPDATE workspace SET cards='[]',selected_id=NULL,results='{}',
            search_job_id=NULL,current_job_id=NULL,updated_at=now() WHERE id=1""")
        db.execute("DELETE FROM sessions WHERE token_hash=%s", (auth["token_hash"],))
    response.delete_cookie(COOKIE, path=BASE, httponly=True, secure=SECURE_COOKIE, samesite="strict")
    return {"ok": True}


@app.get(BASE + "/api/state")
def state(auth=Depends(session)):
    with connect() as db:
        # A coherent snapshot even when the worker completes during polling.
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        workspace = db.execute("SELECT * FROM workspace WHERE id=1").fetchone()
        job = db.execute("SELECT * FROM jobs WHERE id=%s", (workspace["current_job_id"],)).fetchone()
        report = db.execute("SELECT job_id,started_at,window_start,audit,selection FROM search_runs WHERE job_id=%s", (workspace["search_job_id"],)).fetchone()
        generation = db.execute("SELECT job_id,search_job_id,source_id,source_url,metadata FROM generation_runs WHERE job_id=%s", (job["id"],)).fetchone() if job else None
    # Keep historic demo records in DB, but never present them alongside live sources.
    workspace["cards"] = [c for c in workspace["cards"] if not c.get("technical", True)]
    workspace["results"] = {k:v for k,v in workspace["results"].items() if not v.get("technical", True)}
    if workspace["selected_id"] not in {c["id"] for c in workspace["cards"]}:
        workspace["selected_id"] = None
    if job and job["payload"].get("technical"):
        job = None
    if report:
        audit = report.pop("audit")
        selection = report.pop("selection")
        report.update({"feeds": audit.get("feeds", []), "read_count": len(audit.get("originals", audit.get("articles", []))),
            "skipped_count": len(audit.get("skipped", [])), "explanation": selection.get("explanation", "")})
    result = {"login": credentials()[0] if GUEST_MODE else LOGIN, "brand": "DemoDesk", "csrf_token": auth["csrf_token"], "mode": "live", "workspace": workspace, "job": job, "search_report": report, "generation_report": generation}
    if not GUEST_MODE and site_access.configured():
        result["site_password_active"] = bool(auth.get("credential_version"))
    return result


def authorize_mutation(db, auth):
    require_access()
    # Serialize logout/search/select; a request authenticated before waiting must
    # recheck its session after logout releases this lock.
    db.execute("SELECT pg_advisory_xact_lock(20642104)")
    row = db.execute("SELECT csrf_token FROM sessions WHERE token_hash=%s AND expires_at>clock_timestamp()",
                     (auth["token_hash"],)).fetchone()
    if not row:
        raise HTTPException(401, "Войдите в кабинет, чтобы продолжить.")
    if GUEST_MODE:
        version = credential_record()["version"]
        stored = db.execute("SELECT credential_version FROM sessions WHERE token_hash=%s", (auth["token_hash"],)).fetchone()
        if not stored or stored["credential_version"] != version:
            raise HTTPException(401, "Данные доступа обновились. Войдите снова.")
    else:
        site_access.validate_session(auth)
    if not hmac.compare_digest(row["csrf_token"], auth["csrf_token"]):
        raise HTTPException(403, "Сессия обновилась. Перезагрузите страницу.")


def owner_logins(db):
    logins = {"mexico": LOGIN}
    for section in ("blog", "ya", "news"):
        row = db.execute(f"SELECT login FROM {section}_account WHERE id=1").fetchone()
        logins[section] = row["login"] if row else None
    return logins


if not GUEST_MODE:
    @app.get(BASE + "/api/site-access")
    def site_access_status(auth=Depends(session)):
        if not site_access.configured():
            raise HTTPException(404, "Общий пароль недоступен.")
        current = site_access.load()
        with connect() as db:
            return {"active": bool(current.version), "logins": owner_logins(db)}

    @app.post(BASE + "/api/site-access")
    def change_site_password(body: site_access.ChangePassword, response: Response, auth=Depends(session)):
        if not site_access.configured():
            raise HTTPException(404, "Общий пароль недоступен.")
        with connect() as db:
            authorize_mutation(db, auth)
            db.execute("SELECT pg_advisory_xact_lock(20642103)")
            db.execute("DELETE FROM login_attempts WHERE created_at < now()-interval '15 minutes'")
            count = db.execute("SELECT count(*) AS n FROM login_attempts").fetchone()["n"]
            if count >= 10:
                raise HTTPException(429, "Слишком много попыток. Повторите через 15 минут.")
            current = site_access.load()
            valid = password_matches(body.current_password, current.password_hash or PASSWORD_HASH)
            if not valid:
                db.execute("INSERT INTO login_attempts DEFAULT VALUES")
            else:
                # Match the order of account setup locks before activating the new credential.
                db.execute("SELECT pg_advisory_xact_lock(20642114)")
                db.execute("SELECT pg_advisory_xact_lock(20661110)")
                db.execute("SELECT pg_advisory_xact_lock(20661120)")
                if not all(owner_logins(db).values()):
                    raise HTTPException(409, "Сначала настройте логины для блога, «Статьи Я» и News.")
                db.execute("DELETE FROM login_attempts")
                site_access.save(body.password)
        if not valid:
            raise HTTPException(401, "Неверный текущий пароль.")
        response.delete_cookie(COOKIE, path=BASE, httponly=True, secure=SECURE_COOKIE, samesite="strict")
        return {"active": True}


def enqueue(kind, auth, card_id=None):
    with connect() as db:
        authorize_mutation(db, auth)
        workspace = db.execute("SELECT * FROM workspace WHERE id=1 FOR UPDATE").fetchone()
        active = db.execute("SELECT id FROM jobs WHERE status IN ('queued','running')").fetchone()
        if active:
            raise HTTPException(409, {"message": "Задание уже выполняется. Дождитесь завершения.", "job_id": str(active["id"])})
        card = next((c for c in workspace["cards"] if c["id"] == card_id and not c.get("technical", True)), None)
        if card_id is not None and card is None:
            raise HTTPException(400, "Эта карточка больше недоступна. Обновите страницу.")
        payload = {"card_id": card_id, "technical": False}
        if kind == "generate":
            report = db.execute("SELECT audit,selection FROM search_runs WHERE job_id=%s", (workspace["search_job_id"],)).fetchone()
            source = next((a for a in report["audit"].get("articles", []) if a["id"] == card_id), None) if report else None
            if not source or not source.get("text", "").strip() or source["url"] != card["url"] or card not in report["selection"].get("cards", []):
                raise HTTPException(400, "Сохранённый оригинал не найден. Запустите новый поиск.")
            payload["search_job_id"] = str(workspace["search_job_id"])
        job_id = uuid4()
        db.execute("INSERT INTO jobs(id,kind,status,phase,payload) VALUES (%s,%s,'queued','В очереди',%s)", (job_id, kind, Jsonb(payload)))
        if kind == "search":
            db.execute("UPDATE workspace SET cards='[]', selected_id=NULL, results='{}',search_job_id=NULL,current_job_id=%s, updated_at=now() WHERE id=1", (job_id,))
        else:
            db.execute("UPDATE workspace SET selected_id=%s, results='{}',current_job_id=%s, updated_at=now() WHERE id=1", (card_id, job_id))
    return {"job_id": str(job_id), "status": "queued"}


@app.post(BASE + "/api/search", status_code=202)
def search(auth=Depends(session)):
    return enqueue("search", auth)


class Selection(BaseModel):
    card_id: str = Field(max_length=100)


@app.post(BASE + "/api/select", status_code=202)
def select(body: Selection, auth=Depends(session)):
    return enqueue("generate", auth, body.card_id)


@app.get(BASE + "/api/jobs/{job_id}")
def job(job_id: UUID, auth=Depends(session)):
    with connect() as db:
        result = db.execute("SELECT jobs.* FROM jobs JOIN workspace ON workspace.current_job_id=jobs.id WHERE workspace.id=1 AND jobs.id=%s", (job_id,)).fetchone()
    if result is None:
        raise HTTPException(404, "Задание не найдено.")
    return result


@app.get(BASE + "/health")
def health():
    with connect() as db:
        db.execute("SELECT 1")
    return {"status": "ok", "mode": "live"}


@app.get(BASE)
def redirect_base():
    return RedirectResponse(BASE + "/", status_code=308)


@app.get(BASE + "/")
def home(request: Request):
    try:
        session(request)
    except HTTPException:
        return RedirectResponse(BASE + "/login", status_code=303)
    return frontend_page()


@app.get(BASE + "/login")
def login_page():
    return frontend_page()


def frontend_page():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = html.replace("/mexico_agents/assets/", BASE + "/assets/")
    html = html.replace("</head>", '<script src="' + BASE + '/config.js"></script></head>')
    return HTMLResponse(html)


@app.get(BASE + "/config.js")
def frontend_config():
    config = runtime_config(BASE, credentials()[0] if GUEST_MODE else LOGIN)
    # Public bootstrapping exposes routing, never the authenticated brand.
    config.pop("brand", None)
    if not GUEST_MODE and site_access.configured():
        config["siteAccessEnabled"] = True
    return Response("window.__MEXICO_CONFIG__=" + json.dumps(config, ensure_ascii=True) + ";", media_type="application/javascript")


if not GUEST_MODE:
    app.mount("/portfolio-assets", StaticFiles(directory=Path(__file__).resolve().parents[1] / "portfolio/portfolio-assets"), name="shared-assets")
    install_other_auth_routes(app, LOGIN, PASSWORD_HASH, secure_cookie=SECURE_COOKIE)
    install_other_routes(app, other_session, authorize_other_mutation)
    install_news_auth_routes(app, secure_cookie=SECURE_COOKIE)
    install_news_routes(app, news_session, authorize_news_mutation)
    install_news_owner_setup(app, BASE, session, authorize_mutation)
    install_ya_auth_routes(app, secure_cookie=SECURE_COOKIE)
    install_ya_routes(app, ya_session, authorize_ya_mutation)
    install_owner_setup(app, BASE, session, authorize_mutation)
    install_blog_auth_routes(app, secure_cookie=SECURE_COOKIE)
    install_blog_routes(app, blog_session, authorize_blog_mutation)
    install_blog_recovery_routes(app, BASE, session, authorize_mutation)
install_owner_routes(app, BASE, session, authorize_mutation)
app.mount(BASE + "/assets", StaticFiles(directory=STATIC / "assets"), name="assets")
