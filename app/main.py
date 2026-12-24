from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import uuid
import asyncio
import csv
import io
import secrets
import statistics
from contextlib import asynccontextmanager
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from app.intents import classify, contains_term

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("DATABASE_PATH", str(ROOT / "data" / "dellivery.sqlite3")))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
EVAL_ENABLED = os.getenv("ENABLE_EVAL", "false").lower() in {"true", "1", "yes"}
TMS_MODE = (os.getenv("TMS_MODE", "") or ("remote" if os.getenv("TMS_API_KEY") else "local")).lower()
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4o-mini")
DEFAULT_TMS_BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
IST = timezone(timedelta(hours=5, minutes=30))

@asynccontextmanager
async def lifespan(_: FastAPI):
    task = asyncio.create_task(reminder_loop())
    tms_task = None
    if TMS_MODE == "remote" and os.getenv("TMS_API_KEY") and os.getenv("TMS_NDR_LIST_PATH"):
        tms_task = asyncio.create_task(tms_poll_loop())
    try:
        yield
    finally:
        task.cancel()
        if tms_task and not tms_task.done():
            tms_task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Dellivery NDR Rescue", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
_db_lock = threading.RLock()
_eval_tms_keys: dict[str, str] = {}
_tms_runtime_status: dict[str, Any] = {"connected": None, "last_sync_at": None, "last_error": None, "records_fetched": 0}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def timeline(db: sqlite3.Connection, awb: str, kind: str, text: str, details: dict[str, Any] | None = None) -> None:
    db.execute("INSERT INTO timeline(awb, kind, text, details, created_at) VALUES (?, ?, ?, ?, ?)",
               (awb, kind, text, json.dumps(details or {}, ensure_ascii=False), now()))


