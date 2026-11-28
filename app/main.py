from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import settings, validate_startup
from .db import (
    add_message, clear_history, create_lease, get_history, get_session,
    init_db, list_active_leases, redeem_code, revoke_expired, revoke_lease, stats,
)
from .service import ProviderError, ProviderNotConfigured, generate_reply

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("ai_access_hub")
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_startup()
    init_db()
    bot_task: asyncio.Task | None = None
    if settings.tg_bot_token:
        from .bot import run_admin_bot
        bot_task = asyncio.create_task(run_admin_bot(), name="telegram-admin-bot")
    expiry_task = asyncio.create_task(_expiry_loop(), name="lease-expiry-worker")
    yield
    expiry_task.cancel()
    if bot_task:
        bot_task.cancel()
    tasks = [expiry_task] + ([bot_task] if bot_task else [])
    await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="AI Access Hub", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


async def _expiry_loop() -> None:
    while True:
        try:
            count = revoke_expired()
            if count:
                log.info("Expired %s leases", count)
        except Exception:
            log.exception("Expiry worker failed")
        await asyncio.sleep(15)


class GrantRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=160)
    idempotency_key: str | None = Field(default=None, max_length=200)
    buyer: str = Field(default="", max_length=160)
    minutes: int = Field(ge=1, le=525600)
    expires_at: int | None = None
    quantity: int = Field(default=1, ge=1, le=1000)
    description: str = Field(default="", max_length=1000)


class RevokeRequest(BaseModel):
    lease_id: str = Field(min_length=1, max_length=100)
    order_id: str | None = Field(default=None, max_length=160)
    reason: str = Field(default="manual", max_length=60)


class RedeemRequest(BaseModel):
    code: str = Field(min_length=8, max_length=24)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=12000)


class ClearHistoryRequest(BaseModel):
    confirm: bool = True


_AUTH_FAILURES: dict[str, list[float]] = {}
_CHAT_REQUESTS: dict[str, list[float]] = {}


def _client_key(request: Request) -> str:
    # Do not trust X-Forwarded-For unless the reverse proxy is explicitly trusted.
    return request.client.host if request.client else "unknown"


def _rate_limit(bucket: dict[str, list[float]], key: str, maximum: int, window: int = 60) -> bool:
    now = time.time()
    values = [v for v in bucket.get(key, []) if now - v < window]
    if len(values) >= maximum:
        bucket[key] = values
        return False
    values.append(now)
    bucket[key] = values
    return True


def _require_admin_token(authorization: str | None = Header(default=None)) -> None:
    expected = f"Bearer {settings.admin_api_token}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Invalid API token")


def _require_session(request: Request) -> dict[str, Any]:
    token = request.cookies.get("aih_session")
    session = get_session(token)
    if not session:
        raise HTTPException(status_code=401, detail="Access expired or session is invalid")
    return session


@app.get("/")
async def home() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "AI Access Hub"}


@app.post("/v1/leases/grant", dependencies=[Depends(_require_admin_token)])
async def grant_lease(payload: GrantRequest) -> dict[str, Any]:
    try:
        result = create_lease(
            order_id=payload.order_id,
            buyer=payload.buyer,
            minutes=payload.minutes,
            quantity=payload.quantity,
            description=payload.description,
            expires_at=payload.expires_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "lease_id": result["lease_id"],
        "access_url": settings.site_url,
        "access_code": result["access_code"],
        "expires_at": result["expires_at"],
        "message": "Откройте сайт и введите персональный код. Не передавайте код другим людям.",
    }


@app.post("/v1/leases/revoke", dependencies=[Depends(_require_admin_token)])
async def revoke_lease_endpoint(payload: RevokeRequest) -> dict[str, bool]:
    ok = revoke_lease(payload.lease_id, payload.reason)
    if not ok:
        raise HTTPException(status_code=404, detail="Lease not found")
    return {"ok": True}


@app.post("/api/auth/redeem")
async def redeem(payload: RedeemRequest, request: Request, response: Response) -> dict[str, Any]:
    ip = _client_key(request)
    if not _rate_limit(_AUTH_FAILURES, ip, 10):
        raise HTTPException(status_code=429, detail="Слишком много попыток. Попробуйте через минуту.")
    result = redeem_code(payload.code)
    if not result:
        raise HTTPException(status_code=400, detail="Код неверный, уже использован или срок доступа закончился.")
    token, info = result
    response.set_cookie(
        key="aih_session", value=token, httponly=True, secure=settings.cookie_secure,
        samesite="lax", max_age=max(0, info["expires_at"] - int(time.time())), path="/",
    )
    return {"ok": True, "expires_at": info["expires_at"]}


@app.post("/api/auth/logout")
async def logout(request: Request, response: Response) -> dict[str, bool]:
    from .db import logout_session
    logout_session(request.cookies.get("aih_session"))
    response.delete_cookie("aih_session", path="/")
    return {"ok": True}


@app.get("/api/me")
async def me(session: dict[str, Any] = Depends(_require_session)) -> dict[str, Any]:
    return {"ok": True, "expires_at": session["expires_at"], "buyer": session["buyer"]}


@app.get("/api/history")
async def history(session: dict[str, Any] = Depends(_require_session)) -> dict[str, Any]:
    return {"messages": get_history(session["lease_id"], 20)}


@app.delete("/api/history")
async def delete_history(session: dict[str, Any] = Depends(_require_session)) -> dict[str, bool]:
    clear_history(session["lease_id"])
    return {"ok": True}


@app.post("/api/chat")
async def chat(payload: ChatRequest, request: Request, session: dict[str, Any] = Depends(_require_session)) -> dict[str, str]:
    key = session["session_id"]
    if not _rate_limit(_CHAT_REQUESTS, key, settings.max_requests_per_minute):
        raise HTTPException(status_code=429, detail="Слишком много запросов. Подождите минуту.")
    user_message = payload.message.strip()
    if not user_message:
        raise HTTPException(status_code=400, detail="Сообщение пустое")
    if len(user_message) > settings.max_message_chars:
        raise HTTPException(status_code=413, detail=f"Максимальная длина сообщения: {settings.max_message_chars} символов")

    # Re-check the lease immediately before making a billable model request.
    session_now = get_session(request.cookies.get("aih_session"))
    if not session_now:
        raise HTTPException(status_code=401, detail="Срок доступа закончился")
    previous = get_history(session["lease_id"], 12)
    try:
        answer = await generate_reply(previous, user_message)
    except ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ProviderError as exc:
        log.warning("AI provider request failed: %s", exc)
        raise HTTPException(status_code=502, detail="Не удалось получить ответ от ИИ-провайдера. Попробуйте позже.") from exc
    add_message(session["lease_id"], "user", user_message)
    add_message(session["lease_id"], "assistant", answer)
    return {"answer": answer}
