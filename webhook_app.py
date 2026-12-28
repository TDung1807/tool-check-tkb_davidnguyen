"""FastAPI Telegram webhook backed directly by Google Calendar.

This is the production-friendly replacement for long polling:
- Telegram sends updates to POST /telegram/webhook
- The app previews AI-extracted appointments and writes only after confirmation
- The appointment is inserted into Google Calendar

Environment variables:
    TELEGRAM_BOT_TOKEN
    TELEGRAM_WEBHOOK_URL (optional; public HTTPS URL for auto-register)
    TELEGRAM_WEBHOOK_SECRET (required secret token checked on incoming requests)
    GEMINI_API_KEY (optional; Smart Paste falls back to /add when absent)
"""

from __future__ import annotations

import hmac
import datetime as dt
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import requests
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Response

from calendar_sync import (
    SYNC_SOURCE_DEADLINE,
    SYNC_SOURCE_EXAM,
    CalendarConfigurationError,
    CalendarPersistenceError,
    fetch_events_from_calendar,
    fetch_tagged_calendar_events,
    find_tagged_calendar_event,
    insert_calendar_event,
    sync_schedule_week_to_google_calendar,
)
import crypto
from tdtu import fetch_portal_snapshot
from gemini_parser import DEFAULT_MODEL, FALLBACK_MODEL, parse_events_with_gemini
from smart_paste import (
    SMART_PASTE_MAX_INPUT_CHARS,
    SmartPasteBatch,
    SmartPasteBatchStatus,
    SmartPasteClarificationError,
    SmartPasteStateConflict,
    SmartPasteStateStore,
    SmartPasteValidationError,
    smart_paste_fingerprint,
    validate_smart_paste_payload,
)
from telegram_mvp_bot import (
    ADD_FORM_CANCEL_CALLBACK,
    ADD_FORM_DONE_CALLBACK,
    ADD_FORM_EDIT_DATE_CALLBACK,
    ADD_FORM_EDIT_JOB_CALLBACK,
    ADD_FORM_EDIT_TIME_CALLBACK,
    ADD_FORM_EDIT_WHERE_CALLBACK,
    ADD_FORM_SKIP_WHERE_CALLBACK,
    ADD_FORM_TOGGLE_DURATION_CALLBACK,
    ADD_FORM_TOGGLE_REMINDER_CALLBACK,
    SMART_PASTE_ADD_ALL_CALLBACK,
    SMART_PASTE_ADD_PREFIX,
    SMART_PASTE_CANCEL_CALLBACK,
    SMART_PASTE_CANCEL_PREFIX,
    SMART_PASTE_RETRY_PREFIX,
    TelegramDeliveryError,
    _advance_add_form_state,
    _build_add_appointment_from_form,
    _build_add_form_keyboard,
    _build_add_form_raw_input,
    _build_add_form_review_text,
    _build_appointment_confirmation,
    _build_deadline_detail_text,
    _build_deadline_keyboard,
    _build_deadline_list_text,
    _build_exam_list_text,
    _build_schedule_text,
    _build_smart_paste_keyboard,
    _build_smart_paste_preview_text,
    _build_smart_paste_retry_keyboard,
    _build_today_appointments_text,
    _is_add_form_complete,
    _new_add_form_state,
    _normalize_chat_id,
    _parse_schedule_day_arg,
    _send_add_form_step,
    _send_text,
    _send_text_with_keyboard,
    _skip_add_form_optional_step,
)
from time_utils import local_today, period_shift, period_time_range

logger = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)

WEBHOOK_PATH = "/telegram/webhook"
HEALTH_PATH = "/health"
WEBHOOK_INFO_PATH = "/telegram/webhook/info"
GEMINI_HEALTH_PATH = "/gemini/health"
_TELEGRAM_URL_TOKEN_RE = re.compile(r"(https://api\.telegram\.org/bot)[^/\s]+", re.IGNORECASE)
_TELEGRAM_PATH_TOKEN_RE = re.compile(r"(/bot)[^/\s]+", re.IGNORECASE)
_WEBHOOK_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_ADD_FORM_STATES: dict[str, dict[str, object]] = {}
_SMART_PASTE_STATES = SmartPasteStateStore()
_SCHEDULE_PREVIEWS: dict[str, dict[str, object]] = {}
SCHEDULE_SYNC_PREFIX = "schedule_sync:"
SCHEDULE_CANCEL_PREFIX = "schedule_cancel:"

ADD_ONLY_GUIDANCE_TEXT = "Bạn có thể dán lịch tự nhiên để xem trước, hoặc dùng /add để nhập từng mục thủ công."
MENU_CALLBACK_PREFIX = "menu:"
MENU_TODAY_CALLBACK = f"{MENU_CALLBACK_PREFIX}today"
MENU_SCHEDULE_CALLBACK = f"{MENU_CALLBACK_PREFIX}schedule"
MENU_DEADLINE_CALLBACK = f"{MENU_CALLBACK_PREFIX}deadline"
MENU_EXAM_CALLBACK = f"{MENU_CALLBACK_PREFIX}exam"
MENU_ADD_CALLBACK = f"{MENU_CALLBACK_PREFIX}add"
MENU_SETTINGS_CALLBACK = f"{MENU_CALLBACK_PREFIX}settings"
# Backward-compatible name for callers/tests that still import this constant.
MENU_STATUS_CALLBACK = MENU_SETTINGS_CALLBACK
SETTINGS_STATUS_CALLBACK = "settings:status"
SETTINGS_LOGOUT_CALLBACK = "settings:logout"
SETTINGS_BACK_CALLBACK = "settings:back"
START_HELP_TEXT = (
    "Chào bạn! Mình có thể giúp bạn xem lịch học, lịch thi, deadline "
    "và thêm lịch cá nhân.\n\n"
    "Bạn chọn một mục bên dưới hoặc dùng lệnh /today, /schedule, /deadline, "
    "/exam, /add.\n\n"
    "Bạn cũng có thể dán tin nhắn tự nhiên, ví dụ: "
    "Mai 14h họp nhóm ở B402. Mình sẽ xem trước và chỉ lưu khi bạn xác nhận."
)


def _build_main_menu_keyboard(setup_url: str | None = None) -> dict[str, list[list[dict[str, str]]]]:
    """primary menu"""
    keyboard = []
    if setup_url:
        keyboard.append([{"text": "🚀 Bắt đầu kết nối", "web_app": {"url": setup_url}}])
    keyboard.extend([
        [
            {"text": "Lịch hôm nay", "callback_data": MENU_TODAY_CALLBACK},
            {"text": "Lịch tuần này", "callback_data": MENU_SCHEDULE_CALLBACK},
        ],
        [
            {"text": "Deadline", "callback_data": MENU_DEADLINE_CALLBACK},
            {"text": "Lịch thi", "callback_data": MENU_EXAM_CALLBACK},
        ],
        [
            {"text": "Thêm lịch", "callback_data": MENU_ADD_CALLBACK},
            {"text": "Cài đặt", "callback_data": MENU_SETTINGS_CALLBACK},
        ],
    ])
    return {"inline_keyboard": keyboard}


def _build_settings_keyboard() -> dict[str, list[list[dict[str, str]]]]:
    return {
        "inline_keyboard": [
            [{"text": " Trạng thái kết nối", "callback_data": SETTINGS_STATUS_CALLBACK}],
            [{"text": " Đăng xuất tất cả", "callback_data": SETTINGS_LOGOUT_CALLBACK}],
            [{"text": " Quay lại", "callback_data": SETTINGS_BACK_CALLBACK}],
        ]
    }