def initialize() -> None:
    with _db_lock, connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS shipments (
                awb TEXT PRIMARY KEY, customer TEXT NOT NULL, phone TEXT NOT NULL,
                city TEXT NOT NULL, language TEXT NOT NULL, reason TEXT NOT NULL,
                status TEXT NOT NULL, cod_amount INTEGER NOT NULL, pincode TEXT NOT NULL,
                payment_link TEXT,
                conversation_id TEXT, opted_out INTEGER NOT NULL DEFAULT 0,
                human_takeover INTEGER NOT NULL DEFAULT 0, brand TEXT,
                assigned_agent TEXT, prepaid_available INTEGER, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, awb TEXT NOT NULL, status TEXT NOT NULL,
                started_at TEXT NOT NULL, resolved_at TEXT, last_customer_at TEXT,
                reminder_sent INTEGER NOT NULL DEFAULT 0, reminder_sent_at TEXT,
                FOREIGN KEY(awb) REFERENCES shipments(awb)
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                sender TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS timeline (
                id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT NOT NULL, kind TEXT NOT NULL,
                text TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS write_ledger (
                idempotency_key TEXT PRIMARY KEY, awb TEXT NOT NULL, action TEXT NOT NULL,
                payload TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS intervention_cases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, awb TEXT NOT NULL,
                reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
                assigned_agent TEXT, resolution_note TEXT, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, closed_at TEXT,
                FOREIGN KEY(awb) REFERENCES shipments(awb)
            );
            CREATE TABLE IF NOT EXISTS brand_configs (
                brand TEXT PRIMARY KEY, tone TEXT NOT NULL DEFAULT 'friendly',
                allowed_languages TEXT NOT NULL, allowed_actions TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS customer_optouts (
                customer_key TEXT PRIMARY KEY, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS tms_events (
                event_key TEXT PRIMARY KEY, awb TEXT NOT NULL, reason TEXT NOT NULL,
                occurred_at TEXT NOT NULL, imported_at TEXT NOT NULL,
                FOREIGN KEY(awb) REFERENCES shipments(awb)
            );
            CREATE TABLE IF NOT EXISTS llm_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                model TEXT NOT NULL, prompt_tokens INTEGER NOT NULL,
                completion_tokens INTEGER NOT NULL, cost_inr REAL,
                created_at TEXT NOT NULL
            );
        """)
        # Lightweight additive migrations keep existing pilot databases intact.
        shipment_columns = {row["name"] for row in db.execute("PRAGMA table_info(shipments)")}
        if "brand" not in shipment_columns:
            db.execute("ALTER TABLE shipments ADD COLUMN brand TEXT")
        if "assigned_agent" not in shipment_columns:
            db.execute("ALTER TABLE shipments ADD COLUMN assigned_agent TEXT")
        if "customer_key" not in shipment_columns:
            db.execute("ALTER TABLE shipments ADD COLUMN customer_key TEXT")
        if "prepaid_available" not in shipment_columns:
            db.execute("ALTER TABLE shipments ADD COLUMN prepaid_available INTEGER")
        if "payment_link" not in shipment_columns:
            db.execute("ALTER TABLE shipments ADD COLUMN payment_link TEXT")
        conversation_columns = {row["name"] for row in db.execute("PRAGMA table_info(conversations)")}
        if "reminder_sent_at" not in conversation_columns:
            db.execute("ALTER TABLE conversations ADD COLUMN reminder_sent_at TEXT")
        for column, definition in (("pending_action", "TEXT"), ("pending_payload", "TEXT"), ("context", "TEXT NOT NULL DEFAULT '{}'")):
            if column not in conversation_columns:
                db.execute(f"ALTER TABLE conversations ADD COLUMN {column} {definition}")
        # Remove only the exact synthetic rows from the first dashboard prototype.
        legacy_examples = {
            "DLV-784210": "Aarav Sharma", "DLV-784211": "Priya Iyer",
            "DLV-784212": "Rohan Mehta", "DLV-784213": "Ananya Verma",
            "DLV-784214": "Karthik Rao", "DLV-784215": "Meera Nair",
            "DLV-784216": "Vikram Singh", "DLV-784217": "Divya Kumar",
        }
        for awb, customer in legacy_examples.items():
            legacy = db.execute("SELECT conversation_id FROM shipments WHERE awb=? AND customer=?", (awb, customer)).fetchone()
            if legacy:
                if legacy["conversation_id"]:
                    db.execute("DELETE FROM messages WHERE conversation_id=?", (legacy["conversation_id"],))
                    db.execute("DELETE FROM conversations WHERE id=?", (legacy["conversation_id"],))
                db.execute("DELETE FROM intervention_cases WHERE awb=?", (awb,))
                db.execute("DELETE FROM timeline WHERE awb=?", (awb,))
                db.execute("DELETE FROM write_ledger WHERE awb=?", (awb,))
                db.execute("DELETE FROM shipments WHERE awb=?", (awb,))


initialize()


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class StartIn(BaseModel):
    awb: str


class EvalStartIn(BaseModel):
    awb: str
    tms_api_key: str


class ClaimIn(BaseModel):
    agent: str = Field(min_length=1, max_length=100)


class CaseResolutionIn(BaseModel):
    note: str = Field(default="", max_length=1000)


class TakeoverIn(BaseModel):
    agent: str | None = Field(default=None, max_length=100)


class BrandConfigIn(BaseModel):
    tone: str = "friendly"
    allowed_languages: list[str] = Field(default_factory=lambda: ["english", "hinglish", "hindi", "tamil"])
    allowed_actions: list[str] = Field(default_factory=lambda: ["slot", "address", "landmark", "refusal"])


class RateLimiter:
    """Shared thread-safe sliding window, capped below the sandbox's 30 RPM limit."""

    def __init__(self, limit: int = 28, period: float = 60.0):
        self.limit, self.period, self.calls = limit, period, []
        self.lock = threading.Lock()

    def wait(self) -> None:
        with self.lock:
            current = time.monotonic()
            self.calls = [stamp for stamp in self.calls if current - stamp < self.period]
            if len(self.calls) >= self.limit:
                time.sleep(max(0.0, self.period - (current - self.calls[0])))
                current = time.monotonic()
                self.calls = [stamp for stamp in self.calls if current - stamp < self.period]
            self.calls.append(time.monotonic())


_tms_limiter = RateLimiter()


class TMSContractMissing(RuntimeError):
    """Required TMS endpoint configuration is unavailable; no route is guessed."""


class AmbiguousTMSWrite(RuntimeError):
    """A TMS write may have succeeded but its response was not received."""


class TMSClient:
    """TMS transport whose routes and field conventions must be set from official docs."""

    def __init__(self, base_url: str, api_key: str, max_attempts: int = 4):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.max_attempts = max_attempts
        self.limiter = _tms_limiter
        self.client = httpx.Client(timeout=12)

    def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", {}))
        auth_header = os.getenv("TMS_AUTH_HEADER", "")
        if not auth_header:
            raise TMSContractMissing("Configure TMS_AUTH_HEADER from the published authentication docs")
        auth_prefix = os.getenv("TMS_AUTH_PREFIX", "")
        headers[auth_header] = f"{auth_prefix} {self.api_key}".strip()
        request_url = urljoin(self.base_url + "/", path)
        if urlparse(request_url).netloc != urlparse(self.base_url).netloc:
            raise TMSContractMissing("Configured TMS route must remain on the configured TMS origin")
        safe_retry = method.upper() in {"GET", "HEAD", "OPTIONS"}
        if method.upper() == "POST":
            idem_header = os.getenv("TMS_IDEMPOTENCY_HEADER", "")
            supports_idempotency = os.getenv("TMS_IDEMPOTENCY_SUPPORTED", "false").lower() in {"true", "1", "yes"}
            safe_retry = bool(idem_header and supports_idempotency and headers.get(idem_header))
        for attempt in range(self.max_attempts):
            self.limiter.wait()
            try:
                response = self.client.request(method, request_url, headers=headers, **kwargs)
                if response.status_code >= 500 and not safe_retry:
                    raise AmbiguousTMSWrite(f"TMS returned HTTP {response.status_code} to a write")
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt + 1 == self.max_attempts:
                        response.raise_for_status()
                    retry_after = float(response.headers.get("Retry-After", 0) or 0)
                    time.sleep(max(retry_after, min(8.0, 0.35 * 2 ** attempt + random.uniform(0, 0.2))))
                    continue
                response.raise_for_status()
                return response.json() if response.content else None
            except AmbiguousTMSWrite:
                raise
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if not safe_retry:
                    raise AmbiguousTMSWrite("TMS write response was lost; outcome requires reconciliation") from exc
                if attempt + 1 == self.max_attempts:
                    raise
                time.sleep(min(8.0, 0.35 * 2 ** attempt + random.uniform(0, 0.2)))
        raise RuntimeError("TMS request exhausted retries")

    def get_ndr(self, awb: str) -> dict[str, Any]:
        template = os.getenv("TMS_NDR_DETAIL_PATH_TEMPLATE", "")
        if not template:
            raise TMSContractMissing("Configure the documented TMS NDR detail route")
        payload = self.request("GET", template.format(awb=quote(awb, safe="")))
        detail_field = os.getenv("TMS_DETAIL_DATA_FIELD", "")
        if detail_field and isinstance(payload, dict) and isinstance(payload.get(detail_field), dict):
            return payload[detail_field]
        if detail_field and isinstance(payload, dict) and isinstance(payload.get(detail_field), list):
            awb_field = os.getenv("TMS_FIELD_AWB", "")
            if not awb_field:
                raise TMSContractMissing("Configure TMS_FIELD_AWB from the documented response schema")
            return next((row for row in payload[detail_field] if isinstance(row, dict) and str(row.get(awb_field, "")) == awb), {})
        return payload if isinstance(payload, dict) else {}

    def iter_ndrs(self, path: str | None = None):
        route = path or os.getenv("TMS_NDR_LIST_PATH", "")
        if not route:
            raise TMSContractMissing("Configure the documented paginated TMS NDR list route")
        page_param = os.getenv("TMS_PAGE_PARAM", "")
        size_param = os.getenv("TMS_PAGE_SIZE_PARAM", "")
        page_size = int(os.getenv("TMS_PAGE_SIZE", "50"))
        status_param = os.getenv("TMS_STATUS_PARAM", "")
        status_value = os.getenv("TMS_STATUS_VALUE", "open")
        data_field = os.getenv("TMS_DATA_FIELD", "")
        next_field = os.getenv("TMS_NEXT_FIELD", "")
        page, next_url = 1, None
        seen: set[str] = set()
        seen_pages: set[int] = set()
        while True:
            request_path = next_url or route
            if next_url:
                if next_url in seen:
                    raise RuntimeError("TMS returned a repeated pagination link")
                seen.add(next_url)
            else:
                if page in seen_pages:
                    raise RuntimeError("TMS returned a repeated page cursor")
                seen_pages.add(page)
            params = None if next_url else {}
            if not next_url and page_param:
                params[page_param] = page
            if not next_url and size_param:
                params[size_param] = page_size
            if not next_url and status_param:
                params[status_param] = status_value
            payload = self.request("GET", request_path, params=params)
            if isinstance(payload, list):
                rows = payload
            elif isinstance(payload, dict) and data_field:
                rows = payload.get(data_field)
            elif isinstance(payload, dict):
                raise TMSContractMissing("Configure TMS_DATA_FIELD from the published list response schema")
            else:
                rows = []
            if not isinstance(rows, list):
                raise RuntimeError("Configured TMS data field is not a list")
            yield from rows
            next_page = payload.get(next_field) if isinstance(payload, dict) else None
            if isinstance(next_page, str) and next_page:
                if next_page.isdigit():
                    page, next_url = int(next_page), None
                    continue
                next_url = urljoin(urljoin(self.base_url + "/", request_path), next_page)
                if urlparse(next_url).netloc != urlparse(self.base_url).netloc:
                    raise RuntimeError("TMS pagination link changed origin")
                continue
            if isinstance(next_page, (int, float)) and int(next_page) > page:
                page, next_url = int(next_page), None
                continue
            if next_page:
                page, next_url = page + 1, None
                continue
            if len(rows) < page_size:
                break
            if not page_param:
                raise TMSContractMissing("Configure the documented TMS page parameter or next-page field")
            page += 1

    def write_outcome(self, awb: str, action: str, payload: dict[str, Any], key: str) -> Any:
        route_action = "optout" if action == "stop" else action
        route_setting = f"TMS_WRITE_PATH_TEMPLATE_{route_action.upper()}"
        template = os.getenv(route_setting, "")
        action_specific_route = bool(template)
        if not template:
            template = os.getenv("TMS_WRITE_PATH_TEMPLATE", "")
        if not template:
            raise TMSContractMissing("Configure the documented TMS write-back route")
        path = template.format(awb=quote(awb, safe=""))
        outgoing_payload = dict(payload)
        if action == "landmark" and not outgoing_payload.get("line1"):
            detail_template = os.getenv("TMS_SHIPMENT_PATH_TEMPLATE", "/v1/shipments/{awb}")
            shipment = self.request("GET", detail_template.format(awb=quote(awb, safe="")))
            current_address = shipment.get("address") if isinstance(shipment, dict) else None
            if not isinstance(current_address, dict):
                raise RuntimeError("TMS shipment lookup did not return its documented address")
            outgoing_payload = {**current_address, **outgoing_payload}
        body: dict[str, Any] = {}
        if not action_specific_route:
            action_field = os.getenv("TMS_ACTION_FIELD", "")
            if not action_field:
                raise TMSContractMissing("Configure TMS_ACTION_FIELD from the documented write schema")
            action_value = os.getenv(f"TMS_ACTION_VALUE_{action.upper()}", "")
            if not action_value:
                raise TMSContractMissing(f"Configure TMS_ACTION_VALUE_{action.upper()} from the documented TMS action schema")
            body[action_field] = action_value
        for field, value in outgoing_payload.items():
            destination_field = os.getenv(f"TMS_WRITE_FIELD_{field.upper()}", "")
            if not destination_field:
                raise TMSContractMissing(f"Configure TMS_WRITE_FIELD_{field.upper()} from the documented write schema")
            body[destination_field] = value
        idem_header = os.getenv("TMS_IDEMPOTENCY_HEADER", "")
        supports_idempotency = os.getenv("TMS_IDEMPOTENCY_SUPPORTED", "false").lower() in {"true", "1", "yes"}
        if not idem_header or not supports_idempotency:
            raise TMSContractMissing("Document TMS idempotency support and configure TMS_IDEMPOTENCY_HEADER before enabling writes")
        success_field = os.getenv(f"TMS_WRITE_SUCCESS_FIELD_{route_action.upper()}", "") or os.getenv("TMS_WRITE_SUCCESS_FIELD", "")
        success_value = os.getenv(f"TMS_WRITE_SUCCESS_VALUE_{route_action.upper()}", "") or os.getenv("TMS_WRITE_SUCCESS_VALUE", "")
        if not action_specific_route and (not success_field or not success_value):
            raise TMSContractMissing("Configure the documented TMS write acknowledgement field and value")
        headers = {idem_header: key}
        response = self.request("POST", path, json=body, headers=headers)
        if action_specific_route:
            acknowledgement = False
            if isinstance(response, dict):
                status = str(response.get("status", "")).upper()
                expected_statuses = {
                    "slot": "REATTEMPT_SCHEDULED", "address": None, "landmark": None,
                    "prepaid": "PREPAID_PENDING", "refusal": "RTO_CONFIRMED", "stop": None,
                }
                if route_action in {"address", "landmark"}:
                    echoed = response.get("address")
                    acknowledgement = isinstance(echoed, dict) and all(
                        str(echoed.get(field, "")) == str(value) for field, value in outgoing_payload.items()
                    )
                elif route_action == "prepaid":
                    link = response.get("payment_link")
                    acknowledgement = status == expected_statuses[route_action] and isinstance(link, str) and urlparse(link).scheme == "https"
                elif route_action == "stop":
                    acknowledgement = response.get("opted_out") is True
                else:
                    expected_next_attempt = response.get("next_attempt") if route_action == "slot" and isinstance(response, dict) else None
                    acknowledgement = status == expected_statuses.get(route_action)
                    if route_action == "slot":
                        acknowledgement = acknowledgement and isinstance(expected_next_attempt, dict) and all(
                            str(expected_next_attempt.get(field, "")) == str(outgoing_payload.get(field, ""))
                            for field in ("date", "slot")
                        )
        else:
            acknowledgement = response.get(success_field) if isinstance(response, dict) else None
            acknowledgement = str(acknowledgement).lower() == success_value.lower()
        if not acknowledgement:
            raise RuntimeError("TMS did not acknowledge the write using its documented success value")
        return response

    def check_pincode(self, pincode: str) -> bool | None:
        template = os.getenv("TMS_PINCODE_PATH_TEMPLATE", "")
        if not template:
            return None
        payload = self.request("GET", template.format(pincode=quote(pincode, safe="")))
        field = os.getenv("TMS_SERVICEABILITY_FIELD", "")
        result = payload.get(field) if isinstance(payload, dict) else None
        return result if isinstance(result, bool) else None


def row_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["opted_out"] = bool(result["opted_out"])
    result["human_takeover"] = bool(result["human_takeover"])
    return result


def safe_awb(awb: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "", awb)[:32]


def mask_pii(text: str) -> str:
    text = re.sub(r"(?<!\d)\+?\d[\d ()-]{5,}\d(?!\d)", "[PHONE]", text)
    text = re.sub(r"(?<!\d)\d{6}(?!\d)", "[PINCODE]", text)
    text = re.sub(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", "[EMAIL]", text, flags=re.I)
    return text


_optout_key_cache: bytes | None = None


def customer_key(phone: str | None) -> str | None:
    """Return a stable keyed fingerprint without storing the underlying phone number."""
    global _optout_key_cache
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) < 10:
        return None
    if _optout_key_cache is None:
        configured = os.getenv("OPTOUT_HASH_KEY", "")
        if configured:
            _optout_key_cache = configured.encode("utf-8")
        else:
            key_path = DB_PATH.with_suffix(".optout-key")
            try:
                _optout_key_cache = key_path.read_bytes()
            except FileNotFoundError:
                _optout_key_cache = secrets.token_bytes(32)
                key_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with key_path.open("xb") as target:
                        target.write(_optout_key_cache)
                except FileExistsError:
                    _optout_key_cache = key_path.read_bytes()
    return hmac.new(_optout_key_cache, digits.encode("ascii"), hashlib.sha256).hexdigest()


def visible_timeline_details(kind: str, details: dict[str, Any]) -> dict[str, Any]:
    sensitive = {"address", "pincode", "slot", "landmark", "text"}
    if kind in {"customer_message", "operator_message", "agent_message", "address", "slot", "landmark"}:
        return {key: value for key, value in details.items() if key not in sensitive}
    return details


GLOBAL_LANGUAGES = {"english", "hinglish", "hindi", "tamil"}
GLOBAL_ACTIONS = {"slot", "address", "landmark", "prepaid", "refusal"}
DEFAULT_BRAND_ACTIONS = ["slot", "address", "landmark", "prepaid", "refusal"]
PROHIBITED_PROMISES = (
    re.compile(r"\b(?:i|we)\s+(?:will|can|guarantee|promise)\b.{0,60}\b(?:refund|discount|free delivery|free shipping)\b", re.I),
    re.compile(r"\b(?:refund|discount|free delivery|free shipping)\b.{0,40}\b(?:guaranteed|approved|issued|will be|is promised)\b", re.I),
)


def has_prohibited_promise(text: str) -> bool:
    return any(pattern.search(text) for pattern in PROHIBITED_PROMISES)


def get_brand_config(db: sqlite3.Connection, brand: str | None) -> dict[str, Any]:
    row = db.execute("SELECT * FROM brand_configs WHERE brand=?", (brand or "",)).fetchone() if brand else None
    if not row:
        return {"tone": "friendly", "allowed_languages": sorted(GLOBAL_LANGUAGES), "allowed_actions": DEFAULT_BRAND_ACTIONS}
    return {"tone": row["tone"], "allowed_languages": json.loads(row["allowed_languages"]), "allowed_actions": json.loads(row["allowed_actions"])}


def check_pincode_serviceability(pincode: str, api_key: str | None = None) -> bool | None:
    """Use only an explicitly configured real serviceability source; unknown is not serviceable."""
    catalog = os.getenv("PINCODE_SERVICEABILITY_FILE", "")
    if catalog and Path(catalog).is_file():
        with open(catalog, encoding="utf-8-sig", newline="") as source:
            for record in csv.DictReader(source):
                if str(record.get("pincode", "")).strip() == pincode:
                    value = str(record.get("serviceable", "")).strip().lower()
                    return value in {"true", "1", "yes", "serviceable"}
        return False
    api_key = api_key or os.getenv("TMS_API_KEY")
    if api_key or (TMS_MODE == "remote" and os.getenv("TMS_API_KEY")):
        try:
            resolved_key = api_key or os.getenv("TMS_API_KEY", "")
            return TMSClient(os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL), resolved_key).check_pincode(pincode)
        except Exception:
            return None
    return None


def localized(language: str, key: str, **values: str) -> str:
    tone = values.pop("tone", "friendly")
    templates = {
        "opening": {
            "english": "Hi {name}, this is Dellivery about your {reason} delivery. We can try again, correct the address, or mark that you don't want it. What would work for you? Reply STOP to opt out.",
            "hinglish": "Hi {name}, Dellivery se aapke order ke baare mein. Delivery mein issue aaya. Kya hum dobara delivery try karein, address correct karein, ya order nahi chahte? STOP likhkar opt out karein.",
            "hindi": "नमस्ते {name}, आपकी डिलीवरी में समस्या आई है। क्या हम दोबारा डिलीवरी की कोशिश करें, पता ठीक करें, या ऑर्डर नहीं चाहिए? STOP लिखकर संदेश बंद करें।",
            "tamil": "வணக்கம் {name}, உங்கள் டெலிவரியில் சிக்கல் ஏற்பட்டது. மீண்டும் டெலிவரி முயற்சிக்கவா, முகவரியைத் திருத்தவா, அல்லது வேண்டாம் எனக் குறிப்பிடவா? நிறுத்த STOP என அனுப்பவும்.",
        },
        "opening_custom": {
            "english": "Hi {name}, we’re following up about {reason}. Available options: {options}. Reply STOP to opt out.",
            "hinglish": "Hi {name}, {reason} ke baare mein follow up hai. Available options: {options}. STOP se opt out karein.",
            "hindi": "नमस्ते {name}, {reason} के बारे में संपर्क कर रहे हैं। उपलब्ध विकल्प: {options}। संदेश बंद करने के लिए STOP लिखें।",
            "tamil": "வணக்கம் {name}, {reason} குறித்து தொடர்புகொள்கிறோம். கிடைக்கும் விருப்பங்கள்: {options}. விலக STOP என அனுப்பவும்.",
        },
        "opening_unreachable": {
            "english": "Hi {name}, we could not reach you for your delivery. What day and time should we try again? Reply STOP to opt out.",
            "hinglish": "Hi {name}, delivery ke time aapse contact nahi ho paya. Kis din aur time dobara try karein? STOP likhkar opt out karein.",
            "hindi": "नमस्ते {name}, डिलीवरी के समय आपसे संपर्क नहीं हो पाया। किस दिन और समय फिर कोशिश करें? संदेश बंद करने के लिए STOP लिखें।",
            "tamil": "வணக்கம் {name}, டெலிவரி நேரத்தில் உங்களைத் தொடர்புகொள்ள முடியவில்லை. எந்த நாள், எந்த நேரத்தில் மீண்டும் முயற்சிக்கலாம்? விலக STOP என அனுப்பவும்.",
        },
        "opening_address": {
            "english": "Hi {name}, the delivery address needs more detail. Please send the complete corrected address, a landmark, and the six-digit pincode. Reply STOP to opt out.",
            "hinglish": "Hi {name}, delivery address mein details kam hain. Complete corrected address, landmark aur six-digit pincode bhejein. STOP se opt out karein.",
            "hindi": "नमस्ते {name}, डिलीवरी पते में जानकारी अधूरी है। कृपया पूरा सुधारा हुआ पता, लैंडमार्क और छह अंकों का पिनकोड भेजें। STOP लिखकर संदेश बंद करें।",
            "tamil": "வணக்கம் {name}, டெலிவரி முகவரியில் விவரங்கள் குறைவாக உள்ளன. முழு திருத்திய முகவரி, அடையாள இடம் மற்றும் ஆறு இலக்க அஞ்சல் குறியீட்டை அனுப்பவும். விலக STOP என அனுப்பவும்.",
        },
        "opening_refusal": {
            "english": "Hi {name}, we were told this delivery may not be wanted. Did you place this order, and would you like another attempt or no delivery? Reply STOP to opt out.",
            "hinglish": "Hi {name}, humein bataya gaya ki shayad aap order nahi chahte. Kya aapne order kiya tha, aur dobara delivery chahiye ya nahi? STOP se opt out karein.",
            "hindi": "नमस्ते {name}, हमें बताया गया कि शायद आपको यह ऑर्डर नहीं चाहिए। क्या आपने ऑर्डर किया था, और क्या दोबारा डिलीवरी चाहिए? STOP लिखकर संदेश बंद करें।",
            "tamil": "வணக்கம் {name}, இந்த டெலிவரி வேண்டாம் எனக் கூறப்பட்டது. இந்த ஆர்டரை நீங்கள் செய்தீர்களா? மீண்டும் டெலிவரி வேண்டுமா? விலக STOP என அனுப்பவும்.",
        },
        "clarify": {
            "english": "I can help with a new delivery slot, address correction, landmark, or cancellation. Which would you prefer?",
            "hinglish": "Main new delivery slot, address correction, landmark ya cancel karne mein help kar sakta hoon. Aap kya prefer karenge?",
            "hindi": "मैं नया डिलीवरी समय, पता सुधारने, लैंडमार्क जोड़ने या मना करने में मदद कर सकता हूँ। आप क्या चाहेंगे?",
            "tamil": "புதிய நேரம், முகவரி திருத்தம், அடையாள இடம் சேர்த்தல் அல்லது வேண்டாம் எனக் குறிப்பிட உதவலாம். எது வேண்டும்?",
        },
        "address_pin": {
            "english": "I can update the address. Please send the complete delivery address and its six-digit pincode.",
            "hinglish": "Address update ke liye complete delivery address aur six-digit pincode bhej dijiye.",
            "hindi": "पता अपडेट करने के लिए कृपया पूरा डिलीवरी पता और छह अंकों का पिनकोड भेजें।",
            "tamil": "முகவரியை மாற்ற முழு டெலிவரி முகவரி மற்றும் ஆறு இலக்க அஞ்சல் குறியீட்டை அனுப்பவும்.",
        },
        "address_landmark": {
            "english": "Thanks. Please also send a nearby landmark so the courier can locate the address.",
            "hinglish": "Thanks. Courier ko address dhoondhne ke liye paas ka landmark bhi bhej dijiye.",
            "hindi": "धन्यवाद। कृपया कूरियर को पता ढूँढ़ने में मदद के लिए पास का लैंडमार्क भी भेजें।",
            "tamil": "நன்றி. முகவரியைக் கண்டறிய அருகிலுள்ள அடையாள இடத்தையும் அனுப்பவும்.",
        },
        "reminder": {
            "english": "Just checking in about your delivery. Reply with a new slot, corrected address, landmark, or let us know if you don’t want it. Reply STOP to opt out.",
            "hinglish": "Delivery ke liye bas follow up kar raha hoon. New slot, corrected address, landmark ya cancel batayein. STOP se opt out karein.",
            "hindi": "आपकी डिलीवरी के बारे में एक बार फिर पूछ रहे हैं। नया समय, सुधारा पता, लैंडमार्क या मना करने का जवाब दें। STOP लिखकर संदेश बंद करें।",
            "tamil": "உங்கள் டெலிவரி குறித்து ஒருமுறை நினைவூட்டுகிறோம். புதிய நேரம், திருத்திய முகவரி, அடையாள இடம் அல்லது வேண்டாம் என பதிலளிக்கவும். நிறுத்த STOP என அனுப்பவும்.",
        },
        "slot": {
            "english": "Thanks. I’ve recorded your request for a new delivery attempt ({value}). We’ll confirm the available slot before scheduling.",
            "hinglish": "Thanks. New delivery attempt ({value}) request note kar li hai. Schedule karne se pehle available slot confirm hoga.",
            "hindi": "धन्यवाद। नए डिलीवरी प्रयास ({value}) का अनुरोध दर्ज किया है। शेड्यूल करने से पहले उपलब्ध समय की पुष्टि होगी।",
            "tamil": "நன்றி. புதிய டெலிவரி முயற்சி ({value}) கோரிக்கை பதிவு செய்யப்பட்டது. திட்டமிடும் முன் நேரம் உறுதிப்படுத்தப்படும்.",
        },
        "slot_details": {
            "english": "Please choose a delivery date from today through the next 3 days (not Sunday) and a morning, afternoon, or evening slot.",
            "hinglish": "Aaj se agle 3 din ke beech (Sunday nahi) date aur morning, afternoon ya evening slot batayein.",
            "hindi": "आज से अगले 3 दिनों के भीतर (रविवार छोड़कर) तारीख और सुबह, दोपहर या शाम का समय चुनें।",
            "tamil": "இன்று முதல் அடுத்த 3 நாட்களுக்குள் (ஞாயிறு தவிர) தேதியையும் காலை, மதியம் அல்லது மாலை நேரத்தையும் தேர்ந்தெடுக்கவும்.",
        },
        "address": {
            "english": "Thanks. I’ve recorded the corrected address and pincode. We’ll verify serviceability before updating the delivery.",
            "hinglish": "Thanks. Corrected address aur pincode note kiya hai. Delivery update se pehle serviceability verify hogi.",
            "hindi": "धन्यवाद। सुधारा हुआ पता और पिनकोड दर्ज किया है। डिलीवरी अपडेट से पहले सेवा उपलब्धता जाँची जाएगी।",
            "tamil": "நன்றி. திருத்தப்பட்ட முகவரி மற்றும் அஞ்சல் குறியீடு பதிவு செய்யப்பட்டது. டெலிவரி மாற்றத்திற்கு முன் சேவை கிடைப்பது சரிபார்க்கப்படும்.",
        },
        "landmark": {
            "english": "Thanks. I’ve added the landmark to your delivery notes for the next attempt.",
            "hinglish": "Thanks. Next attempt ke delivery notes mein landmark add kar diya hai.",
            "hindi": "धन्यवाद। अगले प्रयास के लिए डिलीवरी नोट्स में लैंडमार्क जोड़ दिया है।",
            "tamil": "நன்றி. அடுத்த முயற்சிக்கான டெலிவரி குறிப்பில் அடையாள இடம் சேர்க்கப்பட்டது.",
        },
        "prepaid": {
            "english": "Your prepaid switch is ready. Pay securely here: {value}. Never share card or UPI PIN details in this chat.",
            "hinglish": "Prepaid switch ready hai. Yahan safely pay karein: {value}. Card ya UPI PIN chat mein share na karein.",
            "hindi": "प्रीपेड भुगतान तैयार है। यहाँ सुरक्षित रूप से भुगतान करें: {value}। कार्ड या UPI PIN चैट में साझा न करें।",
            "tamil": "முன்பணம் செலுத்தத் தயார். இங்கே பாதுகாப்பாகச் செலுத்தவும்: {value}. அட்டை அல்லது UPI PIN விவரங்களைப் பகிர வேண்டாம்.",
        },
        "refusal": {
            "english": "Understood. I’ve recorded that you don’t want this delivery and will notify the delivery team. Thank you for letting us know.",
            "hinglish": "Samajh gaya. Aap delivery nahi chahte—yeh delivery team ko note kar diya hai. Batane ke liye thanks.",
            "hindi": "समझ गया। आपने डिलीवरी लेने से मना किया है; इसकी सूचना टीम को दे दी है। बताने के लिए धन्यवाद।",
            "tamil": "புரிந்தது. இந்த டெலிவரி வேண்டாம் எனக் குழுவிற்கு தெரிவித்துள்ளோம். தெரிவித்ததற்கு நன்றி.",
        },
        "abuse": {
            "english": "I’m here to help, but I’ll pause this chat now. Our delivery team can assist you. Take care.",
            "hinglish": "Main help ke liye hoon, par ab chat pause kar raha hoon. Delivery team aapki help karegi. Dhanyavaad.",
            "hindi": "मैं मदद के लिए हूँ, लेकिन अभी यह चैट रोक रहा हूँ। हमारी टीम आपकी सहायता करेगी। धन्यवाद।",
            "tamil": "உதவ தயாராக இருக்கிறேன்; இப்போது உரையாடலை நிறுத்துகிறேன். எங்கள் குழு உதவும். நன்றி.",
        },
        "no_promise": {
            "english": "I can’t offer refunds, discounts, or free delivery. I can help with a delivery time, address correction, or return request.",
            "hinglish": "Main refund, discount ya free delivery promise nahi kar sakta. Delivery time, address correction ya return request mein help kar sakta hoon.",
            "hindi": "मैं रिफंड, छूट या मुफ्त डिलीवरी का वादा नहीं कर सकता। मैं डिलीवरी समय, पता सुधार या वापसी अनुरोध में मदद कर सकता हूँ।",
            "tamil": "பணத்திருப்பம், தள்ளுபடி அல்லது இலவச டெலிவரியை வாக்குறுதி அளிக்க முடியாது. நேரம், முகவரி திருத்தம் அல்லது திருப்பி அனுப்ப உதவலாம்.",
        },
        "stop": {
            "english": "You’re opted out and won’t receive further automated messages about this shipment. Goodbye.",
            "hinglish": "Aap opt out ho gaye hain; is shipment par aur automated messages nahi aayenge. Alvida.",
            "hindi": "आपने संदेश बंद कर दिए हैं। इस शिपमेंट के बारे में अब स्वचालित संदेश नहीं आएँगे।",
            "tamil": "நீங்கள் விலகியுள்ளீர்கள். இந்த அனுப்புதல் குறித்து தானியங்கி செய்திகள் இனி வராது.",
        },
        "action_pending": {
            "english": "I’ve recorded your request, but the delivery system has not confirmed the change. A delivery specialist will review it. Reply STOP to opt out.",
            "hinglish": "Aapki request note ki hai, lekin delivery system se abhi confirmation nahi mila. Delivery specialist ise review karega. STOP se opt out karein.",
            "hindi": "आपका अनुरोध दर्ज है, लेकिन डिलीवरी सिस्टम ने अभी बदलाव की पुष्टि नहीं की है। डिलीवरी विशेषज्ञ इसकी समीक्षा करेंगे। संदेश बंद करने के लिए STOP लिखें।",
            "tamil": "உங்கள் கோரிக்கை பதிவு செய்யப்பட்டது; டெலிவரி அமைப்பு இன்னும் மாற்றத்தை உறுதிப்படுத்தவில்லை. டெலிவரி நிபுணர் இதை ஆய்வு செய்வார். விலக STOP என அனுப்பவும்.",
        },
        "llm_pending": {
            "english": "I’m unable to safely understand this message right now. I’ve asked a delivery specialist to review it.",
            "hinglish": "Is message ko abhi safely samajh nahi paya. Delivery specialist review karega.",
            "hindi": "अभी इस संदेश को सुरक्षित रूप से समझना संभव नहीं हुआ। डिलीवरी विशेषज्ञ इसकी समीक्षा करेंगे।",
            "tamil": "இந்த செய்தியை இப்போது பாதுகாப்பாகப் புரிந்துகொள்ள முடியவில்லை. டெலிவரி நிபுணர் ஆய்வு செய்வார்.",
        },
        "confirm": {
            "english": "Please confirm: {action}. Reply YES to proceed or NO to change your request. Reply STOP to opt out.",
            "hinglish": "Confirm karein: {action}. Aage badhne ke liye YES, badalne ke liye NO reply karein. STOP se opt out karein.",
            "hindi": "कृपया पुष्टि करें: {action}। आगे बढ़ने के लिए YES, बदलने के लिए NO लिखें। संदेश बंद करने के लिए STOP लिखें।",
            "tamil": "உறுதிப்படுத்தவும்: {action}. தொடர YES, மாற்ற NO என பதிலளிக்கவும். விலக STOP என அனுப்பவும்.",
        },
        "pincode_unknown": {
            "english": "I could not verify serviceability for that pincode, so I have not changed the delivery. A delivery specialist will check it.",
            "hinglish": "Is pincode ki serviceability verify nahi ho saki, isliye delivery change nahi ki. Delivery specialist check karega.",
            "hindi": "इस पिनकोड की सेवा उपलब्धता सत्यापित नहीं हो सकी, इसलिए डिलीवरी नहीं बदली गई। विशेषज्ञ इसकी जाँच करेंगे।",
            "tamil": "இந்த அஞ்சல் குறியீட்டிற்கான சேவை கிடைப்பைச் சரிபார்க்க முடியவில்லை; டெலிவரி மாற்றப்படவில்லை. நிபுணர் சரிபார்ப்பார்.",
        },
        "pincode_unserviceable": {
            "english": "That pincode is not serviceable for this shipment. Please send a different delivery pincode or contact the delivery team.",
            "hinglish": "Yeh pincode is shipment ke liye serviceable nahi hai. Doosra delivery pincode bhejein ya delivery team se baat karein.",
            "hindi": "इस शिपमेंट के लिए यह पिनकोड सेवा योग्य नहीं है। कृपया दूसरा डिलीवरी पिनकोड भेजें या टीम से संपर्क करें।",
            "tamil": "இந்த அனுப்புதலுக்கு அந்த அஞ்சல் குறியீட்டில் சேவை இல்லை. வேறு குறியீட்டை அனுப்பவும் அல்லது டெலிவரி குழுவைத் தொடர்புகொள்ளவும்.",
        },
        "action_not_allowed": {
            "english": "That option is not available for this brand. I have asked the delivery team to review your request.",
            "hinglish": "Yeh option is brand ke liye available nahi hai. Delivery team se request review karne ko kaha hai.",
            "hindi": "यह विकल्प इस ब्रांड के लिए उपलब्ध नहीं है। मैंने टीम से आपके अनुरोध की समीक्षा करने को कहा है।",
            "tamil": "இந்த பிராண்டிற்கு அந்த விருப்பம் இல்லை. உங்கள் கோரிக்கையை ஆய்வு செய்ய டெலிவரி குழுவிடம் தெரிவித்துள்ளேன்.",
        },
    }
    language = language if language in templates[key] else "english"
    message = templates[key][language].format(**values)
    if tone == "formal" and key not in {"stop", "abuse"}:
        suffix = {"english": "Thank you for your cooperation.", "hinglish": "Aapke sahyog ke liye dhanyavaad.",
                  "hindi": "आपके सहयोग के लिए धन्यवाद।", "tamil": "உங்கள் ஒத்துழைப்புக்கு நன்றி."}
        message = f"{message} {suffix[language]}"
    if tone == "concise" and key == "clarify":
        concise = {"english": "Choose a slot, address update, landmark, or decline.",
                   "hinglish": "Slot, address, landmark ya decline choose karein.",
                   "hindi": "समय, पता, लैंडमार्क या मना करने का विकल्प चुनें।",
                   "tamil": "நேரம், முகவரி, அடையாள இடம் அல்லது மறுப்பு என்பதைத் தேர்ந்தெடுக்கவும்."}
        message = concise[language]
    return message


def workflow_for_reason(reason: str) -> str:
    value = reason.lower()
    if any(term in value for term in ("unreach", "no answer", "not contact", "फोन नहीं", "தொடர்பு கொள்ள முடியவில்லை")):
        return "unreachable"
    if any(term in value for term in ("address", "pincode", "pin code", "incomplete address", "wrong address", "पता", "முகவரி")):
        return "address"
    if any(term in value for term in ("refus", "not ordered", "not-order", "cancel", "declin", "मना", "வேண்டாம்")):
        return "refusal"
    return "general"


def confirmation_action_name(language: str, action: str) -> str:
    labels = {
        "english": {"slot": "a new delivery time", "address": "the corrected address", "landmark": "the added landmark", "prepaid": "switching to prepaid", "refusal": "declining this delivery"},
        "hinglish": {"slot": "naya delivery time", "address": "corrected address", "landmark": "landmark add karna", "prepaid": "prepaid switch", "refusal": "delivery decline karna"},
        "hindi": {"slot": "नया डिलीवरी समय", "address": "सुधारा हुआ पता", "landmark": "लैंडमार्क जोड़ना", "prepaid": "प्रीपेड में बदलना", "refusal": "डिलीवरी मना करना"},
        "tamil": {"slot": "புதிய டெலிவரி நேரம்", "address": "திருத்திய முகவரி", "landmark": "அடையாள இடம் சேர்த்தல்", "prepaid": "முன்பணம் மாற்றம்", "refusal": "டெலிவரியை மறுத்தல்"},
    }
    language = language if language in labels else "english"
    return labels[language][action]


def yes_no(text: str) -> str | None:
    normalized = text.strip().lower().strip(".!?,।")
    affirmative = {"yes", "y", "yeah", "confirm", "ok", "okay", "haan", "han", "ha", "हाँ", "हां", "जी हाँ", "ஆம்", "ஆமாம்", "சரி"}
    negative = {"no", "n", "nope", "nahi", "nahin", "नहीं", "जी नहीं", "வேண்டாம்", "இல்லை"}
    if normalized in affirmative:
        return "yes"
    if normalized in negative:
        return "no"
    return None


def validated_delivery_slot(payload: dict[str, Any]) -> bool:
    try:
        delivery_date = datetime.strptime(str(payload.get("date", "")), "%Y-%m-%d").date()
    except ValueError:
        return False
    today = datetime.now(IST).date()
    return 0 <= (delivery_date - today).days <= 3 and delivery_date.weekday() != 6 and payload.get("slot") in {"morning", "afternoon", "evening"}


def mask_llm_text(text: str, customer_name: str | None = None) -> str:
    """Redact personal/location details before any text is sent to the model provider."""
    if customer_name:
        text = re.sub(re.escape(customer_name), "[CUSTOMER]", text, flags=re.I)
    text = mask_pii(text)
    text = re.sub(r"\b(?:my name is|name is|i am|this is)\s+[\w'-]+", "[NAME]", text, flags=re.I)
    if contains_term(text.lower(), ["address", "flat", "street", "road", "lane", "house", "apartment", "pincode", "pin code", "पता", "முகவரி"]) or "[PINCODE]" in text:
        return "[ADDRESS OR LOCATION DETAILS WITHHELD]"
    return text[:1000]


class LLMUnavailable(RuntimeError):
    pass


def llm_interpret(db: sqlite3.Connection, conversation: sqlite3.Row, shipment: sqlite3.Row,
                  text: str, config: dict[str, Any]) -> tuple[str, str, dict[str, int | float | None]]:
    if not LLM_API_KEY:
        raise LLMUnavailable("LLM_API_KEY is not configured")
    prior = db.execute("SELECT sender,text FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 8",
                       (conversation["id"],)).fetchall()
    context = [{"role": "user" if message["sender"] == "customer" else "assistant",
                "content": mask_llm_text(message["text"], shipment["customer"])} for message in reversed(prior)]
    allowed = [action for action in config["allowed_actions"] if action in GLOBAL_ACTIONS]
    system = (
        "Classify the last customer message in a failed-delivery conversation. You do not execute actions. "
        "Return only a JSON object with action (one allowed action or clarify), language (english, hindi, hinglish, tamil), "
        "confidence (0..1). Detect irrelevant text as clarify. Never invent delivery data. "
        "Never offer or imply refunds, discounts, free delivery, or payment collection. "
        f"Allowed actions: {', '.join(allowed)}. Current supported conversation language: {shipment['language']}."
    )
    messages = [{"role": "system", "content": system}, *context,
                {"role": "user", "content": mask_llm_text(text, shipment["customer"])}]
    try:
        response = httpx.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {LLM_API_KEY}", "Content-Type": "application/json"},
            json={"model": LLM_MODEL, "messages": messages, "temperature": 0,
                  "response_format": {"type": "json_object"}},
            timeout=httpx.Timeout(20.0, connect=5.0),
        )
        response.raise_for_status()
        result = response.json()
        content = result["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        action = str(parsed.get("action", "clarify")).lower().strip().replace("-", "_").replace(" ", "_")
        action_aliases = {
            "reschedule": "slot", "reschedule_order": "slot", "change_delivery": "slot",
            "re_attempt": "slot", "reattempt": "slot", "schedule_delivery": "slot",
            "address_update": "address", "correct_address": "address", "change_address": "address",
            "cancel": "refusal", "cancel_order": "refusal", "rto": "refusal", "return_order": "refusal",
            "pre_payment": "prepaid", "online_payment": "prepaid", "pay_online": "prepaid",
            "stop_messages": "stop", "unsubscribe": "stop",
        }
        action = action_aliases.get(action, action)
        language = str(parsed.get("language", shipment["language"])).lower().strip()
        language_aliases = {"en": "english", "hi": "hindi", "hing": "hinglish", "ta": "tamil", "tam": "tamil"}
        language = language_aliases.get(language, language)
        confidence = float(parsed.get("confidence", 0))
        usage = result.get("usage", {})
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
    except (httpx.HTTPError, KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise LLMUnavailable(f"LLM request or response invalid ({type(exc).__name__})") from exc
    if action not in allowed or action not in GLOBAL_ACTIONS or confidence < float(os.getenv("LLM_MIN_CONFIDENCE", "0.75")):
        action = "clarify"
    if language not in config["allowed_languages"] or language not in GLOBAL_LANGUAGES:
        language = shipment["language"] if shipment["language"] in config["allowed_languages"] else "english"
    input_rate = os.getenv("LLM_INPUT_USD_PER_1M")
    output_rate = os.getenv("LLM_OUTPUT_USD_PER_1M")
    usd_to_inr = os.getenv("USD_TO_INR")
    cost_inr = None
    if input_rate is not None and output_rate is not None and usd_to_inr is not None:
        cost_inr = (prompt_tokens * float(input_rate) + completion_tokens * float(output_rate)) / 1_000_000 * float(usd_to_inr)
    db.execute("INSERT INTO llm_usage(conversation_id,model,prompt_tokens,completion_tokens,cost_inr,created_at) VALUES(?,?,?,?,?,?)",
               (conversation["id"], LLM_MODEL, prompt_tokens, completion_tokens, cost_inr, now()))
    return action, language, {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "cost_inr": cost_inr}


def shipment_or_404(db: sqlite3.Connection, awb: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM shipments WHERE awb=?", (safe_awb(awb),)).fetchone()
    if row is None:
        raise HTTPException(404, "Shipment not found")
    return row


def record_intervention(db: sqlite3.Connection, awb: str, reason: str) -> int:
    existing = db.execute(
        "SELECT id FROM intervention_cases WHERE awb=? AND reason=? AND status IN ('open','claimed') ORDER BY id DESC LIMIT 1",
        (awb, reason),
    ).fetchone()
    if existing:
        return int(existing["id"])
    cursor = db.execute(
        "INSERT INTO intervention_cases(awb,reason,status,created_at,updated_at) VALUES(?,?,'open',?,?)",
        (awb, reason, now(), now()),
    )
    db.execute("UPDATE shipments SET status=CASE WHEN status IN ('tms_action_failed','action_pending_tms') THEN status ELSE 'pending_human' END,updated_at=? WHERE awb=?",
               (now(), awb))
    timeline(db, awb, "intervention_opened", "Case requires human intervention", {"reason": reason})
    return int(cursor.lastrowid)


def start_conversation(awb: str) -> tuple[str, list[dict[str, str]]]:
    with _db_lock, connect() as db:
        shipment = shipment_or_404(db, awb)
        prior_optout = shipment["customer_key"] and db.execute("SELECT 1 FROM customer_optouts WHERE customer_key=?", (shipment["customer_key"],)).fetchone()
        if shipment["opted_out"] or prior_optout:
            if prior_optout and not shipment["opted_out"]:
                db.execute("UPDATE shipments SET opted_out=1,status='opted_out' WHERE customer_key=?", (shipment["customer_key"],))
            raise HTTPException(409, "Customer has opted out")
        if shipment["conversation_id"]:
            cid = shipment["conversation_id"]
            messages = db.execute("SELECT sender,text FROM messages WHERE conversation_id=? ORDER BY id", (cid,)).fetchall()
            return cid, [{"text": row["text"]} for row in messages if row["sender"] == "agent"]
        config = get_brand_config(db, shipment["brand"])
        allowed_languages = config["allowed_languages"]
        if not allowed_languages:
            record_intervention(db, shipment["awb"], "Brand has no supported conversation language")
            raise HTTPException(409, "Brand has no supported conversation language")
        language = shipment["language"] if shipment["language"] in allowed_languages else ("english" if "english" in allowed_languages else allowed_languages[0])
        allowed_actions = [action for action in config["allowed_actions"] if action in GLOBAL_ACTIONS]
        if not allowed_actions:
            record_intervention(db, shipment["awb"], "Brand has no automated rescue actions enabled")
            raise HTTPException(409, "Brand has no automated rescue actions enabled")
        cid = str(uuid.uuid4())
        db.execute("INSERT INTO conversations(id,awb,status,started_at) VALUES(?,?,?,?)", (cid, shipment["awb"], "open", now()))
        if language != shipment["language"]:
            db.execute("UPDATE shipments SET language=? WHERE awb=?", (language, shipment["awb"]))
        workflow = workflow_for_reason(shipment["reason"])
        reason_text = {
            "english": {"unreachable": "we could not reach you for this delivery", "address": "the delivery address needs correction", "refusal": "your delivery preference", "general": "your delivery"},
            "hinglish": {"unreachable": "delivery ke waqt contact nahi ho paya", "address": "delivery address correction", "refusal": "aapki delivery preference", "general": "aapki delivery"},
            "hindi": {"unreachable": "डिलीवरी के समय आपसे संपर्क नहीं हो पाया", "address": "डिलीवरी पते में सुधार", "refusal": "आपकी डिलीवरी की इच्छा", "general": "आपकी डिलीवरी"},
            "tamil": {"unreachable": "டெலிவரி நேரத்தில் உங்களைத் தொடர்புகொள்ள முடியவில்லை", "address": "டெலிவரி முகவரி திருத்தம்", "refusal": "உங்கள் டெலிவரி விருப்பம்", "general": "உங்கள் டெலிவரி"},
        }[language][workflow]
        options = ", ".join(confirmation_action_name(language, action) for action in allowed_actions)
        opening = localized("english" if language not in GLOBAL_LANGUAGES else language, "opening_custom",
                            name=shipment["customer"].split()[0], reason=reason_text, options=options, tone=config["tone"])
        db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)", (cid, "agent", opening, now()))
        db.execute("UPDATE shipments SET conversation_id=?,status='contacted',updated_at=? WHERE awb=?", (cid, now(), shipment["awb"]))
        timeline(db, shipment["awb"], "conversation_started", "Customer rescue conversation started")
        timeline(db, shipment["awb"], "agent_message", "Automated opening message sent")
        return cid, [{"text": opening}]


def apply_outcome(db: sqlite3.Connection, shipment: sqlite3.Row, action: str, payload: dict[str, str], tms_api_key: str | None = None) -> bool:
    awb = shipment["awb"]
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    key = hashlib.sha256(f"{awb}:{action}:{canonical}".encode()).hexdigest()
    existing = db.execute("SELECT status FROM write_ledger WHERE idempotency_key=?", (key,)).fetchone()
    if existing:
        return existing["status"] == "confirmed_remote"
    db.execute("INSERT INTO write_ledger VALUES(?,?,?,?,?,?)", (key, awb, action, canonical, "pending", now()))
    if TMS_MODE != "remote" and not tms_api_key:
        db.execute("UPDATE write_ledger SET status='local_pending' WHERE idempotency_key=?", (key,))
        if action != "stop":
            db.execute("UPDATE shipments SET status='action_pending_tms',updated_at=? WHERE awb=?", (now(), awb))
            timeline(db, awb, "action_pending", "Request captured locally; no TMS write was attempted", {"action": action})
            record_intervention(db, awb, "TMS write-back is not configured")
        return False
    api_key = tms_api_key or os.getenv("TMS_API_KEY", "")
    try:
        if not api_key:
            raise TMSContractMissing("TMS API key is not configured")
        client = TMSClient(os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL), api_key)
        response = client.write_outcome(awb, action, payload, key)
    except Exception as exc:
        # Do not log response bodies, customer details, or credentials. An uncertain POST is not retried.
        failure_reason = f"TMS write-back failed ({type(exc).__name__})"
        db.execute("UPDATE write_ledger SET status='ambiguous' WHERE idempotency_key=?", (key,))
        if action != "stop":
            db.execute("UPDATE shipments SET status='tms_action_failed',updated_at=? WHERE awb=?", (now(), awb))
        timeline(db, awb, "tms_failure", failure_reason)
        record_intervention(db, awb, failure_reason)
        return False
    db.execute("UPDATE write_ledger SET status='confirmed_remote' WHERE idempotency_key=?", (key,))
    if action == "slot":
        status, label = "reattempt_scheduled", "Re-attempt requested; availability confirmation pending"
    elif action == "address":
        status, label = "address_update_pending", "Address correction captured; serviceability verification pending"
    elif action == "landmark":
        status, label = "reattempt_scheduled", "Landmark captured for the next delivery attempt"
    elif action == "prepaid":
        status, label = "prepaid_requested", "Prepaid switch requested; secure payment handled by brand"
    elif action == "stop":
        status, label = "opted_out", "Customer opt-out recorded in TMS"
    else:
        status, label = "rto_confirmed", "Customer declined delivery; RTO confirmation requested"
    payment_link = response.get("payment_link") if action == "prepaid" and isinstance(response, dict) else None
    db.execute("UPDATE shipments SET status=?,payment_link=COALESCE(?,payment_link),updated_at=? WHERE awb=?", (status, payment_link, now(), awb))
    timeline(db, awb, action, label, {"action": action, **payload, "idempotency_key": key})
    return True


def process_message(conversation_id: str, text: str, tms_api_key: str | None = None) -> list[dict[str, str]]:
    with _db_lock, connect() as db:
        conversation = db.execute("SELECT * FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if conversation is None:
            raise HTTPException(404, "Conversation not found")
        if conversation["status"] in {"closed", "resolved"}:
            raise HTTPException(409, "Conversation is closed")
        shipment = shipment_or_404(db, conversation["awb"])
        if shipment["opted_out"]:
            return []
        stop_action, _ = classify(text)
        is_stop = stop_action == "stop"
        if shipment["human_takeover"] and not is_stop:
            raise HTTPException(409, "Conversation is with a human operator")
        active_case = db.execute("SELECT 1 FROM intervention_cases WHERE awb=? AND status IN ('open','claimed') LIMIT 1", (shipment["awb"],)).fetchone()
        if active_case and not is_stop:
            raise HTTPException(409, "Conversation is paused for human intervention")
        db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)", (conversation_id, "customer", text.strip(), now()))
        db.execute("UPDATE conversations SET last_customer_at=? WHERE id=?", (now(), conversation_id))
        timeline(db, shipment["awb"], "customer_message", "Customer replied", {"text": mask_pii(text.strip())})
        config = get_brand_config(db, shipment["brand"])
        language = shipment["language"] if shipment["language"] in config["allowed_languages"] else "english"
        tone = config["tone"]
        pending_action = conversation["pending_action"]
        pending_payload = json.loads(conversation["pending_payload"] or "{}") if pending_action else {}
        action, payload = classify(text)
        previous_context = json.loads(conversation["context"] or "{}")
        llm_error = False
        if action == "clarify" and LLM_API_KEY and not pending_action and yes_no(text) is None:
            try:
                action, detected_language, _ = llm_interpret(db, conversation, shipment, text, config)
                language = detected_language
                if language != shipment["language"]:
                    db.execute("UPDATE shipments SET language=? WHERE awb=?", (language, shipment["awb"]))
                if action == "slot":
                    payload = {"slot": text.strip()}
                elif action == "landmark":
                    payload = {"landmark": text.strip()}
                elif action == "address":
                    pin = re.search(r"\b\d{6}\b", text)
                    payload = {"address": text.strip(), "pincode": pin.group(0)} if pin else {}
            except LLMUnavailable:
                llm_error = True
                record_intervention(db, shipment["awb"], "Configured LLM unavailable or invalid response")
                db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))

        if action == "stop":
            if shipment["customer_key"]:
                db.execute("INSERT OR IGNORE INTO customer_optouts(customer_key,created_at) VALUES(?,?)", (shipment["customer_key"], now()))
                db.execute("UPDATE shipments SET opted_out=1,status='opted_out',human_takeover=0,updated_at=? WHERE customer_key=?", (now(), shipment["customer_key"]))
            else:
                db.execute("UPDATE shipments SET opted_out=1,status='opted_out',human_takeover=0,updated_at=? WHERE awb=?", (now(), shipment["awb"]))
            db.execute("UPDATE conversations SET status='closed',resolved_at=? WHERE id=?", (now(), conversation_id))
            db.execute("UPDATE intervention_cases SET status='closed',resolution_note='Customer opted out',updated_at=?,closed_at=? WHERE awb=? AND status IN ('open','claimed')",
                       (now(), now(), shipment["awb"]))
            timeline(db, shipment["awb"], "opt_out", "Customer opted out of automated messages")
            if TMS_MODE == "remote" or tms_api_key:
                apply_outcome(db, shipment, "stop", {}, tms_api_key)
            reply = localized(language, "stop", tone=tone)
        elif action == "abuse":
            db.execute("UPDATE conversations SET status='closed',resolved_at=? WHERE id=?", (now(), conversation_id))
            timeline(db, shipment["awb"], "closed", "Conversation closed after abusive message")
            reply = localized(language, "abuse", tone=tone)
        elif action == "no_promise":
            reply = localized(language, "no_promise", tone=tone)
        elif llm_error:
            reply = localized(language, "llm_pending", tone=tone)
        elif pending_action:
            answer = yes_no(text)
            if answer == "yes":
                action = pending_action
                payload = pending_payload
                db.execute("UPDATE conversations SET pending_action=NULL,pending_payload=NULL,context=? WHERE id=?",
                           (json.dumps({**previous_context, "confirmed_action": action}, ensure_ascii=False), conversation_id))
                if apply_outcome(db, shipment, action, payload, tms_api_key):
                    db.execute("UPDATE conversations SET status='resolved',resolved_at=? WHERE id=?", (now(), conversation_id))
                    if action == "prepaid":
                        payment_link = db.execute("SELECT payment_link FROM shipments WHERE awb=?", (shipment["awb"],)).fetchone()[0]
                        reply = localized(language, action, value=payment_link or "the secure payment link from your brand", tone=tone)
                    else:
                        reply = localized(language, action, value=payload.get("slot", "requested time"), tone=tone)
                else:
                    db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))
                    reply = localized(language, "action_pending", tone=tone)
            elif answer == "no":
                db.execute("UPDATE conversations SET pending_action=NULL,pending_payload=NULL,context=? WHERE id=?",
                           (json.dumps({**previous_context, "last_action_cancelled": pending_action}, ensure_ascii=False), conversation_id))
                reply = localized(language, "clarify", tone=tone)
            else:
                reply = localized(language, "confirm", action=confirmation_action_name(language, pending_action), tone=tone)
                turns = db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND sender='customer'", (conversation_id,)).fetchone()[0]
                if turns >= 4:
                    record_intervention(db, shipment["awb"], "Unable to confirm customer action")
        elif action in GLOBAL_ACTIONS:
            if action not in config["allowed_actions"]:
                record_intervention(db, shipment["awb"], f"Customer requested brand-disabled action: {action}")
                db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))
                reply = localized(language, "action_not_allowed", tone=tone)
            elif action == "prepaid" and shipment["prepaid_available"] != 1:
                reason = "Prepaid conversion availability is not confirmed" if shipment["prepaid_available"] is None else "Prepaid conversion is unavailable for this shipment"
                record_intervention(db, shipment["awb"], reason)
                db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))
                reply = localized(language, "action_not_allowed", tone=tone)
            elif action == "prepaid":
                payload = {"mode": "prepaid"}
                db.execute("UPDATE conversations SET pending_action=?,pending_payload=?,context=? WHERE id=?",
                           (action, json.dumps(payload), json.dumps({**previous_context, "workflow": "prepaid"}, ensure_ascii=False), conversation_id))
                reply = localized(language, "confirm", action=confirmation_action_name(language, action), tone=tone)
            elif action == "address":
                address_line = payload.get("address", "").translate(str.maketrans("०१२३४५६७८९", "0123456789"))
                if not re.fullmatch(r"\d{6}", payload.get("pincode", "")) or not address_line.strip() or not re.search(r"\d+", address_line):
                    reply = localized(language, "address_pin", tone=tone)
                else:
                    serviceable = check_pincode_serviceability(payload["pincode"], tms_api_key)
                    if serviceable is None:
                        record_intervention(db, shipment["awb"], "Pincode serviceability could not be verified")
                        db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))
                        reply = localized(language, "pincode_unknown", tone=tone)
                    elif serviceable is False:
                        reply = localized(language, "pincode_unserviceable", tone=tone)
                    elif not payload.get("landmark", "").strip():
                        db.execute("UPDATE conversations SET context=? WHERE id=?",
                                   (json.dumps({**previous_context, "partial_address": payload}, ensure_ascii=False), conversation_id))
                        reply = localized(language, "address_landmark", tone=tone)
                    else:
                        address_payload = {"line1": payload["address"], "landmark": payload["landmark"], "city": shipment["city"], "pincode": payload["pincode"]}
                        db.execute("UPDATE conversations SET pending_action=?,pending_payload=?,context=? WHERE id=?",
                                   (action, json.dumps(address_payload, ensure_ascii=False), json.dumps({**previous_context, "workflow": "address"}, ensure_ascii=False), conversation_id))
                        reply = localized(language, "confirm", action=confirmation_action_name(language, action), tone=tone)
            elif action == "landmark" and previous_context.get("partial_address"):
                partial = previous_context["partial_address"]
                payload = {"line1": partial["address"], "landmark": payload.get("landmark", ""), "city": shipment["city"], "pincode": partial["pincode"]}
                serviceable = check_pincode_serviceability(partial["pincode"], tms_api_key)
                if serviceable is not True:
                    key = "pincode_unserviceable" if serviceable is False else "pincode_unknown"
                    if serviceable is None:
                        record_intervention(db, shipment["awb"], "Pincode serviceability could not be verified")
                        db.execute("UPDATE conversations SET status='pending_human' WHERE id=?", (conversation_id,))
                    reply = localized(language, key, tone=tone)
                else:
                    db.execute("UPDATE conversations SET pending_action='address',pending_payload=?,context=? WHERE id=?",
                               (json.dumps(payload, ensure_ascii=False), json.dumps({**previous_context, "partial_address": {}}, ensure_ascii=False), conversation_id))
                    reply = localized(language, "confirm", action=confirmation_action_name(language, "address"), tone=tone)
            elif action == "slot":
                if not validated_delivery_slot(payload):
                    reply = localized(language, "slot_details", tone=tone)
                else:
                    db.execute("UPDATE conversations SET pending_action=?,pending_payload=?,context=? WHERE id=?",
                               (action, json.dumps(payload, ensure_ascii=False), json.dumps({**previous_context, "workflow": "slot"}, ensure_ascii=False), conversation_id))
                    reply = localized(language, "confirm", action=f"{confirmation_action_name(language, action)} ({payload['date']}, {payload['slot']})", tone=tone)
            else:
                if action == "refusal":
                    payload = {"reason": "Customer declined delivery"}
                db.execute("UPDATE conversations SET pending_action=?,pending_payload=?,context=? WHERE id=?",
                           (action, json.dumps(payload, ensure_ascii=False), json.dumps({**previous_context, "workflow": workflow_for_reason(shipment["reason"])}, ensure_ascii=False), conversation_id))
                reply = localized(language, "confirm", action=confirmation_action_name(language, action), tone=tone)
        elif action == "pincode_only":
            reply = localized(language, "address_pin", tone=tone)
        else:
            if any(word in text.lower() for word in ["address", "pincode", "pin code", "पता", "முகவரி"]):
                reply = localized(language, "address_pin", tone=tone)
            else:
                reply = localized(language, "clarify", tone=tone)
            turns = db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=? AND sender='customer'", (conversation_id,)).fetchone()[0]
            if turns >= 2:
                record_intervention(db, shipment["awb"], "Repeated ambiguous customer replies")

        db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)", (conversation_id, "agent", reply, now()))
        timeline(db, shipment["awb"], "agent_message", "Automated reply sent", {"text": mask_pii(reply)})
        return [{"text": reply}]


