"""Isolated, expiring Mexico-only deployment and owner-only credential handoff."""
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from backend.db import connect
from backend.security import password_hash

GUEST_MODE = os.getenv("APP_MODE") == "guest"
ACCESS_DIR = Path(os.getenv("GUEST_ACCESS_DIR", "/run/guest-access"))
GUEST_BASE = "/mexico_agents/guest"
GUEST_COOKIE = "mexico_agents_guest_session"


def lifecycle():
    try:
        data = json.loads((ACCESS_DIR / "lifecycle.json").read_text())
        deadline = datetime.fromisoformat(data["expires_at"])
        if deadline.tzinfo is None:
            return None
        return deadline.astimezone(timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def access_open():
    if not GUEST_MODE:
        return True
    deadline = lifecycle()
    return bool(deadline and datetime.now(timezone.utc) < deadline
                and (ACCESS_DIR / "credentials.json").is_file())


def require_access():
    if not access_open():
        raise HTTPException(410, "Срок гостевого доступа истёк.")


def expired_response(request):
    if request.method in {"GET", "HEAD"} and request.url.path in {GUEST_BASE, GUEST_BASE+'/', GUEST_BASE+'/login'}:
        response = HTMLResponse('<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Гостевой доступ завершён</title><main style="max-width:760px;margin:12vh auto;padding:24px;font:22px/1.6 Arial,sans-serif;color:#22302f"><h1>Гостевой доступ завершён</h1><p>Срок действия этой учётной записи истёк.</p></main></html>', status_code=410)
    else:
        response = JSONResponse({"detail": "Срок гостевого доступа истёк."}, status_code=410)
    response.headers['Cache-Control'] = 'no-store'
    response.delete_cookie(GUEST_COOKIE, path=GUEST_BASE)
    return response


def credential_record():
    require_access()
    try:
        data = json.loads((ACCESS_DIR / "credentials.json").read_text())
        if not all(isinstance(data.get(key), str) and data[key] for key in ("login", "password_hash", "version")):
            raise ValueError()
        return data
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(410, "Гостевой доступ закрыт.") from None


def credentials():
    data = credential_record()
    return data["login"], data["password_hash"]


def lease_sql():
    expression = "clock_timestamp()+interval '30 seconds'"
    if not GUEST_MODE:
        return expression
    deadline = lifecycle()
    # Only a parsed datetime is serialized into this SQL expression.
    return f"LEAST({expression},TIMESTAMPTZ '{(deadline or datetime.min.replace(tzinfo=timezone.utc)).isoformat()}')"


def commit_allowed(db):
    if not GUEST_MODE:
        return True
    deadline = lifecycle()
    return bool(deadline and access_open() and db.execute(
        "SELECT clock_timestamp()<%s AS allowed", (deadline,)).fetchone()["allowed"])


def runtime_config(base, login):
    return {"basePath": base, "brand": "DemoDesk",
            "login": login, "guest": GUEST_MODE,
            "expiresAt": lifecycle().isoformat() if GUEST_MODE and lifecycle() else None,
            "guestAccessEnabled": not GUEST_MODE and os.getenv("GUEST_ENABLED") == "true"}


def _info():
    deadline = lifecycle()
    active = bool(deadline and datetime.now(timezone.utc) < deadline
                  and (ACCESS_DIR / "credentials.json").is_file())
    login = None
    if active:
        try:
            login = json.loads((ACCESS_DIR / "credentials.json").read_text())["login"]
        except (OSError, ValueError, KeyError):
            active = False
    return {"active": active, "login": login, "url": GUEST_BASE + "/",
            "brand": "DemoDesk",
            "expires_at": deadline.isoformat() if deadline else None,
            "can_reveal": active and (ACCESS_DIR / "handoff.json").is_file()}


def install_owner_routes(app, base, session, authorize_mutation):
    if GUEST_MODE or os.getenv("GUEST_ENABLED") != "true":
        return

    @app.get(base + "/api/guest-access")
    def info(auth=Depends(session)):
        return _info()

    @app.post(base + "/api/guest-access/reveal")
    def reveal(auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            info = _info()
            if not info["active"]:
                raise HTTPException(410, "Гостевой доступ закрыт.")
            try:
                handoff = json.loads((ACCESS_DIR / "handoff.json").read_text())
                (ACCESS_DIR / "handoff.json").unlink()
            except (OSError, ValueError):
                raise HTTPException(409, "Пароль уже получен. Создайте новый пароль кнопкой ниже.") from None
            return {**info, "password": handoff["password"], "can_reveal": False}

    @app.post(base + "/api/guest-access/password")
    def reset_password(auth=Depends(session)):
        with connect() as db:
            authorize_mutation(db, auth)
            info = _info()
            if not info["active"]:
                raise HTTPException(410, "Гостевой доступ закрыт.")
            password = secrets.token_urlsafe(20)
            # Atomic replacement; the guest reads this file anew on each login.
            temporary = ACCESS_DIR / (".credentials-" + secrets.token_hex(8))
            try:
                with temporary.open("x", encoding="utf-8") as handle:
                    temporary.chmod(0o600)
                    json.dump({"login": info["login"], "password_hash": password_hash(password),
                               "version": secrets.token_hex(16)}, handle)
                temporary.replace(ACCESS_DIR / "credentials.json")
                (ACCESS_DIR / "handoff.json").unlink(missing_ok=True)
                if not _info()["active"]:
                    (ACCESS_DIR / "credentials.json").unlink(missing_ok=True)
                    raise HTTPException(410, "Гостевой доступ закрыт.")
            finally:
                temporary.unlink(missing_ok=True)
            return {**info, "password": password, "can_reveal": False}

    async def proxy(request: Request):
        info = _info()
        if not info["active"]:
            return expired_response(request)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 65536:
                return JSONResponse({"detail": "Слишком большой запрос."}, status_code=413)
        # The upstream is fixed. Never forward the owner's cookie or credentials.
        headers = {key: value for key, value in request.headers.items()
                   if key.lower() in {"origin", "content-type", "x-csrf-token", "accept"}}
        token = request.cookies.get(GUEST_COOKIE)
        if token and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            headers["cookie"] = GUEST_COOKIE + "=" + token
        url = "http://mexico-guest-api:8000" + request.url.path
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False) as client:
                async with client.stream(request.method, url, params=request.query_params,
                                         headers=headers, content=bytes(body)) as upstream:
                    output = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        output.extend(chunk)
                        if len(output) > 2_000_000:
                            return JSONResponse({"detail": "Ответ временно недоступен."}, status_code=502)
                    safe = {key: value for key, value in upstream.headers.items()
                            if key.lower() in {"content-type", "location", "set-cookie", "cache-control"}}
                    return Response(bytes(output), status_code=upstream.status_code, headers=safe)
        except httpx.RequestError:
            return JSONResponse({"detail": "Гостевой кабинет временно недоступен."}, status_code=503)

    app.add_api_route(GUEST_BASE, proxy, methods=["GET", "POST", "HEAD", "OPTIONS"])
    app.add_api_route(GUEST_BASE + "/{path:path}", proxy, methods=["GET", "POST", "HEAD", "OPTIONS"])