def _build_status_text(user: db.User | None = None) -> str:
    """Explain which integrations are ready without exposing credentials."""
    tdtu_ok = False
    google_ok = False
    if user:
        tdtu_ok = bool(user.has_tdtu)
        google_ok = bool(user.google_refresh_token and user.google_calendar_id)
        
    checks = [
        ("TDTU", tdtu_ok),
        ("Google Calendar", google_ok),
        ("Smart Paste (AI)", bool(os.environ.get("GEMINI_API_KEY", "").strip())),
    ]
    lines = ["⚙️ Trạng thái kết nối:", ""]
    for name, ready in checks:
        lines.append(f"{'✅' if ready else '⚠️'} {name}: {'Đã kết nối' if ready else 'Chưa kết nối'}")
    return "\n".join(lines)


def _week_start(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def _build_week_schedule_text(rows: list[dict], week_start: dt.date, week_end: dt.date) -> str:
    lines = [
        f"Lịch học tuần {week_start:%d/%m/%Y}–{week_end:%d/%m/%Y}",
        "",
    ]
    if not rows:
        lines.append("Cổng TDTU chưa có buổi học nào trong tuần trên.")
        return "\n".join(lines)
    by_date: dict[str, list[dict]] = {}
    for row in rows:
        by_date.setdefault(str(row.get("session_date") or "Chưa rõ ngày"), []).append(row)
    for date_key in sorted(by_date):
        try:
            label = dt.date.fromisoformat(date_key).strftime("%A %d/%m")
        except ValueError:
            label = date_key
        lines.append(f"{label}")
        for row in sorted(by_date[date_key], key=lambda x: str(x.get("start_time") or x.get("start_period") or "")):
            subject = str(row.get("subject_name") or "Môn học")
            computed_times = period_time_range(row.get("start_period"), row.get("end_period"))
            start = str(row.get("start_time") or (computed_times[0] if computed_times else "")).strip()[:5]
            end = str(row.get("end_time") or (computed_times[1] if computed_times else "")).strip()[:5]
            time_text = f"{start}–{end}" if start and end else "chưa rõ giờ"
            shift = row.get("shift") or period_shift(row.get("start_period"))
            slot_text = f"Ca {shift} · {time_text}" if shift else time_text
            room = f" · {row.get('room')}" if row.get("room") else ""
            status = str(row.get("status") or "scheduled").lower()
            marker = " ⚠️" if status in {"absent", "cancelled", "moved"} else ""
            lines.append(f"• {slot_text} · {subject}{room}{marker}")
        lines.append("")
    return "\n".join(lines).rstrip()


def _schedule_preview_keyboard(token: str) -> dict[str, list[list[dict[str, str]]]]:
    return {"inline_keyboard": [[
        {"text": "Đồng bộ vào Google Calendar", "callback_data": f"{SCHEDULE_SYNC_PREFIX}{token}"},
        {"text": "Bỏ qua", "callback_data": f"{SCHEDULE_CANCEL_PREFIX}{token}"},
    ]]}


def _crawl_week_schedule(user: db.User) -> tuple[list[dict], dt.date, dt.date]:
    password = crypto.decrypt(user.encrypted_pass)
    current_start = _week_start(local_today())
    snapshot = fetch_portal_snapshot(
        user.mssv, password, weeks_ahead=1, expected_week_start=current_start, schedule_only=True,
    )
    if not snapshot.schedule.success or snapshot.schedule.data is None:
        raise RuntimeError(snapshot.schedule.error or "Không lấy được lịch học từ cổng TDTU.")
    # Semester rollover can return the first teaching week of the next term.
    rows = snapshot.schedule.data
    week_start = snapshot.schedule_window[0].date() if snapshot.schedule_window else current_start
    if week_start < current_start or any(
        _week_start(dt.date.fromisoformat(row["session_date"])) != week_start for row in rows
    ):
        raise ValueError("Dữ liệu lịch học đã cũ hoặc không khớp với tuần trên cổng TDTU.")
    return rows, week_start, week_start + dt.timedelta(days=6)


def _request_week_schedule(
    token: str, chat_id: str, user: db.User, tasks: BackgroundTasks | None, received_at: float | None = None,
) -> None:
    """Acknowledge the webhook before waiting for the school's SSO redirects."""
    _SCHEDULE_PREVIEWS.pop(chat_id, None)
    queued_at = time.perf_counter()
    if received_at is not None:
        logger.info("[schedule.preview.timing] preparation_ms=%.1f", (queued_at - received_at) * 1000)
    if tasks is not None:
        tasks.add_task(_send_week_schedule_preview, token, chat_id, user, received_at, queued_at)
    else:
        _send_week_schedule_preview(token, chat_id, user, received_at, queued_at)


def _send_week_schedule_preview(
    token: str, chat_id: str, user: db.User, received_at: float | None = None, queued_at: float | None = None,
) -> None:
    started = time.perf_counter()
    if queued_at is not None:
        logger.info("[schedule.preview.timing] queue_ms=%.1f", (started - queued_at) * 1000)
    try:
        rows, week_start, week_end = _crawl_week_schedule(user)
    except Exception:
        logger.exception("Could not crawl weekly schedule for user %s", user.telegram_id)
        logger.info("[schedule.preview.timing] result=fetch_error elapsed_ms=%.1f", (time.perf_counter() - started) * 1000)
        _send_text(token, chat_id, "⚠️ Không lấy được lịch học từ cổng TDTU. Bạn thử lại sau nhé.")
        return
    text = _build_week_schedule_text(rows, week_start, week_end)
    if week_start > local_today():
        text = "Cổng TDTU trả về lịch của một tuần sắp tới.\n\n" + text
    keyboard = None
    if rows and user.has_google:
        preview_token = uuid.uuid4().hex
        _SCHEDULE_PREVIEWS[chat_id] = {
            "token": preview_token,
            "rows": rows,
            "week_start": week_start,
            "week_end": week_end,
            "user_id": user.telegram_id,
            "mssv": user.mssv,
            "calendar_id": user.google_calendar_id,
        }
        text += "\n\nBạn có muốn đồng bộ tuần trên vào Google Calendar không?"
        keyboard = _schedule_preview_keyboard(preview_token)
    send_started = time.perf_counter()
    try:
        if keyboard is None:
            _send_text(token, chat_id, text)
        else:
            _send_text_with_keyboard(token, chat_id, text, keyboard)
    except Exception:
        logger.info("[schedule.preview.timing] result=send_error elapsed_ms=%.1f", (time.perf_counter() - started) * 1000)
        raise
    logger.info(
        "[schedule.preview.timing] result=success send_ms=%.1f total_ms=%.1f",
        (time.perf_counter() - send_started) * 1000,
        (time.perf_counter() - (received_at if received_at is not None else started)) * 1000,
    )


def _build_start_message(user: db.User | None) -> str:
    """/start response with connection status shown immediately."""
    lines = [START_HELP_TEXT, "", _build_status_text(user)]
    if not user or not user.is_fully_setup:
        lines.extend(
            [
                "",
                "Hãy bấm *🚀 Bắt đầu kết nối* để cài đặt TDTU và Google Calendar.",
            ]
        )
    return "\n".join(lines)


def _send_main_menu(token: str, chat_id: str, *, prefix: str | None = None) -> None:
    text = prefix or START_HELP_TEXT
    _send_text_with_keyboard(token, chat_id, text, _build_main_menu_keyboard())


def _telegram_api(token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{token}/{method}"


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


import json
from pydantic import BaseModel
from fastapi.responses import FileResponse, RedirectResponse

import db
from telegram_auth import verify_init_data, InitDataError
from google_oauth import build_auth_url, exchange_code, get_calendar_service

def _load_env() -> tuple[str, str, str | None]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    webhook_url = os.environ.get("TELEGRAM_WEBHOOK_URL", "").strip()
    webhook_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip() or None

    if not token:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN.")
    if not webhook_secret or not _WEBHOOK_SECRET_RE.fullmatch(webhook_secret):
        raise RuntimeError("Missing or invalid TELEGRAM_WEBHOOK_SECRET.")

    return token, webhook_url, webhook_secret


class TDTUSetupRequest(BaseModel):
    init_data: str
    mssv: str
    password: str


def _safe_url_label(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        return "<invalid-url>"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _redact_telegram_error(value: object) -> str:
    redacted = _TELEGRAM_URL_TOKEN_RE.sub(r"\1[redacted]", str(value))
    return _TELEGRAM_PATH_TOKEN_RE.sub(r"\1[redacted]", redacted)


def _telegram_post(token: str, method: str, payload: dict[str, object] | None = None) -> dict[str, object]:
    try:
        response = requests.post(
            _telegram_api(token, method),
            json=payload or {},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise TelegramDeliveryError(
            f"Telegram {method} request failed: {_redact_telegram_error(exc)}"
        ) from exc
    try:
        result = response.json()
    except ValueError:
        raise TelegramDeliveryError(f"Telegram {method} returned invalid JSON.")

    if not response.ok or not isinstance(result, dict) or not result.get("ok"):
        raise TelegramDeliveryError(
            f"Telegram {method} failed with HTTP {response.status_code}.",
            status_code=response.status_code,
        )
    return result


def _get_webhook_info(token: str) -> dict[str, object]:
    return _telegram_post(token, "getWebhookInfo")


def _sanitize_webhook_info(info: dict[str, object]) -> dict[str, object]:
    result = info.get("result") if isinstance(info.get("result"), dict) else {}
    assert isinstance(result, dict)
    return {
        "ok": bool(info.get("ok")),
        "url": _safe_url_label(str(result.get("url") or "")) if result.get("url") else None,
        "pending_update_count": result.get("pending_update_count", 0),
        "last_error_message": _redact_telegram_error(result.get("last_error_message"))
        if result.get("last_error_message")
        else None,
    }


def _register_webhook(token: str, webhook_url: str, webhook_secret: str | None) -> None:
    if _safe_url_label(webhook_url) == "<invalid-url>":
        raise RuntimeError("TELEGRAM_WEBHOOK_URL must be an HTTPS URL.")
    payload: dict[str, object] = {
        "url": webhook_url,
        "allowed_updates": ["message", "callback_query"],
        "drop_pending_updates": False,
    }
    payload["secret_token"] = webhook_secret

    logger.info(
        "Registering Telegram webhook url=%s secret_set=%s",
        _safe_url_label(webhook_url),
        bool(webhook_secret),
    )
    result = _telegram_post(token, "setWebhook", payload)

    logger.info("Telegram webhook registered: %s", result.get("description") or "ok")
    try:
        logger.info("Telegram webhook info: %s", _sanitize_webhook_info(_get_webhook_info(token)))
    except (TelegramDeliveryError, requests.RequestException, RuntimeError) as exc:
        logger.warning("Could not fetch Telegram webhook info after registration: %s", type(exc).__name__)


def _register_command_menu(token: str) -> None:
    commands = [
        {"command": "start", "description": "Hướng dẫn sử dụng bot"},
        {"command": "today", "description": "Xem lịch hẹn hôm nay"},
        {"command": "schedule", "description": "Xem lịch học"},
        {"command": "deadline", "description": "Xem deadline eLearning"},
        {"command": "exam", "description": "Xem lịch thi 90 ngày tới"},
        {"command": "add", "description": "Thêm lịch hẹn theo mẫu"},
        {"command": "status", "description": "Kiểm tra trạng thái kết nối"},
    ]
    result = _telegram_post(token, "setMyCommands", {"commands": commands})
    if not result.get("ok"):
        raise RuntimeError(f"Failed to register Telegram command menu: {result}")
    logger.info("Telegram command menu registered with %d command(s).", len(commands))


def _delete_webhook(token: str) -> None:
    try:
        _telegram_post(token, "deleteWebhook", {"drop_pending_updates": False})
        logger.info("Telegram webhook deleted.")
    except (TelegramDeliveryError, requests.RequestException) as exc:
        logger.warning("Could not delete webhook cleanly: %s", type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _load_dotenv()
    token, webhook_url, webhook_secret = _load_env()

    if webhook_url:
        _register_webhook(token, webhook_url, webhook_secret)
    else:
        logger.info("TELEGRAM_WEBHOOK_URL not set; webhook auto-registration skipped.")

    try:
        _register_command_menu(token)
    except (TelegramDeliveryError, requests.RequestException, RuntimeError) as exc:
        logger.warning("Command menu registration failed: %s", type(exc).__name__)

    yield

    # Keep shutdown gentle; do not force delete webhook unless explicitly desired.
    if os.environ.get("TELEGRAM_DELETE_WEBHOOK_ON_SHUTDOWN", "").strip().lower() in {"1", "true", "yes"}:
        _delete_webhook(token)


app = FastAPI(lifespan=lifespan)


@app.get("/", include_in_schema=False)
def public_home():
    """Public information for users connecting Google Calendar."""
    return FileResponse("static/home.html")


@app.get("/privacy", include_in_schema=False)
def public_privacy():
    """Explain the data used by the bot and its integrations."""
    return FileResponse("static/privacy.html")


@app.get(HEALTH_PATH)
def health(response: Response) -> dict[str, str]:
    revision = os.environ.get("RENDER_GIT_COMMIT", "")
    if re.fullmatch(r"[0-9a-f]{40}", revision):
        response.headers["X-Bot-Revision"] = revision[:12]
    return {"status": "ok"}


@app.get(WEBHOOK_INFO_PATH)
def webhook_info(
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, object]:
    token, _, webhook_secret = _load_env()
    if not webhook_secret or not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, webhook_secret
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return _sanitize_webhook_info(_get_webhook_info(token))


@app.get(GEMINI_HEALTH_PATH)
def gemini_health(
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, object]:
    _, _, webhook_secret = _load_env()
    if not webhook_secret or not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, webhook_secret
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    api_key_set = bool(os.environ.get("GEMINI_API_KEY", "").strip())
    sdk_available = False
    sdk_name: str | None = None
    try:
        import google.genai
        sdk_available = True
        sdk_name = "google-genai"
    except ImportError:
        try:
            import google.generativeai  # noqa: F401
            sdk_available = True
            sdk_name = "google-generativeai-legacy"
        except ImportError:
            pass
    return {
        "api_key_set": api_key_set,
        "sdk_available": sdk_available,
        "sdk": sdk_name,
        "model": DEFAULT_MODEL,
        "fallback_model": FALLBACK_MODEL,
    }


@app.get("/app")
def serve_mini_app():
    """Serve the Mini App HTML."""
    return FileResponse("static/app.html")


@app.post("/api/setup/tdtu")
def setup_tdtu(body: TDTUSetupRequest):
    """Step 1: Save TDTU credentials."""
    token, _, _ = _load_env()
    
    try:
        user_data = verify_init_data(body.init_data, token)
        telegram_id = user_data["id"]
        username = user_data.get("username")
    except InitDataError as exc:
        logger.warning(f"Invalid initData: {exc}")
        raise HTTPException(status_code=401, detail="Xác thực Telegram thất bại.")

    # Validate TDTU login
    try:
        from tdtu import TDTUAuthenticationError, TDTUClient
        # TDTUClient receives credentials at construction time and login()
        # performs the network authentication without arguments.
        with TDTUClient(body.mssv, body.password):
            pass
    except TDTUAuthenticationError as exc:
        # The portal uses a specific failure result for invalid credentials.
        # Other authentication errors (network/protocol/redirect failures)
        # should remain a generic service error for the Mini App.
        if str(exc).startswith("Login failed with code:"):
            raise HTTPException(
                status_code=401,
                detail="Sai MSSV hoặc mật khẩu.",
            ) from exc
        logger.error("TDTU authentication service error for %s: %s", telegram_id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Lỗi kết nối tới TDTU. Vui lòng thử lại sau.") from exc
    except Exception as exc:
        logger.error(f"Error checking TDTU login for {telegram_id}: {exc}")
        raise HTTPException(status_code=500, detail="Lỗi kết nối tới TDTU. Vui lòng thử lại sau.")

    # Encrypt & Save
    encrypted_pass = crypto.encrypt(body.password)
    db.upsert_user(
        telegram_id, 
        mssv=body.mssv, 
        encrypted_pass=encrypted_pass,
        telegram_username=username
    )
    
    return {"success": True}


@app.get("/api/setup/google")
def setup_google(state: str):
    """Step 2a: Redirect to Google OAuth Consent."""
    token, _, _ = _load_env()
    
    try:
        user_data = verify_init_data(state, token)
        telegram_id = user_data["id"]
    except InitDataError:
        raise HTTPException(status_code=401, detail="Xác thực Telegram thất bại.")
        
    user = db.get_user(telegram_id)
    if not user or not user.has_tdtu:
        raise HTTPException(status_code=400, detail="Vui lòng kết nối tài khoản portal trước.")
        
    # Redirect URL matches our callback endpoint
    host = os.environ.get("TELEGRAM_WEBHOOK_URL", "").replace("/telegram/webhook", "")
    redirect_uri = f"{host}/api/setup/google/callback"
    
    auth_url = build_auth_url(telegram_id, redirect_uri)
    return RedirectResponse(auth_url)


@app.get("/api/setup/google/callback")
def google_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Step 2b: Handle Google OAuth Callback."""
    if error == "access_denied":
        raise HTTPException(status_code=400, detail="Bạn đã hủy quyền kết nối Google Calendar.")
    if not code or not state:
        raise HTTPException(status_code=400, detail="Google OAuth callback thiếu code hoặc state.")

    host = os.environ.get("TELEGRAM_WEBHOOK_URL", "").replace("/telegram/webhook", "")
    redirect_uri = f"{host}/api/setup/google/callback"
    
    try:
        refresh_token, calendar_id = exchange_code(code, state, redirect_uri)
        
        telegram_id_str = crypto.decrypt(state)
        telegram_id = int(telegram_id_str)
        
        encrypted_refresh_token = crypto.encrypt(refresh_token)
        
        db.upsert_user(
            telegram_id,
            google_refresh_token=encrypted_refresh_token,
            google_calendar_id=calendar_id
        )
        
        # Send confirmation message to user
        token, _, _ = _load_env()
        text = "✅ *Kết nối thành công!*\n\nTài khoản portal và google của bạn đã được kết nối với hệ thống.\nHàng ngày vào lúc 5h sáng, bot sẽ tự động kiểm tra lịch mới nhất rồi thông báo cho bạn và cập nhật Google Calendar nếu có thay đổi.\n\nDùng lệnh /today, /schedule, hoặc /exam để xem ngay."
        try:
            _send_text_with_keyboard(token, str(telegram_id), text, _build_main_menu_keyboard())
        except Exception:
            pass
            
        # OAuth usually finishes in the system browser. Return to the bot's
        # Telegram chat link so the user lands back in the chat automatically.
        try:
            bot_username = str(((_telegram_post(token, "getMe").get("result") or {}).get("username") or "")).strip()
        except Exception:
            logger.warning("Could not resolve bot username for Telegram deep link.")
            bot_username = ""
        if bot_username:
            return RedirectResponse(f"https://t.me/{bot_username}")
        return RedirectResponse("/app?google=success")
    except ValueError as exc:
        logger.warning("Google OAuth callback rejected: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Google OAuth callback error type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=400,
            detail=(
                "Không thể kết nối Google Calendar. Hãy kiểm tra Google Calendar API, "
                "redirect URI và thử lại."
            ),
        ) from exc



def _get_setup_url() -> str:
    host = os.environ.get("TELEGRAM_WEBHOOK_URL", "").replace("/telegram/webhook", "")
    return f"{host}/app"

def _require_user(token: str, chat_id: str, *, portal_only: bool = False) -> db.User | None:
    """A read-only portal preview does not need a linked Google Calendar."""
    user = db.get_user(int(chat_id))
    if not user or not (user.has_tdtu if portal_only else user.is_fully_setup):
        services = "cổng TDTU" if portal_only else "cổng TDTU và Google Calendar"
        text = f"⚠️ Bạn cần kết nối với {services}.\nVui lòng bấm nút bên dưới để tiến hành kết nối."
        _send_text_with_keyboard(token, chat_id, text, _build_main_menu_keyboard(_get_setup_url()))
        return None
    return user

def _get_cal_kwargs(user: db.User) -> dict:
    return {
        "calendar_service": get_calendar_service(user.google_refresh_token),
        "calendar_id": user.google_calendar_id
    }


def _update_key(payload: dict) -> str | None:
    update_id = payload.get("update_id")
    if update_id is not None:
        return f"update:{update_id}"
    callback = payload.get("callback_query") or {}
    callback_id = callback.get("id")
    if callback_id:
        return f"callback:{callback_id}"
    message = payload.get("message") or {}
    message_id = message.get("message_id")
    chat_id = _normalize_chat_id((message.get("chat") or {}).get("id"))
    if message_id and chat_id:
        return f"message:{chat_id}:{message_id}"
    return None


def _callback_message_id(callback_query: dict) -> str | None:
    message_id = ((callback_query.get("message") or {}).get("message_id"))
    return str(message_id) if message_id is not None else None


def _answer_callback(token: str, callback_query: dict, *, text: str | None = None) -> None:
    callback_id = callback_query.get("id")
    if not callback_id:
        return
    payload: dict[str, object] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
    try:
        _telegram_post(token, "answerCallbackQuery", payload)
    except TelegramDeliveryError as exc:
        logger.warning("Could not answer Telegram callback: %s", type(exc).__name__)


def _message_id_from_telegram_result(result: dict[str, object]) -> str | None:
    value = result.get("result")
    if not isinstance(value, dict) or value.get("message_id") is None:
        return None
    return str(value.get("message_id"))


def _event_dicts(batch: SmartPasteBatch) -> list[dict[str, object]]:
    return [
        {
            "title": item.event.title,
            "appointment_date": item.event.appointment_date,
            "start_time": item.event.start_time,
            "end_time": item.event.end_time,
            "location": item.event.location,
            "note": item.event.note,
        }
        for item in batch.events
    ]


def _build_smart_paste_result_text(batch: SmartPasteBatch) -> str:
    succeeded = [item.event.title for item in batch.events if item.status == "succeeded"]
    failed = [item.event.title for item in batch.events if item.status == "failed"]
    if batch.status == SmartPasteBatchStatus.COMPLETED:
        lines = [f"✅ Đã thêm {len(succeeded)} lịch vào Google Calendar:"]
        lines.extend(f"- {title}" for title in succeeded)
        return "\n".join(lines)
    if succeeded:
        lines = [f"⚠️ Đã thêm {len(succeeded)}/{len(batch.events)} lịch vào Google Calendar."]
        lines.append("Các lịch chưa thêm được:")
        lines.extend(f"- {title}" for title in failed)
        lines.append("Bạn có thể thử lại các lịch lỗi hoặc hủy phần còn lại.")
        return "\n".join(lines)
    lines = ["❌ Chưa thêm được lịch nào vào Google Calendar."]
    lines.append("Các lịch chưa thêm được:")
    lines.extend(f"- {item.event.title}" for item in batch.events if item.status == "failed")
    lines.append("Bạn có thể thử lại hoặc hủy các lịch còn lại.")
    return "\n".join(lines)


def _clear_inline_keyboard(token: str, chat_id: str, message_id: str | None) -> None:
    if not message_id:
        return
    try:
        _telegram_post(
            token,
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}},
        )
    except TelegramDeliveryError as exc:
        logger.debug("Could not clear Smart Paste keyboard: %s", type(exc).__name__)


def _edit_or_send_add_form_review(
    token: str,
    chat_id: str,
    state: dict[str, object],
    message_id: str | int | None = None,
) -> None:
    text = _build_add_form_review_text(state)
    keyboard = _build_add_form_keyboard(state)
    if message_id:
        try:
            _telegram_post(
                token,
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": int(message_id),
                    "text": text,
                    "reply_markup": keyboard,
                },
            )
            return
        except (TelegramDeliveryError, ValueError) as exc:
            logger.debug("editMessageText failed, falling back to send: %s", type(exc).__name__)
    _send_text_with_keyboard(token, chat_id, text, keyboard)


def _parse_smart_paste_callback(data: str, chat_id: str) -> tuple[str, str | None]:
    if data == SMART_PASTE_ADD_ALL_CALLBACK:
        batch = _SMART_PASTE_STATES.active_batch_for_chat(chat_id)
        # Compatibility for pre-hardening buttons only when no preview message
        # was recorded; real new previews always carry a batch-specific token.
        if batch and batch.fingerprint == "legacy":
            return "add", batch.batch_id
        return "unknown", None
    if data == SMART_PASTE_CANCEL_CALLBACK:
        batch = _SMART_PASTE_STATES.active_batch_for_chat(chat_id)
        if batch and batch.fingerprint == "legacy":
            return "cancel", batch.batch_id
        return "unknown", None
    for prefix, action in (
        (SMART_PASTE_ADD_PREFIX, "add"),
        (SMART_PASTE_RETRY_PREFIX, "retry"),
        (SMART_PASTE_CANCEL_PREFIX, "cancel"),
    ):
        if data.startswith(prefix):
            batch_id = data[len(prefix) :]
            if re.fullmatch(r"[0-9a-f]{32}", batch_id):
                return action, batch_id
            return "unknown", None
    return "unknown", None


@app.post(WEBHOOK_PATH)
def telegram_webhook(
    payload: dict,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
    background_tasks: BackgroundTasks = None,
) -> dict[str, bool]:
    received_at = time.perf_counter()
    token, _, webhook_secret = _load_env()
    if not webhook_secret or not x_telegram_bot_api_secret_token or not hmac.compare_digest(
        x_telegram_bot_api_secret_token, webhook_secret
    ):
        raise HTTPException(status_code=401, detail="Invalid webhook secret token")

    chat_id = ""
    try:
        callback_query = payload.get("callback_query") or {}
        if callback_query:
            message = callback_query.get("message") or {}
            chat_id = _normalize_chat_id((message.get("chat") or {}).get("id"))
            if not chat_id:
                return {"ok": True}

            data = str(callback_query.get("data") or "")
            if data in {
                MENU_TODAY_CALLBACK,
                MENU_SCHEDULE_CALLBACK,
                MENU_DEADLINE_CALLBACK,
                MENU_EXAM_CALLBACK,
                MENU_ADD_CALLBACK,
                MENU_SETTINGS_CALLBACK,
            }:
                callback_started = time.perf_counter()
                _answer_callback(token, callback_query)
                if data == MENU_SCHEDULE_CALLBACK:
                    logger.info("[schedule.preview.timing] callback_ms=%.1f", (time.perf_counter() - callback_started) * 1000)
                if data == MENU_SETTINGS_CALLBACK:
                    _send_text_with_keyboard(token, chat_id, "⚙️ Cài đặt", _build_settings_keyboard())
                    return {"ok": True}
                    
                lookup_started = time.perf_counter()
                user = _require_user(token, chat_id, portal_only=data == MENU_SCHEDULE_CALLBACK)
                if data == MENU_SCHEDULE_CALLBACK:
                    logger.info("[schedule.preview.timing] user_lookup_ms=%.1f", (time.perf_counter() - lookup_started) * 1000)
                if not user:
                    return {"ok": True}
                if data == MENU_SCHEDULE_CALLBACK:
                    _request_week_schedule(token, chat_id, user, background_tasks, received_at)
                    return {"ok": True}

                cal_kwargs = _get_cal_kwargs(user)

                if data == MENU_TODAY_CALLBACK:
                    classes, appointments, exams = fetch_events_from_calendar(local_today(), **cal_kwargs)
                    rows = [*classes, *appointments, *exams]
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        _build_today_appointments_text(rows),
                        _build_main_menu_keyboard(),
                    )
                elif data == MENU_DEADLINE_CALLBACK:
                    rows = fetch_tagged_calendar_events(SYNC_SOURCE_DEADLINE, **cal_kwargs)
                    keyboard = _build_deadline_keyboard(rows)
                    markup = keyboard if rows and keyboard["inline_keyboard"] else _build_main_menu_keyboard()
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        _build_deadline_list_text(rows),
                        markup,
                    )
                elif data == MENU_EXAM_CALLBACK:
                    rows = fetch_tagged_calendar_events(SYNC_SOURCE_EXAM, **cal_kwargs)
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        _build_exam_list_text(rows),
                        _build_main_menu_keyboard(),
                    )
                elif data == MENU_ADD_CALLBACK:
                    active = _SMART_PASTE_STATES.active_batch_for_chat(chat_id)
                    if active:
                        _SMART_PASTE_STATES.cancel(chat_id, active.batch_id)
                    state = _new_add_form_state()
                    _ADD_FORM_STATES[chat_id] = state
                    _send_add_form_step(token, chat_id, state, prefix="Bắt đầu form thêm lịch.")
                else:
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        _build_status_text(),
                        _build_main_menu_keyboard(),
                    )
                return {"ok": True}

            if data in {SETTINGS_STATUS_CALLBACK, SETTINGS_LOGOUT_CALLBACK, SETTINGS_BACK_CALLBACK}:
                _answer_callback(token, callback_query)
                if data == SETTINGS_BACK_CALLBACK:
                    user = db.get_user(int(chat_id))
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        START_HELP_TEXT,
                        _build_main_menu_keyboard(_get_setup_url() if not user or not user.is_fully_setup else None),
                    )
                    return {"ok": True}
                if data == SETTINGS_STATUS_CALLBACK:
                    user = db.get_user(int(chat_id))
                    _send_text_with_keyboard(token, chat_id, _build_status_text(user), _build_settings_keyboard())
                    return {"ok": True}
                try:
                    db.deactivate_user(int(chat_id))
                    _SCHEDULE_PREVIEWS.pop(chat_id, None)
                    _ADD_FORM_STATES.pop(chat_id, None)
                    _send_text_with_keyboard(
                        token,
                        chat_id,
                        "✅ Đã đăng xuất tất cả và xóa thông tin kết nối portal/Google Calendar khỏi bot.",
                        _build_main_menu_keyboard(_get_setup_url()),
                    )
                except Exception:
                    logger.exception("Could not log out user %s", chat_id)
                    _send_text(token, chat_id, "⚠️ Đăng xuất thất bại. Hãy thử lại.")
                return {"ok": True}

            if data.startswith("deadline:"):
                _answer_callback(token, callback_query)
                user = _require_user(token, chat_id)
                if not user:
                    return {"ok": True}
                selected = find_tagged_calendar_event(SYNC_SOURCE_DEADLINE, data.split(":", 1)[1], **_get_cal_kwargs(user))
                _send_text(token, chat_id, _build_deadline_detail_text(selected))
                return {"ok": True}

            if data.startswith((SCHEDULE_SYNC_PREFIX, SCHEDULE_CANCEL_PREFIX)):
                _answer_callback(token, callback_query)
                preview = _SCHEDULE_PREVIEWS.get(chat_id)
                action, preview_token = data.split(":", 1)
                if not preview or preview.get("token") != preview_token:
                    _send_text(token, chat_id, "Lịch xem trước đã hết hạn. Bạn dùng /schedule để xem lại nhé.")
                    return {"ok": True}
                _SCHEDULE_PREVIEWS.pop(chat_id, None)
                if action == "schedule_cancel":
                    _send_text(token, chat_id, "Đã bỏ qua đồng bộ lịch học.")
                    return {"ok": True}
                user = _require_user(token, chat_id)
                if not user:
                    return {"ok": True}
                if (
                    not preview["rows"]
                    or preview["week_end"] < local_today()
                    or preview["user_id"] != user.telegram_id
                    or preview["mssv"] != user.mssv
                    or preview["calendar_id"] != user.google_calendar_id
                ):
                    _send_text(token, chat_id, "Lịch xem trước đã hết hạn. Bạn dùng /schedule để xem lại nhé.")
                    return {"ok": True}
                try:
                    sync_schedule_week_to_google_calendar(
                        preview["rows"],
                        preview["week_start"],
                        preview["week_end"],
                        user.mssv,
                        **_get_cal_kwargs(user),
                    )
                except Exception:
                    logger.exception("On-demand weekly Calendar sync failed for user %s", user.telegram_id)
                    _send_text(token, chat_id, "⚠️ Không đồng bộ được lịch học vào Google Calendar.")
                    return {"ok": True}
                _send_text(
                    token, chat_id,
                    f"Đã đồng bộ lịch học từ {preview['week_start']:%d/%m/%Y} "
                    f"đến {preview['week_end']:%d/%m/%Y} vào Google Calendar.",
                )
                return {"ok": True}

            _answer_callback(token, callback_query)
            if data == ADD_FORM_CANCEL_CALLBACK:
                _ADD_FORM_STATES.pop(chat_id, None)
                callback_message_id = _callback_message_id(callback_query)
                _clear_inline_keyboard(token, chat_id, callback_message_id)
                _send_text(token, chat_id, "Đã hủy form thêm lịch.")
                return {"ok": True}

            if data == ADD_FORM_TOGGLE_DURATION_CALLBACK:
                state = _ADD_FORM_STATES.get(chat_id)
                if not state:
                    _send_text(token, chat_id, "Form đã hết hạn. Bạn dùng /add để tạo lại nhé.")
                    return {"ok": True}
                durations = [30, 60, 90, 120, 180]
                current_dur = int(state.get("duration_minutes") or 60)
                next_dur = durations[(durations.index(current_dur) + 1) % len(durations)] if current_dur in durations else 60
                state["duration_minutes"] = next_dur
                if state.get("time"):
                    from natural_regex_parser import _add_minutes_to_time
                    state["end_time"] = _add_minutes_to_time(str(state["time"]), next_dur)
                callback_message_id = _callback_message_id(callback_query)
                _edit_or_send_add_form_review(token, chat_id, state, callback_message_id)
                return {"ok": True}

            if data == ADD_FORM_TOGGLE_REMINDER_CALLBACK:
                state = _ADD_FORM_STATES.get(chat_id)
                if not state:
                    _send_text(token, chat_id, "Form đã hết hạn. Bạn dùng /add để tạo lại nhé.")
                    return {"ok": True}
                reminders = [15, 30, 60, 120, 180]
                current_rem = int(state.get("reminder_minutes") or 60)
                next_rem = reminders[(reminders.index(current_rem) + 1) % len(reminders)] if current_rem in reminders else 60
                state["reminder_minutes"] = next_rem
                callback_message_id = _callback_message_id(callback_query)
                _edit_or_send_add_form_review(token, chat_id, state, callback_message_id)
                return {"ok": True}

            if data in {ADD_FORM_EDIT_DATE_CALLBACK, ADD_FORM_EDIT_TIME_CALLBACK, ADD_FORM_EDIT_JOB_CALLBACK, ADD_FORM_EDIT_WHERE_CALLBACK}:
                state = _ADD_FORM_STATES.get(chat_id)
                if not state:
                    _send_text(token, chat_id, "Form đã hết hạn. Bạn dùng /add để tạo lại nhé.")
                    return {"ok": True}
                target = data.split(":")[-1]
                state["edit_target"] = target
                prompts = {
                    "date": "Nhập ngày mới cho lịch hẹn (Ví dụ: mai, thứ 6, 16/5 hoặc 2026-05-16):",
                    "time": "Nhập giờ mới cho lịch hẹn (Ví dụ: 9h00, 9h-11h hoặc 14h30):",
                    "job": "Nhập nội dung công việc mới:",
                    "where": "Nhập địa điểm mới:",
                }
                _send_text(token, chat_id, prompts.get(target, "Nhập thông tin mới:"))
                return {"ok": True}

            if data in {ADD_FORM_DONE_CALLBACK, ADD_FORM_SKIP_WHERE_CALLBACK}:
                state = _ADD_FORM_STATES.get(chat_id)
                if not state:
                    _send_text(token, chat_id, "Form đã hết hạn. Bạn dùng /add để tạo lại nhé.")
                    return {"ok": True}
                if data == ADD_FORM_SKIP_WHERE_CALLBACK:
                    try:
                        reply = _skip_add_form_optional_step(state)
                    except ValueError as exc:
                        _send_text(token, chat_id, str(exc))
                        return {"ok": True}
                    _send_text_with_keyboard(token, chat_id, reply, _build_add_form_keyboard(state))
                    return {"ok": True}
                if not _is_add_form_complete(state):
                    _send_add_form_step(token, chat_id, state, prefix="Bạn chưa điền xong form.")
                    return {"ok": True}
                try:
                    title, appt_date, start_time, location = _build_add_appointment_from_form(state)
                except ValueError as exc:
                    _send_text(token, chat_id, f"⚠️ Thông tin chưa hợp lệ: {exc}")
                    return {"ok": True}
                appointment_id = str(state.setdefault("appointment_id", uuid.uuid4().hex))
                user = _require_user(token, chat_id)
                if not user:
                    return {"ok": True}
                end_time = str(state.get("end_time") or "").strip() or None
                reminder_minutes = int(state.get("reminder_minutes") or 60)
                insert_calendar_event(
                    title=title,
                    appointment_date=appt_date,
                    start_time=start_time,
                    end_time=end_time,
                    location=location,
                    note=_build_add_form_raw_input(state),
                    appointment_id=appointment_id,
                    reminder_minutes=reminder_minutes,
                    **_get_cal_kwargs(user),
                )
                _ADD_FORM_STATES.pop(chat_id, None)
                callback_message_id = _callback_message_id(callback_query)
                _clear_inline_keyboard(token, chat_id, callback_message_id)
                _send_text(token, chat_id, _build_appointment_confirmation(title, appt_date, start_time, location))
                return {"ok": True}

            action, batch_id = _parse_smart_paste_callback(data, chat_id)
            if action == "unknown" or not batch_id:
                _send_text(token, chat_id, "Smart Paste này đã hết hạn. Bạn hãy dán lại nội dung nhé.")
                return {"ok": True}
            if action == "cancel":
                callback_message_id = _callback_message_id(callback_query)
                current = _SMART_PASTE_STATES.get_batch(chat_id, batch_id)
                if not current:
                    _send_text(token, chat_id, "Không tìm thấy lịch chờ xác nhận hoặc đã hết hạn.")
                elif current.action_message_id and current.action_message_id != callback_message_id:
                    _send_text(token, chat_id, "Nút này không thuộc preview hiện tại.")
                elif current.status == SmartPasteBatchStatus.PROCESSING:
                    _send_text(token, chat_id, "Batch đang được xử lý, bạn thử lại sau nhé.")
                elif current.status == SmartPasteBatchStatus.COMPLETED:
                    _send_text(token, chat_id, "Các lịch trong batch này đã được thêm rồi.")
                elif current.status in {
                    SmartPasteBatchStatus.CANCELLED,
                    SmartPasteBatchStatus.EXPIRED,
                    SmartPasteBatchStatus.SUPERSEDED,
                }:
                    _send_text(token, chat_id, "Batch này đã hết hạn hoặc đã được xử lý trước đó.")
                else:
                    batch = _SMART_PASTE_STATES.cancel(
                        chat_id, batch_id, message_id=callback_message_id
                    )
                    if not batch:
                        _send_text(token, chat_id, "Nút này không thuộc preview hiện tại.")
                    else:
                        _clear_inline_keyboard(token, chat_id, current.action_message_id)
                        _send_text(token, chat_id, "Đã hủy các lịch chưa lưu.")
                return {"ok": True}

            status, batch = _SMART_PASTE_STATES.start_processing(
                chat_id, batch_id, _callback_message_id(callback_query)
            )
            if not batch:
                _send_text(token, chat_id, "Không tìm thấy lịch chờ xác nhận hoặc đã hết hạn.")
                return {"ok": True}
            if status == "expired":
                _send_text(token, chat_id, "Preview đã hết hạn. Bạn hãy dán lại nội dung nhé.")
                return {"ok": True}
            if status == "wrong_message":
                _send_text(token, chat_id, "Nút này không thuộc preview hiện tại.")
                return {"ok": True}
            if status == "processing":
                _send_text(token, chat_id, "Batch đang được xử lý, bạn chờ một chút nhé.")
                return {"ok": True}
            if status == SmartPasteBatchStatus.COMPLETED.value:
                _send_text(token, chat_id, _build_smart_paste_result_text(batch))
                return {"ok": True}
            if status == SmartPasteBatchStatus.EXPIRED.value:
                _send_text(token, chat_id, "Preview đã hết hạn. Bạn hãy dán lại nội dung nhé.")
                return {"ok": True}
            if status not in {"started"}:
                _send_text(token, chat_id, "Batch này đã được xử lý hoặc đã hủy.")
                return {"ok": True}

            for item in batch.events:
                if item.status == "succeeded":
                    continue
                event = item.event
                try:
                    user = _require_user(token, chat_id)
                    if not user: continue
                    calendar_event_id = insert_calendar_event(
                        title=event.title,
                        appointment_date=event.appointment_date,
                        start_time=event.start_time,
                        end_time=event.end_time,
                        location=event.location,
                        note=event.note,
                        appointment_id=event.event_id,
                        **_get_cal_kwargs(user),
                    )
                    if not calendar_event_id:
                        raise CalendarPersistenceError("Calendar returned no event ID")
                    _SMART_PASTE_STATES.record_success(
                        chat_id, batch.batch_id, event.event_id, calendar_event_id
                    )
                except (CalendarConfigurationError, CalendarPersistenceError) as exc:
                    logger.warning(
                        "Smart Paste Calendar event failed batch=%s event=%s code=%s",
                        batch.batch_id,
                        event.event_id,
                        type(exc).__name__,
                    )
                    _SMART_PASTE_STATES.record_failure(
                        chat_id, batch.batch_id, event.event_id, type(exc).__name__
                    )
                except Exception:
                    logger.exception(
                        "Unexpected Smart Paste Calendar failure batch=%s event=%s",
                        batch.batch_id,
                        event.event_id,
                    )
                    _SMART_PASTE_STATES.record_failure(
                        chat_id, batch.batch_id, event.event_id, "unexpected_error"
                    )

            finished = _SMART_PASTE_STATES.finish_processing(chat_id, batch.batch_id)
            if not finished:
                _send_text(token, chat_id, "Không tìm thấy kết quả xử lý Smart Paste.")
                return {"ok": True}
            previous_action_message_id = finished.action_message_id
            markup = (
                _build_smart_paste_retry_keyboard(finished.batch_id)
                if finished.status in {SmartPasteBatchStatus.PARTIAL_FAILED, SmartPasteBatchStatus.FAILED}
                else None
            )
            if markup:
                result = _send_text_with_keyboard(
                    token, chat_id, _build_smart_paste_result_text(finished), markup
                )
                result_message_id = _message_id_from_telegram_result(result)
                if _SMART_PASTE_STATES.set_action_message(
                    chat_id, finished.batch_id, result_message_id
                ):
                    if previous_action_message_id != result_message_id:
                        _clear_inline_keyboard(token, chat_id, previous_action_message_id)
                else:
                    logger.warning(
                        "Smart Paste result message had no usable message ID batch=%s",
                        finished.batch_id,
                    )
            else:
                _send_text(token, chat_id, _build_smart_paste_result_text(finished))
                _clear_inline_keyboard(token, chat_id, previous_action_message_id)
            return {"ok": True}

        message = payload.get("message") or {}
        chat_id = _normalize_chat_id((message.get("chat") or {}).get("id"))
        if not chat_id:
            return {"ok": True}
        text = (message.get("text") or "").strip()
        if not text:
            return {"ok": True}
        if len(text) > SMART_PASTE_MAX_INPUT_CHARS:
            _send_text(token, chat_id, "Tin nhắn quá dài. Bạn hãy chia thành vài đoạn nhỏ nhé.")
            return {"ok": True}

        update_key = _update_key(payload)
        if update_key:
            previous_batch_id = _SMART_PASTE_STATES.lookup_update(update_key)
            if previous_batch_id:
                previous = _SMART_PASTE_STATES.get_batch(chat_id, previous_batch_id)
                if previous and previous.status == SmartPasteBatchStatus.PENDING:
                    sent = _send_text_with_keyboard(
                        token,
                        chat_id,
                        _build_smart_paste_preview_text(_event_dicts(previous)),
                        _build_smart_paste_keyboard(previous.batch_id),
                    )
                    _SMART_PASTE_STATES.set_preview_message(
                        chat_id, previous.batch_id, _message_id_from_telegram_result(sent)
                    )
                return {"ok": True}

        lowered = text.lower()
        form_state = _ADD_FORM_STATES.get(chat_id)
        command_token = lowered.split(maxsplit=1)[0] if lowered.startswith("/") else ""
        command = command_token.split("@", 1)[0]
        logger.info("Telegram message received command=%s", command or "<text>")

        if command == "/cancel" and lowered == command_token:
            if form_state:
                _ADD_FORM_STATES.pop(chat_id, None)
                _send_text(token, chat_id, "Đã hủy form thêm lịch.")
                return {"ok": True}
            active = _SMART_PASTE_STATES.active_batch_for_chat(chat_id)
            if active:
                action_message_id = active.action_message_id
                cancelled = _SMART_PASTE_STATES.cancel(chat_id, active.batch_id)
                if cancelled and cancelled.status == SmartPasteBatchStatus.CANCELLED:
                    _clear_inline_keyboard(token, chat_id, action_message_id)
                    _send_text(token, chat_id, "Đã hủy các lịch chưa lưu.")
                else:
                    _send_text(token, chat_id, "Batch này đang được xử lý hoặc đã hết hạn.")
            else:
                _send_text(token, chat_id, "Hiện không có form hoặc preview nào đang chờ.")
            return {"ok": True}

        if command == "/done" and lowered == command_token:
            if not form_state:
                _send_text(token, chat_id, "Hiện không có form /add đang chờ.")
                return {"ok": True}
            if not _is_add_form_complete(form_state):
                _send_add_form_step(token, chat_id, form_state, prefix="Bạn chưa điền xong form.")
                return {"ok": True}
            user = _require_user(token, chat_id)
            if not user:
                return {"ok": True}
            try:
                title, appt_date, start_time, location = _build_add_appointment_from_form(form_state)
            except ValueError as exc:
                _send_text(token, chat_id, f"⚠️ Thông tin chưa hợp lệ: {exc}")
                return {"ok": True}
            appointment_id = str(form_state.setdefault("appointment_id", uuid.uuid4().hex))
            end_time = str(form_state.get("end_time") or "").strip() or None
            reminder_minutes = int(form_state.get("reminder_minutes") or 60)
            insert_calendar_event(
                title=title,
                appointment_date=appt_date,
                start_time=start_time,
                end_time=end_time,
                location=location,
                note=_build_add_form_raw_input(form_state),
                appointment_id=appointment_id,
                reminder_minutes=reminder_minutes,
                **_get_cal_kwargs(user),
            )
            _ADD_FORM_STATES.pop(chat_id, None)
            _send_text(token, chat_id, _build_appointment_confirmation(title, appt_date, start_time, location))
            return {"ok": True}

        if form_state and not lowered.startswith("/"):
            try:
                reply = _advance_add_form_state(form_state, text)
            except ValueError as exc:
                _send_add_form_step(token, chat_id, form_state, prefix=str(exc))
                return {"ok": True}
            if _is_add_form_complete(form_state):
                _send_text_with_keyboard(token, chat_id, reply, _build_add_form_keyboard(form_state))
            else:
                _send_add_form_step(token, chat_id, form_state)
            return {"ok": True}

        if command in {"/start", "/help"} and lowered == command_token:
            user = db.get_user(int(chat_id))
            _send_text_with_keyboard(
                token,
                chat_id,
                _build_start_message(user),
                _build_main_menu_keyboard(
                    _get_setup_url() if not user or not user.is_fully_setup else None
                ),
            )
            return {"ok": True}
        if command == "/status" and lowered == command_token:
            user = db.get_user(int(chat_id)); _send_text_with_keyboard(token, chat_id, _build_status_text(user), _build_main_menu_keyboard(_get_setup_url() if not user or not user.is_fully_setup else None))
            return {"ok": True}
            
        is_week_preview = command in {"/schedule", "/scheduel"} and lowered == command_token
        user = _require_user(token, chat_id, portal_only=is_week_preview)
        if not user:
            return {"ok": True}
        if is_week_preview:
            _request_week_schedule(token, chat_id, user, background_tasks, received_at)
            return {"ok": True}
        cal_kwargs = _get_cal_kwargs(user)

        if command == "/today" and lowered == command_token:
            classes, appointments, exams = fetch_events_from_calendar(local_today(), **cal_kwargs)
            rows = [*classes, *appointments, *exams]
            _send_text(token, chat_id, _build_today_appointments_text(rows))
            return {"ok": True}
        if command == "/deadline" and lowered == command_token:
            rows = fetch_tagged_calendar_events(SYNC_SOURCE_DEADLINE, **cal_kwargs)
            keyboard = _build_deadline_keyboard(rows)
            if rows and keyboard["inline_keyboard"]:
                _send_text_with_keyboard(token, chat_id, _build_deadline_list_text(rows), keyboard)
            else:
                _send_text(token, chat_id, _build_deadline_list_text(rows))
            return {"ok": True}
        if command == "/exam" and lowered == command_token:
            rows = fetch_tagged_calendar_events(SYNC_SOURCE_EXAM, **cal_kwargs)
            _send_text(token, chat_id, _build_exam_list_text(rows))
            return {"ok": True}
        if command in {"/schedule", "/scheduel"}:
            parts = text.split(maxsplit=1)
            try:
                target_date = _parse_schedule_day_arg(parts[1])
            except ValueError as exc:
                _send_text(token, chat_id, str(exc))
                return {"ok": True}
            rows, _, _ = fetch_events_from_calendar(target_date, **cal_kwargs)
            _send_text(token, chat_id, _build_schedule_text(rows, target_date))
            return {"ok": True}
        if command == "/add":
            active = _SMART_PASTE_STATES.active_batch_for_chat(chat_id)
            if active:
                _SMART_PASTE_STATES.cancel(chat_id, active.batch_id)

            arg_text = text[len(command_token):].strip()
            if not arg_text:
                state = _new_add_form_state()
                _ADD_FORM_STATES[chat_id] = state
                _send_add_form_step(token, chat_id, state, prefix="Bắt đầu form thêm lịch.")
                return {"ok": True}

            from natural_regex_parser import parse_quick_add
            res = parse_quick_add(arg_text, reference_date=local_today())
            state = _new_add_form_state()
            if res.appointment_date:
                state["date"] = res.appointment_date.strftime("%d/%m/%Y")
            if res.start_time:
                state["time"] = res.start_time
            if res.end_time:
                state["end_time"] = res.end_time
            if res.duration_minutes:
                state["duration_minutes"] = res.duration_minutes
            if res.location:
                state["where"] = res.location
            if res.reminder_minutes:
                state["reminder_minutes"] = res.reminder_minutes
            if res.title:
                state["job"] = res.title

            _ADD_FORM_STATES[chat_id] = state
            if res.is_complete:
                state["step"] = "confirm"
                _send_text_with_keyboard(
                    token,
                    chat_id,
                    _build_add_form_review_text(state),
                    _build_add_form_keyboard(state),
                )
            else:
                first_missing = res.missing_fields[0] if res.missing_fields else "date"
                state["step"] = first_missing
                _send_add_form_step(
                    token,
                    chat_id,
                    state,
                    prefix="Mình đã nhận diện một phần thông tin, bạn bổ sung tiếp nhé:",
                )
            return {"ok": True}
        if lowered.startswith("/"):
            _send_main_menu(token, chat_id, prefix="Mình chưa nhận ra lệnh đó.")
            return {"ok": True}
        gemini_res = parse_events_with_gemini(text, reference_date=local_today())
        if gemini_res is None:
            _send_text(
                token,
                chat_id,
                "Mình chưa đọc tự động được đoạn này lúc này. Bạn có thể dùng /add để thêm lịch thủ công.",
            )
            return {"ok": True}
        try:
            extraction = validate_smart_paste_payload(gemini_res)
        except SmartPasteClarificationError as exc:
            question_text = "\n".join(f"- {question}" for question in exc.questions)
            _send_text(
                token,
                chat_id,
                "Mình chưa đủ chắc để tạo lịch. Bạn bổ sung giúp mình:\n" + question_text,
            )
            return {"ok": True}
        except SmartPasteValidationError as exc:
            logger.info("Smart Paste validation rejected code=%s", exc.code)
            _send_text(
                token,
                chat_id,
                "Mình chưa đủ chắc để tạo lịch từ đoạn này. Bạn bổ sung ngày/giờ rõ hơn nhé.",
            )
            return {"ok": True}
        if not extraction.events:
            _send_text(
                token,
                chat_id,
                "Mình không tìm thấy lịch hẹn nào. Bạn có thể dán lịch tự nhiên hoặc dùng /add để thêm thủ công.",
            )
            return {"ok": True}

        fingerprint = smart_paste_fingerprint(text)
        try:
            batch, _ = _SMART_PASTE_STATES.create_batch(chat_id, extraction.events, fingerprint)
        except SmartPasteStateConflict:
            _send_text(
                token,
                chat_id,
                "Bạn hãy xử lý preview Smart Paste trước (thêm, thử lại hoặc hủy) nhé.",
            )
            return {"ok": True}
        if update_key:
            _SMART_PASTE_STATES.remember_update(update_key, batch.batch_id)
        preview_result = _send_text_with_keyboard(
            token,
            chat_id,
            _build_smart_paste_preview_text(_event_dicts(batch)),
            _build_smart_paste_keyboard(batch.batch_id),
        )
        _SMART_PASTE_STATES.set_preview_message(
            chat_id, batch.batch_id, _message_id_from_telegram_result(preview_result)
        )
        return {"ok": True}
    except HTTPException:
        raise
    except TelegramDeliveryError as exc:
        logger.warning("Telegram delivery failed while processing webhook: status=%s", exc.status_code)
        raise HTTPException(status_code=503, detail="Telegram delivery temporarily failed") from exc
    except (CalendarConfigurationError, CalendarPersistenceError) as exc:
        logger.warning("Calendar operation failed: %s", exc)
        if chat_id:
            try:
                _send_text(token, chat_id, f"⚠️ Lỗi Google Calendar: {exc}")
            except TelegramDeliveryError:
                raise HTTPException(status_code=503, detail="Telegram delivery temporarily failed")
        return {"ok": True}
    except Exception:
        logger.exception("Webhook processing failed")
        if chat_id:
            try:
                _send_text(token, chat_id, "Mình chưa xử lý được yêu cầu lúc này. Bạn thử lại sau nhé.")
            except TelegramDeliveryError:
                raise HTTPException(status_code=503, detail="Telegram delivery temporarily failed")
        return {"ok": True}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("webhook_app:app", host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), reload=False)