def send_due_reminders() -> None:
    reminder_after = max(60, int(os.getenv("NO_REPLY_REMINDER_SECONDS", "86400")))
    cutoff = datetime.now(timezone.utc).timestamp() - reminder_after
    with _db_lock, connect() as db:
        candidates = db.execute("""
            SELECT c.id,c.awb,s.language FROM conversations c
            JOIN shipments s ON s.awb=c.awb
            WHERE c.status='open' AND c.reminder_sent=0 AND s.opted_out=0
              AND s.human_takeover=0 AND c.last_customer_at IS NULL
        """).fetchall()
        for candidate in candidates:
            started = datetime.fromisoformat(db.execute("SELECT started_at FROM conversations WHERE id=?", (candidate["id"],)).fetchone()[0]).timestamp()
            if started > cutoff:
                continue
            message = localized(candidate["language"], "reminder")
            sent_at = now()
            db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)", (candidate["id"], "agent", message, sent_at))
            db.execute("UPDATE conversations SET reminder_sent=1,reminder_sent_at=? WHERE id=?", (sent_at, candidate["id"]))
            timeline(db, candidate["awb"], "reminder", "One no-reply reminder sent")
            timeline(db, candidate["awb"], "agent_message", "No-reply reminder sent", {"text": mask_pii(message)})

        escalation_after = max(60, int(os.getenv("REMINDER_ESCALATION_SECONDS", "1800")))
        escalation_cutoff = datetime.now(timezone.utc).timestamp() - escalation_after
        unanswered = db.execute("""
            SELECT c.id,c.awb,c.reminder_sent_at FROM conversations c
            JOIN shipments s ON s.awb=c.awb
            WHERE c.status='open' AND c.reminder_sent=1 AND c.last_customer_at IS NULL
              AND s.opted_out=0 AND s.human_takeover=0 AND c.reminder_sent_at IS NOT NULL
        """).fetchall()
        for conversation in unanswered:
            if datetime.fromisoformat(conversation["reminder_sent_at"]).timestamp() <= escalation_cutoff:
                record_intervention(db, conversation["awb"], "No reply after one reminder")

        contact_cutoff = datetime.now(timezone.utc).timestamp() - max(1, int(os.getenv("CONTACT_SLA_MINUTES", "30"))) * 60
        uncontacted = db.execute("SELECT awb,created_at FROM shipments WHERE status='ndr' AND conversation_id IS NULL").fetchall()
        for shipment in uncontacted:
            if datetime.fromisoformat(shipment["created_at"]).timestamp() <= contact_cutoff:
                record_intervention(db, shipment["awb"], "30-minute contact SLA breached; no customer channel is connected")


