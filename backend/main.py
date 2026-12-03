"""
Shop Receptionist tool backend for an ElevenLabs agent.

ElevenLabs "webhook" tools POST JSON bodies to these endpoints during a call,
and the agent reads the JSON reply back to the caller.

Run:  uvicorn --factory main:create_app --reload --port 8000
Expose: ngrok http 8000   (then paste https://<id>.ngrok-free.app/tools/... into each tool)
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import hmac
import html
import json
import logging
import os
import re
import sys
import time
import unicodedata
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, BeforeValidator, Field, ValidationError
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from bear.admin import build_admin_router
from bear.alerts import MODES as ALERT_MODES
from bear.alerts import AlertTarget, StaffAlerter, resend_sender, warn_if_prod_log_only
from bear.db import check_schema, make_engine
from bear.eta import describe_eta
from bear.initiation import InitRequest, shop_initiation, unknown_initiation
from bear.post_call import parse_transcription
from bear.seed import demo_repair_orders
from bear.shops import LANGUAGE_NAMES, SHOP_ID_PATTERN, TOW_FALLBACK_REPLY, UNKNOWN_SHOP_ID, ShopConfig, load_shops
from bear.store import SlotFull, Store
from bear.validation import (
    Name,
    OptionalName,
    OptionalText,
    Phone,
    Text,
    clean_text,
    integer_to_string,
    lowercase,
    normalize_phone,
    validate_date,
)
from bear.webhook_signature import SignatureError, verify_signature

ADMIN_BOARD_REFRESH_SECONDS = 15  # slow enough to read the board, fast enough to see a call land
POST_CALL_MAX_BYTES = 2 * 1024 * 1024  # transcription events only; leave "Send audio data" off
DEFAULT_SHOPS_DIR = Path(__file__).resolve().parent.parent / "shops"


@dataclass(frozen=True)
class Settings:
    tool_secret: str
    env: str
    admin_password: str
    database_url: str
    shop_id: str
    shops_dir: str = str(DEFAULT_SHOPS_DIR)
    init_webhook_secret: str = ""
    init_webhook_secret_previous: str = ""
    post_call_webhook_secret: str = ""
    tool_deadline_ms: int = 4000
    admin_user: str = "admin"
    alerts_mode: str = "log"
    alerts_email_api_key: str = ""
    alerts_email_from: str = ""
    public_base_url: str = ""

    @classmethod
    def from_env(cls) -> Settings:
        try:
            deadline_ms = int(os.getenv("TOOL_DEADLINE_MS", "4000"))
            if deadline_ms <= 0:
                raise ValueError
        except ValueError:
            raise RuntimeError("TOOL_DEADLINE_MS must be a positive integer") from None
        alerts_mode = os.getenv("ALERTS_MODE", "log")
        if alerts_mode not in ALERT_MODES:
            raise RuntimeError("ALERTS_MODE must be off, log or email")
        return cls(
            tool_deadline_ms=deadline_ms,
            tool_secret=os.getenv("TOOL_SECRET", ""),
            init_webhook_secret=os.getenv("INIT_WEBHOOK_SECRET", ""),
            init_webhook_secret_previous=os.getenv("INIT_WEBHOOK_SECRET_PREVIOUS", ""),
            post_call_webhook_secret=os.getenv("POST_CALL_WEBHOOK_SECRET", ""),
            env=os.getenv("BEAR_ENV", ""),
            admin_user=os.getenv("ADMIN_USER", "admin"),
            admin_password=os.getenv("ADMIN_PASSWORD", ""),
            database_url=os.getenv("DATABASE_URL", "sqlite:///./vicecity.db"),
            shop_id=os.getenv("SHOP_ID", "vice-city-auto"),
            shops_dir=os.getenv("SHOPS_DIR") or str(DEFAULT_SHOPS_DIR),
            alerts_mode=alerts_mode,
            alerts_email_api_key=os.getenv("ALERTS_EMAIL_API_KEY", ""),
            alerts_email_from=os.getenv("ALERTS_EMAIL_FROM", ""),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").rstrip("/"),
        )


STATUS_TEXT = {
    "waiting_on_parts": "waiting on parts",
    "in_progress": "being worked on right now",
    "ready_for_pickup": "ready for pickup",
    "awaiting_approval": "waiting for the customer's approval on the estimate",
    "diagnosing": "being diagnosed",
}
# Staff close a repair order by marking it picked up; closed orders no longer answer status lookups.
CLOSED_STATUS = "picked_up"
RO_STATUS_LABELS = {**STATUS_TEXT, CLOSED_STATUS: "picked up (closed)"}


# Said only when the shop lists the language in callback_languages (docs/SHOPS.md).
STAFFED_CALLBACK = {
    "es": "Alguien que habla español le devolverá la llamada.",
    "fr": "Quelqu'un qui parle français vous rappellera.",
    "ht": "Yon moun ki pale Kreyòl ap rele w tounen.",
}

UNKNOWN_SHOP = {
    "ok": False,
    "error": "unknown_shop",
    "message": "I can't actually do that on this line. Offer to take a message so someone can call the caller back.",
}

REPAIR_STATUS_NEEDS = {
    "ok": True,
    "found": False,
    "needs": ["last_name", "phone_or_ro_number"],
    "message": (
        "I just need the last name on the repair order, plus either the phone number on the ticket "
        "or the repair order number. You'll find that number at the top of your written estimate "
        "if you got one, or on your deposit receipt if you already dropped the car off and paid a deposit."
    ),
}
REPAIR_STATUS_FAILURE = {
    "ok": True,
    "found": False,
    "message": (
        "I'm not finding a match with that info. Offer to take a message for the service writer "
        "so they can look it up and call the caller back."
    ),
}


def normalize_name(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold().strip()


# ---------- validation and transport ----------


Language = Annotated[Literal["en", "es", "fr", "ht"], BeforeValidator(lowercase)]
Urgency = Annotated[Literal["low", "normal", "high"], BeforeValidator(lowercase)]


class ToolRequest(BaseModel):
    # Set by the agent's tool config (a dynamic variable), never by the LLM; omitted means SHOP_ID.
    shop_id: str | None = Field(default=None, pattern=SHOP_ID_PATTERN)


class BookAppointment(ToolRequest):
    customer_name: Name
    phone: Phone
    vehicle: Name = Field(description="year make model")
    service: Text = Field(description="what the customer needs")
    preferred_date: Annotated[str, BeforeValidator(validate_date)]
    preferred_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    language: Language = "en"
    notes: OptionalText | None = None


class RepairStatus(ToolRequest):
    phone: Annotated[str | None, BeforeValidator(integer_to_string)] = Field(default=None, max_length=32)
    # Filled from the system__caller_id dynamic variable, never by the LLM. Used as the phone
    # factor only when the caller didn't give one; blank or non-numeric values are ignored.
    caller_phone: Annotated[str | None, BeforeValidator(integer_to_string)] = Field(default=None, max_length=32)
    ro_number: Annotated[str | None, BeforeValidator(integer_to_string)] = Field(default=None, max_length=20)
    last_name: Annotated[str | None, BeforeValidator(clean_text)] = Field(default=None, max_length=80)


class TowRequest(ToolRequest):
    customer_name: Name
    phone: Phone
    vehicle: Name
    pickup_location: Text = Field(description="street address, cross streets, or landmark")
    issue: Text = Field(description="what happened")
    is_safe: bool = Field(description="caller confirmed they are in a safe place")
    destination: OptionalText | None = None
    language: Language = "en"


class TakeMessage(ToolRequest):
    caller_name: Name
    phone: Phone
    reason: Text
    urgency: Urgency = "normal"
    callback_language: Language = "en"
    vehicle: OptionalName | None = None
    conversation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]{1,64}$")


def invalid_input(field, message):
    return {"ok": False, "error": "invalid_input", "field": field, "message": message}


def validation_message(field, error):
    hints = {
        "phone": "I'll need a 10-digit phone number, area code and all. If it's not a US number, just give me the plus sign and the country code first.",
        "preferred_date": "I'll need the date as year-month-day, like 2026-11-20.",
        "preferred_time": "I'll need the time in 24-hour format, like 09:30 or 14:00.",
        "language": "Language must be en, es, fr or ht.",
        "callback_language": "Language must be en, es, fr or ht.",
        "urgency": "Urgency must be low, normal or high.",
        "is_safe": "I need to know if the caller is safe: true or false.",
        "shop_id": "The shop id is not valid; check the tool configuration.",
    }
    label = field.replace("_", " ").capitalize()
    if error["type"] == "string_too_long":
        limit = error["ctx"]["max_length"]
        return f"{label} is too long; keep it under {limit} characters."
    detail = f"{error.get('msg', '')} {(error.get('ctx') or {}).get('error', '')}".lower()
    if field == "phone" and "extension" in detail:
        return "I need the phone number without the extension."
    return hints.get(field, f"{label} is required.")


# Only derived, allowlisted fields belong in request logs; never log exceptions or bodies.
# Mutable bound so a worker thread sees abandoned=True after the event loop times out.
_REQUEST_BOUND = contextvars.ContextVar("tool_bound", default=None)
_TOOL_NAMES = {"book_appointment", "check_repair_status", "request_tow", "take_message"}
_CORRELATION_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


class _DeadlineExceeded(Exception):
    """Private signal preventing an abandoned worker from persisting changes."""


def write_is_open() -> bool:
    bound = _REQUEST_BOUND.get()
    if not bound:
        return True
    if bound.get("abandoned"):
        return False
    deadline = bound.get("deadline")
    return deadline is None or time.monotonic() < deadline


def persist_json(path: Path, db: dict) -> None:
    """Write the data file only if this request is still allowed to commit."""
    if not write_is_open():
        raise _DeadlineExceeded
    path.write_text(json.dumps(db, indent=2, ensure_ascii=False))


def configure_logging():
    """Write plain JSON to stdout without interfering with log capture."""
    logger = logging.getLogger("bear")
    handlers = [h for h in logger.handlers if h.name == "bear-json"]
    for handler in handlers:
        logger.removeHandler(handler)
        handler.close()
    handler = logging.StreamHandler(sys.stdout)
    handler.name = "bear-json"
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = True


class RequestLoggingMiddleware:
    """Bound tool work and log only metadata, validated IDs and masked phones."""

    def __init__(self, app, deadline_ms, default_shop_id):
        self.app = app
        self.deadline_seconds = deadline_ms / 1000
        self.default_shop_id = default_shop_id

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.monotonic()
        path, method = scope["path"], scope["method"]
        is_tool = method == "POST" and path.startswith("/tools/")
        name = path[len("/tools/") :] if is_tool else None
        headers = dict(scope["headers"])

        def correlation(key):
            value = headers.get(key, b"").decode("latin-1")
            return value if _CORRELATION_ID.fullmatch(value) else None

        request_id = correlation(b"x-request-id") or uuid.uuid4().hex
        entry = {
            "request_id": request_id,
            "method": method,
            "path": path,
            "tool": name if name in _TOOL_NAMES else None,
        }
        conversation_id = correlation(b"x-conversation-id")
        if conversation_id:
            entry["conversation_id"] = conversation_id
        status, body, abandoned = 500, bytearray(), False

        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = dict(message)
                message["headers"] = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"] + [
                    (b"x-request-id", request_id.encode("ascii"))
                ]
            elif message["type"] == "http.response.body" and is_tool:
                body.extend(message.get("body", b""))
            await send(message)

        async def downstream_send(message):
            if not abandoned:
                await capture(message)

        async def run_tool():
            try:
                await self.app(scope, receive, downstream_send)
            except Exception as exc:
                if not abandoned:
                    entry["exc_type"] = type(exc).__name__
                    await JSONResponse(
                        {
                            "ok": False,
                            "error": "internal_error",
                            "message": "Sorry about that. Something went wrong on our end. Let me take a message so someone can call you back.",
                        }
                    )(scope, receive, downstream_send)

        bound = {"deadline": start + self.deadline_seconds, "abandoned": False} if is_tool else None
        token = _REQUEST_BOUND.set(bound)
        try:
            if is_tool:
                task = asyncio.create_task(run_tool())
                # Shielding lets us return promptly even while a sync worker is running.
                try:
                    await asyncio.wait_for(
                        asyncio.shield(task), max(0, start + self.deadline_seconds - time.monotonic())
                    )
                except TimeoutError:
                    abandoned = True
                    bound["abandoned"] = True
                    task.cancel()
                    task.add_done_callback(self._consume_task)
                    body.clear()
                    await JSONResponse(
                        {
                            "ok": False,
                            "error": "timeout",
                            "message": "Sorry about the wait. Our system's running a little slow right now. Let me take a message so someone can call you back.",
                        }
                    )(scope, receive, capture)
            else:
                await self.app(scope, receive, capture)
        finally:
            _REQUEST_BOUND.reset(token)
            result = {}
            if is_tool and status == 200:
                try:
                    result = json.loads(body)
                except ValueError:
                    # Invalid JSON leaves logging metadata at its default values.
                    result = {}
            entry.update(
                ts=datetime.now(UTC).isoformat(),
                level="info",
                event="request",
                status=status,
                latency_ms=round((time.monotonic() - start) * 1000, 1),
                ok=result.get("ok", 200 <= status < 300),
            )
            error = {
                401: "unauthorized",
                400: "transport",
                413: "transport",
                415: "transport",
                404: "not_found",
                503: "unavailable",
            }.get(status)
            if result.get("error") in {"invalid_input", "timeout", "internal_error", "unknown_shop"}:
                error = result["error"]
                if error == "invalid_input":
                    entry["field"] = result["field"]
            if error:
                entry["error"] = error
            state = scope.get("state", {})
            tool_body = state.get("bear_body", {})
            if "bear_shop_id" in state:
                # Set by the init webhook after auth; the dialed and calling numbers are never logged.
                entry["shop_id"] = state["bear_shop_id"]
                if "conversation_id" not in entry and _CORRELATION_ID.fullmatch(state["bear_conversation_id"]):
                    entry["conversation_id"] = state["bear_conversation_id"]
            if is_tool:
                shop_id = tool_body.get("shop_id")
                shop_id = self.default_shop_id if shop_id is None else shop_id
                if isinstance(shop_id, str) and re.fullmatch(SHOP_ID_PATTERN, shop_id):
                    entry["shop_id"] = shop_id
            phone = tool_body.get("phone")
            if isinstance(phone, (str, int)) and not isinstance(phone, bool):
                digits = re.sub(r"\D", "", str(phone))
                if len(digits) >= 4:
                    entry["phone"] = "***" + digits[-4:]
            logging.getLogger("bear.request").info(json.dumps(entry, separators=(",", ":"), ensure_ascii=True))

    @staticmethod
    def _consume_task(task):
        """Retrieve abandoned errors without logging their potentially private text."""
        if not task.cancelled():
            task.exception()


class ToolTransportMiddleware:
    def __init__(self, app, tool_secret=""):
        self.app = app
        self.tool_secret = tool_secret

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].startswith("/tools/"):
            return await self.app(scope, receive, send)
        # Auth runs first so a bad secret never has its body parsed or a phone logged.
        headers = dict(scope["headers"])

        async def reject(status, detail):
            await JSONResponse(status_code=status, content={"detail": detail})(scope, receive, send)

        provided = headers.get(b"x-tool-secret", b"").decode("latin-1")
        if self.tool_secret and not hmac.compare_digest(provided.encode("utf-8"), self.tool_secret.encode("utf-8")):
            return await reject(401, "bad tool secret")

        content_type = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if content_type != b"application/json":
            await reject(415, "Content-Type must be application/json")
            return
        try:
            length = int(headers.get(b"content-length", b"0"))
        except ValueError:
            length = 0
        if length > 16384:
            await reject(413, "request body too large")
            return
        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > 16384:
                await reject(413, "request body too large")
                return
            if not message.get("more_body", False):
                break
        try:
            parsed = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            await reject(400, "invalid JSON body")
            return
        if not isinstance(parsed, dict):
            await reject(400, "invalid JSON body")
            return

        scope.setdefault("state", {})["bear_body"] = parsed

        async def replay():
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)


def create_app() -> FastAPI:
    configure_logging()
    settings = Settings.from_env()
    if settings.env != "dev" and len(settings.tool_secret) < 32:
        raise RuntimeError("TOOL_SECRET must be set to at least 32 characters (or set BEAR_ENV=dev for local testing)")
    if not settings.tool_secret:
        logging.getLogger("bear").warning("TOOL_SECRET is unset; tool authentication is disabled in dev")
    if settings.env != "dev" and len(settings.init_webhook_secret) < 32:
        raise RuntimeError(
            "INIT_WEBHOOK_SECRET must be set to at least 32 characters (or set BEAR_ENV=dev for local testing)"
        )
    if settings.init_webhook_secret and settings.init_webhook_secret == settings.tool_secret:
        raise RuntimeError("INIT_WEBHOOK_SECRET must differ from TOOL_SECRET")
    if settings.init_webhook_secret_previous:
        if settings.env != "dev" and len(settings.init_webhook_secret_previous) < 32:
            raise RuntimeError(
                "INIT_WEBHOOK_SECRET_PREVIOUS must be set to at least 32 characters "
                "(or set BEAR_ENV=dev for local testing)"
            )
        if settings.init_webhook_secret_previous == settings.tool_secret:
            raise RuntimeError("INIT_WEBHOOK_SECRET_PREVIOUS must differ from TOOL_SECRET")
    if not settings.init_webhook_secret:
        logging.getLogger("bear").warning("INIT_WEBHOOK_SECRET is unset; the init webhook is open in dev")
    if settings.post_call_webhook_secret in {settings.tool_secret, settings.init_webhook_secret} - {""}:
        raise RuntimeError("POST_CALL_WEBHOOK_SECRET must differ from TOOL_SECRET and INIT_WEBHOOK_SECRET")
    if not settings.post_call_webhook_secret:
        logging.getLogger("bear").warning("POST_CALL_WEBHOOK_SECRET is unset; post-call summaries are disabled")
    warn_if_prod_log_only(settings.alerts_mode, settings.env)
    if settings.alerts_mode == "email" and not (settings.alerts_email_api_key and settings.alerts_email_from):
        raise RuntimeError("ALERTS_MODE=email needs ALERTS_EMAIL_API_KEY and ALERTS_EMAIL_FROM")

    if not re.fullmatch(SHOP_ID_PATTERN, settings.shop_id):
        raise RuntimeError("invalid SHOP_ID")
    shops = load_shops(settings.shops_dir)
    if settings.shop_id not in shops:
        raise RuntimeError(f"SHOP_ID {settings.shop_id} has no shop file in SHOPS_DIR")
    default_shop = shops[settings.shop_id]
    if (
        settings.database_url.startswith("sqlite:")
        and settings.env != "dev"
        and "PYTEST_CURRENT_TEST" not in os.environ
    ):
        raise RuntimeError("SQLite is only allowed when BEAR_ENV=dev; set DATABASE_URL to Postgres in production")
    engine = None
    try:
        engine = make_engine(settings.database_url, timeout_seconds=settings.tool_deadline_ms / 1000)
        check_schema(engine)
    except Exception:
        if engine is not None:
            engine.dispose()
        raise RuntimeError("Database unavailable or schema missing; run alembic upgrade head") from None

    def check_deadline():
        if not write_is_open():
            raise _DeadlineExceeded

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            alerter.close()
            engine.dispose()

    app = FastAPI(lifespan=lifespan, title=f"{default_shop.name} AI Receptionist tools", version="0.1.0")
    app.state.settings = settings
    app.state.shops = shops
    shops_by_number = {shop.twilio_number: shop for shop in shops.values()}
    store = app.state.store = Store(engine, write_guard=check_deadline)
    alerter = app.state.alerter = StaffAlerter(
        settings.alerts_mode,
        email_sender=(
            resend_sender(settings.alerts_email_api_key, settings.alerts_email_from)
            if settings.alerts_mode == "email"
            else None
        ),
        record_outcome=lambda shop_id, public_id, outcome: store.record_audit(
            shop_id, "alert.email", public_id, outcome=outcome
        ),
    )
    if settings.alerts_mode == "email":
        for shop in shops.values():
            if not shop.alerts.email:
                logging.getLogger("bear").warning(
                    "ALERTS_MODE=email but shop %s lists no alerts.email recipients", shop.shop_id
                )

    def alert_target(shop_id: str) -> AlertTarget:
        # Messages from numbers no shop owns go to the default shop's staff.
        shop = shops.get(shop_id, default_shop)
        admin_url = f"{settings.public_base_url}/admin?shop={shop_id}" if settings.public_base_url else None
        name = shop.name if shop_id in shops else "Unrecognized number"
        return AlertTarget(shop_id=shop_id, shop_name=name, recipients=list(shop.alerts.email), admin_url=admin_url)

    app.add_middleware(ToolTransportMiddleware, tool_secret=settings.tool_secret)
    app.add_middleware(
        RequestLoggingMiddleware, deadline_ms=settings.tool_deadline_ms, default_shop_id=settings.shop_id
    )

    @app.exception_handler(RequestValidationError)
    async def tool_validation_error(request, exc):
        if request.url.path.startswith("/tools/"):
            for error in exc.errors():
                if error["loc"][0] == "body" and len(error["loc"]) > 1:
                    field = error["loc"][1]
                    return JSONResponse(invalid_input(field, validation_message(field, error)))
        return await request_validation_exception_handler(request, exc)

    def check_secret(x_tool_secret: str | None = Header(default=None)):
        if settings.tool_secret and not hmac.compare_digest(
            (x_tool_secret or "").encode("utf-8"), settings.tool_secret.encode("utf-8")
        ):
            raise HTTPException(status_code=401, detail="bad tool secret")

    def check_admin(authorization: str | None = Header(default=None)):
        if not settings.admin_password:
            raise HTTPException(status_code=503, detail="admin disabled")
        unauthorized = HTTPException(
            status_code=401,
            detail="Not authenticated",
            headers={"WWW-Authenticate": 'Basic realm="bear-admin"'},
        )
        try:
            scheme, encoded = (authorization or "").split(" ", 1)
            if scheme.lower() != "basic":
                raise ValueError("Expected Basic authorization")
            credentials = base64.b64decode(encoded, validate=True)
            username, password = credentials.split(b":", 1)
        except (ValueError, binascii.Error):
            raise unauthorized from None
        user_ok = hmac.compare_digest(username, settings.admin_user.encode("utf-8"))
        password_ok = hmac.compare_digest(password, settings.admin_password.encode("utf-8"))
        if not (user_ok & password_ok):
            raise unauthorized

    def check_init_secret(x_init_webhook_secret: str | None = Header(default=None)):
        if not settings.init_webhook_secret:
            return
        provided = (x_init_webhook_secret or "").encode("utf-8")
        matched = hmac.compare_digest(provided, settings.init_webhook_secret.encode("utf-8"))
        if settings.init_webhook_secret_previous:
            matched = hmac.compare_digest(provided, settings.init_webhook_secret_previous.encode("utf-8")) | matched
        if not matched:
            raise HTTPException(status_code=401, detail="bad init webhook secret")

    def digits(s: str | None) -> str:
        return re.sub(r"\D", "", s or "")[-10:]

    # ---------- helpers ----------
    def resolve_shop(shop_id: str | None) -> ShopConfig | None:
        return shops.get(settings.shop_id if shop_id is None else shop_id)

    def missing_shop(shop_id: str | None) -> dict | None:
        if shop_id is None and not (settings.env == "dev" and len(shops) == 1):
            return invalid_input("shop_id", "The shop id is missing; check the tool configuration.")
        return None

    def slot_problem(shop: ShopConfig, dt: datetime) -> str | None:
        reason = shop.closed_reason(dt)
        if reason is None and dt < datetime.now(shop.tz):
            return "That time's already come and gone. Want to look at a later slot?"
        return reason

    def next_slots(shop: ShopConfig, start: datetime, n: int = 3) -> list[str]:
        out = []
        counts = store.booked_counts(shop.shop_id, start, start + timedelta(days=15))
        for t in shop.upcoming_slots(start, days=14):
            if counts.get(t.astimezone(UTC), 0) < shop.bays_per_slot:
                out.append(t.strftime("%A %b %d at %I:%M %p").replace(" 0", " "))
                if len(out) == n:
                    break
        return out

    # ---------- endpoints ----------
    @app.get("/health")
    def health():
        return {"ok": True, "time": datetime.now(default_shop.tz).isoformat()}

    @app.get("/ready")
    def ready():
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            raise HTTPException(status_code=503, detail="database unavailable") from None
        return {"ok": True}

    @app.post("/elevenlabs/init", dependencies=[Depends(check_init_secret)])
    async def elevenlabs_init(request: Request):
        """Conversation-initiation webhook: pick the shop by the dialed number before the call connects."""
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 16384:
                raise HTTPException(status_code=413, detail="request body too large")
        try:
            call = InitRequest.model_validate_json(bytes(raw))
        except ValidationError:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        try:
            number = normalize_phone(call.called_number)
        except ValueError:
            number = call.called_number
        shop = shops_by_number.get(number)
        request.state.bear_shop_id = UNKNOWN_SHOP_ID if shop is None else shop.shop_id
        request.state.bear_conversation_id = call.conversation_id
        now = datetime.now(UTC)
        if shop is None:
            reply = unknown_initiation(now, default_shop.tz)
        else:
            reply = shop_initiation(shop, now)
        return JSONResponse(reply.model_dump(exclude_none=True))

    @app.post("/elevenlabs/post-call")
    async def elevenlabs_post_call(request: Request):
        """Post-call webhook: keep a short, signed summary of each finished call (never the transcript)."""
        if not settings.post_call_webhook_secret:
            raise HTTPException(status_code=503, detail="post-call webhook disabled")
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > POST_CALL_MAX_BYTES:
                raise HTTPException(status_code=413, detail="request body too large")
        try:
            verify_signature(
                bytes(raw),
                request.headers.get("elevenlabs-signature"),
                settings.post_call_webhook_secret,
                now=time.time(),
            )
        except SignatureError:
            raise HTTPException(status_code=401, detail="bad signature") from None
        try:
            event = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid JSON body") from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise HTTPException(status_code=400, detail="invalid event")
        if event["type"] != "post_call_transcription":
            return {"status": "ignored"}  # audio, call_initiation_failure, and future types
        if not isinstance(event.get("data"), dict):
            raise HTTPException(status_code=400, detail="invalid event")
        try:
            call = parse_transcription(event["data"])
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid conversation_id") from None
        shop_id = call.shop_id if call.shop_id in shops else UNKNOWN_SHOP_ID
        request.state.bear_shop_id = shop_id
        request.state.bear_conversation_id = call.fields["conversation_id"]
        saved = await run_in_threadpool(store.save_call_summary, shop_id, **call.fields)
        return {"status": "stored" if saved else "duplicate"}

    @app.post("/tools/book_appointment", dependencies=[Depends(check_secret)])
    def book_appointment(req: BookAppointment):
        if error := missing_shop(req.shop_id):
            return error
        shop = resolve_shop(req.shop_id)
        if shop is None:
            return UNKNOWN_SHOP
        if date.fromisoformat(req.preferred_date) > datetime.now(shop.tz).date() + timedelta(days=60):
            return invalid_input(
                "preferred_date", "I can only book up to 60 days out, so we'll need a date sooner than that."
            )
        dt = datetime.strptime(f"{req.preferred_date} {req.preferred_time}", "%Y-%m-%d %H:%M").replace(tzinfo=shop.tz)
        slot = shop.slot_start(dt)
        if slot is not None and slot != dt:
            step = shop.slot_minutes
            example = f"09:00 or {9 + step // 60}:{step % 60:02d}"
            return invalid_input("preferred_time", f"I need a time that starts a slot, like {example}.")
        problem = slot_problem(shop, dt)
        if problem is None:
            fields = req.model_dump(exclude={"preferred_date", "preferred_time", "shop_id"})
            try:
                appt = store.book_appointment(shop.shop_id, shop.slot_start(dt), shop.bays_per_slot, **fields)
            except SlotFull:
                problem = "That time's already booked up. I can offer a few other times that are open."
        if problem:
            return {
                "ok": True,
                "booked": False,
                "message": problem,
                "alternatives": next_slots(shop, max(dt, datetime.now(shop.tz))),
            }
        when = dt.strftime("%A %b %d at %I:%M %p").replace(" 0", " ")
        alerter.send(
            "booking",
            alert_target(shop.shop_id),
            appt["public_id"],
            {
                "name": req.customer_name,
                "phone": req.phone,
                "vehicle": req.vehicle,
                "service": req.service,
                "when": when,
                "notes": req.notes,
                "language": req.language,
            },
        )
        return {
            "ok": True,
            "booked": True,
            "confirmation": appt["public_id"],
            "when": when,
            "message": (
                f"You're all set. I've booked the {req.vehicle} for {req.service}. "
                "Just bring the keys to the front desk when you come in."
            ),
        }

    @app.post("/tools/check_repair_status", dependencies=[Depends(check_secret)])
    def check_repair_status(req: RepairStatus):
        if error := missing_shop(req.shop_id):
            return error
        shop = resolve_shop(req.shop_id)
        if shop is None:
            return UNKNOWN_SHOP
        last_name = (req.last_name or "").strip()
        phone = (req.phone or "").strip()
        caller_phone = (req.caller_phone or "").strip()
        phone_from_caller_id = not phone and len(re.sub(r"\D", "", caller_phone)) >= 10
        if phone_from_caller_id:
            phone = caller_phone
        ro = (req.ro_number or "").strip()
        if not last_name or not (phone or ro):
            store.record_audit(shop.shop_id, "repair_status.lookup", outcome="needs_info")
            return REPAIR_STATUS_NEEDS

        names = {normalize_name(last_name), normalize_name(last_name.split()[-1])}
        phone_digits = re.sub(r"\D", "", phone)
        hits = []
        for record in store.list_repair_orders(shop.shop_id):
            if record["status"] == CLOSED_STATUS:
                continue
            customer_tokens = record["customer_name"].split()
            if not customer_tokens or normalize_name(customer_tokens[-1]) not in names:
                continue
            if phone and (len(phone_digits) < 10 or digits(record["phone"]) != phone_digits[-10:]):
                continue
            if ro and record["ro_number"] != ro:
                continue
            hits.append(record)
        if len(hits) != 1:
            if phone_from_caller_id and not ro:
                # They may be calling from another phone: ask for the ticket's phone or RO number.
                store.record_audit(shop.shop_id, "repair_status.lookup", outcome="needs_info")
                return REPAIR_STATUS_NEEDS
            store.record_audit(shop.shop_id, "repair_status.lookup", outcome="failed")
            return REPAIR_STATUS_FAILURE
        r = hits[0]
        store.record_audit(shop.shop_id, "repair_status.lookup", r["public_id"], outcome="verified")
        return {
            "ok": True,
            "found": True,
            "ro_number": r["ro_number"],
            "customer_first_name": r["customer_name"].split()[0],
            "vehicle": r["vehicle"],
            "status": STATUS_TEXT.get(r["status"], r["status"]),
            "details": r["note"],
            "estimated_balance": r["balance_estimate"],
            **describe_eta(
                status=r["status"],
                eta_at=r["eta_at"],
                eta_note=r["eta"],
                updated_at=r["updated_at"],
                now=datetime.now(shop.tz),
                shop_tz=shop.tz,
            ),
        }

    @app.post("/tools/request_tow", dependencies=[Depends(check_secret)])
    def request_tow(req: TowRequest):
        if error := missing_shop(req.shop_id):
            return error
        shop = resolve_shop(req.shop_id)
        if shop is None:
            return UNKNOWN_SHOP
        fields = req.model_dump(exclude={"shop_id"})
        fields["destination"] = req.destination or shop.name
        tow = store.create_tow(shop.shop_id, **fields, status="dispatch_requested")
        alerter.send(
            "tow",
            alert_target(shop.shop_id),
            tow["public_id"],
            {
                "name": req.customer_name,
                "phone": req.phone,
                "vehicle": req.vehicle,
                "pickup_location": req.pickup_location,
                "issue": req.issue,
                "is_safe": req.is_safe,
                "destination": fields["destination"],
                "language": req.language,
            },
        )
        if shop.features.tow_dispatch:
            msg = (
                "I've gone ahead and logged the tow. A dispatcher will call you back "
                "within 15 minutes with an arrival time."
            )
        else:
            msg = f'I\'ve gone ahead and logged the tow. Tell the caller: "{TOW_FALLBACK_REPLY}"'
        if not req.is_safe:
            msg = "Caller may be unsafe: tell them to call 911 now if anyone is hurt or they're in traffic. " + msg
        return {"ok": True, "logged": True, "ticket": tow["public_id"], "message": msg}

    @app.post("/tools/take_message", dependencies=[Depends(check_secret)])
    def take_message(req: TakeMessage):
        # Calls to a number no shop owns (Task 8) may still leave a message, filed under "unknown".
        if error := missing_shop(req.shop_id):
            return error
        if req.shop_id == UNKNOWN_SHOP_ID:
            shop_id, staffed = UNKNOWN_SHOP_ID, ["en"]
        else:
            shop = resolve_shop(req.shop_id)
            if shop is None:
                return UNKNOWN_SHOP
            shop_id, staffed = shop.shop_id, shop.callback_languages
        m = store.create_message(shop_id, **req.model_dump(exclude={"shop_id"}))
        alerter.send(
            "message",
            alert_target(shop_id),
            m["public_id"],
            {
                "name": req.caller_name,
                "phone": req.phone,
                "reason": req.reason,
                "urgency": req.urgency,
                "callback_language": req.callback_language,
                "vehicle": req.vehicle,
            },
        )
        language = req.callback_language
        if language == "en":
            lang = ""
        elif language in staffed:
            lang = " " + STAFFED_CALLBACK[language]
        else:
            lang = (
                f" Don't promise a {LANGUAGE_NAMES[language]}-speaking callback; "
                "no one who speaks it is listed for this shop."
            )
        return {
            "ok": True,
            "saved": True,
            "ticket": m["public_id"],
            "message": "I've gone ahead and saved your message for the service writer. The shop will call you back as soon as possible."
            + lang,
        }

    @app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(check_admin)])
    def admin(shop: str | None = None):
        """Live board for the requested shop."""
        shop = settings.shop_id if shop is None else shop
        if not re.fullmatch(SHOP_ID_PATTERN, shop):
            raise HTTPException(status_code=400, detail="invalid shop")
        if shop == UNKNOWN_SHOP_ID:
            # Messages from numbers no shop owns, shown in the default shop's time zone.
            board_name, board_tz = "Unrecognized numbers", default_shop.tz
        elif shop in shops:
            board_name, board_tz = shops[shop].name, shops[shop].tz
        else:
            raise HTTPException(status_code=404, detail="unknown shop")
        db = store.board(shop, 50)

        def display(value):
            if value is None:
                return ""
            if isinstance(value, datetime):
                return value.astimezone(board_tz).strftime("%Y-%m-%d %H:%M %Z")
            return str(value)

        def table(rows, cols):
            def th(col):
                name = html.escape(str(col), quote=True)
                if col in {"urgency", "callback_language"}:
                    return f'<th class="standout">{name}</th>'
                return f"<th>{name}</th>"

            def td(col, row):
                value = row.get(col, "")
                text = html.escape(display(value), quote=True)
                classes = []
                if col == "urgency" and str(value).lower() == "high":
                    classes.append("urgency-high")
                if col == "callback_language" and value not in (None, "", "en"):
                    classes.append("callback-other")
                attr = f' class="{" ".join(classes)}"' if classes else ""
                return f"<td{attr}>{text}</td>"

            h = "".join(th(c) for c in cols)
            b = "".join("<tr>" + "".join(td(c, r) for c in cols) + "</tr>" for r in rows)
            return f"<table><tr>{h}</tr>{b}</table>"

        def call_row(row):
            seconds = row["duration_secs"]
            return {
                **{key: "" if value is None else value for key, value in row.items()},
                "duration": "" if seconds is None else f"{seconds // 60}:{seconds % 60:02}",
            }

        calls = [call_row(row) for row in db["call_summaries"]]
        repair_orders_link = (
            ""
            if shop == UNKNOWN_SHOP_ID
            else f'<p><a href="/admin/ros?shop={html.escape(shop, quote=True)}">Manage repair orders</a></p>'
        )

        return f"""<html><head><meta http-equiv="refresh" content="{ADMIN_BOARD_REFRESH_SECONDS}"><title>{html.escape(str(board_name), quote=True)} board</title>
    <style>body{{font-family:system-ui;margin:24px}}table{{border-collapse:collapse;margin-bottom:24px}}
    td,th{{border:1px solid #ccc;padding:6px 10px}}th{{background:#222;color:#fff}}
    th.standout{{background:#4a3b14}}td.urgency-high{{background:#f6c1c1;font-weight:700}}td.callback-other{{background:#ffe08a;font-weight:700}}</style></head><body>
    <h1>{html.escape(str(board_name), quote=True)}: AI receptionist live board</h1>
    {repair_orders_link}
    <h2>Appointments</h2>{table(db["appointments"], ["public_id", "slot_start", "customer_name", "phone", "vehicle", "service", "language"])}
    <h2>Tow requests</h2>{table(db["tows"], ["public_id", "created_at", "customer_name", "phone", "pickup_location", "issue", "is_safe"])}
    <h2>Messages</h2>{table(db["messages"], ["public_id", "created_at", "caller_name", "phone", "vehicle", "reason", "urgency", "callback_language", "conversation_id"])}
    <h2>Open repair orders</h2>{table(db["repair_orders"], ["ro_number", "customer_name", "vehicle", "status", "eta"])}
    <h2>Recent calls</h2>{table(calls, ["started_at", "duration", "outcome", "title", "summary", "language", "conversation_id"])}
    </body></html>"""

    app.include_router(
        build_admin_router(
            store=store,
            shops=shops,
            default_shop_id=settings.shop_id,
            check_admin=check_admin,
            status_labels=RO_STATUS_LABELS,
            closed_status=CLOSED_STATUS,
        )
    )

    @app.post("/admin/reset")
    def reset(authorization: str | None = Header(default=None)):
        if settings.env != "dev":
            raise HTTPException(status_code=404, detail="Not Found")
        check_admin(authorization)
        store.reset_shop(settings.shop_id)
        for record in demo_repair_orders(default_shop.tz):
            store.upsert_repair_order(settings.shop_id, **record)
        return {"reset": True}

    return app