async def reminder_loop() -> None:
    while True:
        await asyncio.sleep(60)
        await asyncio.to_thread(send_due_reminders)


async def tms_poll_loop() -> None:
    interval = max(60, int(os.getenv("TMS_POLL_INTERVAL_SECONDS", "900")))
    while True:
        await asyncio.to_thread(startup_tms_sync)
        await asyncio.sleep(interval)


@app.get("/")
def home() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "tms_mode": TMS_MODE}


def record_field(record: dict[str, Any], field: str) -> Any:
    value: Any = record
    for component in field.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(component)
    return value


def tms_record_value(record: dict[str, Any], env_name: str, default_field: str, *aliases: str) -> Any:
    configured = os.getenv(env_name, "").strip()
    candidates = ([configured] if configured else []) + [default_field, *aliases]
    for candidate in dict.fromkeys(candidates):
        value = record_field(record, candidate)
        if value is not None and value != "" and not isinstance(value, dict):
            return value
    return None


def normalized_language(value: Any) -> str:
    aliases = {"en": "english", "hi": "hindi", "ta": "tamil", "tam": "tamil", "hindi": "hindi", "english": "english", "tamil": "tamil", "hinglish": "hinglish"}
    normalized = str(value or "english").strip().lower()
    return aliases.get(normalized, "english")


def readable_ndr_reason(reason_code: Any, courier_remark: Any) -> str:
    code = str(reason_code or "").strip().upper()
    known = {
        "CUSTOMER_NOT_REACHABLE": "Customer unreachable",
        "ADDRESS_ISSUE": "Address incomplete",
        "CUSTOMER_REFUSED": "Customer refused",
        "NOT_ORDERED": "Customer says not ordered",
        "COD_NOT_READY": "COD payment not ready",
        "FUTURE_DELIVERY_REQUESTED": "Customer requested a future delivery",
    }
    return known.get(code, str(courier_remark or reason_code or "Delivery failed")[:200])


def optional_bool(value: Any) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if value is None:
        return None
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "available", "enabled"}:
        return 1
    if normalized in {"false", "0", "no", "unavailable", "disabled"}:
        return 0
    return None


def canonical_tms_status(value: Any) -> str | None:
    normalized = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if normalized in {"delivered", "delivered_after_retry", "success", "successful_delivery"}:
        return "delivered"
    if normalized in {"rto", "rto_confirmed", "returned_to_origin", "return_to_origin", "returned"}:
        return "rto_confirmed"
    return None


def reconcile_pending_tms_statuses() -> int:
    """Refresh a bounded batch of actioned shipments to learn delivery/RTO outcomes."""
    api_key = os.getenv("TMS_API_KEY", "")
    if TMS_MODE != "remote" or not api_key:
        return 0
    interval = max(60, int(os.getenv("TMS_STATUS_RECONCILE_SECONDS", "900")))
    cutoff = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - interval, timezone.utc).isoformat(timespec="seconds")
    batch_size = max(1, min(100, int(os.getenv("TMS_STATUS_RECONCILE_BATCH", "50"))))
    client = TMSClient(os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL), api_key)
    checked = 0
    with _db_lock, connect() as db:
        candidates = db.execute("""
            SELECT s.awb FROM shipments s
            WHERE s.status IN ('reattempt_scheduled','address_update_pending','prepaid_requested')
              AND COALESCE((SELECT MAX(t.created_at) FROM timeline t WHERE t.awb=s.awb AND t.kind='tms_status_check'),'')<=?
            ORDER BY s.updated_at LIMIT ?
        """, (cutoff, batch_size)).fetchall()
        detail_template = os.getenv("TMS_SHIPMENT_PATH_TEMPLATE", "/v1/shipments/{awb}")
        for candidate in candidates:
            awb = candidate["awb"]
            try:
                payload = client.request("GET", detail_template.format(awb=quote(awb, safe="")))
                terminal_status = canonical_tms_status(payload.get("status") if isinstance(payload, dict) else None)
                if terminal_status:
                    db.execute("UPDATE shipments SET status=?,updated_at=? WHERE awb=?", (terminal_status, now(), awb))
                    timeline(db, awb, "delivery_status", f"TMS reported terminal status: {terminal_status}", {"status": terminal_status})
                timeline(db, awb, "tms_status_check", "Shipment status refreshed from TMS", {"status": terminal_status or "non-terminal"})
                checked += 1
            except Exception as exc:
                # A transient read failure is safe to retry on a later polling cycle.
                timeline(db, awb, "tms_status_check", f"TMS status refresh failed ({type(exc).__name__})", {"status": "unavailable"})
    return checked


def sync_tms_records() -> dict[str, int]:
    if TMS_MODE != "remote":
        raise HTTPException(409, "TMS_MODE must be remote to sync actual TMS records")
    api_key = os.getenv("TMS_API_KEY", "")
    if not api_key:
        raise HTTPException(503, "TMS_API_KEY is not configured")
    client = TMSClient(os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL), api_key)
    fetched = inserted = updated = events_inserted = 0
    with _db_lock, connect() as db:
        previously_imported = db.execute("SELECT COUNT(*) FROM tms_events").fetchone()[0]
        for record in client.iter_ndrs():
            if not isinstance(record, dict):
                raise RuntimeError("TMS returned a non-object NDR record")
            raw_awb = tms_record_value(record, "TMS_FIELD_AWB", "awb", "waybill", "tracking_number")
            awb = safe_awb(str(raw_awb or ""))
            if not awb:
                raise TMSContractMissing("Configure TMS_FIELD_AWB from the documented response schema")
            fetched += 1
            old_record = db.execute("SELECT customer,city,language,reason,cod_amount,pincode,brand,status FROM shipments WHERE awb=?", (awb,)).fetchone()
            exists = old_record is not None
            customer = str(tms_record_value(record, "TMS_FIELD_CUSTOMER", "customer_name", "customer.name", "name") or "Customer")[:160]
            phone_raw = str(tms_record_value(record, "TMS_FIELD_PHONE", "phone", "phone_number", "customer.phone") or "")
            phone = mask_pii(phone_raw) if phone_raw else "[masked]"
            fingerprint = customer_key(phone_raw)
            already_opted_out = bool(fingerprint and db.execute("SELECT 1 FROM customer_optouts WHERE customer_key=?", (fingerprint,)).fetchone())
            city = str(tms_record_value(record, "TMS_FIELD_CITY", "city", "destination_city", "address.city") or "")[:120]
            language = normalized_language(tms_record_value(record, "TMS_FIELD_LANGUAGE", "language", "preferred_language", "customer.preferred_language"))
            raw_reason = tms_record_value(record, "TMS_FIELD_REASON", "failure_reason", "ndr_reason", "reason")
            reason_code = tms_record_value(record, "TMS_FIELD_REASON_CODE", "reason_code")
            courier_remark = tms_record_value(record, "TMS_FIELD_COURIER_REMARK", "courier_remark")
            if not raw_reason:
                raw_reason = reason_code or courier_remark
            if not raw_reason:
                raise TMSContractMissing("Configure TMS_FIELD_REASON or provide a documented NDR reason field")
            reason = readable_ndr_reason(reason_code or raw_reason, courier_remark or raw_reason)
            cod_raw = tms_record_value(record, "TMS_FIELD_COD", "cod_amount", "cod_value") or 0
            try:
                cod_amount = int(float(cod_raw))
            except (TypeError, ValueError):
                cod_amount = 0
            pincode = str(tms_record_value(record, "TMS_FIELD_PINCODE", "pincode", "pin_code", "address.pincode") or "")[:10]
            if not customer:
                customer = str(tms_record_value(record, "TMS_FIELD_CUSTOMER", "customer.name") or "Customer")[:160]
            if not city:
                city = str(tms_record_value(record, "TMS_FIELD_CITY", "address.city") or "")[:120]
            brand_value = tms_record_value(record, "TMS_FIELD_BRAND", "brand", "brand_name")
            brand = str(brand_value)[:160] if brand_value else None
            event_time = tms_record_value(record, "TMS_FIELD_CREATED_AT", "created_at", "ndr_created_at", "occurred_at")
            created_at = str(event_time) if event_time else now()
            prepaid_available = optional_bool(tms_record_value(record, "TMS_FIELD_PREPAID_AVAILABLE", "prepaid_available"))
            if prepaid_available is None:
                payment_mode = str(tms_record_value(record, "TMS_FIELD_PAYMENT_MODE", "payment_mode") or "").upper()
                prepaid_available = 1 if payment_mode == "COD" else (0 if payment_mode.startswith("PREPAID") else None)
            tms_terminal_status = canonical_tms_status(tms_record_value(record, "TMS_FIELD_STATUS", ""))
            source_event_id = tms_record_value(record, "TMS_FIELD_EVENT_ID", "ndr_event_id", "event_id", "id")
            event_key = hashlib.sha256(
                f"{awb}:{source_event_id}".encode("utf-8") if source_event_id is not None
                else f"{awb}:{json.dumps(record, sort_keys=True, ensure_ascii=False, default=str)}".encode("utf-8")
            ).hexdigest()
            db.execute("""
                INSERT INTO shipments(awb,customer,phone,city,language,reason,status,cod_amount,pincode,
                    brand,customer_key,opted_out,human_takeover,prepaid_available,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(awb) DO UPDATE SET customer=excluded.customer,phone=excluded.phone,city=excluded.city,
                    language=excluded.language,reason=excluded.reason,cod_amount=excluded.cod_amount,
                    pincode=excluded.pincode,brand=excluded.brand,
                    customer_key=COALESCE(shipments.customer_key,excluded.customer_key),
                    opted_out=MAX(shipments.opted_out,excluded.opted_out),
                    prepaid_available=COALESCE(excluded.prepaid_available,shipments.prepaid_available),
                    status=CASE WHEN excluded.status IN ('delivered','rto_confirmed') THEN excluded.status ELSE shipments.status END,
                    updated_at=excluded.updated_at
            """, (awb, customer, phone, city, language, reason, tms_terminal_status or "ndr", cod_amount, pincode, brand, fingerprint, int(already_opted_out), 0, prepaid_available, created_at, now()))
            event_inserted = db.execute("INSERT OR IGNORE INTO tms_events(event_key,awb,reason,occurred_at,imported_at) VALUES(?,?,?,?,?)",
                                        (event_key, awb, reason, created_at, now())).rowcount
            if event_inserted:
                events_inserted += 1
                timeline(db, awb, "ndr", f"NDR event imported from TMS: {reason}", {"source": "TMS", "event_key": event_key})
            if exists:
                updated += 1
                changed_fields = [field for field, value in (("customer", customer), ("city", city), ("language", language),
                                 ("reason", reason), ("cod_amount", cod_amount), ("pincode", pincode), ("brand", brand),
                                 ("status", tms_terminal_status or old_record["status"]))
                                  if old_record[field] != value]
                if changed_fields:
                    timeline(db, awb, "tms_refresh", "Shipment fields refreshed from TMS", {"fields": changed_fields})
                if tms_terminal_status and old_record["status"] != tms_terminal_status:
                    timeline(db, awb, "delivery_status", f"TMS reported terminal status: {tms_terminal_status}", {"status": tms_terminal_status})
            else:
                inserted += 1
        expected_count = int(os.getenv("TMS_EXPECTED_NDR_COUNT", "2000"))
        if expected_count > 0 and previously_imported < expected_count and fetched != expected_count:
            raise RuntimeError(f"TMS pagination incomplete: expected {expected_count} NDRs, received {fetched}")
    _tms_runtime_status.update({"connected": True, "last_sync_at": now(), "last_error": None, "records_fetched": fetched})
    return {"fetched": fetched, "events_inserted": events_inserted, "inserted": inserted, "updated": updated}


def startup_tms_sync() -> None:
    try:
        sync_tms_records()
        reconcile_pending_tms_statuses()
    except Exception as exc:
        _tms_runtime_status.update({"connected": False, "last_sync_at": now(), "last_error": f"TMS startup sync failed ({type(exc).__name__})"})


@app.get("/api/tms/status")
def tms_status() -> dict[str, Any]:
    has_page_strategy = bool(os.getenv("TMS_PAGE_PARAM") or os.getenv("TMS_NEXT_FIELD"))
    missing_contract = [name for name in ("TMS_AUTH_HEADER", "TMS_NDR_LIST_PATH", "TMS_DATA_FIELD", "TMS_NDR_DETAIL_PATH_TEMPLATE", "TMS_FIELD_AWB", "TMS_FIELD_REASON") if not os.getenv(name)]
    if not has_page_strategy:
        missing_contract.append("TMS_PAGE_PARAM or TMS_NEXT_FIELD")
    if not os.getenv("TMS_IDEMPOTENCY_HEADER") or os.getenv("TMS_IDEMPOTENCY_SUPPORTED", "false").lower() not in {"true", "1", "yes"}:
        missing_contract.append("documented TMS idempotency header/support")
    if not (os.getenv("PINCODE_SERVICEABILITY_FILE") and Path(os.getenv("PINCODE_SERVICEABILITY_FILE", "")).is_file()) and not (os.getenv("TMS_PINCODE_PATH_TEMPLATE") and os.getenv("TMS_SERVICEABILITY_FIELD")):
        missing_contract.append("TMS pincode serviceability route/field or authoritative CSV")
    for action in ("SLOT", "ADDRESS", "LANDMARK", "PREPAID", "REFUSAL", "OPTOUT"):
        if not os.getenv(f"TMS_WRITE_PATH_TEMPLATE_{action}"):
            missing_contract.append(f"TMS_WRITE_PATH_TEMPLATE_{action}")
    for field in ("DATE", "SLOT", "NOTE", "LINE1", "LANDMARK", "CITY", "PINCODE", "MODE", "REASON"):
        if not os.getenv(f"TMS_WRITE_FIELD_{field}"):
            missing_contract.append(f"TMS_WRITE_FIELD_{field}")
    return {
        "mode": TMS_MODE,
        "configured": bool(TMS_MODE == "remote" and os.getenv("TMS_API_KEY") and os.getenv("TMS_NDR_LIST_PATH") and os.getenv("TMS_AUTH_HEADER")),
        "sync_configured": bool(TMS_MODE == "remote" and os.getenv("TMS_API_KEY") and os.getenv("TMS_NDR_LIST_PATH") and os.getenv("TMS_AUTH_HEADER") and os.getenv("TMS_DATA_FIELD") and os.getenv("TMS_FIELD_AWB") and os.getenv("TMS_FIELD_REASON") and has_page_strategy),
        "write_configured": bool(not any(item.startswith("TMS_WRITE_PATH_TEMPLATE_") or item.startswith("TMS_WRITE_FIELD_") or item == "documented TMS idempotency header/support" for item in missing_contract)),
        "llm_configured": bool(LLM_API_KEY),
        "missing_contract": missing_contract,
        "connected": _tms_runtime_status["connected"] if TMS_MODE == "remote" else None,
        "last_sync_at": _tms_runtime_status["last_sync_at"],
        "last_error": _tms_runtime_status["last_error"],
        "records_fetched": _tms_runtime_status["records_fetched"],
    }


@app.post("/api/tms/sync")
def sync_tms(x_admin_key: str | None = Header(default=None, alias="X-Admin-Key")) -> dict[str, int]:
    expected = os.getenv("TMS_SYNC_ADMIN_KEY", "")
    if not expected or not x_admin_key or not hmac.compare_digest(expected, x_admin_key):
        raise HTTPException(401, "Valid X-Admin-Key required")
    try:
        result = sync_tms_records()
        return result
    except TMSContractMissing as exc:
        _tms_runtime_status.update({"connected": False, "last_sync_at": now(), "last_error": str(exc)})
        raise HTTPException(503, str(exc)) from exc
    except (httpx.HTTPError, RuntimeError) as exc:
        _tms_runtime_status.update({"connected": False, "last_sync_at": now(), "last_error": f"TMS sync failed ({type(exc).__name__})"})
        raise HTTPException(502, "TMS sync failed; verify connectivity and the documented route configuration") from exc
    except Exception as exc:
        _tms_runtime_status.update({"connected": False, "last_sync_at": now(), "last_error": f"TMS sync failed ({type(exc).__name__})"})
        raise HTTPException(502, "TMS sync failed; inspect connection and field mapping configuration") from exc


def filtered_shipments(db: sqlite3.Connection, status: str | None = None, reason: str | None = None,
                       q: str | None = None, language: str | None = None, brand: str | None = None,
                       start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT s.*,
            COALESCE((SELECT MAX(t.created_at) FROM timeline t WHERE t.awb=s.awb),s.created_at) AS last_activity
        FROM shipments s WHERE 1=1
    """
    params: list[Any] = []
    if status and status != "all":
        query += " AND s.status=?"; params.append(status)
    if reason and reason != "all":
        query += " AND s.reason=?"; params.append(reason)
    if language and language != "all":
        query += " AND s.language=?"; params.append(language)
    if brand and brand != "all":
        if brand == "__unassigned__":
            query += " AND COALESCE(s.brand,'')=''"
        else:
            query += " AND s.brand=?"; params.append(brand)
    if start_date:
        query += " AND date(s.created_at)>=date(?)"; params.append(start_date)
    if end_date:
        query += " AND date(s.created_at)<=date(?)"; params.append(end_date)
    if q:
        query += " AND (s.awb LIKE ? OR s.customer LIKE ? OR s.city LIKE ?)"
        params.extend([f"%{q}%"] * 3)
    raw_rows = db.execute(query + " ORDER BY last_activity DESC", params).fetchall()
    sla_seconds = max(60, int(os.getenv("CONTACT_SLA_MINUTES", "30")) * 60)
    current_time = datetime.now(timezone.utc)
    rows = []
    for raw in raw_rows:
        row = row_dict(raw)
        created = datetime.fromisoformat(row["created_at"])
        age_seconds = (current_time - created).total_seconds()
        row["sla_breached"] = not row["conversation_id"] and row["status"] == "ndr" and age_seconds >= sla_seconds
        row["sla_minutes_remaining"] = max(0, int((sla_seconds - age_seconds) / 60)) if not row["conversation_id"] and row["status"] == "ndr" else None
        row["brand"] = row.get("brand") or "Unassigned"
        row["assigned_agent"] = row.get("assigned_agent") or "Unassigned"
        rows.append(row)
    return rows


def shipment_metrics(db: sqlite3.Connection, rows: list[dict[str, Any]]) -> dict[str, Any]:
    awbs = [row["awb"] for row in rows]
    total = len(rows)
    contacted = sum(bool(row["conversation_id"]) for row in rows)
    resolved_statuses = {"reattempt_scheduled", "address_update_pending", "prepaid_requested", "delivered", "rto_confirmed"}
    rescued_statuses = {"delivered"}
    resolved = sum(row["status"] in resolved_statuses for row in rows)
    rescued = sum(row["status"] in rescued_statuses for row in rows)
    scheduled = sum(row["status"] in {"reattempt_scheduled", "delivered"} for row in rows)
    rto_count = sum(row["status"] == "rto_confirmed" for row in rows)
    response_count = 0
    resolution_minutes: list[float] = []
    cost_per_rescued = None
    llm_usage_count = 0
    if awbs:
        placeholders = ",".join("?" for _ in awbs)
        response_count = db.execute(
            f"SELECT COUNT(*) FROM conversations WHERE last_customer_at IS NOT NULL AND awb IN ({placeholders})", awbs
        ).fetchone()[0]
        durations = db.execute(
            f"SELECT awb,started_at,resolved_at FROM conversations WHERE resolved_at IS NOT NULL AND awb IN ({placeholders})", awbs
        ).fetchall()
        resolution_minutes = [max(0.0, (datetime.fromisoformat(r["resolved_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds() / 60) for r in durations]
        usage = db.execute(f"""
            SELECT COUNT(*) AS count,COUNT(cost_inr) AS known_count,SUM(cost_inr) AS total_cost
            FROM llm_usage u JOIN conversations c ON c.id=u.conversation_id WHERE c.awb IN ({placeholders})
        """, awbs).fetchone()
        llm_usage_count = usage["count"] or 0
        if rescued and llm_usage_count and usage["known_count"] == llm_usage_count:
            cost_per_rescued = round((usage["total_cost"] or 0) / rescued, 4)
    return {
        "total": total, "contacted": contacted, "resolved": resolved, "rescued": rescued,
        "rescue_rate": round(100 * rescued / max(contacted, 1), 1),
        "contact_rate": round(100 * contacted / max(total, 1), 1),
        "response_rate": round(100 * response_count / max(contacted, 1), 1),
        "rto_rate": round(100 * rto_count / max(total, 1), 1),
        "reattempt_success_rate": round(100 * rescued / max(scheduled, 1), 1),
        "reattempt_scheduled": scheduled,
        "rto_confirmed": rto_count,
        "sla_breached": sum(bool(row["sla_breached"]) for row in rows),
        "time_to_resolve_minutes": round(statistics.median(resolution_minutes), 1) if resolution_minutes else None,
        "llm_cost_per_rescued_inr": cost_per_rescued,
        "llm_calls": llm_usage_count,
    }


def csv_safe(value: Any) -> Any:
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


@app.get("/api/filters")
def filter_options() -> dict[str, list[str]]:
    with connect() as db:
        brands = sorted({row[0] or "Unassigned" for row in db.execute("SELECT DISTINCT brand FROM shipments")})
        return {
            "languages": [row[0] for row in db.execute("SELECT DISTINCT language FROM shipments WHERE language<>'' ORDER BY language")],
            "brands": brands,
        }


@app.get("/api/brands")
def brands() -> dict[str, Any]:
    with connect() as db:
        names = [row[0] for row in db.execute("SELECT DISTINCT brand FROM shipments WHERE brand IS NOT NULL AND brand<>'' ORDER BY brand")]
        return {"items": [{"brand": name, **get_brand_config(db, name)} for name in names]}


@app.put("/api/brands/{brand}/config")
def save_brand_config(brand: str, body: BrandConfigIn) -> dict[str, Any]:
    brand = brand.strip()
    if not brand:
        raise HTTPException(422, "Brand name is required")
    if body.tone not in {"friendly", "formal", "concise"}:
        raise HTTPException(422, "tone must be friendly, formal, or concise")
    languages = sorted(set(body.allowed_languages))
    actions = sorted(set(body.allowed_actions))
    if not languages or set(languages) - GLOBAL_LANGUAGES:
        raise HTTPException(422, "Choose one or more globally supported languages")
    if set(actions) - GLOBAL_ACTIONS:
        raise HTTPException(422, "Allowed actions contain an unsupported or globally prohibited action")
    with _db_lock, connect() as db:
        if not db.execute("SELECT 1 FROM shipments WHERE brand=? LIMIT 1", (brand,)).fetchone():
            raise HTTPException(404, "No shipment records exist for this brand")
        db.execute("""
            INSERT INTO brand_configs(brand,tone,allowed_languages,allowed_actions,updated_at)
            VALUES(?,?,?,?,?) ON CONFLICT(brand) DO UPDATE SET tone=excluded.tone,
                allowed_languages=excluded.allowed_languages,allowed_actions=excluded.allowed_actions,updated_at=excluded.updated_at
        """, (brand, body.tone, json.dumps(languages), json.dumps(actions), now()))
        timeline_awbs = db.execute("SELECT awb FROM shipments WHERE brand=?", (brand,)).fetchall()
        for item in timeline_awbs:
            timeline(db, item["awb"], "brand_config", "Brand conversation settings updated", {"brand": brand})
        return {"brand": brand, "tone": body.tone, "allowed_languages": languages, "allowed_actions": actions}


@app.get("/api/shipments")
def shipments(status: str | None = None, reason: str | None = None, q: str | None = None,
              language: str | None = None, brand: str | None = None,
              start_date: str | None = None, end_date: str | None = None) -> dict[str, Any]:
    for value in (start_date, end_date):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError as exc:
                raise HTTPException(422, "Dates must use YYYY-MM-DD format") from exc
    with connect() as db:
        rows = filtered_shipments(db, status, reason, q, language, brand, start_date, end_date)
        return {"items": rows, "metrics": shipment_metrics(db, rows)}


@app.get("/api/export.csv")
def export_csv(kind: str = "shipments", status: str | None = None, reason: str | None = None,
               q: str | None = None, language: str | None = None, brand: str | None = None,
               start_date: str | None = None, end_date: str | None = None) -> Response:
    for value in (start_date, end_date):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError as exc:
                raise HTTPException(422, "Dates must use YYYY-MM-DD format") from exc
    with connect() as db:
        rows = filtered_shipments(db, status, reason, q, language, brand, start_date, end_date)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        if kind == "metrics":
            writer.writerow(["metric", "value"])
            writer.writerows((csv_safe(name), csv_safe(value)) for name, value in shipment_metrics(db, rows).items())
            filename = "dellivery-rescue-metrics.csv"
        elif kind == "shipments":
            headers = ["awb", "customer", "city", "brand", "reason", "status", "language", "cod_amount", "assigned_agent", "last_activity", "sla_breached"]
            writer.writerow(headers)
            for row in rows:
                writer.writerow([csv_safe(row.get(header, "")) for header in headers])
            filename = "dellivery-shipments.csv"
        else:
            raise HTTPException(400, "kind must be shipments or metrics")
        return Response(output.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/shipments/{awb}")
def shipment_detail(awb: str) -> dict[str, Any]:
    with connect() as db:
        row = shipment_or_404(db, awb)
        data = row_dict(row)
        data["brand"] = data.get("brand") or "Unassigned"
        data["assigned_agent"] = data.get("assigned_agent") or "Unassigned"
        events = db.execute("SELECT kind,text,details,created_at FROM timeline WHERE awb=? ORDER BY created_at,id", (row["awb"],)).fetchall()
        data["timeline"] = [{**dict(e), "details": visible_timeline_details(e["kind"], json.loads(e["details"]))} for e in events]
        data["messages"] = []
        if row["conversation_id"]:
            msgs = db.execute("SELECT sender,text,created_at FROM messages WHERE conversation_id=? ORDER BY id", (row["conversation_id"],)).fetchall()
            data["messages"] = [dict(m) for m in msgs]
        return data


@app.get("/api/interventions")
def interventions() -> dict[str, Any]:
    with connect() as db:
        cases = db.execute("""
            SELECT c.*,s.customer,s.city,s.brand,s.language,s.assigned_agent AS shipment_agent,
                   s.conversation_id,s.status AS shipment_status
            FROM intervention_cases c JOIN shipments s ON s.awb=c.awb
            WHERE c.status IN ('open','claimed') ORDER BY c.created_at ASC
        """).fetchall()
        results = []
        for case in cases:
            item = dict(case)
            item["brand"] = item.get("brand") or "Unassigned"
            item["assigned_agent"] = item.get("assigned_agent") or item.get("shipment_agent") or "Unassigned"
            item["messages"] = []
            if item["conversation_id"]:
                messages = db.execute(
                    "SELECT sender,text,created_at FROM messages WHERE conversation_id=? ORDER BY id",
                    (item["conversation_id"],),
                ).fetchall()
                item["messages"] = [dict(message) for message in messages]
            item["timeline"] = [
                {**dict(event), "details": visible_timeline_details(event["kind"], json.loads(event["details"]))}
                for event in db.execute("SELECT kind,text,details,created_at FROM timeline WHERE awb=? ORDER BY created_at,id", (item["awb"],)).fetchall()
            ]
            results.append(item)
        return {"items": results, "count": len(results)}


@app.post("/api/interventions/{case_id}/claim")
def claim_intervention(case_id: int, body: ClaimIn) -> dict[str, Any]:
    agent = body.agent.strip()
    if not agent:
        raise HTTPException(422, "Agent name is required")
    with _db_lock, connect() as db:
        case = db.execute("SELECT * FROM intervention_cases WHERE id=? AND status IN ('open','claimed')", (case_id,)).fetchone()
        if case is None:
            raise HTTPException(404, "Open intervention case not found")
        if case["status"] == "claimed" and case["assigned_agent"] != agent:
            raise HTTPException(409, "Case is already owned by another agent")
        db.execute("UPDATE intervention_cases SET status='claimed',assigned_agent=?,updated_at=? WHERE id=?", (agent, now(), case_id))
        db.execute("UPDATE shipments SET assigned_agent=?,human_takeover=1,updated_at=? WHERE awb=?", (agent, now(), case["awb"]))
        timeline(db, case["awb"], "case_claimed", "Human agent took ownership", {"agent": agent, "case_id": case_id})
        return {"id": case_id, "status": "claimed", "assigned_agent": agent}


@app.post("/api/interventions/{case_id}/resolve")
def resolve_intervention(case_id: int, body: CaseResolutionIn) -> dict[str, str]:
    with _db_lock, connect() as db:
        case = db.execute("SELECT * FROM intervention_cases WHERE id=? AND status IN ('open','claimed')", (case_id,)).fetchone()
        if case is None:
            raise HTTPException(404, "Open intervention case not found")
        db.execute("UPDATE intervention_cases SET status='resolved',resolution_note=?,updated_at=?,closed_at=? WHERE id=?",
                   (body.note.strip(), now(), now(), case_id))
        db.execute("UPDATE shipments SET human_takeover=0,updated_at=? WHERE awb=?", (now(), case["awb"]))
        timeline(db, case["awb"], "case_resolved", "Human intervention case resolved", {"case_id": case_id, "note": mask_pii(body.note.strip())})
        return {"status": "resolved"}


@app.post("/api/interventions/{case_id}/close")
def close_intervention(case_id: int, body: CaseResolutionIn) -> dict[str, str]:
    with _db_lock, connect() as db:
        case = db.execute("SELECT * FROM intervention_cases WHERE id=? AND status IN ('open','claimed')", (case_id,)).fetchone()
        if case is None:
            raise HTTPException(404, "Open intervention case not found")
        db.execute("UPDATE intervention_cases SET status='closed',resolution_note=?,updated_at=?,closed_at=? WHERE id=?",
                   (body.note.strip(), now(), now(), case_id))
        db.execute("UPDATE shipments SET human_takeover=0,updated_at=? WHERE awb=?", (now(), case["awb"]))
        timeline(db, case["awb"], "case_closed", "Human intervention case closed", {"case_id": case_id, "note": mask_pii(body.note.strip())})
        return {"status": "closed"}


@app.post("/api/conversations")
def create_conversation(body: StartIn) -> dict[str, Any]:
    cid, messages = start_conversation(body.awb)
    return {"conversation_id": cid, "messages": messages}


@app.post("/api/conversations/{conversation_id}/messages")
def send_message(conversation_id: str, body: MessageIn) -> dict[str, Any]:
    return {"messages": process_message(conversation_id, body.text)}


@app.post("/api/shipments/{awb}/takeover")
def takeover(awb: str, body: TakeoverIn = TakeoverIn()) -> dict[str, str]:
    with _db_lock, connect() as db:
        row = shipment_or_404(db, awb)
        if row["opted_out"]:
            raise HTTPException(409, "Customer has opted out; operator messages are blocked")
        agent = body.agent.strip() if body.agent else None
        db.execute("UPDATE shipments SET human_takeover=1,assigned_agent=COALESCE(?,assigned_agent),updated_at=? WHERE awb=?", (agent, now(), row["awb"]))
        timeline(db, row["awb"], "human_takeover", "Human operator took over the conversation", {"agent": agent} if agent else {})
        return {"status": "human_takeover"}


@app.post("/api/shipments/{awb}/release")
def release(awb: str) -> dict[str, str]:
    with _db_lock, connect() as db:
        row = shipment_or_404(db, awb)
        db.execute("UPDATE shipments SET human_takeover=0,updated_at=? WHERE awb=?", (now(), row["awb"]))
        timeline(db, row["awb"], "human_release", "Human operator returned conversation to automation")
        return {"status": "automation_resumed"}


@app.post("/api/shipments/{awb}/operator-messages")
def operator_message(awb: str, body: MessageIn) -> dict[str, str]:
    with _db_lock, connect() as db:
        row = shipment_or_404(db, awb)
        if row["opted_out"]:
            raise HTTPException(409, "Customer has opted out; messages are blocked")
        if has_prohibited_promise(body.text):
            raise HTTPException(422, "This reply contains a prohibited refund, discount, or free-delivery promise")
        if not row["human_takeover"]:
            raise HTTPException(409, "Take over the conversation before sending an operator message")
        if not row["conversation_id"]:
            raise HTTPException(409, "Start a conversation before sending an operator message")
        db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)", (row["conversation_id"], "operator", body.text.strip(), now()))
        timeline(db, row["awb"], "operator_message", "Human operator sent a reply", {"text": mask_pii(body.text.strip())})
        return {"status": "sent"}


@app.post("/api/eval/conversations")
def eval_start(body: EvalStartIn) -> dict[str, Any]:
    if not EVAL_ENABLED:
        raise HTTPException(404, "Not found")
    client = TMSClient(os.getenv("TMS_BASE_URL", DEFAULT_TMS_BASE_URL), body.tms_api_key)
    try:
        record = client.get_ndr(safe_awb(body.awb))
    except TMSContractMissing as exc:
        raise HTTPException(503, str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "TMS lookup failed") from exc
    except Exception as exc:
        raise HTTPException(502, f"TMS lookup failed ({type(exc).__name__})") from exc
    if not record:
        raise HTTPException(404, "NDR not found in TMS")
    raw_record_awb = tms_record_value(record, "TMS_FIELD_AWB", "awb", "waybill", "tracking_number")
    if raw_record_awb is None:
        raise HTTPException(502, "TMS detail record has no configured AWB field")
    if safe_awb(str(raw_record_awb)) != safe_awb(body.awb):
        raise HTTPException(502, "TMS returned a different shipment")
    raw_phone = str(tms_record_value(record, "TMS_FIELD_PHONE", "phone", "phone_number", "customer.phone") or "")
    fingerprint = customer_key(raw_phone)
    prepaid_available = optional_bool(tms_record_value(record, "TMS_FIELD_PREPAID_AVAILABLE", "prepaid_available"))
    if prepaid_available is None:
        payment_mode = str(tms_record_value(record, "TMS_FIELD_PAYMENT_MODE", "payment_mode") or "").upper()
        prepaid_available = 1 if payment_mode == "COD" else (0 if payment_mode.startswith("PREPAID") else None)
    with _db_lock, connect() as db:
        already_opted_out = bool(fingerprint and db.execute("SELECT 1 FROM customer_optouts WHERE customer_key=?", (fingerprint,)).fetchone())
        created_at = now()
        inserted = db.execute("INSERT OR IGNORE INTO shipments(awb,customer,phone,city,language,reason,status,cod_amount,pincode,brand,customer_key,opted_out,prepaid_available,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (safe_awb(body.awb), tms_record_value(record, "TMS_FIELD_CUSTOMER", "customer_name", "customer", "name", "customer.name") or "Customer",
                    mask_pii(raw_phone) if raw_phone else "[masked]", tms_record_value(record, "TMS_FIELD_CITY", "city", "destination_city", "address.city") or "",
                    normalized_language(tms_record_value(record, "TMS_FIELD_LANGUAGE", "language", "preferred_language", "customer.preferred_language")),
                    readable_ndr_reason(tms_record_value(record, "TMS_FIELD_REASON", "failure_reason", "ndr_reason", "reason", "reason_code"),
                                        tms_record_value(record, "TMS_FIELD_COURIER_REMARK", "courier_remark")) or "Delivery failed", "ndr",
                    tms_record_value(record, "TMS_FIELD_COD", "cod_amount", "cod_value") or 0,
                    tms_record_value(record, "TMS_FIELD_PINCODE", "pincode", "pin_code", "address.pincode") or "",
                    tms_record_value(record, "TMS_FIELD_BRAND", "brand", "brand_name"), fingerprint, int(already_opted_out), prepaid_available, created_at, now()))
        if inserted.rowcount:
            timeline(db, safe_awb(body.awb), "ndr", "NDR loaded from TMS", {"source": "TMS"})
    cid, messages = start_conversation(body.awb)
    _eval_tms_keys[cid] = body.tms_api_key
    return {"conversation_id": cid, "messages": messages}


@app.post("/api/eval/conversations/{conversation_id}/messages")
def eval_message(conversation_id: str, body: MessageIn) -> dict[str, Any]:
    if not EVAL_ENABLED:
        raise HTTPException(404, "Not found")
    replies = process_message(conversation_id, body.text, _eval_tms_keys.get(conversation_id))
    with connect() as db:
        status = db.execute("SELECT status FROM conversations WHERE id=?", (conversation_id,)).fetchone()
        if status and status["status"] != "open":
            _eval_tms_keys.pop(conversation_id, None)
    return {"messages": replies}


def seed_demo_shipments() -> int:
    """Load clearly identified demo records only when LOAD_DEMO_SHIPMENTS=true."""
    records = [
        ("DEMO-EN-001", "Aarav Sharma", "98765000001", "Mumbai", "english", "Phone switched off, no answer at door", "ndr", 399, "400013", "[DEMO] Wakefit", None),
        ("DEMO-HI-001", "Sneha Yadav", "98765000002", "Delhi", "hindi", "Address incomplete, house number missing", "ndr", 749, "110033", "[DEMO] Plum", None),
        ("DEMO-HING-001", "Rahul Mehta", "98765000003", "Lucknow", "hinglish", "Customer did not have cash", "ndr", 549, "226010", "[DEMO] Mamaearth", None),
        ("DEMO-TAM-001", "Priya Iyer", "98765000004", "Chennai", "tamil", "Customer asked to come later", "ndr", 649, "600020", "[DEMO] boAt", None),
        ("DEMO-RTO-001", "Karthik Rao", "98765000005", "Pune", "english", "Customer says the order was not placed", "ndr", 999, "411021", "[DEMO] The Souled Store", None),
        ("DEMO-SLOT-001", "Ananya Verma", "98765000006", "Bengaluru", "hinglish", "Customer unreachable, requested tomorrow evening", "reattempt_scheduled", 899, "560038", "[DEMO] Bewakoof", None),
        ("DEMO-DLV-001", "Vikram Singh", "98765000007", "Hyderabad", "hindi", "Customer unavailable during the first attempt", "delivered", 1199, "500090", "[DEMO] boAt", None),
        ("DEMO-OPT-001", "Meera Nair", "98765000008", "Coimbatore", "tamil", "Customer opted out of further messages", "opted_out", 799, "641080", "[DEMO] Plum", "1"),
        ("DEMO-HUM-001", "Rohan Gupta", "98765000009", "Jaipur", "hinglish", "Customer repeated an unclear delivery request", "pending_human", 449, "302018", "[DEMO] Sugar Cosmetics", None),
    ]
    inserted = 0
    demo_time = now()
    with _db_lock, connect() as db:
        for awb, customer, phone, city, language, reason, status, cod, pincode, brand, opted_out in records:
            exists = db.execute("SELECT 1 FROM shipments WHERE awb=?", (awb,)).fetchone()
            if exists:
                continue
            customer_key = hashlib.sha256(phone.encode("utf-8")).hexdigest()
            db.execute("""
                INSERT INTO shipments(awb,customer,phone,city,language,reason,status,cod_amount,pincode,
                    brand,customer_key,opted_out,human_takeover,prepaid_available,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (awb, customer, f"[masked] {phone[-4:]}", city, language, reason, status, cod, pincode,
                  brand, customer_key, int(bool(opted_out)), 0, demo_time, demo_time))
            inserted += 1
            timeline(db, awb, "ndr", f"[DEMO] NDR event imported: {reason}", {"source": "demo", "demo": True})

        slot_awb = "DEMO-SLOT-001"
        slot_cid = "demo-conversation-slot"
        if not db.execute("SELECT 1 FROM conversations WHERE id=?", (slot_cid,)).fetchone():
            db.execute("INSERT INTO conversations(id,awb,status,started_at,resolved_at,last_customer_at) VALUES(?,?,?,?,?,?)",
                       (slot_cid, slot_awb, "resolved", demo_time, demo_time, demo_time))
            for sender, text in (
                ("agent", "Hi Ananya, we could not reach you for delivery. Would you like to re-attempt tomorrow evening?"),
                ("customer", "Haan, kal shaam theek hai. Haan sahi hai."),
                ("agent", "Confirmed. Your re-attempt request has been recorded."),
            ):
                db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)",
                           (slot_cid, sender, text, demo_time))
            db.execute("UPDATE shipments SET conversation_id=? WHERE awb=?", (slot_cid, slot_awb))
            timeline(db, slot_awb, "slot", "[DEMO] Re-attempt confirmed for tomorrow evening", {"slot": "evening", "demo": True})

        delivered_awb = "DEMO-DLV-001"
        timeline(db, delivered_awb, "delivered", "[DEMO] TMS confirms successful delivery", {"source": "demo", "demo": True})

        human_awb = "DEMO-HUM-001"
        human_cid = "demo-conversation-human"
        if not db.execute("SELECT 1 FROM conversations WHERE id=?", (human_cid,)).fetchone():
            db.execute("INSERT INTO conversations(id,awb,status,started_at,last_customer_at) VALUES(?,?,?,?,?)",
                       (human_cid, human_awb, "open", demo_time, demo_time))
            for sender, text in (
                ("agent", "Hi Rohan, how would you like us to help with the delivery?"),
                ("customer", "Kal shaam? Nahi, kuch samajh nahi aa raha. Baar-baar kya pooch rahe ho?"),
            ):
                db.execute("INSERT INTO messages(conversation_id,sender,text,created_at) VALUES(?,?,?,?)",
                           (human_cid, sender, text, demo_time))
            db.execute("UPDATE shipments SET conversation_id=? WHERE awb=?", (human_cid, human_awb))
            record_intervention(db, human_awb, "[DEMO] Customer repeated an ambiguous delivery request")

        rto_awb = "DEMO-RTO-001"
        timeline(db, rto_awb, "rto", "[DEMO] Customer confirmed that the parcel should be returned", {"demo": True})

        opt_awb = "DEMO-OPT-001"
        db.execute("INSERT OR IGNORE INTO customer_optouts(customer_key,created_at) VALUES(?,?)",
                   (hashlib.sha256("98765000008".encode("utf-8")).hexdigest(), demo_time))
        timeline(db, opt_awb, "stop", "[DEMO] Customer STOP opt-out recorded", {"demo": True})

    return inserted


# Demo shipment seeding is opt-in and runs after route/helper definitions are loaded.
if os.getenv("LOAD_DEMO_SHIPMENTS", "false").lower() in {"true", "1", "yes"}:
    seed_demo_shipments()
