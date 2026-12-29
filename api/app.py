import base64
import hashlib
import ipaddress
import csv
import io
import json
import os
import secrets
import threading
import time
import tempfile
import zipfile
import re
import math
import logging
from datetime import datetime, timezone, date, timedelta
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

import httpx
import psycopg2
from fastapi import FastAPI, HTTPException, Request, Query, Depends
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from models.schemas import AirSensorSettings, ExhaustVpdPlanPayload, GrowProfilePatch, IrrigationPlanPayload, ManualIrrigationPayload, StrainPayload, TentPayload, CameraPositionsPayload, normalize_flowering_weeks
from services.shelly_status import parse_rpc_status
from services import shelly_history
from services.analysis_export import build_analysis_export, read_irrigation_events, HOURS as ANALYSIS_EXPORT_HOURS
from services.analysis_archive import get_camera_jpeg, make_analysis_zip, _hdr_style_camera_jpeg, MAX_CAMERA_FETCH_BYTES
from services.pot_markers import normalize_pot_positions
from services.air_sensor_service import AirSensorService, normalize_air_sensor_host, validate_safe_sensor_host
from services.tent_urls import validate_source_url, validate_rtsp_url
from services.secret_vault import (open_secret, seal_secret, require_key, encrypt_backup, decrypt_backup,
                                  migrate_legacy_secrets, BACKUP_KIND)
from services.vpd_channels import (
    finite_number as _finite_sensor_number,
    esp_control_vpd as _esp_control_vpd,
    esp_raw_vpd as _esp_raw_vpd,
    normalise_vpd_channels as _normalise_vpd_channels,
)
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
# POLL_URL removed: no default tent source is injected on fresh installs.
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "10"))
SOIL_SENSOR_POLL_SECONDS = int(os.getenv("SOIL_SENSOR_POLL_SECONDS", "40"))
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "7"))
OFFLINE_NOTIFY_DELAY_SECONDS = int(os.getenv("OFFLINE_NOTIFY_DELAY_SECONDS", "300"))
HEAP_WARN_FREE_BYTES = int(os.getenv("HEAP_WARN_FREE_BYTES", "120000"))
HEAP_WARN_LARGEST_BLOCK_BYTES = int(os.getenv("HEAP_WARN_LARGEST_BLOCK_BYTES", "60000"))
HEAP_WARN_FRAGMENTATION_RATIO = float(os.getenv("HEAP_WARN_FRAGMENTATION_RATIO", "0.35"))
HEAP_WARN_CONSECUTIVE_SAMPLES = int(os.getenv("HEAP_WARN_CONSECUTIVE_SAMPLES", "3"))
HEAP_RECOVER_CONSECUTIVE_SAMPLES = int(os.getenv("HEAP_RECOVER_CONSECUTIVE_SAMPLES", "6"))
HEAP_WARN_COOLDOWN_SECONDS = int(os.getenv("HEAP_WARN_COOLDOWN_SECONDS", "3600"))
HEAP_RECOVER_COOLDOWN_SECONDS = int(os.getenv("HEAP_RECOVER_COOLDOWN_SECONDS", "3600"))
GO2RTC_BASE_URL = os.getenv("GO2RTC_BASE_URL", "http://go2rtc:1984")
PROJECT_ROOT = os.getenv("PROJECT_ROOT", "/project")
STRAINS_CSV_PATH = Path(os.getenv("STRAINS_CSV_PATH", "/data/strains.csv"))
GROMATE_API_PASSWORD = os.getenv("GROMATE_API_PASSWORD", "")
APP_VERSION = "v0.432"
INSTALL_API_ENABLED = (os.getenv("INSTALL_API_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"})
INSTALL_API_REQUIRE_TOKEN = (os.getenv("INSTALL_API_REQUIRE_TOKEN", "true").strip().lower() in {"1", "true", "yes", "on"})
INSTALL_API_TOKEN = (os.getenv("INSTALL_API_TOKEN") or "").strip()
PROJECT_DOWNLOAD_ENABLED = (os.getenv("PROJECT_DOWNLOAD_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"})
SESSION_COOKIE_SECURE = (os.getenv("SESSION_COOKIE_SECURE", "true").strip().lower() in {"1", "true", "yes", "on"})
LOGIN_RATE_LIMIT_ATTEMPTS = max(3, int(os.getenv("LOGIN_RATE_LIMIT_ATTEMPTS", "6")))
LOGIN_RATE_LIMIT_WINDOW_SECONDS = max(60, int(os.getenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "900")))
# Trust forwarding headers only from a manually allowlisted reverse-proxy address.
# No default private-network wildcard: Docker peers are not automatically trusted.
GT_TRUSTED_PROXY_CIDRS = (os.getenv("GT_TRUSTED_PROXY_CIDRS") or "").strip()
TWOFA_MAX_ATTEMPTS = max(3, int(os.getenv("TWOFA_MAX_ATTEMPTS", "5")))
STEP_UP_TTL_SECONDS = max(30, min(300, int(os.getenv("STEP_UP_TTL_SECONDS", "300"))))
STEP_UP_MAX_ATTEMPTS = 5
STEP_UP_LOCK_SECONDS = 900

app = FastAPI(title="GrowTent Backend PoC")
app.mount("/static", StaticFiles(directory="/app/static"), name="static")
FAVICON_LINKS = (
    f'<link rel="icon" type="image/svg+xml" href="/favicon.svg?v={APP_VERSION}" />\n'
    f'    <link rel="shortcut icon" href="/favicon.ico?v={APP_VERSION}" />'
)

SESSIONS: dict[str, dict] = {}
TWOFA_ENROLL: dict[str, dict] = {}
LOGIN_FAILURES: dict[str, list[float]] = {}
LOGIN_FAILURES_LOCK = threading.RLock()
SESSION_TTL_SECONDS = int(os.getenv("SESSION_TTL_SECONDS", str(60 * 60 * 72)))
SESSION_REFRESH_THRESHOLD_SECONDS = int(os.getenv("SESSION_REFRESH_THRESHOLD_SECONDS", "900"))
EMA_ALPHA = float(os.getenv("EMA_ALPHA", "0.3"))
EMA_STATE: dict[int, dict] = {}
SENSOR_INIT: dict[int, bool] = {}
SOIL_SENSOR_CACHE: dict[int, dict] = {}
LOGGER = logging.getLogger("growtent.api")
STRAINS_CSV_LOCK = threading.RLock()
STRAINS_CSV_IMPORT_MAX_BYTES = int(os.getenv("STRAINS_CSV_IMPORT_MAX_BYTES", str(2 * 1024 * 1024)))
STRAINS_CSV_COLUMNS = (
    "Name",
    "Genetics",
    "THC",
    "CBD",
    "Effects",
    "Aroma",
    "FloweringWeeks",
)
STRAIN_FIELD_TO_CSV = {
    "name": "Name",
    "genetics": "Genetics",
    "thc": "THC",
    "cbd": "CBD",
    "effects": "Effects",
    "aroma": "Aroma",
    "flowering_weeks": "FloweringWeeks",
}
STRAIN_CSV_ALIASES = {
    "name": ("Name", "Sorte"),
    "genetics": ("Genetics", "Genetik", "Genetik_DE", "Genetics_EN"),
    "thc": ("THC",),
    "cbd": ("CBD",),
    "effects": ("Effects", "Effects_EN", "Wirkung_DE", "Effexts_DE", "effect"),
    "aroma": ("Aroma", "Aroma_EN", "Aroma_DE"),
    "flowering_weeks": ("FloweringWeeks", "Flowering weeks", "Flowering time (weeks)", "Blütezeit (Wochen)", "Blütezeit", "flowering_weeks"),
}
STRAIN_PAYLOAD_ALIASES = {
    "name": ("name", "Name", "Sorte"),
    "genetics": ("genetics", "Genetics", "Genetik", "genetics_en", "genetics_de"),
    "thc": ("thc", "THC"),
    "cbd": ("cbd", "CBD"),
    "effects": ("effects", "Effects", "effects_en", "Effects_EN", "effect", "effects_de", "Wirkung_DE", "Effexts_DE"),
    "aroma": ("aroma", "Aroma", "aroma_en", "Aroma_EN", "aroma_de", "Aroma_DE"),
    "flowering_weeks": ("flowering_weeks", "FloweringWeeks", "Blütezeit (Wochen)", "Blütezeit"),
}
POT_STRAIN_KEYS = ("pot1", "pot2", "pot3")

TEMP_MIN_C = float(os.getenv("SENSOR_TEMP_MIN_C", "-20"))
TEMP_MAX_C = float(os.getenv("SENSOR_TEMP_MAX_C", "80"))
VPD_MIN_KPA = float(os.getenv("SENSOR_VPD_MIN_KPA", "0"))
VPD_MAX_KPA = float(os.getenv("SENSOR_VPD_MAX_KPA", "6"))

PUSHOVER_APP_TOKEN = (os.getenv("PUSHOVER_APP_TOKEN") or "").strip()
PUSHOVER_USER_KEY = (os.getenv("PUSHOVER_USER_KEY") or "").strip()
PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"
PUSHOVER_DEVICE = (os.getenv("PUSHOVER_DEVICE") or "").strip()
SOIL_MOISTURE_ALERT_THRESHOLD_PCT = float(os.getenv("SOIL_MOISTURE_ALERT_THRESHOLD_PCT", "25"))
SOIL_MOISTURE_ALERT_MAX_AGE_SECONDS = int(os.getenv("SOIL_MOISTURE_ALERT_MAX_AGE_SECONDS", "300"))
FLOOD_BATTERY_ALERT_THRESHOLD_PCT = 7
FLOOD_BATTERY_ALERT_COOLDOWN = timedelta(days=7)
POLL_NOTIFY_STATE: dict[int, dict] = {}
WATERING_ACTIVE_BY_TENT: dict[int, bool] = {}
SHELLY_SCHEDULE_CACHE_SECONDS = int(os.getenv("SHELLY_SCHEDULE_CACHE_SECONDS", "1800"))
SHELLY_SCHEDULE_CACHE: dict[tuple[int, str, str], dict] = {}
SHELLY_SCHEDULE_CACHE_LOCK = threading.RLock()
AIR_SENSOR_SERVICE = AirSensorService()

PASSWORD_HASHER = PasswordHasher()
# Keep unknown-account logins on the same expensive password-verification path.
_DUMMY_LOGIN_PASSWORD_HASH = PASSWORD_HASHER.hash(secrets.token_urlsafe(32))


def _hash_secret(value: str) -> str:
    """Hash a password or recovery code for storage with Argon2id."""
    return PASSWORD_HASHER.hash(value)


def _verify_secret(stored_hash: str | None, value: str | None) -> bool:
    """Verify an Argon2id hash. Legacy password hash formats are intentionally unsupported."""
    if not stored_hash or value is None:
        return False
    stored = str(stored_hash).strip()
    if not stored.startswith("$argon2"):
        return False
    try:
        return PASSWORD_HASHER.verify(stored, value)
    except (VerifyMismatchError, VerificationError, InvalidHashError, ValueError, TypeError):
        return False


def _session_cookie(response: Response, token: str, max_age: int) -> None:
    response.set_cookie(
        "caop_session",
        token,
        httponly=True,
        secure=SESSION_COOKIE_SECURE,
        samesite="lax",
        path="/",
        max_age=max(1, int(max_age)),
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie("caop_session", path="/", secure=SESSION_COOKIE_SECURE, samesite="lax")


def _trusted_proxy_networks():
    """Fail closed on malformed proxy configuration instead of trusting all headers."""
    networks = []
    for item in GT_TRUSTED_PROXY_CIDRS.split(','):
        item = item.strip()
        if item:
            networks.append(ipaddress.ip_network(item, strict=False))
    return tuple(networks)


def _login_client_address(request: Request | None) -> str:
    """Use XFF only when the immediate TCP peer is explicitly trusted.

    Starting at the right (closest hop) avoids trusting a spoofed XFF prefix.
    Uvicorn is run with --no-proxy-headers so its request.client is the real peer.
    """
    if request is None:
        return 'unknown'
    peer = str(getattr(getattr(request, 'client', None), 'host', '') or '').strip()
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return 'unknown'
    networks = _trusted_proxy_networks()
    if not any(peer_ip in network for network in networks):
        return peer_ip.compressed
    chain = str(request.headers.get('x-forwarded-for') or '')
    if not chain or len(chain) > 1024:
        return peer_ip.compressed
    for hop in reversed(chain.split(',')):
        try:
            ip = ipaddress.ip_address(hop.strip())
        except ValueError:
            return peer_ip.compressed
        if not any(ip in network for network in networks):
            return ip.compressed
    return peer_ip.compressed


def _login_rate_keys(username: str, request: Request | None = None) -> list[str]:
    """One pair-scoped limit; neither an IP nor a username can lock everyone out."""
    identity = str(username or '').strip().casefold() or '_empty'
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]
    return [f'login:{_login_client_address(request)}:{digest}']


def _matching_totp_step(secret: str, code: str, now: float | None = None) -> int | None:
    """Return the exact TOTP time step; accepting the same step twice is unsafe."""
    code = str(code or '').strip()
    if not re.fullmatch(r'[0-9]{6}', code) or not secret:
        return None
    totp = pyotp.TOTP(secret)
    interval = int(totp.interval)
    current = int(time.time() if now is None else now) // interval
    # Same drift as the previous pyotp.verify(valid_window=1), but explicit.
    for delta in (0, -1, 1):
        counter = current + delta
        if counter >= 0 and secrets.compare_digest(str(totp.at(counter * interval)), code):
            return counter
    return None


def _record_totp_step(cur, *, account_key: str, secret: str, step: int) -> bool:
    """Atomic, cross-worker replay guard; reset only when the TOTP secret rotates."""
    fingerprint = hashlib.sha256(secret.encode('utf-8')).hexdigest()
    cur.execute('''
        INSERT INTO app_totp_replay(account_key, secret_fingerprint, last_step)
        VALUES (%s, %s, %s)
        ON CONFLICT (account_key) DO UPDATE
        SET secret_fingerprint=EXCLUDED.secret_fingerprint,
            last_step=EXCLUDED.last_step, updated_at=NOW()
        WHERE app_totp_replay.secret_fingerprint <> EXCLUDED.secret_fingerprint
           OR app_totp_replay.last_step < EXCLUDED.last_step
        RETURNING last_step
    ''', (account_key, fingerprint, int(step)))
    return cur.fetchone() is not None


def _consume_totp_code(*, admin_id: int | None, username: str,
                       secret: str, code: str) -> bool:
    """One valid TOTP code per account/time step across workers and restarts."""
    step = _matching_totp_step(secret, code)
    if step is None:
        return False
    account_key = (f'admin:{int(admin_id)}' if admin_id is not None else
                   f'legacy:{str(username).strip().casefold()}')
    with get_conn() as conn:
        with conn.cursor() as cur:
            return _record_totp_step(cur, account_key=account_key,
                                     secret=secret, step=step)


def _prune_login_failures(now: float) -> None:
    cutoff = now - LOGIN_RATE_LIMIT_WINDOW_SECONDS
    for key in list(LOGIN_FAILURES):
        kept = [ts for ts in LOGIN_FAILURES.get(key, []) if ts >= cutoff]
        if kept:
            LOGIN_FAILURES[key] = kept
        else:
            LOGIN_FAILURES.pop(key, None)


def _check_login_rate_limit(username: str, request: Request | None = None) -> None:
    now = time.time()
    with LOGIN_FAILURES_LOCK:
        _prune_login_failures(now)
        for key in _login_rate_keys(username, request):
            if len(LOGIN_FAILURES.get(key, [])) >= LOGIN_RATE_LIMIT_ATTEMPTS:
                raise HTTPException(
                    status_code=429,
                    detail="too many login attempts; try again later",
                    headers={"Retry-After": str(LOGIN_RATE_LIMIT_WINDOW_SECONDS)},
                )


def _record_login_failure(username: str, request: Request | None = None) -> None:
    now = time.time()
    with LOGIN_FAILURES_LOCK:
        _prune_login_failures(now)
        for key in _login_rate_keys(username, request):
            LOGIN_FAILURES.setdefault(key, []).append(now)


def _clear_login_failures(username: str, request: Request | None = None) -> None:
    with LOGIN_FAILURES_LOCK:
        for key in _login_rate_keys(username, request):
            LOGIN_FAILURES.pop(key, None)


def _revoke_admin_sessions(admin_id: int | None = None, username: str | None = None) -> int:
    removed = 0
    normalized_username = str(username or "").strip().casefold()
    for token, session in list(SESSIONS.items()):
        if (session.get("role") or "admin") != "admin":
            continue
        id_match = admin_id is not None and session.get("admin_id") is not None and int(session.get("admin_id")) == int(admin_id)
        user_match = bool(normalized_username and str(session.get("username") or "").strip().casefold() == normalized_username)
        if id_match or user_match:
            SESSIONS.pop(token, None)
            removed += 1
    return removed



def _get_session_admin(session: dict) -> dict | None:
    """Fetch current credentials; a disabled/renamed admin must not step up."""
    if not session or session.get("role") != "admin":
        return None
    username = str(session.get("username") or "").strip()
    if not username:
        return None
    admin_id = session.get("admin_id")
    if admin_id is not None:
        admin = _get_admin_user_by_id(int(admin_id), include_disabled=False)
    else:
        admin = _get_admin_user_by_username(username, include_disabled=False)
    if admin and str(admin.get("username") or "").casefold() == username.casefold():
        return admin
    # Pre-migration admin sessions can have no id; accept only the exact mirror
    # identity, never another admin's credentials.
    if admin_id is None:
        cfg = load_auth_config()
        if (str(cfg.get("username") or "").casefold() == username.casefold()
                and cfg.get("password_hash")):
            return {"id": None, "username": username, "password_hash": cfg["password_hash"],
                    "enabled": True, "twofa_enabled": bool(cfg.get("twofa_enabled")),
                    "totp_secret": cfg.get("totp_secret")}
    return None


def _step_up_fingerprint(admin: dict) -> str:
    """Bind a short-lived confirmation to current password and 2FA state."""
    binding = "\0".join([str(admin.get(k) or "") for k in (
        "username", "password_hash", "twofa_enabled", "totp_secret")])
    return hashlib.sha256(binding.encode("utf-8")).hexdigest()


def _step_up_required_for(path: str, method: str) -> bool:
    """Sensitive actions only; normal control routes must remain usable."""
    method = method.upper()
    if path in {"/config/auth", "/config/auth/2fa", "/config/auth/2fa/verify"}:
        return method == "POST"
    if path.startswith("/config/admins"):
        return method in {"POST", "PUT", "PATCH", "DELETE"}
    if path == "/config/backup/export":
        return method == "GET"
    if path == "/config/backup/import":
        return method == "POST"
    return False


def require_recent_admin_confirmation(request: Request) -> None:
    """Enforce password+TOTP step-up on the server for sensitive config routes."""
    token = request.cookies.get("caop_session")
    session = get_session(token)
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="administrator required")
    try:
        admin = _get_session_admin(session)
    except Exception:
        LOGGER.exception("Cannot check current administrator credentials")
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    if not admin:
        raise HTTPException(status_code=401, detail="Administrator account no longer available")
    if (float(session.get("step_up_until") or 0) <= time.time()
            or not secrets.compare_digest(str(session.get("step_up_fingerprint") or ""),
                                          _step_up_fingerprint(admin))):
        session.pop("step_up_until", None)
        session.pop("step_up_fingerprint", None)
        raise HTTPException(status_code=428, detail="Fresh security confirmation required",
                            headers={"Cache-Control": "no-store", "X-Step-Up-Required": "1"})


class StepUpPayload(BaseModel):
    password: str
    code: str | None = None


@app.post("/auth/step-up")
def auth_step_up(payload: StepUpPayload, request: Request):
    """Confirm the logged-in administrator's *current* password and TOTP."""
    token = request.cookies.get("caop_session")
    session = get_session(token)
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="administrator required")
    if float(session.get("step_up_locked_until") or 0) > time.time():
        raise HTTPException(status_code=429, detail="Too many confirmations; try later",
                            headers={"Retry-After": str(STEP_UP_LOCK_SECONDS)})
    try:
        admin = _get_session_admin(session)
    except Exception:
        LOGGER.exception("Administrator credentials unavailable during security confirmation")
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    if not admin:
        raise HTTPException(status_code=401, detail="Administrator account no longer available")
    password = str(payload.password or "")
    code = str(payload.code or "").strip()
    valid_password = (0 < len(password) <= 1024 and
                      _verify_secret(admin.get("password_hash"), password))
    valid_totp = True
    if admin.get("twofa_enabled"):
        valid_totp = False
        if valid_password and code and len(code) <= 12 and admin.get("totp_secret"):
            try:
                valid_totp = _consume_totp_code(admin_id=admin.get('id'),
                    username=str(admin.get('username') or session.get('username') or ''),
                    secret=admin['totp_secret'], code=code)
            except Exception:
                LOGGER.exception('TOTP replay protection unavailable during step-up')
                raise HTTPException(status_code=503, detail='Authentication service unavailable')
    if not (valid_password and valid_totp):
        failures = int(session.get("step_up_failures") or 0) + 1
        session["step_up_failures"] = failures
        session.pop("step_up_until", None)
        session.pop("step_up_fingerprint", None)
        if failures >= STEP_UP_MAX_ATTEMPTS:
            session["step_up_locked_until"] = time.time() + STEP_UP_LOCK_SECONDS
            raise HTTPException(status_code=429, detail="Too many confirmations; try later",
                                headers={"Retry-After": str(STEP_UP_LOCK_SECONDS)})
        raise HTTPException(status_code=401, detail="Invalid password or two-factor code")
    session["step_up_failures"] = 0
    session.pop("step_up_locked_until", None)
    session["step_up_fingerprint"] = _step_up_fingerprint(admin)
    session["step_up_until"] = min(time.time() + STEP_UP_TTL_SECONDS,
                                    float(session.get("expires_at") or 0))
    return JSONResponse({"ok": True, "valid_for_seconds": STEP_UP_TTL_SECONDS},
                        headers={"Cache-Control": "no-store"})


@app.get("/auth/step-up/status")
def auth_step_up_status(request: Request):
    session = get_session(request.cookies.get("caop_session"))
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="administrator required")
    try:
        admin = _get_session_admin(session)
    except Exception:
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    if not admin:
        raise HTTPException(status_code=401, detail="Administrator account no longer available")
    return JSONResponse({"requires_totp": bool(admin.get("twofa_enabled"))},
                        headers={"Cache-Control": "no-store"})


def _clean_imported_secret_hash(value: object) -> str | None:
    """Accept only Argon2 hashes from imported backups; reject legacy/unknown formats."""
    if not value:
        return None
    stored = str(value).strip()
    return stored if stored.startswith("$argon2") else None


def _clean_imported_recovery_codes_json(value: object) -> str:
    """Keep only unused/used recovery-code entries that contain Argon2 hashes."""
    try:
        items = json.loads(str(value or "[]"))
    except Exception:
        return "[]"
    if not isinstance(items, list):
        return "[]"
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            continue
        stored = _clean_imported_secret_hash(item.get("hash"))
        if not stored:
            continue
        cleaned.append({"hash": stored, "used": bool(item.get("used"))})
    return json.dumps(cleaned)


def _refresh_session_if_needed(token: str | None, session: dict | None) -> int | None:
    if not token or not session:
        return None
    # An account/2FA/password change may have revoked the session while the
    # request was running. Never reinsert a revoked token during TTL refresh.
    if SESSIONS.get(token) is not session:
        return None
    if not bool(session.get("authenticated")) or bool(session.get("preauth")):
        return None
    now = time.time()
    current_exp = float(session.get("expires_at") or 0)
    if current_exp <= now:
        return None
    # Reduce write churn: only refresh when remaining time is below threshold.
    if (current_exp - now) > SESSION_REFRESH_THRESHOLD_SECONDS:
        return None
    new_exp = now + SESSION_TTL_SECONDS
    max_exp = session.get("max_expires_at")
    if max_exp is not None:
        try:
            new_exp = min(float(max_exp), new_exp)
        except Exception:
            pass
    # Avoid no-op writes.
    if new_exp <= current_exp + 1:
        return None
    session["expires_at"] = new_exp
    SESSIONS[token] = session
    return max(1, int(new_exp - now))


@app.get("/", response_class=HTMLResponse)
def root_page():
    try:
        if is_initial_install_available():
            return RedirectResponse(url="/install", status_code=302)
    except Exception:
        pass
    return RedirectResponse(url="/app?page=dashboard", status_code=302)




@app.get("/favicon.svg")
def favicon_svg():
    svg = """<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>
  <defs>
    <linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>
      <stop offset='0%' stop-color='#22d3ee'/>
      <stop offset='100%' stop-color='#22c55e'/>
    </linearGradient>
  </defs>
  <rect x='2' y='2' width='60' height='60' rx='14' fill='#0f172a'/>
  <path d='M16 42c0-10 7-18 16-20 0 11-7 20-16 20z' fill='url(#g)'/>
  <path d='M48 42c0-10-7-18-16-20 0 11 7 20 16 20z' fill='url(#g)' opacity='0.9'/>
  <circle cx='32' cy='26' r='4' fill='#86efac'/>
</svg>"""
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    response = RedirectResponse(url=f"/favicon.svg?v={APP_VERSION}", status_code=302)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/auth/login", response_class=HTMLResponse)
def auth_login_page():
    try:
        if is_initial_install_available():
            return RedirectResponse(url="/install", status_code=302)
    except Exception:
        pass
    return """
    <html><head><title>CanopyOps Login</title><meta name="viewport" content="width=device-width, initial-scale=1" />
    __FAVICON_LINKS__
    <style>
      :root{--bg:#0f172a;--text:#e2e8f0;--card:#1e293b;--input:#0b1220;--inputBorder:rgba(148,163,184,.25);--btn:#2563eb}
      :root[data-theme='light']{--bg:#eef2f5;--text:#0f172a;--card:#f8fafc;--input:#ffffff;--inputBorder:rgba(51,65,85,.22);--btn:#1d4ed8}
      body{font-family:Arial;background:var(--bg);color:var(--text);display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
      .card{background:var(--card);padding:16px;border-radius:12px;max-width:360px;width:92%;box-shadow:0 2px 10px rgba(2,6,23,.2)}
      input,button{width:100%;padding:10px;border-radius:8px;margin-top:8px}
      input{background:var(--input);color:var(--text);border:1px solid var(--inputBorder)}
      button{background:var(--btn);color:#fff;border:0}
      .hidden{display:none}
    </style></head>
    <body><div class='card'><h3>CanopyOps Login</h3>
      <div id='step1'>
        <input id='u' placeholder='Username'/><input id='p' type='password' placeholder='Password'/><button id='b1'>Weiter</button>
      </div>
      <div id='step2' class='hidden'>
        <input id='c' placeholder='2FA Code'/><input id='r' placeholder='Recovery Code (optional)'/><button id='b2'>Anmelden</button>
      </div>
      <div id='m' style='margin-top:10px;opacity:.9'></div></div>
    <script>
      try {
        const t = (localStorage.getItem('gt_theme') || 'dark');
        document.documentElement.setAttribute('data-theme', t === 'light' ? 'light' : 'dark');
      } catch {}
      let preauthToken='';
      b1.onclick=async()=>{const res=await fetch('/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u.value.trim(),password:p.value})});const j=await res.json().catch(()=>({}));if(!res.ok){m.textContent=j.detail||'Login failed';return;}if(j.requires2fa){preauthToken=j.preauth_token||'';step1.classList.add('hidden');step2.classList.remove('hidden');m.textContent='2FA Code eingeben';setTimeout(()=>c.focus(),0);return;}location.href='/app?page=dashboard';};
      b2.onclick=async()=>{const res=await fetch('/auth/login/2fa',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({preauth_token:preauthToken,code:c.value.trim(),recoveryCode:r.value.trim()})});const j=await res.json().catch(()=>({}));if(!res.ok){m.textContent=j.detail||'2FA failed';setTimeout(()=>c.focus(),0);return;}location.href='/app?page=dashboard';};
      [u,p].forEach(el=>el.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();b1.click();}}));
      [c,r].forEach(el=>el.addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();b2.click();}}));
    </script></body></html>
    """.replace("__FAVICON_LINKS__", FAVICON_LINKS)


class LoginPayload(BaseModel):
    username: str
    password: str


class InstallPayload(BaseModel):
    username: str
    password: str
    password_confirm: str
    install_token: str | None = None


class Login2FAPayload(BaseModel):
    preauth_token: str
    code: str | None = None
    recoveryCode: str | None = None


class StatusNotifyPayload(BaseModel):
    title: str | None = None
    message: str
    priority: int = 0
    device: str | None = None


def _send_pushover(title: str, message: str, priority: int = 0, device: str | None = None) -> bool:
    try:
        cfg = load_auth_config()
        token = (cfg.get("pushover_app_token") or PUSHOVER_APP_TOKEN or "").strip()
        user = (cfg.get("pushover_user_key") or PUSHOVER_USER_KEY or "").strip()
        if not token or not user:
            return False
        data = {
            "token": token,
            "user": user,
            "title": title[:100],
            "message": message[:1024],
            "priority": int(priority),
        }
        dev = (device or (cfg.get("pushover_device") or "") or PUSHOVER_DEVICE or "").strip()
        if dev:
            data["device"] = dev
        with httpx.Client(timeout=8.0) as client:
            r = client.post(PUSHOVER_API_URL, data=data)
            return r.status_code == 200
    except Exception:
        return False


def _tent_label_for_notify(tent: dict, payload: dict | None = None) -> str:
    try:
        if payload:
            box_name = str(payload.get("settings.ui.boxName") or "").strip()
            if box_name:
                return box_name
    except Exception:
        pass
    name = str((tent or {}).get("name") or "").strip()
    if name:
        return name
    return f"Tent #{(tent or {}).get('id')}"


@app.post("/auth/login")
def auth_login(payload: LoginPayload, request: Request):
    try:
        if is_initial_install_available():
            raise HTTPException(status_code=403, detail="initial installation required")
    except HTTPException:
        raise
    except Exception:
        pass
    if len(payload.password) > 1024 or len(payload.username) > 150:
        raise HTTPException(status_code=400, detail="login input is too long")
    cfg = load_auth_config()
    _check_login_rate_limit(payload.username, request)

    admin_user = (cfg.get("username") or "")
    admin_hash = (cfg.get("password_hash") or "")
    guest_user = (cfg.get("guest_username") or "")
    guest_hash = (cfg.get("guest_password_hash") or "")
    guest_enabled = bool(cfg.get("guest_enabled"))
    guest_expires_at = cfg.get("guest_expires_at")

    known_admin = _get_admin_user_by_username(payload.username, include_disabled=True)
    # Run a dummy Argon2 check when no real account hash was available. This
    # reduces account-discovery timing differences without changing login errors.
    has_known_password_hash = bool((known_admin and known_admin.get('enabled')) or
                                   (known_admin is None and payload.username == admin_user and admin_hash) or
                                   (payload.username == guest_user and guest_enabled and guest_hash))
    admin_account = known_admin if known_admin and known_admin.get("enabled") and _verify_secret(known_admin.get("password_hash"), payload.password) else None
    # Legacy fallback is only for an installation that has not been migrated yet.
    # A disabled multi-admin account must never authenticate through the mirror.
    legacy_admin_login = bool(known_admin is None and payload.username == admin_user and _verify_secret(admin_hash, payload.password))
    is_admin_login = bool(admin_account or legacy_admin_login)
    legacy_guest_login = bool(payload.username == guest_user and guest_enabled and _verify_secret(guest_hash, payload.password))
    db_guest = _find_active_guest_user(payload.username, payload.password)
    db_guest_login = bool(db_guest and not db_guest.get("expired"))
    is_guest_login = bool(legacy_guest_login or db_guest_login)

    if not is_admin_login and not is_guest_login:
        if not has_known_password_hash:
            _verify_secret(_DUMMY_LOGIN_PASSWORD_HASH, payload.password)
        _record_login_failure(payload.username, request)
        raise HTTPException(status_code=401, detail="invalid credentials")

    _clear_login_failures(payload.username, request)

    if is_guest_login:
        guest_exp_ts = None
        src_expires = db_guest.get("expires_at") if db_guest_login and db_guest else guest_expires_at
        try:
            if src_expires:
                guest_exp_ts = datetime.fromisoformat(str(src_expires).replace('Z', '+00:00')).timestamp()
        except Exception:
            guest_exp_ts = None
        if guest_exp_ts is None or guest_exp_ts <= time.time():
            raise HTTPException(status_code=401, detail="guest access expired")
        token = secrets.token_urlsafe(32)
        exp = min(time.time() + SESSION_TTL_SECONDS, guest_exp_ts)
        SESSIONS[token] = {"authenticated": True, "role": "guest", "username": payload.username, "expires_at": exp, "max_expires_at": guest_exp_ts}
        resp = JSONResponse({"ok": True, "role": "guest", "guest_expires_at": src_expires})
        _session_cookie(resp, token, max(1, int(exp - time.time())))
        return resp

    admin_twofa_enabled = bool(admin_account.get("twofa_enabled")) if admin_account else bool(cfg.get("twofa_enabled"))
    admin_id = int(admin_account["id"]) if admin_account else None
    if admin_twofa_enabled:
        pre = secrets.token_urlsafe(24)
        SESSIONS[pre] = {
            "preauth": True,
            "role": "admin",
            "username": payload.username,
            "admin_id": admin_id,
            "expires_at": time.time() + 300,
            "attempts": 0,
        }
        return {"ok": True, "requires2fa": True, "preauth_token": pre}

    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {"authenticated": True, "role": "admin", "username": payload.username, "admin_id": admin_id, "expires_at": time.time() + SESSION_TTL_SECONDS}
    resp = JSONResponse({"ok": True})
    _session_cookie(resp, token, SESSION_TTL_SECONDS)
    return resp


@app.post("/auth/login/2fa")
def auth_login_2fa(payload: Login2FAPayload, request: Request):
    s = SESSIONS.get(payload.preauth_token)
    if not s or not s.get("preauth") or s.get("expires_at", 0) < time.time():
        raise HTTPException(status_code=401, detail="2FA session expired")

    admin_id = s.get("admin_id")
    admin = _get_admin_user_by_id(int(admin_id), include_disabled=False) if admin_id is not None else None
    cfg = load_auth_config()
    twofa_enabled = bool(admin.get("twofa_enabled")) if admin else bool(cfg.get("twofa_enabled"))
    secret = (admin.get("totp_secret") if admin else cfg.get("totp_secret")) or ""
    recovery_json = (admin.get("recovery_codes_json") if admin else cfg.get("recovery_codes_json")) or "[]"
    if not twofa_enabled:
        raise HTTPException(status_code=400, detail="2FA not enabled")

    code_ok = False
    if payload.code:
        try:
            code_ok = _consume_totp_code(admin_id=admin_id,
                        username=str(s.get('username') or ''), secret=secret,
                        code=payload.code)
        except Exception:
            LOGGER.exception('TOTP replay protection unavailable during login')
            raise HTTPException(status_code=503, detail='Authentication service unavailable')

    if not code_ok and payload.recoveryCode:
        try:
            rc_list = json.loads(recovery_json)
        except Exception:
            rc_list = []
        recovery_code = payload.recoveryCode.strip()
        matched = False
        new_list = []
        for item in rc_list:
            item = dict(item or {})
            if not matched and not item.get("used") and _verify_secret(item.get("hash"), recovery_code):
                item["used"] = True
                matched = True
            new_list.append(item)
        if matched:
            code_ok = True
            with get_conn() as conn:
                with conn.cursor() as cur:
                    if admin:
                        cur.execute(
                            "UPDATE app_admin_users SET recovery_codes_json=%s, updated_at=NOW() WHERE id=%s",
                            (json.dumps(new_list), int(admin["id"])),
                        )
                        _sync_legacy_admin_mirror(cur, int(admin["id"]))
                    else:
                        cur.execute(
                            "UPDATE app_auth_config SET recovery_codes_json=%s, updated_at=NOW() WHERE id=1",
                            (json.dumps(new_list),),
                        )

    if not code_ok:
        s["attempts"] = int(s.get("attempts") or 0) + 1
        SESSIONS[payload.preauth_token] = s
        if s["attempts"] >= TWOFA_MAX_ATTEMPTS:
            SESSIONS.pop(payload.preauth_token, None)
            raise HTTPException(status_code=429, detail="too many 2FA attempts; start login again")
        raise HTTPException(status_code=401, detail="2FA code or recovery code required")

    SESSIONS.pop(payload.preauth_token, None)
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {
        "authenticated": True,
        "role": "admin",
        "username": s.get("username"),
        "admin_id": int(admin["id"]) if admin else None,
        "expires_at": time.time() + SESSION_TTL_SECONDS,
    }
    resp = JSONResponse({"ok": True})
    _session_cookie(resp, token, SESSION_TTL_SECONDS)
    return resp


@app.post("/auth/logout")
def auth_logout(request: Request):
    token = request.cookies.get("caop_session")
    if token:
        SESSIONS.pop(token, None)
    resp = JSONResponse({"ok": True})
    _clear_session_cookie(resp)
    return resp


@app.get("/auth/whoami")
def auth_whoami(request: Request):
    s = get_session(request.cookies.get("caop_session"))
    if not s:
        raise HTTPException(status_code=401, detail="Authentication required")
    return {
        "authenticated": True,
        "role": s.get("role") or "admin",
        "username": s.get("username") or None,
        "admin_id": s.get("admin_id"),
        "expires_at": s.get("expires_at"),
    }


def _session_user_key(session: dict | None) -> str | None:
    if not session:
        return None
    role = str(session.get("role") or "admin").strip() or "admin"
    username = str(session.get("username") or "").strip()
    if not username:
        username = "_default"
    return f"{role}:{username}"


@app.get("/ui/preferences")
def get_ui_preferences(request: Request):
    session = get_session(request.cookies.get("caop_session"))
    if not session:
        raise HTTPException(status_code=401, detail="unauthorized")
    user_key = _session_user_key(session)
    view_mode = None
    if user_key:
        try:
            with get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT view_mode FROM app_user_ui_prefs WHERE user_key=%s", (user_key,))
                    row = cur.fetchone()
                    if row and row[0] in ("mobile", "desktop"):
                        view_mode = row[0]
        except Exception:
            view_mode = None
    return {"view_mode": view_mode}


class UiPreferencesPayload(BaseModel):
    view_mode: str


@app.post("/ui/preferences")
def save_ui_preferences(payload: UiPreferencesPayload, request: Request):
    session = get_session(request.cookies.get("caop_session"))
    if not session:
        raise HTTPException(status_code=401, detail="unauthorized")
    role = str(session.get("role") or "admin")
    # Requirement: display option is only for guest users.
    if role != "guest":
        raise HTTPException(status_code=403, detail="display option only allowed for guest users")
    mode = str(payload.view_mode or "").strip().lower()
    if mode not in ("mobile", "desktop"):
        raise HTTPException(status_code=400, detail="view_mode must be 'mobile' or 'desktop'")
    user_key = _session_user_key(session)
    if not user_key:
        raise HTTPException(status_code=400, detail="invalid session user")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO app_user_ui_prefs(user_key, view_mode, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (user_key)
                DO UPDATE SET view_mode=EXCLUDED.view_mode, updated_at=NOW()
                """,
                (user_key, mode),
            )
    return {"ok": True, "view_mode": mode}


@app.get("/auth/qr.png")
def auth_qr_png(token: str, request: Request):
    """QR is derived from a pending server-side enrollment, not a secret URL."""
    session_token = request.cookies.get("caop_session")
    session = get_session(session_token)
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="administrator required")
    pending = TWOFA_ENROLL.get(token)
    if (not pending or pending.get("expires_at", 0) < time.time()
            or not session_token or not secrets.compare_digest(
                str(pending.get("owner_session") or ""), session_token)):
        raise HTTPException(status_code=404, detail="Enrollment unavailable")
    name = str(pending.get("username") or "")
    secret = str(pending.get("secret") or "")
    if not name or not secret:
        raise HTTPException(status_code=404, detail="Enrollment unavailable")
    uri = pyotp.TOTP(secret).provisioning_uri(name=name, issuer_name="CanopyOps")
    img = qrcode.make(uri)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def get_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is required. Set a strong, deployment-specific database URL via environment or .env.")
    lowered = DATABASE_URL.lower()
    if "postgresql://growtent:growtent@" in lowered or "replace_with" in lowered or "change-me" in lowered:
        raise RuntimeError("Refusing to use placeholder or weak default database credentials. Replace DATABASE_URL with deployment-specific credentials.")
    return psycopg2.connect(DATABASE_URL)


def _clean_optional_str(value):
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _clean_required_str(value):
    if value is None:
        return ""
    return str(value).strip()


def _normalise_pot_strains(value) -> dict:
    if isinstance(value, str):
        try:
            value = json.loads(value or "{}")
        except Exception:
            value = {}
    if not isinstance(value, dict):
        value = {}
    result = {}
    for idx, key in enumerate(POT_STRAIN_KEYS, start=1):
        strain = value.get(key)
        if strain is None:
            strain = value.get(f"pot{idx}_strain")
        result[key] = str(strain or "").strip()[:200]
    return result


def _pot_strains_json(value) -> str:
    return json.dumps(_normalise_pot_strains(value), ensure_ascii=False)


def _normalise_soil_sensor_hosts(value, *, validate_hosts: bool = False) -> list[str]:
    """Return exactly three pot-aligned soil sensor host slots.

    Empty entries are intentionally preserved so sensor 2 remains assigned to
    pot 2 even when pot 1 has no configured sensor.
    """
    if isinstance(value, str):
        try:
            parsed = json.loads(value or "[]")
            value = parsed
        except Exception:
            value = [line.strip() for line in value.splitlines()]
    if isinstance(value, dict):
        value = [value.get(f"sensor{idx}") or value.get(f"soil{idx}") for idx in range(1, 4)]
    if not isinstance(value, list):
        value = []

    result: list[str] = ["", "", ""]
    seen: set[str] = set()
    for index, item in enumerate(value[:3]):
        raw = str(item or "").strip()
        if not raw:
            continue
        try:
            host = validate_safe_sensor_host(raw) if validate_hosts else normalize_air_sensor_host(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"invalid soil sensor host: {exc}")
        if host and host not in seen:
            result[index] = host
            seen.add(host)
    return result


def _soil_sensors_json(value, *, validate_hosts: bool = False) -> str:
    return json.dumps(_normalise_soil_sensor_hosts(value, validate_hosts=validate_hosts), ensure_ascii=False)


def load_auth_config():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT enabled, username, password_hash, twofa_enabled, totp_secret, recovery_codes_json, guest_enabled, guest_username, guest_password_hash, guest_expires_at, pushover_device, pushover_app_token, pushover_user_key, gromate_api_password, history_api_enabled, air_sensor_enabled, air_sensor_host, soil_moisture_alert_enabled FROM app_auth_config WHERE id=1")
            row = cur.fetchone()
            if not row:
                # init_db always creates this row, including on first install.
                # An absent row later must never silently disable authentication.
                raise RuntimeError("Authentication configuration row missing")
            return {
                "enabled": bool(row[0]),
                "username": row[1],
                "password_hash": row[2],
                "twofa_enabled": bool(row[3]) if row[3] is not None else False,
                "totp_secret": open_secret(row[4]),
                "recovery_codes_json": row[5] or "[]",
                "guest_enabled": bool(row[6]) if row[6] is not None else False,
                "guest_username": row[7],
                "guest_password_hash": row[8],
                "guest_expires_at": row[9].isoformat() if row[9] else None,
                "pushover_device": row[10] or "",
                "pushover_app_token": open_secret(row[11]) or "",
                "pushover_user_key": open_secret(row[12]) or "",
                "gromate_api_password": open_secret(row[13]) or "",
                "history_api_enabled": bool(row[14]) if row[14] is not None else True,
                "air_sensor_enabled": bool(row[15]) if row[15] is not None else False,
                "air_sensor_host": row[16],
                "soil_moisture_alert_enabled": bool(row[17]) if row[17] is not None else True,
            }



def _admin_row_dict(row) -> dict | None:
    if not row:
        return None
    return {
        "id": int(row[0]),
        "username": row[1],
        "password_hash": row[2],
        "enabled": bool(row[3]),
        "twofa_enabled": bool(row[4]),
        "totp_secret": open_secret(row[5]),
        "recovery_codes_json": row[6] or "[]",
        "created_at": row[7].isoformat() if row[7] else None,
        "updated_at": row[8].isoformat() if row[8] else None,
    }


def _get_admin_user_by_username(username: str, *, include_disabled: bool = False) -> dict | None:
    username = str(username or "").strip()
    if not username:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            sql = """
                SELECT id, username, password_hash, enabled, twofa_enabled, totp_secret,
                       recovery_codes_json, created_at, updated_at
                FROM app_admin_users
                WHERE LOWER(username)=LOWER(%s)
            """
            if not include_disabled:
                sql += " AND enabled=TRUE"
            sql += " LIMIT 1"
            cur.execute(sql, (username,))
            return _admin_row_dict(cur.fetchone())


def _get_admin_user_by_id(admin_id: int, *, include_disabled: bool = True) -> dict | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            sql = """
                SELECT id, username, password_hash, enabled, twofa_enabled, totp_secret,
                       recovery_codes_json, created_at, updated_at
                FROM app_admin_users
                WHERE id=%s
            """
            if not include_disabled:
                sql += " AND enabled=TRUE"
            cur.execute(sql, (int(admin_id),))
            return _admin_row_dict(cur.fetchone())


def _list_admin_users(*, include_disabled: bool = True) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            sql = """
                SELECT id, username, password_hash, enabled, twofa_enabled, totp_secret,
                       recovery_codes_json, created_at, updated_at
                FROM app_admin_users
            """
            if not include_disabled:
                sql += " WHERE enabled=TRUE"
            sql += " ORDER BY id"
            cur.execute(sql)
            return [_admin_row_dict(row) for row in cur.fetchall()]


def _find_admin_user(username: str, password: str) -> dict | None:
    admin = _get_admin_user_by_username(username, include_disabled=False)
    if not admin or not _verify_secret(admin.get("password_hash"), password):
        return None
    return admin


def _sync_legacy_admin_mirror(cur, preferred_admin_id: int | None = None) -> None:
    """Keep the oldest active admin mirrored for rollback to pre-v0.322 releases."""
    cur.execute(
        """
        SELECT username, password_hash, twofa_enabled, totp_secret, recovery_codes_json
        FROM app_admin_users
        ORDER BY CASE WHEN enabled THEN 0 ELSE 1 END, id
        LIMIT 1
        """
    )
    row = cur.fetchone()
    if row:
        cur.execute(
            """
            UPDATE app_auth_config
            SET username=%s, password_hash=%s, twofa_enabled=%s, totp_secret=%s,
                recovery_codes_json=%s, updated_at=NOW()
            WHERE id=1
            """,
            (row[0], row[1], bool(row[2]), row[3], row[4] or "[]"),
        )


def _migrate_legacy_admin_if_needed(cur) -> None:
    """Idempotently migrate the pre-v0.322 single admin into app_admin_users."""
    cur.execute("SELECT COUNT(*) FROM app_admin_users")
    if int(cur.fetchone()[0] or 0) > 0:
        return
    cur.execute(
        """
        SELECT username, password_hash, twofa_enabled, totp_secret, recovery_codes_json
        FROM app_auth_config WHERE id=1
        """
    )
    legacy = cur.fetchone()
    if not legacy or not legacy[0] or not legacy[1]:
        return
    cur.execute(
        """
        INSERT INTO app_admin_users(
            username, password_hash, enabled, twofa_enabled, totp_secret,
            recovery_codes_json, created_at, updated_at
        ) VALUES (%s, %s, TRUE, %s, %s, %s, NOW(), NOW())
        ON CONFLICT (username) DO NOTHING
        """,
        (legacy[0], legacy[1], bool(legacy[2]), legacy[3], legacy[4] or "[]"),
    )



def is_initial_install_available() -> bool:
    """Return True only before the first admin password has been configured."""
    if not INSTALL_API_ENABLED:
        return False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM app_auth_config WHERE id=1")
            row = cur.fetchone()
            if row and row[0]:
                return False
            # An existing administrator is not a new installation, even if
            # its legacy mirror password is empty. Never offer public bootstrap
            # as a password-recovery mechanism; use manage_auth.py instead.
            cur.execute("SELECT 1 FROM app_admin_users WHERE COALESCE(password_hash, '') <> '' LIMIT 1")
            return cur.fetchone() is None


def _create_admin_session_response(username: str, admin_id: int | None = None):
    token = secrets.token_urlsafe(32)
    if admin_id is None:
        try:
            admin = _get_admin_user_by_username(username, include_disabled=True)
            admin_id = int(admin["id"]) if admin else None
        except Exception:
            admin_id = None
    SESSIONS[token] = {
        "authenticated": True,
        "role": "admin",
        "username": username,
        "admin_id": admin_id,
        "expires_at": time.time() + SESSION_TTL_SECONDS,
    }
    resp = JSONResponse({"ok": True, "installed": True, "username": username})
    _session_cookie(resp, token, SESSION_TTL_SECONDS)
    return resp


def _not_installable():
    # Behave as if the bootstrap endpoint does not exist once installation is complete.
    raise HTTPException(status_code=404, detail="install API is not available")


def _require_install_token(request: Request, payload: InstallPayload | None = None) -> None:
    if not INSTALL_API_REQUIRE_TOKEN:
        return
    if not INSTALL_API_TOKEN:
        raise HTTPException(status_code=503, detail="install API token is required but not configured")
    provided = (
        request.headers.get("x-install-token")
    )
    if not provided or not secrets.compare_digest(str(provided), INSTALL_API_TOKEN):
        raise HTTPException(status_code=403, detail="valid install token is required")


@app.get("/api/install")
def install_status():
    if not is_initial_install_available():
        _not_installable()
    return {"available": True, "app_version": APP_VERSION, "token_required": INSTALL_API_REQUIRE_TOKEN, "token_configured": bool(INSTALL_API_TOKEN)}


@app.post("/api/install")
def install_create_admin(payload: InstallPayload, request: Request):
    if not is_initial_install_available():
        _not_installable()
    _require_install_token(request, payload)

    username = (payload.username or "").strip()
    password = payload.password or ""
    password_confirm = payload.password_confirm or ""

    if not username:
        raise HTTPException(status_code=400, detail="admin username is required")
    if len(username) > 150:
        raise HTTPException(status_code=400, detail="admin username is too long")
    if not password:
        raise HTTPException(status_code=400, detail="admin password is required")
    if len(password) < 8 or len(password) > 1024:
        raise HTTPException(status_code=400, detail="admin password must have 8–1024 characters")
    if password != password_confirm:
        raise HTTPException(status_code=400, detail="password confirmation does not match")

    password_hash = _hash_secret(password)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM app_auth_config WHERE id=1 FOR UPDATE")
            row = cur.fetchone()
            if row and row[0]:
                _not_installable()
            if not row:
                cur.execute(
                    """
                    INSERT INTO app_auth_config(id, enabled, username, password_hash, twofa_enabled, totp_secret, recovery_codes_json, updated_at)
                    VALUES (1, TRUE, %s, %s, FALSE, NULL, '[]', NOW())
                    """,
                    (username, password_hash),
                )
            else:
                cur.execute(
                    """
                    UPDATE app_auth_config
                    SET enabled=TRUE,
                        username=%s,
                        password_hash=%s,
                        twofa_enabled=FALSE,
                        totp_secret=NULL,
                        recovery_codes_json='[]',
                        updated_at=NOW()
                    WHERE id=1
                    """,
                    (username, password_hash),
                )
            cur.execute(
                """
                INSERT INTO app_admin_users(username, password_hash, enabled, twofa_enabled, totp_secret, recovery_codes_json, created_at, updated_at)
                VALUES (%s, %s, TRUE, FALSE, NULL, '[]', NOW(), NOW())
                ON CONFLICT (username)
                DO UPDATE SET password_hash=EXCLUDED.password_hash, enabled=TRUE, updated_at=NOW()
                RETURNING id
                """,
                (username, password_hash),
            )
            admin_id = int(cur.fetchone()[0])
            _sync_legacy_admin_mirror(cur, admin_id)

    return _create_admin_session_response(username, admin_id)


@app.get("/install", response_class=HTMLResponse)
def install_page():
    if not is_initial_install_available():
        _not_installable()
    return f"""
    <html><head><title>CanopyOps Initial Setup</title><meta name="viewport" content="width=device-width, initial-scale=1" />
    {FAVICON_LINKS}
    <style>
      :root{{--bg:#0f172a;--text:#e2e8f0;--card:#1e293b;--muted:#94a3b8;--input:#0b1220;--inputBorder:rgba(148,163,184,.25);--btn:#2563eb;--err:#fca5a5;--ok:#86efac}}
      :root[data-theme='light']{{--bg:#eef2f5;--text:#0f172a;--card:#f8fafc;--muted:#64748b;--input:#ffffff;--inputBorder:rgba(51,65,85,.22);--btn:#1d4ed8;--err:#b91c1c;--ok:#15803d}}
      *{{box-sizing:border-box}}
      body{{font-family:Arial,Helvetica,sans-serif;background:var(--bg);color:var(--text);display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:18px}}
      .card{{background:var(--card);padding:20px;border-radius:14px;max-width:440px;width:100%;box-shadow:0 2px 14px rgba(2,6,23,.25)}}
      h1{{font-size:22px;margin:0 0 8px}}
      p{{color:var(--muted);line-height:1.45;margin:8px 0 16px}}
      label{{display:block;font-weight:700;margin-top:12px}}
      input,button{{width:100%;padding:11px;border-radius:9px;margin-top:7px;font-size:15px}}
      input{{background:var(--input);color:var(--text);border:1px solid var(--inputBorder)}}
      button{{background:var(--btn);color:#fff;border:0;font-weight:700;cursor:pointer;margin-top:16px}}
      button:disabled{{opacity:.65;cursor:wait}}
      .hint{{font-size:13px;color:var(--muted)}}
      #m{{margin-top:12px;min-height:20px}}
      .err{{color:var(--err)}} .ok{{color:var(--ok)}}
    </style></head>
    <body><div class="card">
      <h1>Initial installation</h1>
      <p>Create the first administrator account. This installation endpoint is only available until the first admin password has been stored.</p>
      <label for="u">Admin username</label>
      <input id="u" autocomplete="username" autocapitalize="none" spellcheck="false" placeholder="admin" autofocus />
      <div class="hint">Leading and trailing spaces are removed before saving.</div>
      <label for="p">Admin password</label>
      <input id="p" type="password" autocomplete="new-password" placeholder="At least 8 characters" />
      <label for="pc">Repeat password</label>
      <input id="pc" type="password" autocomplete="new-password" placeholder="Repeat password" />
      <label for="it">Install token</label>
      <input id="it" type="password" autocomplete="one-time-code" placeholder="Set INSTALL_API_TOKEN in .env" />
      <div class="hint">Required by default for first-run bootstrap. Store it only in your server-side .env file.</div>
      <button id="b">Create admin account</button>
      <div id="m"></div>
      <p class="hint">Version: {APP_VERSION}</p>
    </div>
    <script>
      try {{
        const t = (localStorage.getItem('gt_theme') || 'dark');
        document.documentElement.setAttribute('data-theme', t === 'light' ? 'light' : 'dark');
      }} catch {{}}
      async function submitInstall() {{
        const username = (u.value || '').trim();
        const password = p.value || '';
        const password_confirm = pc.value || '';
        const install_token = it.value || '';
        m.className=''; m.textContent='';
        if(!username){{m.className='err';m.textContent='Admin username is required.';u.focus();return;}}
        if(password.length < 8){{m.className='err';m.textContent='Admin password must be at least 8 characters.';p.focus();return;}}
        if(password !== password_confirm){{m.className='err';m.textContent='Password confirmation does not match.';pc.focus();return;}}
        b.disabled = true;
        try {{
          const headers = {{'Content-Type':'application/json'}};
          if(install_token){{headers['X-Install-Token']=install_token;}}
          const res = await fetch('/api/install', {{
            method:'POST',
            headers,
            body:JSON.stringify({{username,password,password_confirm}})
          }});
          const j = await res.json().catch(()=>({{}}));
          if(!res.ok){{m.className='err';m.textContent=j.detail || 'Installation failed.';b.disabled=false;return;}}
          m.className='ok'; m.textContent='Admin account created. Opening dashboard...';
          setTimeout(()=>{{ location.href='/app?page=dashboard'; }}, 350);
        }} catch(e) {{
          m.className='err'; m.textContent='Installation failed.'; b.disabled=false;
        }}
      }}
      b.onclick=submitInstall;
      [u,p,pc,it].forEach(el=>el.addEventListener('keydown',e=>{{if(e.key==='Enter'){{e.preventDefault();submitInstall();}}}}));
    </script></body></html>
    """


def _parse_iso_datetime(value: str | None):
    try:
        if not value:
            return None
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except Exception:
        return None


def list_guest_users(include_disabled: bool = True):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if include_disabled:
                cur.execute("SELECT id, username, password_hash, expires_at, enabled, created_at, updated_at FROM app_guest_users ORDER BY id")
            else:
                cur.execute("SELECT id, username, password_hash, expires_at, enabled, created_at, updated_at FROM app_guest_users WHERE enabled=TRUE ORDER BY id")
            rows = cur.fetchall()
            out = []
            for r in rows:
                out.append({
                    "id": r[0],
                    "username": r[1],
                    "password_hash": r[2],
                    "expires_at": r[3].isoformat() if r[3] else None,
                    "enabled": bool(r[4]),
                    "created_at": r[5].isoformat() if r[5] else None,
                    "updated_at": r[6].isoformat() if r[6] else None,
                })
            return out


def _find_active_guest_user(username: str, password: str):
    if not username or not password:
        return None
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, username, password_hash, expires_at, enabled
                FROM app_guest_users
                WHERE username=%s AND enabled=TRUE
                LIMIT 1
                """,
                (username,),
            )
            row = cur.fetchone()
            if not row or not _verify_secret(row[2], password):
                return None
            expires_at = row[3]
            if not expires_at or expires_at <= now:
                return {"expired": True}
            return {
                "id": row[0],
                "username": row[1],
                "expires_at": expires_at.isoformat(),
                "enabled": bool(row[4]),
            }

def get_session(token: str | None):
    if not token:
        return None
    s = SESSIONS.get(token)
    if not s:
        return None
    if s.get("expires_at", 0) < time.time():
        SESSIONS.pop(token, None)
        return None
    if not bool(s.get("authenticated")):
        return None
    return s


def is_valid_session(token: str | None) -> bool:
    return get_session(token) is not None


def require_admin(request: Request):
    try:
        cfg = load_auth_config()
    except Exception:
        LOGGER.exception("Cannot read authentication configuration for administrator check")
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    if not isinstance(cfg, dict) or not isinstance(cfg.get("enabled"), bool):
        LOGGER.error("Invalid authentication configuration during administrator check")
        raise HTTPException(status_code=503, detail="Authentication service unavailable")
    # Administrator operations always require an authenticated admin session.
    token = request.cookies.get("caop_session")
    session = get_session(token)
    if not session or (session.get("role") or "admin") != "admin":
        raise HTTPException(status_code=403, detail="admin required")


from services.security_headers import security_headers_middleware

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    public_exact = {
        "/favicon.svg", "/favicon.ico",
        "/auth/login", "/auth/login/2fa",
        "/install", "/api/install",
    }
    if path in public_exact:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    # Every application route requires a valid session. Database/configuration
    # errors must never weaken authentication (also for legacy enabled=false).
    try:
        cfg = load_auth_config()
    except Exception:
        LOGGER.exception("Cannot read authentication configuration")
        return JSONResponse(status_code=503, content={"detail": "Authentication service unavailable"},
                            headers={"Cache-Control": "no-store"})
    if not isinstance(cfg, dict) or not isinstance(cfg.get("enabled"), bool):
        LOGGER.error("Invalid authentication configuration")
        return JSONResponse(status_code=503, content={"detail": "Authentication service unavailable"},
                            headers={"Cache-Control": "no-store"})

    try:
        install_available = is_initial_install_available()
    except Exception:
        install_available = False
    if install_available and "text/html" in (request.headers.get("accept") or ""):
        return RedirectResponse(url="/install", status_code=302)

    token = request.cookies.get("caop_session")
    session = get_session(token)

    # Sensitive administrator-only URLs are checked separately from regular
    # authenticated user/guest access.
    grow_profile_shell = path == "/app" and request.query_params.get("page") == "grow-profile"
    always_admin = (
        path == "/setup"
        or path == "/grow-profile"
        or grow_profile_shell
        or path.startswith("/config")
        or path == "/download/project.zip"
        or path == "/openapi.json"
        or path == "/docs"
        or path.startswith("/docs/")
        or path == "/poll-errors"
        or path == "/api/poll-errors"
        or path == "/auth/qr.png"
    )
    if always_admin:
        if not session or (session.get("role") or "admin") != "admin":
            if "text/html" in (request.headers.get("accept") or ""):
                return RedirectResponse(url="/auth/login", status_code=302)
            return JSONResponse(status_code=403, content={"detail": "admin required"})

    # Mandatory login, regardless of the legacy app_auth_config.enabled bit.
    # Browsers see only the login page; APIs, camera feeds, previews, static
    # assets and even /health reveal no application data without a session.
    if not session:
        if "text/html" in (request.headers.get("accept") or ""):
            return RedirectResponse(url="/auth/login", status_code=302,
                                    headers={"Cache-Control": "no-store"})
        return JSONResponse(status_code=401, content={"detail": "Authentication required"},
                            headers={"Cache-Control": "no-store"})

    if session and (session.get("role") or "admin") == "guest":
        if path.startswith("/config") or always_admin:
            if "text/html" in (request.headers.get("accept") or ""):
                return RedirectResponse(url="/app?page=dashboard", status_code=302)
            return JSONResponse(status_code=403, content={"detail": "guest mode: access denied"})
        if request.method.upper() != "GET" and path != "/auth/logout":
            return JSONResponse(status_code=403, content={"detail": "guest mode: write actions disabled"})

    if _step_up_required_for(path, request.method):
        try:
            require_recent_admin_confirmation(request)
        except HTTPException as exc:
            content = {"detail": exc.detail}
            if exc.status_code == 428:
                content["code"] = "step_up_required"
            return JSONResponse(status_code=exc.status_code, content=content,
                                headers={"Cache-Control": "no-store", **(exc.headers or {})})

    response = await call_next(request)
    refreshed_max_age = _refresh_session_if_needed(token, session)
    if refreshed_max_age is not None:
        _session_cookie(response, token, refreshed_max_age)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.method == "GET" and (
        path.startswith("/app") or path.startswith("/setup") or path.startswith("/dashboard") or path.startswith("/changelog") or path.startswith("/strain")
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# Outer middleware covers early redirects/401/403/503 responses as well.
app.middleware("http")(security_headers_middleware)


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tents (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    source_url TEXT NOT NULL UNIQUE,
                    rtsp_url TEXT,
                    shelly_main_user TEXT,
                    shelly_main_password TEXT,
                    irrigation_plan_json TEXT NOT NULL DEFAULT '{"enabled":false,"every_n_days":1,"offset_after_light_on_min":0}',
                    irrigation_last_run_date DATE,
                    pot_strains_json TEXT NOT NULL DEFAULT '{"pot1":"","pot2":"","pot3":""}',
                    pot_positions_json TEXT NOT NULL DEFAULT '{"pot1":null,"pot2":null,"pot3":null}',
                    soil_sensors_json TEXT NOT NULL DEFAULT '[]',
                    backend_write_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    backend_controller_url TEXT,
                    backend_hmac_secret TEXT,
                    heap_alert_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    growlight_power_alert_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    growlight_power_drop_w DOUBLE PRECISION NOT NULL DEFAULT 20.0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS rtsp_url TEXT;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS shelly_main_user TEXT;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS shelly_main_password TEXT;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS irrigation_plan_json TEXT NOT NULL DEFAULT '{\"enabled\":false,\"every_n_days\":1,\"offset_after_light_on_min\":0}';")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS irrigation_last_run_date DATE;")
            from services.irrigation_store import create_tables
            create_tables(cur)
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS pot_strains_json TEXT NOT NULL DEFAULT '{\"pot1\":\"\",\"pot2\":\"\",\"pot3\":\"\"}';")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS pot_positions_json TEXT NOT NULL DEFAULT '{\"pot1\":null,\"pot2\":null,\"pot3\":null}';")
            # Optional, per-tent VPD automation is OFF by default. The applied
            # state stays separate to guarantee once-per-phase-week updates.
            cur.execute("""ALTER TABLE tents ADD COLUMN IF NOT EXISTS vpd_auto_plan_json TEXT NOT NULL DEFAULT
                '{"enabled":false,"vegetative":[0.6,0.7,0.9,1.0,1.1,1.15],"flowering":[1.0,1.1,1.25,1.3,1.35,1.4,1.4,1.35,1.3,1.3],"drying":0.9}'""")
            cur.execute("""CREATE TABLE IF NOT EXISTS tent_vpd_auto_state (
                tent_id INTEGER PRIMARY KEY REFERENCES tents(id) ON DELETE CASCADE,
                applied_phase INTEGER, applied_week INTEGER, applied_target DOUBLE PRECISION,
                applied_at TIMESTAMPTZ,
                attempt_phase INTEGER, attempt_week INTEGER, attempt_target DOUBLE PRECISION,
                attempt_at TIMESTAMPTZ, last_status TEXT
            )""")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS soil_sensors_json TEXT NOT NULL DEFAULT '[]';")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS backend_write_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS backend_controller_url TEXT;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS backend_hmac_secret TEXT;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS heap_alert_enabled BOOLEAN NOT NULL DEFAULT TRUE;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS growlight_power_alert_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE tents ADD COLUMN IF NOT EXISTS growlight_power_drop_w DOUBLE PRECISION NOT NULL DEFAULT 20.0;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS grow_write_audit (
                    id BIGSERIAL PRIMARY KEY,
                    tent_id INTEGER REFERENCES tents(id) ON DELETE SET NULL,
                    tent_name TEXT NOT NULL DEFAULT '',
                    admin_username TEXT NOT NULL DEFAULT '',
                    changed_fields_json TEXT NOT NULL DEFAULT '[]',
                    firmware_request_id TEXT,
                    http_status INTEGER,
                    result_code TEXT NOT NULL DEFAULT '',
                    verification_ok BOOLEAN NOT NULL DEFAULT FALSE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_grow_write_audit_tent_created ON grow_write_audit(tent_id, created_at DESC);")
            cur.execute("ALTER TABLE tents DROP COLUMN IF EXISTS exhaust_vpd_plan_json;")
            cur.execute("ALTER TABLE tents DROP COLUMN IF EXISTS exhaust_vpd_triggered;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS tent_state (
                    id BIGSERIAL PRIMARY KEY,
                    tent_id INTEGER NOT NULL REFERENCES tents(id) ON DELETE CASCADE,
                    captured_at TIMESTAMPTZ NOT NULL,
                    payload JSONB NOT NULL
                );
                """
            )
            shelly_history.create_tables(cur)
            shelly_history.create_main_config_table(cur)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS soil_moisture_alert_state (
                    tent_id INTEGER NOT NULL REFERENCES tents(id) ON DELETE CASCADE,
                    pot_index SMALLINT NOT NULL,
                    last_notified_date DATE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (tent_id, pot_index),
                    CHECK (pot_index BETWEEN 1 AND 3)
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS temperature_alert_config (
                    id INTEGER PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    threshold_c DOUBLE PRECISION NOT NULL DEFAULT 30.0,
                    display_unit TEXT NOT NULL DEFAULT 'C',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CHECK (id = 1),
                    CHECK (threshold_c >= 0 AND threshold_c <= 80)
                );
                """
            )
            cur.execute("ALTER TABLE temperature_alert_config ADD COLUMN IF NOT EXISTS display_unit TEXT NOT NULL DEFAULT 'C';")
            cur.execute(
                "INSERT INTO temperature_alert_config(id, enabled, threshold_c, display_unit) VALUES (1, FALSE, 30.0, 'C') ON CONFLICT (id) DO NOTHING"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS temperature_alert_state (
                    tent_id INTEGER NOT NULL REFERENCES tents(id) ON DELETE CASCADE,
                    sensor_key TEXT NOT NULL,
                    alert_active BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (tent_id, sensor_key),
                    CHECK (sensor_key IN ('bme280', 'ds18b20'))
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS flood_alert_config (
                    id INTEGER PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    CHECK (id = 1)
                );
                """
            )
            cur.execute(
                "INSERT INTO flood_alert_config(id, enabled) VALUES (1, FALSE) ON CONFLICT (id) DO NOTHING"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS flood_alert_state (
                    tent_id INTEGER PRIMARY KEY REFERENCES tents(id) ON DELETE CASCADE,
                    alert_active BOOLEAN NOT NULL DEFAULT FALSE,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("ALTER TABLE flood_alert_state ADD COLUMN IF NOT EXISTS battery_alert_last_sent TIMESTAMPTZ;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_auth_config (
                    id INTEGER PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    username TEXT,
                    password_hash TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS twofa_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS totp_secret TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS recovery_codes_json TEXT NOT NULL DEFAULT '[]';")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS guest_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS guest_username TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS guest_password_hash TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS guest_expires_at TIMESTAMPTZ;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS pushover_device TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS pushover_app_token TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS pushover_user_key TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS soil_moisture_alert_enabled BOOLEAN NOT NULL DEFAULT TRUE;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS gromate_api_password TEXT;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS history_api_enabled BOOLEAN NOT NULL DEFAULT TRUE;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS air_sensor_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
            cur.execute("ALTER TABLE app_auth_config ADD COLUMN IF NOT EXISTS air_sensor_host TEXT;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_admin_users (
                    id BIGSERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    twofa_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                    totp_secret TEXT,
                    recovery_codes_json TEXT NOT NULL DEFAULT '[]',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_app_admin_users_username_lower ON app_admin_users(LOWER(username));")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_totp_replay (
                    account_key TEXT PRIMARY KEY,
                    secret_fingerprint TEXT NOT NULL,
                    last_step BIGINT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_guest_users (
                    id SERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_guest_users (
                    id BIGSERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_app_guest_users_enabled_exp ON app_guest_users(enabled, expires_at);")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_user_ui_prefs (
                    user_key TEXT PRIMARY KEY,
                    view_mode TEXT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS strains (
                    id BIGSERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    genetics TEXT NOT NULL DEFAULT '',
                    thc TEXT NOT NULL DEFAULT '',
                    cbd TEXT NOT NULL DEFAULT '',
                    effects TEXT NOT NULL DEFAULT '',
                    aroma TEXT NOT NULL DEFAULT '',
                    flowering_weeks TEXT NOT NULL DEFAULT '',
                    effect TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS genetics TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS thc TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS cbd TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS effects TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS aroma TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS flowering_weeks TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ADD COLUMN IF NOT EXISTS effect TEXT NOT NULL DEFAULT '';")
            cur.execute("ALTER TABLE strains ALTER COLUMN effect SET DEFAULT '';")
            cur.execute("UPDATE strains SET effects=effect WHERE COALESCE(effects, '') = '' AND COALESCE(effect, '') <> '';")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_strains_name_lower ON strains(LOWER(name));")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_tent_state_tent_time ON tent_state(tent_id, captured_at DESC);")
            cur.execute(
                """
                INSERT INTO app_auth_config(id, enabled)
                VALUES (1, TRUE)
                ON CONFLICT (id) DO UPDATE SET enabled=TRUE
                WHERE app_auth_config.enabled IS DISTINCT FROM TRUE;
                """
            )
            _migrate_legacy_admin_if_needed(cur)
            # Upgrade existing plaintext credentials in the SAME transaction.
            # Missing or incorrect encryption keys cannot partially migrate data.
            migrate_legacy_secrets(cur)
            # No default tent auto-insert on fresh installs.


def _first_str(data: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = data.get(key)
        if value is not None:
            value = str(value).strip()
            if value:
                return value
    return ""


def _normalise_strain(data: dict) -> dict:
    item = {
        field: _first_str(data, STRAIN_PAYLOAD_ALIASES.get(field, (field,)))
        for field in STRAIN_FIELD_TO_CSV
    }
    item["genetics"] = _normalise_genetics(item["genetics"], item["name"])
    item["flowering_weeks"] = normalize_flowering_weeks(item["flowering_weeks"]) or ""
    return item


def _normalise_genetics(value: str, strain_name: str = "") -> str:
    normalized = str(value or "").strip().casefold()
    compact = normalized.replace(" ", "").replace("_", "-")
    if normalized in {"sativa-hybrid", "sativa hybrid"}:
        return "Sativa-hybrid"
    if normalized in {"indica-hybrid", "indica hybrid"}:
        return "Indica-hybrid"
    if compact in {"50/50", "50-50", "50:50", "5050"} or "balanced" in normalized:
        return "50/50"
    if "hybrid" in normalized or "/" in normalized:
        if "sativa" in normalized and "indica" not in normalized:
            return "Sativa-hybrid"
        if "indica" in normalized and "sativa" not in normalized:
            return "Indica-hybrid"
        if "sativa" in normalized and "indica" in normalized:
            return "50/50"
        name = str(strain_name or "").strip().casefold()
        if name == "jack herer":
            return "Sativa-hybrid"
        return "50/50"
    if "sativa" in normalized and not normalized.startswith("indica"):
        return "Sativa"
    if "indica" in normalized:
        return "Indica"
    return ""


def _parse_strains_csv_text(csv_text: str) -> list[dict]:
    try:
        reader = csv.DictReader(io.StringIO(str(csv_text or ""), newline=""))
        fieldnames = [str(name or "").strip() for name in (reader.fieldnames or [])]
        if not fieldnames:
            raise ValueError("strain CSV has no header row")
        if not any(column in fieldnames for column in STRAIN_CSV_ALIASES["name"]):
            raise ValueError("strain CSV is missing column: Name")
        rows: list[dict] = []
        seen_names: set[str] = set()
        for row_number, row in enumerate(reader, start=2):
            item = {
                field: _first_str(row, STRAIN_CSV_ALIASES.get(field, (csv_column,)))
                for field, csv_column in STRAIN_FIELD_TO_CSV.items()
            }
            item["genetics"] = _normalise_genetics(item["genetics"], item["name"])
            if not item["name"]:
                # Ignore completely empty CSV lines, but reject populated rows without a name.
                if any(str(value or "").strip() for value in row.values()):
                    raise ValueError(f"strain CSV row {row_number} has no Name")
                continue
            if not any(column in fieldnames for column in STRAIN_CSV_ALIASES["flowering_weeks"]):
                item.pop("flowering_weeks", None)  # legacy CSV must not erase existing values
            else:
                try:
                    item["flowering_weeks"] = normalize_flowering_weeks(item["flowering_weeks"]) or ""
                except ValueError as exc:
                    raise ValueError(f"strain CSV row {row_number}: {exc}") from exc
            key = item["name"].casefold()
            if key in seen_names:
                raise ValueError(f'duplicate strain name in CSV: {item["name"]}')
            seen_names.add(key)
            rows.append(item)
        if not rows:
            raise ValueError("strain CSV contains no strain rows")
        return rows
    except csv.Error as exc:
        raise ValueError(f"invalid strain CSV: {exc}") from exc


def _parse_strains_csv_bytes(data: bytes) -> list[dict]:
    if not data:
        raise ValueError("strain CSV is empty")
    if len(data) > STRAINS_CSV_IMPORT_MAX_BYTES:
        raise ValueError(f"strain CSV is too large (max {STRAINS_CSV_IMPORT_MAX_BYTES} bytes)")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("strain CSV must be UTF-8 encoded") from exc
    return _parse_strains_csv_text(text)


def _upsert_strains_db(strains: list[dict]) -> dict:
    created = 0
    updated = 0
    unchanged = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            for raw in strains:
                item = _normalise_strain(raw)
                cur.execute(
                    """
                    SELECT id, name, genetics, thc, cbd, effects, aroma, flowering_weeks
                    FROM strains
                    WHERE LOWER(name)=LOWER(%s)
                    LIMIT 1
                    """,
                    (item["name"],),
                )
                row = cur.fetchone()
                if not row:
                    cur.execute(
                        """
                        INSERT INTO strains(name, genetics, thc, cbd, effects, aroma, flowering_weeks, effect)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            item["name"],
                            item["genetics"],
                            item["thc"],
                            item["cbd"],
                            item["effects"],
                            item["aroma"],
                            item["flowering_weeks"],
                            item["effects"],
                        ),
                    )
                    created += 1
                    continue

                current = _db_strain_row(row)
                if not any(key in raw for key in STRAIN_PAYLOAD_ALIASES["flowering_weeks"]):
                    item["flowering_weeks"] = current["flowering_weeks"]
                comparable_fields = ("name", "genetics", "thc", "cbd", "effects", "aroma", "flowering_weeks")
                if all(str(current.get(field) or "") == str(item.get(field) or "") for field in comparable_fields):
                    unchanged += 1
                    continue

                cur.execute(
                    """
                    UPDATE strains
                    SET name=%s,
                        genetics=%s,
                        thc=%s,
                        cbd=%s,
                        effects=%s,
                        aroma=%s,
                        flowering_weeks=%s,
                        effect=%s,
                        updated_at=NOW()
                    WHERE id=%s
                    """,
                    (
                        item["name"],
                        item["genetics"],
                        item["thc"],
                        item["cbd"],
                        item["effects"],
                        item["aroma"],
                        item["flowering_weeks"],
                        item["effects"],
                        int(row[0]),
                    ),
                )
                updated += 1
    return {
        "rows": len(strains),
        "created": created,
        "updated": updated,
        "unchanged": unchanged,
    }


def _read_strains_csv_unlocked() -> list[dict]:
    if not STRAINS_CSV_PATH.exists():
        return []
    try:
        data = STRAINS_CSV_PATH.read_bytes()
        return _parse_strains_csv_bytes(data)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"could not read strain CSV: {exc}") from exc


def _write_strains_csv_unlocked(strains: list[dict]) -> None:
    STRAINS_CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_path = tempfile.mkstemp(
        prefix=f".{STRAINS_CSV_PATH.name}.",
        suffix=".tmp",
        dir=str(STRAINS_CSV_PATH.parent),
        text=True,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=STRAINS_CSV_COLUMNS)
            writer.writeheader()
            for strain in strains:
                item = _normalise_strain(strain)
                writer.writerow({
                    csv_column: item[field]
                    for field, csv_column in STRAIN_FIELD_TO_CSV.items()
                })
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o644)
        os.replace(temporary_path, STRAINS_CSV_PATH)
    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def _strain_response(strain: dict, index: int) -> dict:
    return {"id": index + 1, **_normalise_strain(strain)}


def _db_strain_row(row) -> dict:
    return {
        "id": int(row[0]),
        "name": row[1] or "",
        "genetics": _normalise_genetics(row[2] or "", row[1] or ""),
        "thc": row[3] or "",
        "cbd": row[4] or "",
        "effects": row[5] or "",
        "aroma": row[6] or "",
        "flowering_weeks": row[7] or "",
    }


def _read_strains_db() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, genetics, thc, cbd, effects, aroma, flowering_weeks
                FROM strains
                ORDER BY LOWER(name), id
                """
            )
            return [_db_strain_row(row) for row in cur.fetchall()]


def _insert_strains_db(strains: list[dict], replace: bool = False) -> int:
    imported = 0
    seen_names = set()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if replace:
                cur.execute("DELETE FROM strains")
            for raw in strains:
                if not isinstance(raw, dict):
                    continue
                legacy_effect = _first_str(raw, ("effects", "effects_en", "effect", "effects_de"))
                item = _normalise_strain({**raw, "effects": legacy_effect})
                key = item["name"].casefold()
                if not item["name"] or key in seen_names:
                    continue
                seen_names.add(key)
                cur.execute("SELECT 1 FROM strains WHERE LOWER(name)=LOWER(%s) LIMIT 1", (item["name"],))
                if cur.fetchone():
                    continue
                cur.execute(
                    """
                    INSERT INTO strains(name, genetics, thc, cbd, effects, aroma, flowering_weeks, effect)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        item["name"],
                        item["genetics"],
                        item["thc"],
                        item["cbd"],
                        item["effects"],
                        item["aroma"],
                        item["flowering_weeks"],
                        item["effects"],
                    ),
                )
                if cur.fetchone():
                    imported += 1
            if replace:
                cur.execute("SELECT COALESCE(MAX(id), 1) FROM strains")
                max_id = int(cur.fetchone()[0] or 1)
                cur.execute("SELECT setval(pg_get_serial_sequence('strains','id'), %s, true)", (max_id,))
    return imported


def _ensure_strains_db() -> None:
    """Use PostgreSQL as the strain source of truth; seed once from CSV when empty."""
    with STRAINS_CSV_LOCK:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE strains SET effects=effect WHERE COALESCE(effects, '') = '' AND COALESCE(effect, '') <> ''")
                cur.execute("SELECT COUNT(*) FROM strains")
                count = int(cur.fetchone()[0] or 0)
        if count > 0:
            return
        seed_rows = _read_strains_csv_unlocked() if STRAINS_CSV_PATH.exists() else []
        imported = _insert_strains_db(seed_rows, replace=False)
        if imported:
            LOGGER.info("Seeded %d strain records from %s into PostgreSQL", imported, STRAINS_CSV_PATH)

def _to_float(v):
    try:
        n = float(v)
        return n if n == n else None
    except Exception:
        return None


def _normalise_growlight_power_drop_w(value, default: float = 20.0) -> float:
    parsed = _to_float(value)
    if parsed is None or not math.isfinite(parsed):
        parsed = float(default)
    return max(1.0, min(1000.0, float(parsed)))


def _ema_next(prev: float | None, cur: float | None, alpha: float):
    if cur is None:
        return prev
    if prev is None:
        return cur
    a = max(0.0, min(1.0, float(alpha)))
    return (a * cur) + ((1.0 - a) * prev)


def _sensor_values_valid(temp_c: float | None, humidity_pct: float | None, vpd_kpa: float | None) -> bool:
    if temp_c is None or humidity_pct is None or vpd_kpa is None:
        return False
    if not (TEMP_MIN_C <= temp_c <= TEMP_MAX_C):
        return False
    if not (0.0 <= humidity_pct <= 100.0):
        return False
    if not (VPD_MIN_KPA <= vpd_kpa <= VPD_MAX_KPA):
        return False
    return True


def _get_last_payload(tent_id: int):
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT payload
                    FROM tent_state
                    WHERE tent_id=%s
                    ORDER BY captured_at DESC
                    LIMIT 1
                    """,
                    (tent_id,),
                )
                row = cur.fetchone()
                return (row[0] or {}) if row else {}
    except Exception:
        return {}


def _soil_sensor_url(host: str | None) -> str | None:
    try:
        normalized = normalize_air_sensor_host(host)
    except ValueError:
        return None
    if not normalized:
        return None
    return f"http://{normalized}/api/current-values"


def _clean_soil_sensor(item: object, index: int) -> dict | None:
    if not isinstance(item, dict):
        return None
    moisture = _to_float(item.get("moisture_percent"))
    raw_adc = _to_float(item.get("raw_adc"))
    if moisture is None and raw_adc is None:
        return None

    calibrated_raw = item.get("calibrated")
    calibrated = None
    if isinstance(calibrated_raw, bool):
        calibrated = calibrated_raw
    elif calibrated_raw is not None:
        calibrated = str(calibrated_raw).strip().lower() in {"1", "true", "yes", "on"}

    pot_index_raw = _to_float(item.get("pot_index"))
    pot_index = int(pot_index_raw) if pot_index_raw is not None and 1 <= int(pot_index_raw) <= 3 else index
    sensor_name = str(item.get("sensor") or item.get("device") or f"SoilSensor-{index}").strip()
    device_name = str(item.get("device") or sensor_name).strip()
    return {
        "id": sensor_name or device_name or f"SoilSensor-{index}",
        "pot_index": pot_index,
        "device": device_name or sensor_name or f"SoilSensor-{index}",
        "sensor": sensor_name or device_name or f"SoilSensor-{index}",
        "signal_pin": str(item.get("signal_pin") or "").strip() or None,
        "firmware_version": str(item.get("firmware_version") or "").strip() or None,
        "raw_adc": int(raw_adc) if raw_adc is not None else None,
        "moisture_percent": round(max(0.0, min(100.0, moisture)), 2) if moisture is not None else None,
        "calibrated": calibrated,
        "sensor_plausible": item.get("sensor_plausible") if isinstance(item.get("sensor_plausible"), bool) else None,
        "sensor_status": str(item.get("sensor_status") or "").strip() or None,
        "last_measurement_at": str(item.get("last_measurement_at") or "").strip() or None,
        "wifi_rssi": int(_to_float(item.get("wifi_rssi"))) if _to_float(item.get("wifi_rssi")) is not None else None,
        "uptime_seconds": int(_to_float(item.get("uptime_seconds"))) if _to_float(item.get("uptime_seconds")) is not None else None,
    }


def _parse_soil_sensor_payload(payload: object) -> list[dict]:
    candidates: object
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        for key in ("sensors", "soil_sensors", "current_values", "values"):
            value = payload.get(key)
            if isinstance(value, list):
                candidates = value
                break
        else:
            candidates = [payload]
    else:
        candidates = []

    sensors: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(candidates, start=1):
        cleaned = _clean_soil_sensor(item, index)
        if not cleaned:
            continue
        sid = str(cleaned.get("id") or f"SoilSensor-{index}")
        if sid in seen:
            continue
        seen.add(sid)
        sensors.append(cleaned)
        if len(sensors) >= 3:
            break
    return sensors


def _refresh_soil_sensors_in_payload(payload: dict, tent: dict, client: httpx.Client) -> None:
    tent_id = int(tent.get("id"))
    hosts = _normalise_soil_sensor_hosts(tent.get("soil_sensors"))
    if not any(hosts):
        return

    now = time.monotonic()
    cache = SOIL_SENSOR_CACHE.get(tent_id) or {}
    hosts_key = "|".join(hosts)
    if cache.get("hosts_key") != hosts_key:
        cache = {"hosts_key": hosts_key}
    should_poll = cache.get("last_poll_monotonic") is None or (
        now - float(cache.get("last_poll_monotonic") or 0.0)
    ) >= max(1, SOIL_SENSOR_POLL_SECONDS)

    if should_poll:
        sensors_by_host = dict(cache.get("sensors_by_host") or {})
        errors: dict[str, str] = {}
        last_poll_at = datetime.now(timezone.utc).isoformat()
        cache = {
            **cache,
            "last_poll_monotonic": now,
            "last_poll_at": last_poll_at,
            "hosts_key": hosts_key,
        }
        for pot_index, host in enumerate(hosts, start=1):
            if not host:
                continue
            url = _soil_sensor_url(host)
            if not url:
                errors[host] = "invalid soil sensor host"
                continue
            try:
                r = client.get(url, timeout=5.0)
                r.raise_for_status()
                sensors = _parse_soil_sensor_payload(r.json())
                if sensors:
                    sensor = sensors[0]
                    sensor["pot_index"] = pot_index
                    sensor["host"] = host
                    sensor["poll_url"] = url
                    sensor["poll_ok"] = True
                    sensor["last_error"] = None
                    sensors_by_host[host] = sensor
                else:
                    errors[host] = "soil sensor response contained no usable values"
            except Exception as exc:
                errors[host] = str(exc)
                if host in sensors_by_host and isinstance(sensors_by_host[host], dict):
                    sensors_by_host[host] = {
                        **sensors_by_host[host],
                        "poll_ok": False,
                        "last_error": str(exc),
                    }
        sensors = [sensors_by_host[host] for host in hosts if host and host in sensors_by_host][:3]
        cache.update({"ok": not errors, "sensors_by_host": sensors_by_host, "sensors": sensors, "last_errors": errors})
        SOIL_SENSOR_CACHE[tent_id] = cache

    sensors = cache.get("sensors") or []
    if sensors:
        payload["soil.sensors"] = sensors
    payload["soil.poll.ok"] = bool(cache.get("ok")) if cache else False
    payload["soil.poll.hosts"] = hosts
    payload["soil.poll.lastPollAt"] = cache.get("last_poll_at")
    payload["soil.poll.lastErrors"] = cache.get("last_errors") or {}


def save_state(tent_id: int, payload: dict, source_url=None):
    captured_at = datetime.now(timezone.utc)

    # VPD is owned by the ESP regulation channel. Preserve the existing
    # temperature/humidity handling, without calculating or filling a VPD.
    d = dict(payload or {})

    raw_t = _to_float(d.get("sensors.cur.temperatureRawC"))
    raw_h = _to_float(d.get("sensors.cur.humidityRawPct"))
    if raw_t is None:
        raw_t = _to_float(d.get("sensors.raw.temperatureC"))
    if raw_h is None:
        raw_h = _to_float(d.get("sensors.raw.humidityPct"))

    raw_vpd = _esp_raw_vpd(d)

    # Retain existing temperature/humidity continuity only. VPD is never filled
    # from a prior sample, another channel or a backend calculation.
    if raw_t is None or raw_h is None:
        prev = _get_last_payload(tent_id)
        if raw_t is None:
            raw_t = _to_float(prev.get("sensors.raw.temperatureC"))
        if raw_h is None:
            raw_h = _to_float(prev.get("sensors.raw.humidityPct"))

    # Mark tent sensor initialization as valid from first accepted sample.
    if not SENSOR_INIT.get(tent_id):
        SENSOR_INIT[tent_id] = True

    sm_t = _to_float(d.get("sensors.smoothed.temperatureC"))
    sm_h = _to_float(d.get("sensors.smoothed.humidityPct"))
    if sm_t is None:
        sm_t = _to_float(d.get("sensors.cur.temperatureC"))
    if sm_h is None:
        sm_h = _to_float(d.get("sensors.cur.humidityPct"))
    sm_vpd = _esp_control_vpd(d)
    if sm_t is None or sm_h is None:
        prev = _get_last_payload(tent_id)
        if sm_t is None:
            sm_t = _to_float(prev.get("sensors.smoothed.temperatureC"))
        if sm_h is None:
            sm_h = _to_float(prev.get("sensors.smoothed.humidityPct"))

    payload = dict(payload or {})
    payload["sensors.raw.temperatureC"] = raw_t
    payload["sensors.raw.humidityPct"] = raw_h
    payload["sensors.raw.vpdKpa"] = raw_vpd
    payload["sensors.smoothed.temperatureC"] = sm_t
    payload["sensors.smoothed.humidityPct"] = sm_h
    payload["sensors.smoothed.vpdKpa"] = sm_vpd

    # Keep UI-facing cur keys populated for continuity when controller sends nulls.
    if _to_float(payload.get("sensors.cur.temperatureC")) is None:
        payload["sensors.cur.temperatureC"] = sm_t
    if _to_float(payload.get("sensors.cur.humidityPct")) is None:
        payload["sensors.cur.humidityPct"] = sm_h
    if _to_float(payload.get("sensors.cur.temperatureRawC")) is None:
        payload["sensors.cur.temperatureRawC"] = raw_t
    if _to_float(payload.get("sensors.cur.humidityRawPct")) is None:
        payload["sensors.cur.humidityRawPct"] = raw_h
    payload = _normalise_vpd_channels(payload)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tent_state(tent_id, captured_at, payload) VALUES (%s, %s, %s::jsonb)",
                (tent_id, captured_at, json.dumps(payload)),
            )
            if "settings.shelly.main.ip" in payload:
                shelly_history.remember_main_config(cur, tent_id, payload, captured_at, source_url=source_url)


def cleanup_old_data():
    # Keep only the last RETENTION_DAYS days of history.
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM tent_state
                WHERE captured_at < NOW() - (%s || ' days')::interval
                """,
                (RETENTION_DAYS,),
            )
            cur.execute("DELETE FROM shelly_history WHERE captured_at < NOW() - (%s || ' days')::interval",
                        (RETENTION_DAYS,))


def _stored_shelly_main_password(tent: dict | None) -> str:
    """Return the internal stored Shelly password without exposing the public API field name."""
    if not isinstance(tent, dict):
        return ""
    return str(open_secret(tent.get("_shelly_main_password") or tent.get("shelly_main_password")) or "").strip()


def list_tent_sources():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password, irrigation_plan_json, irrigation_last_run_date, pot_strains_json, soil_sensors_json, growlight_power_alert_enabled, growlight_power_drop_w, heap_alert_enabled FROM tents ORDER BY id")
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "name": r[1],
                    "source_url": r[2],
                    "rtsp_url": open_secret(r[3]),
                    "shelly_main_user": r[4] or "",
                    "_shelly_main_password": open_secret(r[5]) or "",
                    "irrigation_plan": json.loads(r[6] or '{}') if r[6] else {},
                    "irrigation_last_run_date": r[7].isoformat() if r[7] else None,
                    "pot_strains": _normalise_pot_strains(r[8] if len(r) > 8 else None),
                    "soil_sensors": _normalise_soil_sensor_hosts(r[9] if len(r) > 9 else None),
                    "growlight_power_alert_enabled": bool(r[10]) if len(r) > 10 else False,
                    "heap_alert_enabled": bool(r[12]) if len(r) > 12 else True,
                    "growlight_power_drop_w": float(r[11] if len(r) > 11 and r[11] is not None else 20.0),
                }
                for r in rows
            ]


def register_rtsp_stream(tent_id: int, rtsp_url: str):
    if not rtsp_url:
        return
    try:
        rtsp_url = validate_rtsp_url(rtsp_url, resolve=True)
        with httpx.Client(timeout=4.0, follow_redirects=False) as client:
            client.put(f"{GO2RTC_BASE_URL}/api/streams", json={f"tent_{tent_id}": rtsp_url})
    except Exception:
        # Device URLs may contain RTSP credentials. Never log exception strings.
        print(f"[go2rtc] register failed for tent #{tent_id}")


def _latest_shelly_cache(tent_id: int, payload: dict, device=None, *, dashboard_grace=False):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT DISTINCT ON (device) device, captured_at, state
                FROM shelly_history
                WHERE tent_id=%s AND (%s::text IS NULL OR device=%s)
                  AND captured_at >= NOW() - INTERVAL '120 seconds'
                  AND (NOT %s OR jsonb_typeof(state->'isOn') = 'boolean')
                ORDER BY device, captured_at DESC
            """, (tent_id, device, device, dashboard_grace))
            rows = cur.fetchall()
    return shelly_history.fresh_states(rows, payload, datetime.now(timezone.utc))


def _refresh_main_shelly_in_payload(payload: dict, tent: dict):
    # Preserve the legacy raw ESP/export projection, but do not perform a
    # second device read. The authoritative power history has its own clock.
    try:
        reading = _latest_shelly_cache(tent["id"], payload, "main").get("main")
        if reading:
            for field in ("Watt", "Wh"):
                if reading.get(field) is not None:
                    payload[f"cur.shelly.main.{field}"] = reading[field]
    except Exception:
        print(f"[main-shelly-cache] tent #{tent.get('id')} unavailable")


def _store_shelly_sample(tent_id, key, ts, state):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO shelly_history(tent_id, device, captured_at, state)
                VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (tent_id, key, ts, json.dumps(state) if state is not None else None))
            if key == "main":
                shelly_history.remember_main_metering_type(cur, tent_id, state)


def _poll_shelly_history(tent):
    payload = get_latest_payload_for_tent(tent["id"]) or {}
    for key, ts, state in shelly_history.collect_samples(payload, tent, _get_shelly_direct_state_for_key):
        # Commit per-device so a slow/unavailable device cannot delay the
        # publication of readings already collected from other devices.
        _store_shelly_sample(tent["id"], key, ts, state)


def _remember_shelly_action_reading(tent_id, key, state):
    # Reuse the status read already performed after a manual switch action.
    # A history write failure must not turn a successful switch into an error.
    try:
        payload = get_latest_payload_for_tent(tent_id) or {}
        base, gen = shelly_history.device_target(payload, key)
        safe_state = shelly_history.clean_state(state, base, gen)
        _store_shelly_sample(tent_id, key, datetime.now(timezone.utc), safe_state)
    except Exception:
        print(f"[shelly-history] tent #{tent_id} action sample unavailable")


def _power_history(tent_id, minutes, legacy):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT role.device, first_sample.captured_at
                FROM unnest(%s::text[]) AS role(device)
                CROSS JOIN LATERAL (
                    SELECT captured_at FROM shelly_history
                    WHERE tent_id=%s AND device=role.device
                    ORDER BY captured_at LIMIT 1
                ) AS first_sample
            """, (list(shelly_history.POWER_FIELDS), tent_id))
            cutoffs = dict(cur.fetchall())
            cur.execute("""
                SELECT device, captured_at, state FROM shelly_history
                WHERE tent_id=%s AND device=ANY(%s) AND captured_at >= NOW() - (%s || ' minutes')::interval
                ORDER BY captured_at
            """, (tent_id, list(shelly_history.POWER_FIELDS), minutes))
            rows = cur.fetchall()
    return shelly_history.merge_power_history(legacy, rows, cutoffs)


def _parse_light_on_minutes(payload: dict) -> int | None:
    try:
        line = str((payload or {}).get("settings.shelly.light.line") or "")
        m = re.search(r"ON\s*(\d{1,2}):(\d{2})", line, flags=re.IGNORECASE)
        if not m:
            return None
        h = int(m.group(1))
        mi = int(m.group(2))
        if h < 0 or h > 23 or mi < 0 or mi > 59:
            return None
        return h * 60 + mi
    except Exception:
        return None


def _format_minutes_as_hhmm(minutes: int | None) -> str | None:
    try:
        m = int(minutes)
    except Exception:
        return None
    if m < 0:
        return None
    m = m % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def _parse_shelly_timespec_minutes(timespec: object) -> int | None:
    """Extract a simple HH:MM time from a Shelly Gen2/Gen3 schedule timespec."""
    s = str(timespec or "").strip()
    if not s:
        return None

    # Accept direct time strings as a defensive fallback.
    m = re.search(r"\b(\d{1,2}):(\d{2})\b", s)
    if m:
        h = int(m.group(1))
        mi = int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return h * 60 + mi

    parts = s.split()
    hour = minute = None
    if len(parts) >= 6:
        # Shelly cron with seconds: second minute hour day month weekday
        minute, hour = parts[1], parts[2]
    elif len(parts) >= 5:
        # Standard cron: minute hour day month weekday
        minute, hour = parts[0], parts[1]

    def simple_int_field(v: object) -> int | None:
        txt = str(v or "").strip()
        if not re.fullmatch(r"\d{1,2}", txt):
            return None
        return int(txt)

    h = simple_int_field(hour)
    mi = simple_int_field(minute)
    if h is None or mi is None:
        return None
    if h < 0 or h > 23 or mi < 0 or mi > 59:
        return None
    return h * 60 + mi


def _shelly_schedule_jobs(schedule_payload: object) -> list[dict]:
    if isinstance(schedule_payload, list):
        return [j for j in schedule_payload if isinstance(j, dict)]
    if not isinstance(schedule_payload, dict):
        return []
    for key in ("jobs", "schedules", "schedule"):
        value = schedule_payload.get(key)
        if isinstance(value, list):
            return [j for j in value if isinstance(j, dict)]
    return []


def _schedule_job_turns_on(job: dict) -> bool:
    return _schedule_job_action(job) == "on"


def _schedule_job_action(job: dict) -> str | None:
    if not isinstance(job, dict):
        return None
    if job.get("enable") is False or job.get("enabled") is False:
        return None
    calls = job.get("calls") or []
    if isinstance(calls, dict):
        calls = [calls]
    if not isinstance(calls, list):
        return None

    for call in calls:
        if not isinstance(call, dict):
            continue
        method = str(call.get("method") or call.get("name") or "").strip().lower()
        if not (method.endswith("switch.set") or method.endswith("light.set") or method in {"switch.set", "light.set"}):
            continue
        params = call.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        on_value = params.get("on")
        turns_on = (
            on_value is True
            or str(on_value).strip().lower() in {"true", "1", "yes", "on"}
            or str(params.get("turn") or "").strip().lower() == "on"
        )
        turns_off = (
            on_value is False
            or str(on_value).strip().lower() in {"false", "0", "no", "off"}
            or str(params.get("turn") or "").strip().lower() == "off"
        )
        if turns_on:
            return "on"
        if turns_off:
            return "off"
    return None


def _format_hours_for_cycle(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    hours = float(minutes) / 60.0
    if abs(hours - round(hours)) < 0.01:
        return str(int(round(hours)))
    return f"{hours:.1f}".rstrip("0").rstrip(".")


def _extract_light_cycle_from_schedule(schedule_payload: object) -> dict:
    jobs = _shelly_schedule_jobs(schedule_payload)
    enabled_jobs = [j for j in jobs if j.get("enable") is not False and j.get("enabled") is not False]
    matches = []
    for job in enabled_jobs:
        action = _schedule_job_action(job)
        if action not in {"on", "off"}:
            continue
        minutes = _parse_shelly_timespec_minutes(job.get("timespec"))
        if minutes is None:
            continue
        matches.append(
            {
                "action": action,
                "minutes": minutes,
                "time": _format_minutes_as_hhmm(minutes),
                "timespec": str(job.get("timespec") or ""),
            }
        )

    matches.sort(key=lambda item: item["minutes"])
    on_matches = [m for m in matches if m["action"] == "on"]
    off_matches = [m for m in matches if m["action"] == "off"]
    on = on_matches[0] if on_matches else None
    off = None
    if on and off_matches:
        off = next((m for m in off_matches if m["minutes"] > on["minutes"]), None) or off_matches[0]

    light_minutes = dark_minutes = None
    cycle_label = None
    if on and off:
        light_minutes = (int(off["minutes"]) - int(on["minutes"])) % (24 * 60)
        if light_minutes == 0:
            light_minutes = None
        if light_minutes is not None:
            dark_minutes = (24 * 60) - light_minutes
            light_h = _format_hours_for_cycle(light_minutes)
            dark_h = _format_hours_for_cycle(dark_minutes)
            if light_h is not None and dark_h is not None:
                cycle_label = f"{light_h}/{dark_h}"

    return {
        "jobs_seen": len(jobs),
        "enabled_jobs_seen": len(enabled_jobs),
        "matches": matches,
        "on_minutes": on["minutes"] if on else None,
        "on_time": on["time"] if on else None,
        "off_minutes": off["minutes"] if off else None,
        "off_time": off["time"] if off else None,
        "light_minutes": light_minutes,
        "dark_minutes": dark_minutes,
        "light_hours": (light_minutes / 60.0) if light_minutes is not None else None,
        "dark_hours": (dark_minutes / 60.0) if dark_minutes is not None else None,
        "cycle_label": cycle_label,
    }


def _extract_light_on_schedule_minutes(schedule_payload: object) -> tuple[int | None, dict]:
    info = _extract_light_cycle_from_schedule(schedule_payload)
    return (info.get("on_minutes") if info.get("on_minutes") is not None else None), info


def _get_shelly_schedule_for_key(tent_id: int, key: str = "light", force_refresh: bool = False) -> dict:
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    latest = get_latest_payload_for_tent(tent_id) or {}
    ip = str((latest or {}).get(f"settings.shelly.{key}.ip") or "").strip()
    gen = int((latest or {}).get(f"settings.shelly.{key}.gen") or 2)

    # This is still on-demand: if the local state cache lacks the Shelly IP, read the
    # controller state once for this request and persist it for future normal state use.
    if not ip:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(validate_source_url(tent["source_url"], resolve=True))
                r.raise_for_status()
                fresh = r.json() or {}
                save_state(tent_id, fresh, source_url=tent["source_url"])
                latest = fresh
                ip = str((fresh or {}).get(f"settings.shelly.{key}.ip") or "").strip()
                gen = int((fresh or {}).get(f"settings.shelly.{key}.gen") or gen or 2)
        except Exception:
            pass

    checked_at = datetime.now(timezone.utc).isoformat()
    if not ip:
        return {"ok": False, "tent_id": tent_id, "device": key, "checked_at": checked_at, "cached": False, "on_minutes": None, "on_time": None, "line": None, "detail": f"shelly {key} ip missing"}
    if gen < 2:
        return {"ok": False, "tent_id": tent_id, "device": key, "checked_at": checked_at, "cached": False, "on_minutes": None, "on_time": None, "line": None, "detail": "Shelly Gen1 schedule read is not supported"}

    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    cache_key = (tent_id, key, base)
    now = time.time()
    with SHELLY_SCHEDULE_CACHE_LOCK:
        cached = SHELLY_SCHEDULE_CACHE.get(cache_key)
        if cached and not force_refresh and (now - float(cached.get("ts", 0))) < SHELLY_SCHEDULE_CACHE_SECONDS:
            data = dict(cached.get("data") or {})
            data["cached"] = True
            data["cache_ttl_seconds"] = SHELLY_SCHEDULE_CACHE_SECONDS
            return data

    user = (tent.get("shelly_main_user") or "").strip()
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)
    schedule_payload = None
    last_err = None
    with httpx.Client(timeout=5.0) as client:
        for auth in auth_candidates:
            try:
                r = client.get(f"{base}/rpc/Schedule.List", auth=auth)
                r.raise_for_status()
                schedule_payload = r.json() or {}
                break
            except Exception as e:
                last_err = e
                try:
                    r = client.post(f"{base}/rpc/Schedule.List", json={}, auth=auth)
                    r.raise_for_status()
                    schedule_payload = r.json() or {}
                    break
                except Exception as e2:
                    last_err = e2
                    continue

    if schedule_payload is None:
        if last_err:
            print(f"[shelly-schedule] tent #{tent_id} {key} schedule read failed: {type(last_err).__name__}")
        data = {"ok": False, "tent_id": tent_id, "device": key, "checked_at": checked_at, "cached": False, "on_minutes": None, "on_time": None, "line": None, "detail": "Shelly schedule read failed"}
    else:
        on_minutes, info = _extract_light_on_schedule_minutes(schedule_payload)
        on_time = _format_minutes_as_hhmm(on_minutes)
        off_minutes = info.get("off_minutes")
        off_time = _format_minutes_as_hhmm(off_minutes)
        data = {
            "ok": True,
            "tent_id": tent_id,
            "device": key,
            "source": "shelly",
            "ip": base,
            "gen": gen,
            "checked_at": checked_at,
            "cached": False,
            "cache_ttl_seconds": SHELLY_SCHEDULE_CACHE_SECONDS,
            "on_minutes": on_minutes,
            "on_time": on_time,
            "off_minutes": off_minutes,
            "off_time": off_time,
            "light_hours": info.get("light_hours"),
            "dark_hours": info.get("dark_hours"),
            "cycle_label": info.get("cycle_label"),
            "line": f"ON {on_time}" if on_time else None,
            "detail": "found light schedule" if on_minutes is not None else "no matching enabled light ON schedule found",
            **info,
        }

    with SHELLY_SCHEDULE_CACHE_LOCK:
        SHELLY_SCHEDULE_CACHE[cache_key] = {"ts": now, "data": dict(data)}
    return data


def _shelly_light_schedule_on_minutes(tent_id: int, tent: dict | None = None, payload: dict | None = None) -> int | None:
    try:
        data = _get_shelly_schedule_for_key(tent_id, "light", force_refresh=False)
        value = data.get("on_minutes") if isinstance(data, dict) else None
        return int(value) if value is not None else None
    except Exception as e:
        print(f"[shelly-schedule] tent #{tent_id} light schedule read failed: {e}")
        return None


def _shelly_auth_candidates(user: str, pw: str):
    user = (user or "").strip()
    if not user:
        return [None]
    return [
        (user, pw),
        httpx.DigestAuth(user, pw),
        None,
    ]


def _read_exhaust_shelly_output(payload: dict, tent: dict | None = None) -> bool | None:
    ip = str((payload or {}).get("settings.shelly.exhaust.ip") or "").strip()
    if not ip:
        return None
    gen = int((payload or {}).get("settings.shelly.exhaust.gen") or 2)
    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    user = ((tent or {}).get("shelly_main_user") or "").strip() if tent else ""
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)
    tried = set()

    with httpx.Client(timeout=4.0) as client:
        for auth in auth_candidates:
            key = str(auth)
            if key in tried:
                continue
            tried.add(key)
            try:
                if gen >= 2:
                    r = client.get(f"{base}/rpc/Shelly.GetStatus", auth=auth)
                    r.raise_for_status()
                    j = r.json() or {}
                    sw = (j.get("switch:0") or {})
                    return bool(sw.get("output"))
                r = client.get(f"{base}/status", auth=auth)
                r.raise_for_status()
                j = r.json() or {}
                relays = j.get("relays") or [{}]
                return bool((relays[0] or {}).get("ison"))
            except Exception:
                continue
    print(f"[exhaust-direct-read] failed for {base} (tent #{(tent or {}).get('id')})")
    return None


def _get_exhaust_shelly_direct_state_from_payload(payload: dict, tent: dict | None = None) -> dict | None:
    ip = str((payload or {}).get("settings.shelly.exhaust.ip") or "").strip()
    if not ip:
        return None
    gen = int((payload or {}).get("settings.shelly.exhaust.gen") or 2)
    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    user = ((tent or {}).get("shelly_main_user") or "").strip() if tent else ""
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)
    tried = set()
    with httpx.Client(timeout=4.0) as client:
        for auth in auth_candidates:
            key = str(auth)
            if key in tried:
                continue
            tried.add(key)
            try:
                if gen >= 2:
                    r = client.get(f"{base}/rpc/Shelly.GetStatus", auth=auth)
                    r.raise_for_status()
                    j = r.json() or {}
                    sw = (j.get("switch:0") or {})
                    is_on = bool(sw.get("output"))
                    watt = sw.get("apower")
                    wh = (sw.get("aenergy") or {}).get("total")
                else:
                    r = client.get(f"{base}/status", auth=auth)
                    r.raise_for_status()
                    j = r.json() or {}
                    relays = j.get("relays") or [{}]
                    meters = j.get("meters") or [{}]
                    is_on = bool((relays[0] or {}).get("ison"))
                    watt = (meters[0] or {}).get("power")
                    wh = (meters[0] or {}).get("total")
                return {"isOn": is_on, "Watt": watt, "Wh": wh, "ip": base, "gen": gen}
            except Exception:
                continue
    return None


def _set_exhaust_shelly_output(payload: dict, turn_on: bool, tent: dict | None = None) -> bool:
    ip = str((payload or {}).get("settings.shelly.exhaust.ip") or "").strip()
    if not ip:
        return False
    gen = int((payload or {}).get("settings.shelly.exhaust.gen") or 2)
    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    user = ((tent or {}).get("shelly_main_user") or "").strip() if tent else ""
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)
    tried = set()
    with httpx.Client(timeout=4.0) as client:
        for auth in auth_candidates:
            key = str(auth)
            if key in tried:
                continue
            tried.add(key)
            try:
                if gen >= 2:
                    r = client.post(f"{base}/rpc/Switch.Set", json={"id": 0, "on": bool(turn_on)}, auth=auth)
                    r.raise_for_status()
                else:
                    r = client.get(f"{base}/relay/0", params={"turn": "on" if turn_on else "off"}, auth=auth)
                    r.raise_for_status()
                return True
            except Exception:
                continue
    print(f"[exhaust-direct-set] failed for {base} -> {'on' if turn_on else 'off'} (tent #{(tent or {}).get('id')})")
    return False


def _try_run_exhaust_vpd_control(tent: dict, payload: dict):
    plan = tent.get("exhaust_vpd_plan") or {}
    if not plan.get("enabled"):
        return

    ip = str((payload or {}).get("settings.shelly.exhaust.ip") or "").strip()
    if not ip:
        return

    try:
        min_vpd = max(0.1, float(plan.get("min_vpd_kpa", 0.6) or 0.6))
        hysteresis = max(0.0, float(plan.get("hysteresis_kpa", 0.05) or 0.05))
    except Exception:
        return

    cur_vpd = _esp_control_vpd(payload)
    if cur_vpd is None:
        return

    # Read real current exhaust state from Shelly directly (never from stale /api/state).
    direct_state = _read_exhaust_shelly_output(payload, tent)
    if direct_state is None:
        return
    is_on = bool(direct_state)

    # Hysteresis control:
    # - ON threshold:  VPD < min_vpd
    # - OFF threshold: VPD >= min_vpd + hysteresis
    if is_on:
        should_be_on = cur_vpd < (min_vpd + hysteresis)
    else:
        should_be_on = cur_vpd < min_vpd

    if should_be_on != is_on:
        ok = _set_exhaust_shelly_output(payload, should_be_on, tent)
        if not ok:
            print(f"[exhaust-vpd] tent #{tent.get('id')} direct set failed (vpd={cur_vpd:.2f}, min={min_vpd:.2f}, hyst={hysteresis:.2f}, is_on={is_on}, should_on={should_be_on})")
            return

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE tents SET exhaust_vpd_triggered=%s WHERE id=%s", (should_be_on, tent["id"]))


def _find_light_on_today_dt(tent_id: int):
    today = date.today()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT captured_at, payload
                FROM tent_state
                WHERE tent_id=%s
                  AND captured_at >= date_trunc('day', NOW())
                ORDER BY captured_at ASC
                """,
                (tent_id,),
            )
            rows = cur.fetchall()

    prev = None
    for ts, p in rows:
        d = p or {}
        cur_state = bool(d.get("cur.shelly.light.isOn"))
        if prev is None:
            prev = cur_state
            continue
        if (not prev) and cur_state:
            return ts
        prev = cur_state
    return None


def _try_run_irrigation_schedule(tent: dict, payload: dict):
    # Retained symbol for compatibility. The ESP is the only automatic scheduler.
    return None


def _track_watering_run_from_payload(tent_id: int, payload: dict):
    # Signed ESP history/events are authoritative, including manual starts.
    return None


def _heap_alert_enabled(tent: dict) -> bool:
    return bool(tent.get("heap_alert_enabled", True))


def _heap_warning_reason(payload: dict):
    try:
        free_heap = _to_float((payload or {}).get("sys.freeHeap"))
        min_free_heap = _to_float((payload or {}).get("sys.minFreeHeap"))
        largest_block = _to_float((payload or {}).get("sys.largestFreeHeapBlock"))

        if free_heap is None and min_free_heap is None and largest_block is None:
            return False, "", {"free": None, "min": None, "largest": None, "ratio": None}

        ratio = None
        if free_heap and free_heap > 0 and largest_block is not None:
            ratio = float(largest_block) / float(free_heap)

        reasons = []
        if free_heap is not None and free_heap < HEAP_WARN_FREE_BYTES:
            reasons.append(f"freeHeap low ({int(free_heap)} B)")
        if largest_block is not None and largest_block < HEAP_WARN_LARGEST_BLOCK_BYTES:
            reasons.append(f"largestFreeBlock low ({int(largest_block)} B)")
        if ratio is not None and ratio < HEAP_WARN_FRAGMENTATION_RATIO:
            reasons.append(f"fragmentation high (largest/free={ratio:.2f})")

        if reasons:
            return True, ", ".join(reasons), {
                "free": free_heap,
                "min": min_free_heap,
                "largest": largest_block,
                "ratio": ratio,
            }
        return False, "", {"free": free_heap, "min": min_free_heap, "largest": largest_block, "ratio": ratio}
    except Exception:
        return False, "", {"free": None, "min": None, "largest": None, "ratio": None}



def _heap_warning_ready_to_send(state: dict, consecutive_samples: int, now: datetime) -> bool:
    """Notify once per low-heap episode, not once per cooldown interval.

    The controller must first recover for HEAP_RECOVER_CONSECUTIVE_SAMPLES
    to rearm an active episode. Keep the existing cooldown between separate
    episodes so a briefly fluctuating sensor cannot flood Pushover.
    """
    if bool(state.get("heap_warn_active")):
        return False
    if consecutive_samples < max(1, HEAP_WARN_CONSECUTIVE_SAMPLES):
        return False
    last_sent = state.get("heap_warn_sent_at")
    if last_sent:
        try:
            previous = datetime.fromisoformat(str(last_sent).replace("Z", "+00:00"))
            return (now - previous).total_seconds() >= max(0, HEAP_WARN_COOLDOWN_SECONDS)
        except (TypeError, ValueError):
            pass
    return True


def _grow_phase_is_drying(payload: dict | None) -> bool:
    data = payload or {}
    for key in ("settings.grow.currentPhase", "settings.currentPhase", "grow.currentPhase", "curPhase"):
        raw = data.get(key)
        if raw is None:
            continue
        try:
            if int(float(raw)) == 3:
                return True
        except Exception:
            pass
        value = str(raw).strip().casefold()
        if value in {"dry", "drying", "trocknung", "trocken", "3"}:
            return True
    return False


def _soil_measurement_is_fresh(sensor: dict, max_age_seconds: int | None = None, now: datetime | None = None) -> bool:
    raw = str((sensor or {}).get("last_measurement_at") or "").strip()
    if not raw:
        return False
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:
        return False
    limit = max(0, int(SOIL_MOISTURE_ALERT_MAX_AGE_SECONDS if max_age_seconds is None else max_age_seconds))
    try:
        if dt.tzinfo is None:
            ref = now if now is not None and now.tzinfo is None else datetime.now()
        else:
            ref = now.astimezone(dt.tzinfo) if now is not None and now.tzinfo is not None else datetime.now(dt.tzinfo)
        age = (ref - dt).total_seconds()
        return age <= limit
    except Exception:
        return False


def _low_soil_moisture_candidates(payload: dict | None) -> list[dict]:
    if _grow_phase_is_drying(payload):
        return []
    data = payload or {}
    raw_sensors = data.get("soil.sensors")
    if not isinstance(raw_sensors, list):
        return []
    result: list[dict] = []
    for index, sensor in enumerate(raw_sensors[:3], start=1):
        if not isinstance(sensor, dict):
            continue
        moisture = _to_float(sensor.get("moisture_percent"))
        if moisture is None or moisture >= SOIL_MOISTURE_ALERT_THRESHOLD_PCT:
            continue
        if sensor.get("sensor_plausible") is False:
            continue
        status = str(sensor.get("sensor_status") or "").strip().casefold()
        if status in {"not_connected", "not connected", "disconnected", "nak", "bad"}:
            continue
        if not _soil_measurement_is_fresh(sensor):
            continue
        pot_raw = _to_float(sensor.get("pot_index"))
        pot_index = int(pot_raw) if pot_raw is not None and 1 <= int(pot_raw) <= 3 else index
        result.append({
            "pot_index": pot_index,
            "moisture_percent": round(float(moisture), 1),
            "sensor": str(sensor.get("sensor") or sensor.get("device") or f"SoilSensor-{pot_index}").strip(),
        })
    return result


def _soil_alerts_not_notified_today(candidates: list[dict], last_notified: dict[int, date | None], today: date) -> list[dict]:
    return [
        item for item in candidates
        if last_notified.get(int(item.get("pot_index") or 0)) != today
    ]


def _soil_alert_last_notified_dates(tent_id: int) -> dict[int, date | None]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pot_index, last_notified_date FROM soil_moisture_alert_state WHERE tent_id=%s",
                (tent_id,),
            )
            return {int(row[0]): row[1] for row in cur.fetchall()}


def _mark_soil_alerts_notified(alerts: list[dict], notified_date: date) -> None:
    if not alerts:
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            for alert in alerts:
                cur.execute(
                    """
                    INSERT INTO soil_moisture_alert_state(tent_id, pot_index, last_notified_date, updated_at)
                    VALUES(%s, %s, %s, NOW())
                    ON CONFLICT (tent_id, pot_index)
                    DO UPDATE SET last_notified_date=EXCLUDED.last_notified_date, updated_at=NOW()
                    """,
                    (int(alert["tent_id"]), int(alert["pot_index"]), notified_date),
                )


def _send_grouped_soil_moisture_alerts(alerts: list[dict], notified_date: date) -> bool:
    if not alerts:
        return False
    grouped: dict[tuple[int, str], list[dict]] = {}
    for alert in alerts:
        key = (int(alert["tent_id"]), str(alert.get("tent_label") or f"Tent #{alert['tent_id']}"))
        grouped.setdefault(key, []).append(alert)

    lines: list[str] = []
    for (_tent_id, label), items in grouped.items():
        ordered = sorted(items, key=lambda item: int(item["pot_index"]))
        for item in ordered:
            lines.append(
                f"{label} – Topf {int(item['pot_index'])}: {float(item['moisture_percent']):.1f} %"
            )

    message = f"Bodenfeuchte unter {SOIL_MOISTURE_ALERT_THRESHOLD_PCT:g} %:\n" + "\n".join(lines)
    if not _send_pushover("CanopyOps: Bodenfeuchte niedrig", message, priority=0):
        return False
    _mark_soil_alerts_notified(alerts, notified_date)
    return True

def _normalize_temperature_unit(value: object) -> str:
    return "F" if str(value or "").strip().upper() == "F" else "C"


def _temperature_display_value(value_c: float, unit: str) -> float:
    return (float(value_c) * 9.0 / 5.0 + 32.0) if _normalize_temperature_unit(unit) == "F" else float(value_c)


def _get_temperature_alert_config() -> dict:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT enabled, threshold_c, display_unit FROM temperature_alert_config WHERE id=1")
                row = cur.fetchone()
                if row:
                    return {
                        "enabled": bool(row[0]),
                        "threshold_c": float(row[1]),
                        "display_unit": _normalize_temperature_unit(row[2]),
                    }
    except Exception as exc:
        LOGGER.warning("Could not load temperature alert config: %s", exc)
    return {"enabled": False, "threshold_c": 30.0, "display_unit": "C"}


def _temperature_readings(payload: dict | None) -> list[dict]:
    data = payload or {}
    readings: list[dict] = []
    main_temp = _to_float(data.get("sensors.cur.temperatureC"))
    if main_temp is None:
        main_temp = _to_float(data.get("sensors.smoothed.temperatureC"))
    ext_temp = _to_float(data.get("sensors.cur.extTempC"))
    for sensor_key, sensor_label, value in (
        ("bme280", "BME280", main_temp),
        ("ds18b20", "DS18B20", ext_temp),
    ):
        if value is None:
            continue
        if value < TEMP_MIN_C or value > TEMP_MAX_C:
            continue
        readings.append({
            "sensor_key": sensor_key,
            "sensor_label": sensor_label,
            "temperature_c": float(value),
        })
    return readings


def _temperature_alert_candidates(
    payload: dict | None,
    threshold_c: float,
    active_states: dict[str, bool] | None = None,
) -> tuple[list[dict], list[str]]:
    states = active_states or {}
    alerts: list[dict] = []
    reset_keys: list[str] = []
    for reading in _temperature_readings(payload):
        key = str(reading["sensor_key"])
        value = float(reading["temperature_c"])
        was_active = bool(states.get(key, False))
        if value > float(threshold_c):
            if not was_active:
                alerts.append(reading)
        elif was_active:
            reset_keys.append(key)
    return alerts, reset_keys


def _temperature_alert_active_states(tent_id: int) -> dict[str, bool]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT sensor_key, alert_active FROM temperature_alert_state WHERE tent_id=%s",
                (tent_id,),
            )
            return {str(row[0]): bool(row[1]) for row in cur.fetchall()}


def _set_temperature_alert_states(tent_id: int, sensor_keys: list[str], active: bool) -> None:
    if not sensor_keys:
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            for sensor_key in sensor_keys:
                cur.execute(
                    """
                    INSERT INTO temperature_alert_state(tent_id, sensor_key, alert_active, updated_at)
                    VALUES(%s, %s, %s, NOW())
                    ON CONFLICT (tent_id, sensor_key)
                    DO UPDATE SET alert_active=EXCLUDED.alert_active, updated_at=NOW()
                    """,
                    (int(tent_id), str(sensor_key), bool(active)),
                )


def _mark_temperature_alerts_active(alerts: list[dict]) -> None:
    grouped: dict[int, list[str]] = {}
    for alert in alerts:
        grouped.setdefault(int(alert["tent_id"]), []).append(str(alert["sensor_key"]))
    for tent_id, sensor_keys in grouped.items():
        _set_temperature_alert_states(tent_id, sensor_keys, True)


def _send_grouped_temperature_alerts(alerts: list[dict], threshold_c: float, display_unit: str = "C") -> bool:
    if not alerts:
        return False
    unit = _normalize_temperature_unit(display_unit)
    unit_label = "°F" if unit == "F" else "°C"
    threshold_display = _temperature_display_value(threshold_c, unit)
    lines: list[str] = []
    for item in alerts:
        label = str(item.get("tent_label") or f"Tent #{item['tent_id']}")
        value_display = _temperature_display_value(float(item["temperature_c"]), unit)
        lines.append(f"{label} – {item['sensor_label']}: {value_display:.1f} {unit_label}")
    message = f"Temperatur über {threshold_display:.1f} {unit_label}:\n" + "\n".join(lines)
    if not _send_pushover("CanopyOps: Temperatur zu hoch", message, priority=0):
        return False
    _mark_temperature_alerts_active(alerts)
    return True


def _get_flood_alert_config() -> dict:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT enabled FROM flood_alert_config WHERE id=1")
                row = cur.fetchone()
                if row:
                    return {"enabled": bool(row[0])}
    except Exception as exc:
        LOGGER.warning("Could not load flood alert config: %s", exc)
    return {"enabled": False}


def _boolish(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _flood_alarm_state(payload: dict | None) -> dict:
    data = payload or {}
    configured = _boolish(data.get("sensors.flood.configured"))
    status = str(data.get("sensors.flood.status") or "").strip().lower()
    alarm = configured and (_boolish(data.get("sensors.flood.alarm")) or status == "alarm")
    battery_raw = _to_float(data.get("sensors.flood.batteryPct"))
    battery_pct = None
    if battery_raw is not None and math.isfinite(battery_raw):
        battery_pct = max(0, min(100, int(round(battery_raw))))
    return {
        "configured": configured,
        "alarm": bool(alarm),
        "status": status or None,
        "battery_pct": battery_pct,
        "last_seen": str(data.get("sensors.flood.lastSeen") or "").strip() or None,
    }


def _flood_alert_active_state(tent_id: int) -> bool:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT alert_active FROM flood_alert_state WHERE tent_id=%s", (int(tent_id),))
            row = cur.fetchone()
            return bool(row[0]) if row else False


def _set_flood_alert_state(tent_id: int, active: bool) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flood_alert_state(tent_id, alert_active, updated_at)
                VALUES(%s, %s, NOW())
                ON CONFLICT (tent_id)
                DO UPDATE SET alert_active=EXCLUDED.alert_active, updated_at=NOW()
                """,
                (int(tent_id), bool(active)),
            )


def _flood_alert_candidate(payload: dict | None, was_active: bool) -> tuple[dict | None, bool]:
    state = _flood_alarm_state(payload)
    if state["alarm"]:
        return (state if not was_active else None), False
    return None, bool(was_active)


def _flood_battery_last_sent(tent_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT battery_alert_last_sent FROM flood_alert_state WHERE tent_id=%s", (int(tent_id),))
            row = cur.fetchone()
            return row[0] if row else None


def _set_flood_battery_last_sent(tent_id: int, sent_at: datetime | None = None) -> None:
    timestamp = sent_at or datetime.now(timezone.utc)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flood_alert_state(tent_id, alert_active, battery_alert_last_sent, updated_at)
                VALUES(%s, FALSE, %s, NOW())
                ON CONFLICT (tent_id)
                DO UPDATE SET battery_alert_last_sent=EXCLUDED.battery_alert_last_sent, updated_at=NOW()
                """,
                (int(tent_id), timestamp),
            )


def _flood_battery_alert_candidate(payload: dict | None, last_sent_at, now: datetime | None = None) -> dict | None:
    state = _flood_alarm_state(payload)
    battery = state.get("battery_pct")
    if not state.get("configured") or battery is None or int(battery) > FLOOD_BATTERY_ALERT_THRESHOLD_PCT:
        return None
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if last_sent_at is not None:
        previous = last_sent_at
        if getattr(previous, "tzinfo", None) is None:
            previous = previous.replace(tzinfo=timezone.utc)
        if current - previous < FLOOD_BATTERY_ALERT_COOLDOWN:
            return None
    return state


def _mark_flood_battery_alerts_sent(alerts: list[dict], sent_at: datetime | None = None) -> None:
    timestamp = sent_at or datetime.now(timezone.utc)
    for alert in alerts:
        _set_flood_battery_last_sent(int(alert["tent_id"]), timestamp)


def _send_grouped_flood_battery_alerts(alerts: list[dict]) -> bool:
    if not alerts:
        return False
    lines: list[str] = []
    for item in alerts:
        label = str(item.get("tent_label") or f"Tent #{item['tent_id']}")
        battery = int(item.get("battery_pct"))
        lines.append(f"{label} – Flood: Batterie {battery} %")
    message = f"Flood-Batterie bei {FLOOD_BATTERY_ALERT_THRESHOLD_PCT} % oder weniger:\n" + "\n".join(lines)
    if not _send_pushover("CanopyOps: Flood-Batterie niedrig", message, priority=0):
        return False
    _mark_flood_battery_alerts_sent(alerts)
    return True


def _mark_flood_alerts_active(alerts: list[dict]) -> None:
    for alert in alerts:
        _set_flood_alert_state(int(alert["tent_id"]), True)


def _send_grouped_flood_alerts(alerts: list[dict]) -> bool:
    if not alerts:
        return False
    lines: list[str] = []
    for item in alerts:
        label = str(item.get("tent_label") or f"Tent #{item['tent_id']}")
        battery = item.get("battery_pct")
        battery_text = f" – Batterie {int(battery)} %" if battery is not None else ""
        lines.append(f"{label} – Flood: WASSER{battery_text}")
    message = "Wasser erkannt:\n" + "\n".join(lines)
    if not _send_pushover("CanopyOps: Wasser erkannt", message, priority=0):
        return False
    _mark_flood_alerts_active(alerts)
    return True



def _growlight_power_sample(payload: dict | None) -> tuple[bool, float | None]:
    data = payload or {}
    is_on = _boolish(data.get("cur.shelly.light.isOn"))
    watt = _to_float(data.get("cur.shelly.light.Watt"))
    if watt is None or not math.isfinite(watt) or watt < 0:
        watt = None
    return bool(is_on), watt


def _growlight_power_drop_candidate(payload: dict | None, threshold_w: float, state: dict | None) -> tuple[dict | None, dict]:
    """Evaluate one Growlight sample without causing an alert on a normal light-off transition.

    A rapid drop is defined as a drop larger than ``threshold_w`` between two
    consecutive successful backend polls while the light reports ON in both
    samples.  After one alert, the detector rearms when the light is switched
    off or power recovers to within half the configured drop threshold of the
    pre-drop reference level.
    """
    try:
        threshold = float(threshold_w)
    except Exception:
        threshold = 20.0
    if not math.isfinite(threshold) or threshold < 1.0:
        threshold = 20.0

    current_on, current_watt = _growlight_power_sample(payload)
    src = dict(state or {})
    previous_on = bool(src.get("growlight_power_last_on", False))
    previous_watt = _to_float(src.get("growlight_power_last_watt"))
    if previous_watt is not None and (not math.isfinite(previous_watt) or previous_watt < 0):
        previous_watt = None
    alert_active = bool(src.get("growlight_power_alert_active", False))
    reference_watt = _to_float(src.get("growlight_power_reference_watt"))

    next_state = {
        "growlight_power_last_on": current_on,
        "growlight_power_last_watt": current_watt,
        "growlight_power_alert_active": alert_active,
        "growlight_power_reference_watt": reference_watt,
    }

    if not current_on:
        next_state.update({
            "growlight_power_last_watt": None,
            "growlight_power_alert_active": False,
            "growlight_power_reference_watt": None,
        })
        return None, next_state

    if current_watt is None:
        # Do not compare across a missing/invalid Watt sample.
        next_state["growlight_power_last_watt"] = None
        return None, next_state

    if alert_active:
        if reference_watt is not None and current_watt >= max(0.0, reference_watt - (threshold / 2.0)):
            next_state["growlight_power_alert_active"] = False
            next_state["growlight_power_reference_watt"] = None
        return None, next_state

    if previous_on and previous_watt is not None:
        drop_w = previous_watt - current_watt
        if drop_w > threshold:
            # Preserve the high sample until notification delivery succeeds so
            # a transient Pushover failure can be retried on the next poll.
            next_state["growlight_power_last_watt"] = previous_watt
            return {
                "before_w": previous_watt,
                "after_w": current_watt,
                "drop_w": drop_w,
                "threshold_w": threshold,
            }, next_state

    return None, next_state


def _send_growlight_power_drop_alert(tent_label: str, candidate: dict) -> bool:
    before_w = float(candidate.get("before_w") or 0.0)
    after_w = float(candidate.get("after_w") or 0.0)
    drop_w = float(candidate.get("drop_w") or 0.0)
    threshold_w = float(candidate.get("threshold_w") or 20.0)
    message = (
        f"{tent_label}: Growlight ist eingeschaltet, aber die Leistung ist zwischen zwei Messungen "
        f"von {before_w:.1f} W auf {after_w:.1f} W gefallen "
        f"(-{drop_w:.1f} W; Warnschwelle > {threshold_w:g} W). Bitte Beleuchtung prüfen."
    )
    return _send_pushover("CanopyOps: Growlight-Leistungsabfall", message, priority=0)


def _poll_tent(tent):
    """One tent's sequential work, isolated from other tents."""
    started = time.monotonic()
    soil_alerts_to_send: list[dict] = []
    soil_alert_date = datetime.now().date()
    soil_moisture_alert_enabled = bool(load_auth_config().get("soil_moisture_alert_enabled", True))
    temperature_alerts_to_send: list[dict] = []
    temperature_alert_config = _get_temperature_alert_config()
    temperature_alert_enabled = bool(temperature_alert_config.get("enabled", False))
    temperature_alert_threshold_c = float(temperature_alert_config.get("threshold_c", 30.0))
    temperature_alert_display_unit = _normalize_temperature_unit(temperature_alert_config.get("display_unit", "C"))
    flood_alerts_to_send: list[dict] = []
    flood_battery_alerts_to_send: list[dict] = []
    flood_alert_enabled = bool(_get_flood_alert_config().get("enabled", False))
    with httpx.Client(timeout=5.0) as client:
        try:
            stage = "camera"
            if tent.get("rtsp_url"):
                register_rtsp_stream(tent["id"], tent["rtsp_url"])

            stage = "esp-state"
            r = client.get(validate_source_url(tent["source_url"], resolve=True))
            r.raise_for_status()
            payload = r.json()

            # Keep main consumption history sourced from Shelly directly.
            stage = "main-shelly"
            _refresh_main_shelly_in_payload(payload, tent)
            stage = "soil"
            _refresh_soil_sensors_in_payload(payload, tent, client)

            stage = "save-state"
            save_state(tent["id"], payload, source_url=tent["source_url"])
            stage = "post-processing"
            try:
                from services.vpd_auto_store import reconcile as reconcile_vpd_auto
                reconcile_vpd_auto(int(tent["id"]), payload)
            except Exception:
                # Automation errors must never interrupt sensor polling or alerts.
                print(f"[vpd-auto] tent #{tent['id']} reconciliation unavailable")
            try:
                from services.irrigation_service import IrrigationService
                IrrigationService().sync(tent["id"])
            except Exception:
                # No exception payloads: HTTP client objects may contain credentials.
                print(f"[irrigation] tent #{tent['id']} synchronization failed")

            label = _tent_label_for_notify(tent, payload)
            st = POLL_NOTIFY_STATE.get(tent["id"]) or {"online": None}

            # Optional Growlight power-drop warning. It uses the Watt value already
            # present in /api/state, so it adds no extra Shelly/controller request.
            if bool(tent.get("growlight_power_alert_enabled", False)):
                threshold_w = _normalise_growlight_power_drop_w(tent.get("growlight_power_drop_w"), 20.0)
                power_candidate, power_state = _growlight_power_drop_candidate(payload, threshold_w, st)
                st.update(power_state)
                if power_candidate and _send_growlight_power_drop_alert(label, power_candidate):
                    st["growlight_power_alert_active"] = True
                    st["growlight_power_reference_watt"] = float(power_candidate["before_w"])
                    st["growlight_power_last_watt"] = float(power_candidate["after_w"])
            else:
                st.update({
                    "growlight_power_last_on": False,
                    "growlight_power_last_watt": None,
                    "growlight_power_alert_active": False,
                    "growlight_power_reference_watt": None,
                })
            POLL_NOTIFY_STATE[tent["id"]] = st

            # Low soil-moisture Pushover: one notification per sensor and calendar day.
            # Drying phase, disconnected/stale sensors and recovery messages are intentionally ignored.
            if soil_moisture_alert_enabled:
                low_soil = _low_soil_moisture_candidates(payload)
                if low_soil:
                    last_notified = _soil_alert_last_notified_dates(int(tent["id"]))
                    for item in _soil_alerts_not_notified_today(low_soil, last_notified, soil_alert_date):
                        soil_alerts_to_send.append({
                            **item,
                            "tent_id": int(tent["id"]),
                            "tent_label": label,
                        })

            # Global high-temperature Pushover. Each sensor alerts once per
            # continuous over-threshold episode and rearms at/below the threshold.
            if temperature_alert_enabled:
                temp_states = _temperature_alert_active_states(int(tent["id"]))
                temp_candidates, reset_keys = _temperature_alert_candidates(
                    payload, temperature_alert_threshold_c, temp_states
                )
                if reset_keys:
                    _set_temperature_alert_states(int(tent["id"]), reset_keys, False)
                for item in temp_candidates:
                    temperature_alerts_to_send.append({
                        **item,
                        "tent_id": int(tent["id"]),
                        "tent_label": label,
                    })

            # Shelly Flood Pushover: one notification per continuous alarm episode.
            if flood_alert_enabled:
                flood_was_active = _flood_alert_active_state(int(tent["id"]))
                flood_candidate, flood_reset = _flood_alert_candidate(payload, flood_was_active)
                if flood_reset:
                    _set_flood_alert_state(int(tent["id"]), False)
                if flood_candidate:
                    flood_alerts_to_send.append({
                        **flood_candidate,
                        "tent_id": int(tent["id"]),
                        "tent_label": label,
                    })

                battery_last_sent = _flood_battery_last_sent(int(tent["id"]))
                battery_candidate = _flood_battery_alert_candidate(payload, battery_last_sent)
                if battery_candidate:
                    flood_battery_alerts_to_send.append({
                        **battery_candidate,
                        "tent_id": int(tent["id"]),
                        "tent_label": label,
                    })

            # status reset on successful fetch
            was_offline = (st.get("online") is False)
            was_offline_notified = bool(st.get("offline_notified"))
            offline_since_prev = st.get("offline_since")

            # send recovery notification once when an offline episode was notified
            if was_offline and was_offline_notified:
                mins_txt = ""
                try:
                    if offline_since_prev:
                        since_dt = datetime.fromisoformat(str(offline_since_prev).replace('Z', '+00:00'))
                        offline_mins = max(0, int((datetime.now(timezone.utc) - since_dt).total_seconds() // 60))
                        mins_txt = f" (offline for ~{offline_mins} min)"
                except Exception:
                    mins_txt = ""
                _send_pushover(
                    "CanopyOps: tent online",
                    f"{label} is reachable again{mins_txt} ({tent['source_url']}).",
                    priority=0,
                )

            st["online"] = True
            st["offline_since"] = None
            st["offline_notified"] = False
            st["last_ok"] = datetime.now(timezone.utc).isoformat()

            if not _heap_alert_enabled(tent):
                st["heap_warn_count"] = 0
                st["heap_ok_count"] = 0
                st["heap_warn_active"] = False
                st.pop("heap_warn_sent_at", None)
                st.pop("heap_recover_sent_at", None)
            else:
                heap_problem, heap_reason, heap_metrics = _heap_warning_reason(payload)
                heap_count = int(st.get("heap_warn_count") or 0)
                heap_ok_count = int(st.get("heap_ok_count") or 0)
                if heap_problem:
                    heap_count += 1
                    heap_ok_count = 0
                    st["heap_warn_count"] = heap_count
                    st["heap_ok_count"] = heap_ok_count
                    now = datetime.now(timezone.utc)
                    if _heap_warning_ready_to_send(st, heap_count, now):
                        free_b = heap_metrics.get("free")
                        min_b = heap_metrics.get("min")
                        largest_b = heap_metrics.get("largest")
                        ratio = heap_metrics.get("ratio")
                        _send_pushover(
                            "CanopyOps: heap warning",
                            (
                                f"{label} heap looks problematic: {heap_reason}. "
                                f"free={int(free_b) if free_b is not None else '-'} B, "
                                f"min={int(min_b) if min_b is not None else '-'} B, "
                                f"largest={int(largest_b) if largest_b is not None else '-'} B, "
                                f"largest/free={(f'{ratio:.2f}' if ratio is not None else '-')}."
                            ),
                            priority=0,
                        )
                        st["heap_warn_sent_at"] = now.isoformat()
                        st["heap_warn_active"] = True
                else:
                    st["heap_warn_count"] = 0
                    heap_ok_count += 1
                    st["heap_ok_count"] = heap_ok_count
                    if bool(st.get("heap_warn_active")) and heap_ok_count >= max(1, HEAP_RECOVER_CONSECUTIVE_SAMPLES):
                        now = datetime.now(timezone.utc)
                        allow_recover = True
                        last_recover = st.get("heap_recover_sent_at")
                        if last_recover:
                            try:
                                prev = datetime.fromisoformat(str(last_recover).replace('Z', '+00:00'))
                                allow_recover = (now - prev).total_seconds() >= max(0, HEAP_RECOVER_COOLDOWN_SECONDS)
                            except Exception:
                                allow_recover = True
                        if allow_recover:
                            _send_pushover(
                                "CanopyOps: heap recovered",
                                f"{label} heap metrics are stable again.",
                                priority=0,
                            )
                            st["heap_recover_sent_at"] = now.isoformat()
                        st["heap_warn_active"] = False

            POLL_NOTIFY_STATE[tent["id"]] = st

            try:
                _try_run_irrigation_schedule(tent, payload)
            except Exception as sched_err:
                print(f"[scheduler] tent #{tent['id']} schedule failed: {sched_err}")

        except Exception as tent_err:
            print(f"[poller] tent #{tent['id']} stage={stage} failed: {type(tent_err).__name__} elapsed={time.monotonic()-started:.1f}s")
            now = datetime.now(timezone.utc)
            st = POLL_NOTIFY_STATE.get(tent["id"]) or {"online": None}
            # Break the Growlight comparison chain across failed polls/offline time.
            # A reconnect must establish a fresh ON/Watt baseline first.
            st.update({
                "growlight_power_last_on": False,
                "growlight_power_last_watt": None,
                "growlight_power_alert_active": False,
                "growlight_power_reference_watt": None,
            })

            # mark first offline timestamp
            if st.get("online") is not False or not st.get("offline_since"):
                st["offline_since"] = now.isoformat()
                st["offline_notified"] = False

            # send offline notification only once per offline episode,
            # and only after configured delay
            offline_since = st.get("offline_since")
            delay_elapsed = False
            try:
                if offline_since:
                    since_dt = datetime.fromisoformat(str(offline_since).replace('Z', '+00:00'))
                    delay_elapsed = (now - since_dt).total_seconds() >= max(0, OFFLINE_NOTIFY_DELAY_SECONDS)
            except Exception:
                delay_elapsed = False

            if delay_elapsed and not bool(st.get("offline_notified")):
                mins = max(0, int(OFFLINE_NOTIFY_DELAY_SECONDS // 60))
                label = _tent_label_for_notify(tent)
                _send_pushover(
                    "CanopyOps: tent offline",
                    f"{label} is unreachable for ~{mins} min ({tent['source_url']}). Last error: {tent_err}",
                    priority=0,
                )
                st["offline_notified"] = True

            st["online"] = False
            st["last_error"] = str(tent_err)
            st["last_err_at"] = now.isoformat()
            POLL_NOTIFY_STATE[tent["id"]] = st
    elapsed = time.monotonic() - started
    if elapsed > max(10, POLL_INTERVAL_SECONDS * 2):
        print(f"[poller] tent #{tent['id']} slow cycle elapsed={elapsed:.1f}s")
    return {
        "soil": soil_alerts_to_send,
        "soil_date": soil_alert_date,
        "temperature": temperature_alerts_to_send,
        "threshold": temperature_alert_threshold_c,
        "unit": temperature_alert_display_unit,
        "flood": flood_alerts_to_send,
        "battery": flood_battery_alerts_to_send,
    }


def _deliver_poll_alerts(results):
    # Combine completed jobs; retain the original date/configuration for each
    # candidate and mark notifications only through the existing send helpers.
    soil_by_date = {}
    temperatures_by_config = {}
    flood, battery = [], []
    for result in results:
        soil_by_date.setdefault(result["soil_date"], []).extend(result["soil"])
        temperatures_by_config.setdefault((result["threshold"], result["unit"]), []).extend(result["temperature"])
        flood.extend(result["flood"])
        battery.extend(result["battery"])
    for day, alerts in soil_by_date.items():
        if alerts:
            _send_grouped_soil_moisture_alerts(alerts, day)
    for (threshold, unit), alerts in temperatures_by_config.items():
        if alerts:
            _send_grouped_temperature_alerts(alerts, threshold, unit)
    if flood:
        _send_grouped_flood_alerts(flood)
    if battery:
        _send_grouped_flood_battery_alerts(battery)


def _irrigation_notification_loop():
    # Durable outbox retries must never delay acquisition from any ESP.
    while True:
        try:
            from services.irrigation_store import IrrigationStore
            IrrigationStore().deliver(_send_pushover)
        except Exception:
            print("[irrigation] notification outbox delivery failed")
        time.sleep(max(1, POLL_INTERVAL_SECONDS))


def poll_loop():
    from concurrent.futures import ThreadPoolExecutor
    from services.poll_workers import PollWorkers
    workers = PollWorkers(POLL_INTERVAL_SECONDS)
    shelly_workers = PollWorkers(shelly_history.INTERVAL_SECONDS)
    alert_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="poll-alerts")
    pending_alerts = {}
    active_alerts = None
    active_ids = set()
    tents = []
    next_refresh = 0.0
    next_cleanup = time.monotonic() + 60 * max(1, POLL_INTERVAL_SECONDS)
    try:
        while True:
            try:
                now = time.monotonic()
                if now >= next_refresh:
                    next_refresh = now + max(1, POLL_INTERVAL_SECONDS)
                    tents = []
                    tents = list_tent_sources()
                for key, _, error in shelly_workers.collect():
                    if error:
                        print(f"[shelly-history] tent #{key} worker failed: {error}")
                shelly_workers.dispatch(tents, _poll_shelly_history)
                for key, result, error in workers.collect():
                    if error:
                        print(f"[poller] tent #{key} worker failed: {error}")
                    elif result and any(result[name] for name in ("soil", "temperature", "flood", "battery")):
                        pending_alerts[key] = result
                if active_alerts is not None and active_alerts.done():
                    try:
                        active_alerts.result()
                    except Exception as exc:
                        print(f"[poller] grouped alert delivery failed: {type(exc).__name__}")
                    active_alerts = None
                    active_ids.clear()
                if active_alerts is None and pending_alerts:
                    active_ids = set(pending_alerts)
                    active_alerts = alert_executor.submit(_deliver_poll_alerts, list(pending_alerts.values()))
                    pending_alerts.clear()
                # Preserve alert deduplication: only tents with an outstanding
                # candidate wait for its result; other tents continue polling.
                workers.dispatch(tents, _poll_tent, blocked=active_ids | set(pending_alerts))
                if now >= next_cleanup:
                    next_cleanup = now + 60 * max(1, POLL_INTERVAL_SECONDS)
                    cleanup_old_data()
            except Exception as exc:
                print(f"[poller] coordinator failed: {type(exc).__name__}")
            # Only the scheduler wakes each second. Per-tent acquisition still
            # waits the configured POLL_INTERVAL_SECONDS after completion.
            time.sleep(1)
    finally:
        workers.close()
        shelly_workers.close()
        alert_executor.shutdown(wait=True, cancel_futures=True)


@app.on_event("startup")
def startup_event():
    # Fail closed if an operator starts the API without its off-database key.
    # Never silently resume plaintext database writes after an upgrade.
    require_key()
    init_db()
    _ensure_strains_db()
    t = threading.Thread(target=poll_loop, daemon=True, name="poll-coordinator")
    t.start()
    threading.Thread(target=_irrigation_notification_loop, daemon=True, name="irrigation-outbox").start()


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/config/auth")
def get_auth_config():
    cfg = load_auth_config()
    username = cfg.get("username") or "admin"
    # Never reveal an active TOTP seed via config/auth or a URL.
    otpauth_url = None
    qr_png_url = None
    return {
        "enabled": True,  # Mandatory-login policy, including legacy installations.
        "username": username,
        "twofa_enabled": bool(cfg.get("twofa_enabled")),
        "totp_configured": bool(cfg.get("totp_secret")),
        "has_password": bool(cfg.get("password_hash")),
        "guest_enabled": bool(cfg.get("guest_enabled")),
        "guest_username": cfg.get("guest_username") or "",
        "guest_has_password": bool(cfg.get("guest_password_hash")),
        "guest_expires_at": cfg.get("guest_expires_at"),
        "pushover_device": cfg.get("pushover_device") or "",
        "pushover_app_token": cfg.get("pushover_app_token") or "",
        "pushover_user_key": cfg.get("pushover_user_key") or "",
        "soil_moisture_alert_enabled": bool(cfg.get("soil_moisture_alert_enabled", True)),
        "gromate_api_password": cfg.get("gromate_api_password") or "",
        "history_api_enabled": bool(cfg.get("history_api_enabled", True)),
        "otpauth_url": otpauth_url,
        "qr_png_url": qr_png_url,
    }


def load_air_sensor_settings() -> AirSensorSettings:
    cfg = load_auth_config()
    return AirSensorSettings(
        enabled=bool(cfg.get("air_sensor_enabled")),
        host=cfg.get("air_sensor_host"),
    )


class TemperatureAlertSettings(BaseModel):
    enabled: bool = False
    threshold_c: float = 30.0
    display_unit: str = "C"


@app.get("/config/temperature-alert")
def get_temperature_alert_config():
    return _get_temperature_alert_config()


@app.post("/config/temperature-alert")
def set_temperature_alert_config(payload: TemperatureAlertSettings):
    threshold_c = float(payload.threshold_c)
    if not math.isfinite(threshold_c) or threshold_c < 0 or threshold_c > 80:
        raise HTTPException(status_code=400, detail="temperature threshold must be between 0 and 80 °C")
    display_unit = _normalize_temperature_unit(payload.display_unit)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO temperature_alert_config(id, enabled, threshold_c, display_unit, updated_at)
                VALUES(1, %s, %s, %s, NOW())
                ON CONFLICT (id)
                DO UPDATE SET enabled=EXCLUDED.enabled,
                              threshold_c=EXCLUDED.threshold_c,
                              display_unit=EXCLUDED.display_unit,
                              updated_at=NOW()
                """,
                (bool(payload.enabled), threshold_c, display_unit),
            )
            cur.execute("UPDATE temperature_alert_state SET alert_active=FALSE, updated_at=NOW()")
    return {"enabled": bool(payload.enabled), "threshold_c": threshold_c, "display_unit": display_unit}


class FloodAlertSettings(BaseModel):
    enabled: bool = False


@app.get("/config/flood-alert")
def get_flood_alert_config():
    return _get_flood_alert_config()


@app.post("/config/flood-alert")
def set_flood_alert_config(payload: FloodAlertSettings):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO flood_alert_config(id, enabled, updated_at)
                VALUES(1, %s, NOW())
                ON CONFLICT (id)
                DO UPDATE SET enabled=EXCLUDED.enabled, updated_at=NOW()
                """,
                (bool(payload.enabled),),
            )
            cur.execute("UPDATE flood_alert_state SET alert_active=FALSE, updated_at=NOW()")
    return {"enabled": bool(payload.enabled)}


@app.get("/config/air-sensor")
def get_air_sensor_config():
    settings = load_air_sensor_settings()
    return settings.model_dump()


@app.post("/config/air-sensor")
def set_air_sensor_config(payload: AirSensorSettings):
    host = normalize_air_sensor_host(payload.host)
    if payload.enabled and not host:
        raise HTTPException(status_code=400, detail="air sensor host is required")
    if payload.enabled and host:
        try:
            host = validate_safe_sensor_host(host)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE app_auth_config
                SET air_sensor_enabled=%s,
                    air_sensor_host=%s,
                    updated_at=NOW()
                WHERE id=1
                """,
                (bool(payload.enabled), host),
            )
    AIR_SENSOR_SERVICE.reset()
    return AirSensorSettings(enabled=bool(payload.enabled), host=host).model_dump()


@app.get("/air-sensor/current")
def air_sensor_current():
    settings = load_air_sensor_settings()
    return AIR_SENSOR_SERVICE.current(settings).model_dump()


import pyotp
import qrcode


class AuthConfigPayload(BaseModel):
    enabled: bool = True
    username: str | None = None
    password: str | None = None
    password_confirm: str | None = None
    twofa_enabled: bool | None = None
    regenerate_recovery_codes: bool = False
    guest_enabled: bool | None = None
    guest_username: str | None = None
    guest_password: str | None = None
    guest_expires_at: str | None = None
    pushover_device: str | None = None
    pushover_app_token: str | None = None
    pushover_user_key: str | None = None
    soil_moisture_alert_enabled: bool | None = None
    gromate_api_password: str | None = None
    history_api_enabled: bool | None = None


class TwoFAVerifyPayload(BaseModel):
    token: str
    code: str


class TwoFAConfigPayload(BaseModel):
    enabled: bool = False
    regenerate_recovery_codes: bool = False


@app.post("/config/auth")
def set_auth_config(payload: AuthConfigPayload, request: Request):
    def as_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return int(v) != 0
        s = str(v).strip().lower()
        return s in {"1", "true", "yes", "on"}

    # Never re-enable anonymous read mode through the configuration API.
    if not as_bool(payload.enabled):
        raise HTTPException(status_code=400, detail="Authentication cannot be disabled")
    enabled = True
    username = (payload.username or "").strip()
    password = payload.password
    revoke_primary_admin_id = None
    revoke_primary_username = None
    revoke_primary_sessions = False
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT username, password_hash, twofa_enabled, guest_enabled, guest_username, guest_password_hash, guest_expires_at, pushover_device, pushover_app_token, pushover_user_key, gromate_api_password, history_api_enabled, soil_moisture_alert_enabled FROM app_auth_config WHERE id=1")
            row = cur.fetchone() or (None, None, False, False, None, None, None, "", "", "", "", True, True)
            current_username = (row[0] or "").strip()
            current_hash = row[1]
            is_twofa_enabled = bool(row[2])
            current_guest_enabled = bool(row[3])
            current_guest_hash = row[5]
            current_pushover_device = (row[7] or "")
            current_pushover_app_token = (open_secret(row[8]) or "")
            current_pushover_user_key = (open_secret(row[9]) or "")
            current_gromate_api_password = (open_secret(row[10]) or "")
            current_history_api_enabled = bool(row[11]) if row[11] is not None else True
            current_soil_moisture_alert_enabled = bool(row[12]) if row[12] is not None else True
            want_twofa = is_twofa_enabled if payload.twofa_enabled is None else as_bool(payload.twofa_enabled)

            if enabled and not username:
                raise HTTPException(status_code=400, detail="username required when auth is enabled")
            if enabled and not current_hash and not password:
                raise HTTPException(status_code=400, detail="password required for first auth enable")
            if want_twofa and not enabled:
                raise HTTPException(status_code=400, detail="2FA requires enabled authentication")

            new_hash = current_hash
            if isinstance(password, str) and password != "":
                if payload.password_confirm is not None and password != payload.password_confirm:
                    raise HTTPException(status_code=400, detail="password confirmation does not match")
                new_hash = _hash_secret(password)

            guest_enabled = current_guest_enabled if payload.guest_enabled is None else as_bool(payload.guest_enabled)
            guest_username = (payload.guest_username or "").strip()
            guest_password = payload.guest_password
            guest_hash = current_guest_hash
            if isinstance(guest_password, str) and guest_password != "":
                guest_hash = _hash_secret(guest_password)

            guest_expires_at = payload.guest_expires_at
            guest_exp_ts = None
            pushover_device = current_pushover_device if payload.pushover_device is None else str(payload.pushover_device or "").strip()
            pushover_app_token = current_pushover_app_token if payload.pushover_app_token is None else str(payload.pushover_app_token or "").strip()
            pushover_user_key = current_pushover_user_key if payload.pushover_user_key is None else str(payload.pushover_user_key or "").strip()
            gromate_api_password = current_gromate_api_password if payload.gromate_api_password is None else str(payload.gromate_api_password or "").strip()
            history_api_enabled = current_history_api_enabled if payload.history_api_enabled is None else as_bool(payload.history_api_enabled)
            soil_moisture_alert_enabled = current_soil_moisture_alert_enabled if payload.soil_moisture_alert_enabled is None else as_bool(payload.soil_moisture_alert_enabled)
            if guest_enabled:
                if not guest_username:
                    raise HTTPException(status_code=400, detail="guest username required when guest mode is enabled")
                if not guest_hash:
                    raise HTTPException(status_code=400, detail="guest password required when guest mode is enabled")
                try:
                    if not guest_expires_at:
                        raise ValueError("missing")
                    guest_exp_ts = datetime.fromisoformat(str(guest_expires_at).replace('Z', '+00:00'))
                except Exception:
                    raise HTTPException(status_code=400, detail="guest_expires_at must be ISO datetime")
                if guest_exp_ts.timestamp() <= time.time():
                    raise HTTPException(status_code=400, detail="guest_expires_at must be in the future")

            # Persist base auth settings first.
            cur.execute(
                """
                INSERT INTO app_auth_config(id, enabled, username, password_hash, guest_enabled, guest_username, guest_password_hash, guest_expires_at, pushover_device, pushover_app_token, pushover_user_key, gromate_api_password, history_api_enabled, soil_moisture_alert_enabled, updated_at)
                VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (id)
                DO UPDATE SET enabled=EXCLUDED.enabled, username=EXCLUDED.username, password_hash=EXCLUDED.password_hash,
                              guest_enabled=EXCLUDED.guest_enabled, guest_username=EXCLUDED.guest_username,
                              guest_password_hash=EXCLUDED.guest_password_hash, guest_expires_at=EXCLUDED.guest_expires_at,
                              pushover_device=EXCLUDED.pushover_device,
                              pushover_app_token=EXCLUDED.pushover_app_token,
                              pushover_user_key=EXCLUDED.pushover_user_key,
                              gromate_api_password=EXCLUDED.gromate_api_password,
                              history_api_enabled=EXCLUDED.history_api_enabled,
                              soil_moisture_alert_enabled=EXCLUDED.soil_moisture_alert_enabled,
                              updated_at=NOW()
                """,
                (enabled, username or None, new_hash, guest_enabled, guest_username or None, guest_hash, guest_exp_ts, pushover_device or None, seal_secret(pushover_app_token or None), seal_secret(pushover_user_key or None), seal_secret(gromate_api_password or None), history_api_enabled, soil_moisture_alert_enabled),
            )

            # Keep the primary legacy admin editable through the existing Access card.
            primary_admin_id = None
            if new_hash and username:
                if current_username:
                    cur.execute("SELECT id FROM app_admin_users WHERE LOWER(username)=LOWER(%s) LIMIT 1", (current_username,))
                    primary_row = cur.fetchone()
                else:
                    cur.execute("SELECT id FROM app_admin_users ORDER BY id LIMIT 1")
                    primary_row = cur.fetchone()
                if primary_row:
                    primary_admin_id = int(primary_row[0])
                    try:
                        cur.execute(
                            "UPDATE app_admin_users SET username=%s, password_hash=%s, enabled=TRUE, updated_at=NOW() WHERE id=%s",
                            (username, new_hash, primary_admin_id),
                        )
                    except psycopg2.Error as exc:
                        if getattr(exc, "pgcode", None) == "23505":
                            raise HTTPException(status_code=409, detail="username already exists")
                        raise
                else:
                    cur.execute(
                        """
                        INSERT INTO app_admin_users(username, password_hash, enabled, twofa_enabled, totp_secret, recovery_codes_json, created_at, updated_at)
                        VALUES (%s, %s, TRUE, FALSE, NULL, '[]', NOW(), NOW())
                        RETURNING id
                        """,
                        (username, new_hash),
                    )
                    primary_admin_id = int(cur.fetchone()[0])

            # Explicit 2FA disable request
            if not want_twofa and is_twofa_enabled:
                cur.execute("UPDATE app_auth_config SET twofa_enabled=FALSE, totp_secret=NULL, recovery_codes_json='[]', updated_at=NOW() WHERE id=1")
                if primary_admin_id is not None:
                    cur.execute(
                        "UPDATE app_admin_users SET twofa_enabled=FALSE, totp_secret=NULL, recovery_codes_json='[]', updated_at=NOW() WHERE id=%s",
                        (primary_admin_id,),
                    )
            if primary_admin_id is not None:
                _sync_legacy_admin_mirror(cur, primary_admin_id)
                revoke_primary_admin_id = int(primary_admin_id)
                revoke_primary_username = current_username or username
                revoke_primary_sessions = (
                    username != current_username
                    or new_hash != current_hash
                    or (is_twofa_enabled and not want_twofa)
                )

    if revoke_primary_sessions:
        _revoke_admin_sessions(revoke_primary_admin_id, revoke_primary_username)

    # Start 2FA enrollment flow (QR + verify code), do NOT enable immediately.
    if enabled and want_twofa and not load_auth_config().get("twofa_enabled"):
        secret = pyotp.random_base32()
        recovery_codes = [
            "-".join([secrets.token_hex(2), secrets.token_hex(2), secrets.token_hex(2)]).upper()
            for _ in range(10)
        ]
        recovery_payload = [
            {"hash": _hash_secret(c), "used": False}
            for c in recovery_codes
        ]
        if not request.cookies.get("caop_session"):
            raise HTTPException(status_code=403, detail="administrator session required for enrollment")
        token = secrets.token_urlsafe(24)
        primary_admin = _get_admin_user_by_username(username, include_disabled=True)
        TWOFA_ENROLL[token] = {
            "secret": secret,
            "recovery_json": json.dumps(recovery_payload),
            "expires_at": time.time() + 600,
            "username": username,
            "admin_id": int(primary_admin["id"]) if primary_admin else None,
            "owner_session": request.cookies.get("caop_session"),
        }
        cfg_after_auth_save = load_auth_config()
        return {
            "ok": True,
            "enabled": True,
            "username": username,
            "twofa_enabled": False,
            "has_password": True,
            "pending_2fa": True,
            "verify_token": token,
            "otpauth_url": None,
            "qr_png_url": f"/auth/qr.png?token={token}",
            "recovery_codes": recovery_codes,
            "pushover_device": cfg_after_auth_save.get("pushover_device") or "",
            "soil_moisture_alert_enabled": bool(cfg_after_auth_save.get("soil_moisture_alert_enabled", True)),
        }

    cfg = load_auth_config()
    return {
        "ok": True,
        "enabled": bool(cfg.get("enabled")),
        "username": cfg.get("username") or "",
        "twofa_enabled": bool(cfg.get("twofa_enabled")),
        "has_password": bool(cfg.get("password_hash")),
        "guest_enabled": bool(cfg.get("guest_enabled")),
        "guest_username": cfg.get("guest_username") or "",
        "guest_has_password": bool(cfg.get("guest_password_hash")),
        "guest_expires_at": cfg.get("guest_expires_at"),
        "pushover_device": cfg.get("pushover_device") or "",
        "pushover_app_token": cfg.get("pushover_app_token") or "",
        "pushover_user_key": cfg.get("pushover_user_key") or "",
        "soil_moisture_alert_enabled": bool(cfg.get("soil_moisture_alert_enabled", True)),
        "gromate_api_password": cfg.get("gromate_api_password") or "",
        "history_api_enabled": bool(cfg.get("history_api_enabled", True)),
        "otpauth_url": None,
        "qr_png_url": None,
        "recovery_codes": [],
    }


class AdminUserCreatePayload(BaseModel):
    username: str
    password: str
    enabled: bool = True


class AdminUserUpdatePayload(BaseModel):
    username: str | None = None
    password: str | None = None
    enabled: bool | None = None


class AdminTwoFAConfigPayload(BaseModel):
    enabled: bool = False
    regenerate_recovery_codes: bool = False


def _public_admin_item(admin: dict) -> dict:
    return {
        "id": int(admin["id"]),
        "username": admin.get("username") or "",
        "enabled": bool(admin.get("enabled")),
        "twofa_enabled": bool(admin.get("twofa_enabled")),
        "totp_configured": bool(admin.get("totp_secret")),
        "created_at": admin.get("created_at"),
        "updated_at": admin.get("updated_at"),
    }


@app.get("/config/admins")
def get_admin_users_config(request: Request):
    # Self-heal upgrades where the legacy admin exists but the v0.322 migration
    # did not populate app_admin_users (for example after a partial deployment).
    with get_conn() as conn:
        with conn.cursor() as cur:
            _migrate_legacy_admin_if_needed(cur)
    session = get_session(request.cookies.get("caop_session"))
    current_admin_id = None
    if session and session.get("role") == "admin" and session.get("admin_id") is not None:
        try:
            current_admin_id = int(session.get("admin_id"))
        except Exception:
            current_admin_id = None
    return {
        "items": [_public_admin_item(a) for a in _list_admin_users(include_disabled=True)],
        "current_admin_id": current_admin_id,
    }


@app.post("/config/admins")
def create_admin_user(payload: AdminUserCreatePayload):
    username = str(payload.username or "").strip()
    password = str(payload.password or "")
    if not username:
        raise HTTPException(status_code=400, detail="username required")
    if len(username) > 150:
        raise HTTPException(status_code=400, detail="username is too long")
    if len(password) < 8 or len(password) > 1024:
        raise HTTPException(status_code=400, detail="password must have 8–1024 characters")
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO app_admin_users(username, password_hash, enabled, twofa_enabled, totp_secret, recovery_codes_json, created_at, updated_at)
                    VALUES (%s, %s, %s, FALSE, NULL, '[]', NOW(), NOW())
                    RETURNING id
                    """,
                    (username, _hash_secret(password), bool(payload.enabled)),
                )
                admin_id = int(cur.fetchone()[0])
                cur.execute("UPDATE app_auth_config SET enabled=TRUE, updated_at=NOW() WHERE id=1")
                _sync_legacy_admin_mirror(cur)
    except psycopg2.Error as exc:
        if getattr(exc, "pgcode", None) == "23505":
            raise HTTPException(status_code=409, detail="username already exists")
        raise
    admin = _get_admin_user_by_id(admin_id)
    return {"ok": True, "item": _public_admin_item(admin)}


@app.put("/config/admins/{admin_id}")
def update_admin_user(admin_id: int, payload: AdminUserUpdatePayload):
    current = _get_admin_user_by_id(admin_id)
    if not current:
        raise HTTPException(status_code=404, detail="admin user not found")
    username = str(payload.username if payload.username is not None else current["username"]).strip()
    if not username:
        raise HTTPException(status_code=400, detail="username required")
    if len(username) > 150:
        raise HTTPException(status_code=400, detail="username is too long")
    enabled = bool(current["enabled"]) if payload.enabled is None else bool(payload.enabled)
    if not enabled and current["enabled"]:
        active = _list_admin_users(include_disabled=False)
        if len(active) <= 1:
            raise HTTPException(status_code=400, detail="at least one active admin is required")
    password_hash = current["password_hash"]
    if payload.password is not None and str(payload.password) != "":
        if not 8 <= len(str(payload.password)) <= 1024:
            raise HTTPException(status_code=400, detail="password must have 8–1024 characters")
        password_hash = _hash_secret(str(payload.password))
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE app_admin_users
                    SET username=%s, password_hash=%s, enabled=%s, updated_at=NOW()
                    WHERE id=%s
                    """,
                    (username, password_hash, enabled, int(admin_id)),
                )
                _sync_legacy_admin_mirror(cur, int(admin_id) if enabled else None)
    except psycopg2.Error as exc:
        if getattr(exc, "pgcode", None) == "23505":
            raise HTTPException(status_code=409, detail="username already exists")
        raise
    security_changed = (
        username != str(current.get("username") or "")
        or enabled != bool(current.get("enabled"))
        or password_hash != current.get("password_hash")
    )
    if security_changed:
        _revoke_admin_sessions(int(admin_id), str(current.get("username") or ""))
    return {"ok": True, "item": _public_admin_item(_get_admin_user_by_id(admin_id))}


@app.delete("/config/admins/{admin_id}")
def delete_admin_user(admin_id: int, request: Request):
    current = _get_admin_user_by_id(admin_id)
    if not current:
        raise HTTPException(status_code=404, detail="admin user not found")
    active = _list_admin_users(include_disabled=False)
    if current["enabled"] and len(active) <= 1:
        raise HTTPException(status_code=400, detail="at least one active admin is required")
    session = get_session(request.cookies.get("caop_session"))
    if session and session.get("admin_id") is not None and int(session.get("admin_id")) == int(admin_id):
        raise HTTPException(status_code=400, detail="you cannot delete your own active admin account")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM app_admin_users WHERE id=%s", (int(admin_id),))
            _sync_legacy_admin_mirror(cur)
    _revoke_admin_sessions(int(admin_id), str(current.get("username") or ""))
    return {"ok": True}


@app.post("/config/admins/{admin_id}/2fa")
def set_admin_2fa_config(admin_id: int, payload: AdminTwoFAConfigPayload, request: Request):
    admin = _get_admin_user_by_id(admin_id)
    if not admin:
        raise HTTPException(status_code=404, detail="admin user not found")
    want_twofa = bool(payload.enabled)
    regen_codes = bool(payload.regenerate_recovery_codes)
    if not want_twofa:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE app_admin_users SET twofa_enabled=FALSE, totp_secret=NULL, recovery_codes_json='[]', updated_at=NOW() WHERE id=%s",
                    (int(admin_id),),
                )
                _sync_legacy_admin_mirror(cur, int(admin_id))
        _revoke_admin_sessions(int(admin_id), str(admin.get("username") or ""))
        return {"ok": True, "twofa_enabled": False, "recovery_codes": []}

    if admin.get("twofa_enabled") and admin.get("totp_secret") and regen_codes:
        recovery_codes = [
            "-".join([secrets.token_hex(2), secrets.token_hex(2), secrets.token_hex(2)]).upper()
            for _ in range(10)
        ]
        recovery_payload = [{"hash": _hash_secret(code), "used": False} for code in recovery_codes]
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE app_admin_users SET recovery_codes_json=%s, updated_at=NOW() WHERE id=%s",
                    (json.dumps(recovery_payload), int(admin_id)),
                )
                _sync_legacy_admin_mirror(cur, int(admin_id))
        return {"ok": True, "twofa_enabled": True, "recovery_codes": recovery_codes}

    if admin.get("twofa_enabled") and admin.get("totp_secret"):
        return {"ok": True, "twofa_enabled": True, "recovery_codes": []}

    secret = pyotp.random_base32()
    recovery_codes = [
        "-".join([secrets.token_hex(2), secrets.token_hex(2), secrets.token_hex(2)]).upper()
        for _ in range(10)
    ]
    recovery_payload = [{"hash": _hash_secret(code), "used": False} for code in recovery_codes]
    if not request.cookies.get("caop_session"):
        raise HTTPException(status_code=403, detail="administrator session required for enrollment")
    token = secrets.token_urlsafe(24)
    TWOFA_ENROLL[token] = {
        "secret": secret,
        "recovery_json": json.dumps(recovery_payload),
        "expires_at": time.time() + 600,
        "username": admin["username"],
        "admin_id": int(admin_id),
        "owner_session": request.cookies.get("caop_session"),
    }
    return {
        "ok": True,
        "pending_2fa": True,
        "verify_token": token,
        "twofa_enabled": False,
        "otpauth_url": None,
        "qr_png_url": f"/auth/qr.png?token={token}",
        "recovery_codes": recovery_codes,
        "username": admin["username"],
    }


class GuestUserCreatePayload(BaseModel):
    username: str
    password: str
    expires_at: str
    enabled: bool = True


class GuestUserUpdatePayload(BaseModel):
    username: str | None = None
    password: str | None = None
    expires_at: str | None = None
    enabled: bool | None = None


@app.get("/config/guests")
def get_guest_users_config():
    guests = list_guest_users(include_disabled=True)
    items = [
        {
            "id": g["id"],
            "username": g["username"],
            "expires_at": g["expires_at"],
            "enabled": g["enabled"],
            "created_at": g["created_at"],
            "updated_at": g["updated_at"],
        }
        for g in guests
    ]

    # Compatibility: include legacy single-guest config in the list as pseudo item
    # so users always see what is currently configured.
    cfg = load_auth_config()
    legacy_enabled = bool(cfg.get("guest_enabled"))
    legacy_user = (cfg.get("guest_username") or "").strip()
    legacy_exp = cfg.get("guest_expires_at")
    if legacy_enabled and legacy_user and not any((x.get("username") or "").strip() == legacy_user for x in items):
        items.insert(0, {
            "id": -1,
            "username": legacy_user,
            "expires_at": legacy_exp,
            "enabled": True,
            "created_at": None,
            "updated_at": None,
        })

    return {"items": items}


@app.post("/config/guests")
def create_guest_user(payload: GuestUserCreatePayload):
    username = (payload.username or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="username required")
    if not 8 <= len(payload.password or "") <= 1024:
        raise HTTPException(status_code=400, detail="guest password must have 8–1024 characters")
    exp = _parse_iso_datetime(payload.expires_at)
    if not exp:
        raise HTTPException(status_code=400, detail="expires_at must be ISO datetime")
    if exp <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="expires_at must be in the future")
    pw_hash = _hash_secret(payload.password)
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO app_guest_users(username, password_hash, expires_at, enabled, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, NOW(), NOW())
                    RETURNING id, username, expires_at, enabled, created_at, updated_at
                    """,
                    (username, pw_hash, exp, bool(payload.enabled)),
                )
                row = cur.fetchone()
    except psycopg2.Error as e:
        if getattr(e, "pgcode", None) == "23505":
            raise HTTPException(status_code=409, detail="username already exists")
        raise
    return {"ok": True, "item": {"id": row[0], "username": row[1], "expires_at": row[2].isoformat() if row[2] else None, "enabled": bool(row[3]), "created_at": row[4].isoformat() if row[4] else None, "updated_at": row[5].isoformat() if row[5] else None}}


@app.put("/config/guests/{guest_id}")
def update_guest_user(guest_id: int, payload: GuestUserUpdatePayload):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, username, password_hash, expires_at, enabled FROM app_guest_users WHERE id=%s", (guest_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="guest user not found")
            username = (payload.username if payload.username is not None else row[1])
            username = (username or "").strip()
            if not username:
                raise HTTPException(status_code=400, detail="username required")
            pw_hash = row[2]
            if isinstance(payload.password, str) and payload.password != "":
                if not 8 <= len(payload.password) <= 1024:
                    raise HTTPException(status_code=400, detail="guest password must have 8–1024 characters")
                pw_hash = _hash_secret(payload.password)
            exp = row[3]
            if payload.expires_at is not None:
                exp = _parse_iso_datetime(payload.expires_at)
                if not exp:
                    raise HTTPException(status_code=400, detail="expires_at must be ISO datetime")
            if not exp or exp <= datetime.now(timezone.utc):
                raise HTTPException(status_code=400, detail="expires_at must be in the future")
            enabled = row[4] if payload.enabled is None else bool(payload.enabled)
            try:
                cur.execute(
                    """
                    UPDATE app_guest_users
                    SET username=%s, password_hash=%s, expires_at=%s, enabled=%s, updated_at=NOW()
                    WHERE id=%s
                    RETURNING id, username, expires_at, enabled, created_at, updated_at
                    """,
                    (username, pw_hash, exp, enabled, guest_id),
                )
                out = cur.fetchone()
            except psycopg2.Error as e:
                if getattr(e, "pgcode", None) == "23505":
                    raise HTTPException(status_code=409, detail="username already exists")
                raise
    return {"ok": True, "item": {"id": out[0], "username": out[1], "expires_at": out[2].isoformat() if out[2] else None, "enabled": bool(out[3]), "created_at": out[4].isoformat() if out[4] else None, "updated_at": out[5].isoformat() if out[5] else None}}


@app.delete("/config/guests/{guest_id}")
def delete_guest_user(guest_id: int):
    # Legacy single-guest entry from app_auth_config is exposed as pseudo id -1.
    if int(guest_id) < 0:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE app_auth_config
                    SET guest_enabled=FALSE,
                        guest_username=NULL,
                        guest_password_hash=NULL,
                        guest_expires_at=NULL,
                        updated_at=NOW()
                    WHERE id=1
                    """
                )
        return {"ok": True}

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM app_guest_users WHERE id=%s", (guest_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="guest user not found")
    return {"ok": True}


@app.post("/config/auth/2fa")
def set_2fa_config(payload: TwoFAConfigPayload, request: Request):
    """Backward-compatible primary-admin 2FA endpoint used by older setup UIs."""
    cfg = load_auth_config()
    if not cfg.get("enabled"):
        raise HTTPException(status_code=400, detail="Enable authentication first")
    admins = _list_admin_users(include_disabled=True)
    primary = admins[0] if admins else None
    if not primary:
        if not cfg.get("username") or not cfg.get("password_hash"):
            raise HTTPException(status_code=400, detail="Set username/password first")
        with get_conn() as conn:
            with conn.cursor() as cur:
                _migrate_legacy_admin_if_needed(cur)
        admins = _list_admin_users(include_disabled=True)
        primary = admins[0] if admins else None
    if not primary:
        raise HTTPException(status_code=400, detail="No admin account configured")
    result = set_admin_2fa_config(
        int(primary["id"]),
        AdminTwoFAConfigPayload(
            enabled=bool(payload.enabled),
            regenerate_recovery_codes=bool(payload.regenerate_recovery_codes),
        ),
        request,
    )
    return result


@app.get("/tents")
def list_tents(request: Request):
    is_admin = (get_session(request.cookies.get("caop_session")) or {}).get("role") == "admin"
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password, irrigation_plan_json, irrigation_last_run_date, pot_strains_json, soil_sensors_json, created_at FROM tents ORDER BY id")
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "name": r[1],
                    "source_url": r[2] if is_admin else "",
                    "rtsp_url": open_secret(r[3]) if is_admin else None,
                    "shelly_main_user": (r[4] or "") if is_admin else "",
                    "has_shelly_main_password": bool(r[5]),
                    "irrigation_plan": json.loads(r[6] or '{}') if r[6] else {},
                    "irrigation_last_run_date": r[7].isoformat() if r[7] else None,
                    "pot_strains": _normalise_pot_strains(r[8]),
                    "soil_sensors": _normalise_soil_sensor_hosts(r[9]),
                    "created_at": r[10].isoformat(),
                }
                for r in rows
            ]


@app.get("/strains")
def list_strains():
    return _read_strains_db()


@app.get("/strains.csv")
def download_strains_csv():
    strains = _read_strains_db()
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=STRAINS_CSV_COLUMNS)
    writer.writeheader()
    for strain in strains:
        item = _normalise_strain(strain)
        writer.writerow({
            csv_column: item[field]
            for field, csv_column in STRAIN_FIELD_TO_CSV.items()
        })
    headers = {"Content-Disposition": "attachment; filename=strains.csv"}
    return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)


@app.post("/strains/import.csv")
async def import_strains_csv(request: Request):
    require_admin(request)
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > STRAINS_CSV_IMPORT_MAX_BYTES:
            raise HTTPException(status_code=413, detail="strain CSV exceeds upload size limit")
    try:
        strains = _parse_strains_csv_bytes(bytes(raw))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result = _upsert_strains_db(strains)
    return {"ok": True, **result}


@app.post("/strains")
def create_strain(payload: StrainPayload, request: Request):
    require_admin(request)
    strain = _normalise_strain(payload.model_dump())
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM strains WHERE LOWER(name)=LOWER(%s) LIMIT 1", (strain["name"],))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="strain name already exists")
            cur.execute(
                """
                INSERT INTO strains(name, genetics, thc, cbd, effects, aroma, flowering_weeks, effect)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, name, genetics, thc, cbd, effects, aroma, flowering_weeks
                """,
                (
                    strain["name"],
                    strain["genetics"],
                    strain["thc"],
                    strain["cbd"],
                    strain["effects"],
                    strain["aroma"],
                    strain["flowering_weeks"],
                    strain["effects"],
                ),
            )
            return _db_strain_row(cur.fetchone())


@app.put("/strains/{strain_id}")
def update_strain(strain_id: int, payload: StrainPayload, request: Request):
    require_admin(request)
    strain = _normalise_strain(payload.model_dump())
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM strains WHERE id=%s", (strain_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="strain not found")
            cur.execute("SELECT 1 FROM strains WHERE id<>%s AND LOWER(name)=LOWER(%s) LIMIT 1", (strain_id, strain["name"]))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="strain name already exists")
            cur.execute(
                """
                UPDATE strains
                SET name=%s,
                    genetics=%s,
                    thc=%s,
                    cbd=%s,
                    effects=%s,
                    aroma=%s,
                    flowering_weeks=COALESCE(%s, flowering_weeks),
                    effect=%s,
                    updated_at=NOW()
                WHERE id=%s
                RETURNING id, name, genetics, thc, cbd, effects, aroma, flowering_weeks
                """,
                (
                    strain["name"],
                    strain["genetics"],
                    strain["thc"],
                    strain["cbd"],
                    strain["effects"],
                    strain["aroma"],
                    strain["flowering_weeks"] if payload.flowering_weeks is not None else None,
                    strain["effects"],
                    strain_id,
                ),
            )
            return _db_strain_row(cur.fetchone())


@app.delete("/strains/{strain_id}")
def delete_strain(strain_id: int, request: Request):
    require_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM strains
                WHERE id=%s
                RETURNING id, name
                """,
                (strain_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="strain not found")
    return {"ok": True, "deleted": {"id": int(row[0]), "name": row[1]}}


@app.get("/api/poll-errors")
def api_poll_errors(request: Request):
    # Not for guest users.
    require_admin(request)

    tents_by_id = {}
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name, source_url FROM tents ORDER BY id")
                for r in cur.fetchall():
                    tents_by_id[int(r[0])] = {
                        "id": int(r[0]),
                        "name": r[1] or f"Tent {int(r[0])}",
                        "source_url": r[2] or "",
                    }
    except Exception:
        tents_by_id = {}

    tent_filter = request.query_params.get("tent")
    tent_filter_id = None
    if tent_filter is not None:
        try:
            tent_filter_id = int(str(tent_filter))
        except Exception:
            tent_filter_id = None

    items = []
    # Keep deterministic order by tent id.
    for tid in sorted(POLL_NOTIFY_STATE.keys()):
        if tent_filter_id is not None and int(tid) != int(tent_filter_id):
            continue
        st = POLL_NOTIFY_STATE.get(tid) or {}
        tent = tents_by_id.get(int(tid), {"id": int(tid), "name": f"Tent {int(tid)}", "source_url": ""})
        items.append({
            "tent_id": int(tid),
            "tent_name": tent.get("name") or f"Tent {int(tid)}",
            "source_url": tent.get("source_url") or "",
            "online": st.get("online"),
            "last_ok": st.get("last_ok"),
            "offline_since": st.get("offline_since"),
            "offline_notified": bool(st.get("offline_notified")),
            "last_error": st.get("last_error") or "",
        })

    return {
        "ok": True,
        "count": len(items),
        "items": items,
    }


@app.get("/poll-errors")
def poll_errors_page(request: Request):
    # Not for guest users.
    require_admin(request)

    tent_q = request.query_params.get("tent")
    tent_q_js = ""
    try:
        if tent_q is not None:
            tent_q_js = str(int(str(tent_q)))
    except Exception:
        tent_q_js = ""

    return HTMLResponse(
        """
<!doctype html>
<html lang="de">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Polling-Fehler (Live)</title>
    __FAVICON_LINKS__
    <style>
      :root { color-scheme: dark; }
      body { font-family: Arial, sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:16px; }
      h1 { margin:0 0 12px 0; font-size:1.1rem; }
      .muted { color:#94a3b8; font-size:.9rem; margin-bottom:12px; }
      .card { border:1px solid rgba(148,163,184,.2); border-radius:10px; padding:10px; margin-bottom:10px; background:#111827; }
      .ok { color:#22c55e; font-weight:700; }
      .bad { color:#ef4444; font-weight:700; }
      .status-pill { display:inline-flex; align-items:center; margin-left:8px; padding:2px 6px; border-radius:999px; vertical-align:middle; }
      .status-dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
      .status-pill.online { background:rgba(34,197,94,.14); border:1px solid rgba(34,197,94,.35); }
      .status-pill.offline { background:rgba(239,68,68,.14); border:1px solid rgba(239,68,68,.35); }
      .status-pill.online .status-dot { background:#22c55e; }
      .status-pill.offline .status-dot { background:#ef4444; }
      .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; white-space: pre-wrap; }
      a { color:#93c5fd; }
    </style>
  </head>
  <body>
    <h1>Polling-Fehler (Live)</h1>
    <div class="muted" id="scopeHint" data-tent-filter="__TENT_FILTER__">Aktualisierung alle 5 Sekunden</div>
    <div id="list"></div>
    <script>
      const scopeHint = document.getElementById('scopeHint');
      const tentFilter = scopeHint?.dataset.tentFilter || '';
      if (scopeHint && tentFilter) scopeHint.textContent = `Nur Zelt #${tentFilter} · Aktualisierung alle 5 Sekunden`;
      function esc(v){ return String(v ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;'); }
      async function tick(){
        const list = document.getElementById('list');
        try {
          const url = tentFilter ? `/api/poll-errors?tent=${encodeURIComponent(tentFilter)}` : '/api/poll-errors';
          const r = await fetch(url, { cache:'no-store' });
          if (!r.ok) { list.innerHTML = `<div class="card bad">HTTP ${r.status}</div>`; return; }
          const j = await r.json();
          const items = Array.isArray(j?.items) ? j.items : [];
          if (!items.length) { list.innerHTML = '<div class="card muted">Keine Polling-Fehlerdaten vorhanden.</div>'; return; }
          list.innerHTML = items.map(it => {
            const online = it.online === true;
            const statusClass = online ? 'online' : 'offline';
            const label = online ? 'online' : 'offline';
            const err = it.last_error ? `<div class="mono" style="margin-top:8px;">${esc(it.last_error)}</div>` : '<div class="muted" style="margin-top:8px;">Kein Fehlertext</div>';
            const src = it.source_url ? `<div><a href="${esc(it.source_url)}" target="_blank" rel="noopener">${esc(it.source_url)}</a></div>` : '';
            return `<div class="card">
              <div><strong>${esc(it.tent_name || ('Tent ' + it.tent_id))}</strong> <span class="status-pill ${statusClass}" title="${label}" aria-label="${label}"><span class="status-dot"></span></span></div>
              ${src}
              <div class="muted">last_ok: ${esc(it.last_ok || '-')} | offline_since: ${esc(it.offline_since || '-')}</div>
              ${err}
            </div>`;
          }).join('');
        } catch (e) {
          list.innerHTML = `<div class="card bad">Fetch-Fehler: ${esc(e?.message || e)}</div>`;
        }
      }
      tick();
      setInterval(tick, 5000);
    </script>
  </body>
</html>
        """.replace("__TENT_FILTER__", tent_q_js).replace("__FAVICON_LINKS__", FAVICON_LINKS)
    )


@app.post("/config/auth/2fa/verify")
def verify_2fa_setup(payload: TwoFAVerifyPayload, request: Request):
    pending = TWOFA_ENROLL.get(payload.token)
    if not pending or pending.get("expires_at", 0) < time.time():
        TWOFA_ENROLL.pop(payload.token, None)
        raise HTTPException(status_code=400, detail="2FA setup expired, please start again")
    session_token = request.cookies.get("caop_session")
    session = get_session(session_token)
    if (not session or session.get("role") != "admin"
            or not session_token or not secrets.compare_digest(
                str(pending.get("owner_session") or ""), session_token)):
        raise HTTPException(status_code=403, detail="administrator enrollment session required")

    secret = pending.get("secret") or ""
    code = (payload.code or "").strip()
    used_step = _matching_totp_step(secret, code)
    if used_step is None:
        raise HTTPException(status_code=400, detail="invalid 2FA code")

    admin_id = pending.get("admin_id")
    with get_conn() as conn:
        with conn.cursor() as cur:
            if admin_id is not None:
                cur.execute(
                    """
                    UPDATE app_admin_users
                    SET twofa_enabled=TRUE, totp_secret=%s, recovery_codes_json=%s, updated_at=NOW()
                    WHERE id=%s
                    """,
                    (seal_secret(secret), pending.get("recovery_json") or "[]", int(admin_id)),
                )
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="admin user not found")
                _sync_legacy_admin_mirror(cur, int(admin_id))
            else:
                cur.execute(
                    "UPDATE app_auth_config SET twofa_enabled=TRUE, totp_secret=%s, recovery_codes_json=%s, updated_at=NOW() WHERE id=1",
                    (seal_secret(secret), pending.get("recovery_json") or "[]"),
                )
                legacy_username = str(pending.get("username") or "").strip()
                if legacy_username:
                    cur.execute(
                        """
                        UPDATE app_admin_users
                        SET twofa_enabled=TRUE, totp_secret=%s, recovery_codes_json=%s, updated_at=NOW()
                        WHERE LOWER(username)=LOWER(%s)
                        """,
                        (seal_secret(secret), pending.get("recovery_json") or "[]", legacy_username),
                    )
            account_key = (f'admin:{int(admin_id)}' if admin_id is not None else
                           f'legacy:{str(pending.get("username") or "").strip().casefold()}')
            if not _record_totp_step(cur, account_key=account_key,
                                     secret=secret, step=used_step):
                raise HTTPException(status_code=400, detail='2FA code already used')

    TWOFA_ENROLL.pop(payload.token, None)
    if admin_id is not None:
        admin = _get_admin_user_by_id(int(admin_id))
        _revoke_admin_sessions(int(admin_id), str((admin or {}).get("username") or pending.get("username") or ""))
        return {"ok": True, "twofa_enabled": bool(admin and admin.get("twofa_enabled")), "admin_id": int(admin_id)}
    cfg = load_auth_config()
    return {"ok": True, "twofa_enabled": bool(cfg.get("twofa_enabled"))}


@app.get("/config/backup/export")
def export_config_backup():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password,
                       irrigation_plan_json, irrigation_last_run_date, pot_strains_json, soil_sensors_json,
                       backend_write_enabled, backend_controller_url, backend_hmac_secret,
                       growlight_power_alert_enabled, growlight_power_drop_w, created_at, pot_positions_json, vpd_auto_plan_json, heap_alert_enabled
                FROM tents
                ORDER BY id
                """
            )
            tent_rows = cur.fetchall()

            cur.execute(
                """
                SELECT enabled, username, password_hash, twofa_enabled, totp_secret, recovery_codes_json, pushover_device, pushover_app_token, pushover_user_key, gromate_api_password, history_api_enabled, air_sensor_enabled, air_sensor_host, soil_moisture_alert_enabled, updated_at
                FROM app_auth_config
                WHERE id=1
                """
            )
            auth_row = cur.fetchone()

            cur.execute(
                """
                SELECT id, username, password_hash, enabled, twofa_enabled, totp_secret,
                       recovery_codes_json, created_at, updated_at
                FROM app_admin_users
                ORDER BY id
                """
            )
            admin_rows = cur.fetchall()

            cur.execute("SELECT enabled, threshold_c, display_unit FROM temperature_alert_config WHERE id=1")
            temperature_alert_row = cur.fetchone()

            cur.execute("SELECT enabled FROM flood_alert_config WHERE id=1")
            flood_alert_row = cur.fetchone()

    from services.vpd_auto import normalize_plan as normalize_vpd_plan
    tents = []
    for r in tent_rows:
        tents.append(
            {
                "id": r[0],
                "name": r[1],
                "source_url": r[2],
                "rtsp_url": open_secret(r[3]),
                "shelly_main_user": r[4],
                "shelly_main_password": open_secret(r[5]),
                "has_shelly_main_password": bool(r[5]),
                "irrigation_plan_json": r[6],
                "irrigation_last_run_date": r[7].isoformat() if r[7] else None,
                "pot_strains": _normalise_pot_strains(r[8]),
                "soil_sensors": _normalise_soil_sensor_hosts(r[9]),
                "backend_write_enabled": bool(r[10]),
                "backend_controller_url": r[11] or "",
                "backend_hmac_secret": open_secret(r[12]),
                "has_backend_hmac_secret": bool(r[12]),
                "growlight_power_alert_enabled": bool(r[13]),
                "growlight_power_drop_w": float(r[14] if r[14] is not None else 20.0),
                "pot_positions": normalize_pot_positions(r[16]),
                "vpd_auto": normalize_vpd_plan(r[17]),
                "heap_alert_enabled": bool(r[18]),
                "created_at": r[15].isoformat() if r[15] else None,
            }
        )

    auth = None
    if auth_row:
        auth = {
            "enabled": bool(auth_row[0]),
            "username": auth_row[1],
            "password_hash": auth_row[2],
            "twofa_enabled": bool(auth_row[3]),
            "totp_secret": open_secret(auth_row[4]),
            "recovery_codes_json": auth_row[5],
            "pushover_device": auth_row[6] or "",
            "pushover_app_token": open_secret(auth_row[7]) or "",
            "pushover_user_key": open_secret(auth_row[8]) or "",
            "gromate_api_password": open_secret(auth_row[9]) or "",
            "history_api_enabled": bool(auth_row[10]) if auth_row[10] is not None else True,
            "air_sensor_enabled": bool(auth_row[11]) if auth_row[11] is not None else False,
            "air_sensor_host": auth_row[12] or None,
            "soil_moisture_alert_enabled": bool(auth_row[13]) if auth_row[13] is not None else True,
            "updated_at": auth_row[14].isoformat() if auth_row[14] else None,
        }

    admins = [
        {
            "id": int(r[0]),
            "username": r[1],
            "password_hash": r[2],
            "enabled": bool(r[3]),
            "twofa_enabled": bool(r[4]),
            "totp_secret": open_secret(r[5]),
            "recovery_codes_json": r[6] or "[]",
            "created_at": r[7].isoformat() if r[7] else None,
            "updated_at": r[8].isoformat() if r[8] else None,
        }
        for r in admin_rows
    ]

    strains = _read_strains_db()

    backup = {
        "kind": "canopyops-config-backup",
        "schema_version": 14,
        "app_version": APP_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "data": {
            "tents": tents,
            "auth": auth,
            "admins": admins,
            "temperature_alert": {
                "enabled": bool(temperature_alert_row[0]) if temperature_alert_row else False,
                "threshold_c": float(temperature_alert_row[1]) if temperature_alert_row else 30.0,
                "display_unit": _normalize_temperature_unit(temperature_alert_row[2]) if temperature_alert_row else "C",
            },
            "flood_alert": {
                "enabled": bool(flood_alert_row[0]) if flood_alert_row else False,
            },
            "strains": strains,
        },
    }

    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        content = json.dumps(encrypt_backup(backup), ensure_ascii=False, indent=2)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Backup encryption key is not configured")
    headers = {"Content-Disposition": f"attachment; filename=canopyops-backup-{ts}.encrypted.json",
               "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    return Response(content=content, media_type="application/json", headers=headers)


@app.post("/config/backup/import")
def import_config_backup(payload: dict):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")
    if payload.get("kind") == BACKUP_KIND:
        try:
            payload = decrypt_backup(payload)
        except (RuntimeError, ValueError):
            raise HTTPException(status_code=400, detail="Backup decryption failed; check encryption key and file")
    if payload.get("kind") != "canopyops-config-backup":
        raise HTTPException(status_code=400, detail="invalid backup kind")

    data = payload.get("data") or {}
    tents = data.get("tents")
    auth = data.get("auth")
    admins = data.get("admins", None)
    temperature_alert = data.get("temperature_alert", None)
    flood_alert = data.get("flood_alert", None)
    strains = data.get("strains", [])
    if not isinstance(tents, list):
        raise HTTPException(status_code=400, detail="invalid tents section")
    if admins is not None and not isinstance(admins, list):
        raise HTTPException(status_code=400, detail="invalid admins section")
    if temperature_alert is not None and not isinstance(temperature_alert, dict):
        raise HTTPException(status_code=400, detail="invalid temperature_alert section")
    if flood_alert is not None and not isinstance(flood_alert, dict):
        raise HTTPException(status_code=400, detail="invalid flood_alert section")
    if not isinstance(strains, list):
        raise HTTPException(status_code=400, detail="invalid strains section")
    try:
        for strain in strains:
            if isinstance(strain, dict):
                _normalise_strain(strain)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Validate all VPD plans before starting the destructive import.
    from services.vpd_auto import normalize_plan as normalize_vpd_plan
    try:
        for tent in tents:
            if isinstance(tent, dict):
                plan = normalize_vpd_plan(tent.get("vpd_auto"))
                if plan["enabled"] and not (
                    tent.get("backend_write_enabled")
                    and str(tent.get("backend_controller_url") or "").strip()
                    and str(tent.get("backend_hmac_secret") or "").strip()
                ):
                    raise ValueError("Enabled VPD plan requires complete HMAC controller configuration")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid VPD automation plan in backup: {exc}") from exc

    # Validate untrusted backup URLs BEFORE deleting the current configuration.
    try:
        for tent in tents:
            if isinstance(tent, dict):
                validate_source_url(tent.get("source_url"), resolve=True)
                validate_rtsp_url(tent.get("rtsp_url"), resolve=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Unsafe tent URL in backup: {exc}") from exc

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM tents")

            for t in tents:
                if not isinstance(t, dict):
                    continue
                cur.execute(
                    """
                    INSERT INTO tents(
                        id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password,
                        irrigation_plan_json, irrigation_last_run_date, pot_strains_json, soil_sensors_json,
                        backend_write_enabled, backend_controller_url, backend_hmac_secret,
                        growlight_power_alert_enabled, growlight_power_drop_w, created_at, pot_positions_json, vpd_auto_plan_json, heap_alert_enabled
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, NOW()),%s,%s,%s)
                    """,
                    (
                        int(t.get("id") or 0),
                        str(t.get("name") or "").strip(),
                        str(t.get("source_url") or "").strip(),
                        seal_secret(str(t.get("rtsp_url")).strip() if t.get("rtsp_url") else None),
                        (str(t.get("shelly_main_user")).strip() if t.get("shelly_main_user") else None),
                        seal_secret(str(t.get("shelly_main_password")).strip() if t.get("shelly_main_password") else None),
                        str(t.get("irrigation_plan_json") or '{"enabled":false,"every_n_days":1,"offset_after_light_on_min":0}'),
                        t.get("irrigation_last_run_date"),
                        _pot_strains_json(t.get("pot_strains") or t.get("pot_strains_json")),
                        _soil_sensors_json(t.get("soil_sensors") or t.get("soil_sensors_json"), validate_hosts=False),
                        bool(t.get("backend_write_enabled", False)) and bool(str(t.get("backend_hmac_secret") or "").strip()),
                        (str(t.get("backend_controller_url") or "").strip() or None),
                        seal_secret(str(t.get("backend_hmac_secret") or "").strip() or None),
                        bool(t.get("growlight_power_alert_enabled", False)),
                        _normalise_growlight_power_drop_w(t.get("growlight_power_drop_w"), 20.0),
                        t.get("created_at"),
                        json.dumps(normalize_pot_positions(t.get("pot_positions") or t.get("pot_positions_json")), ensure_ascii=False),
                        json.dumps(normalize_vpd_plan(t.get("vpd_auto")), separators=(",", ":")),
                        bool(t.get("heap_alert_enabled", True)),
                    ),
                )

            if auth and isinstance(auth, dict):
                cur.execute(
                    """
                    UPDATE app_auth_config
                    SET enabled=TRUE,
                        username=%s,
                        password_hash=%s,
                        twofa_enabled=%s,
                        totp_secret=%s,
                        recovery_codes_json=%s,
                        pushover_device=%s,
                        pushover_app_token=%s,
                        pushover_user_key=%s,
                        gromate_api_password=%s,
                        history_api_enabled=%s,
                        air_sensor_enabled=%s,
                        air_sensor_host=%s,
                        soil_moisture_alert_enabled=%s,
                        updated_at=NOW()
                    WHERE id=1
                    """,
                    (
                        (str(auth.get("username")).strip() if auth.get("username") else None),
                        _clean_imported_secret_hash(auth.get("password_hash")),
                        bool(auth.get("twofa_enabled", False)),
                        seal_secret(str(auth.get("totp_secret")) if auth.get("totp_secret") else None),
                        _clean_imported_recovery_codes_json(auth.get("recovery_codes_json")),
                        (str(auth.get("pushover_device")).strip() if auth.get("pushover_device") else None),
                        seal_secret(str(auth.get("pushover_app_token")).strip() if auth.get("pushover_app_token") else None),
                        seal_secret(str(auth.get("pushover_user_key")).strip() if auth.get("pushover_user_key") else None),
                        seal_secret(str(auth.get("gromate_api_password")).strip() if auth.get("gromate_api_password") else None),
                        bool(auth.get("history_api_enabled", True)),
                        bool(auth.get("air_sensor_enabled", False)),
                        normalize_air_sensor_host(auth.get("air_sensor_host")),
                        bool(auth.get("soil_moisture_alert_enabled", True)),
                    ),
                )

            if temperature_alert is not None:
                try:
                    threshold_c = float(temperature_alert.get("threshold_c", 30.0))
                except Exception:
                    threshold_c = 30.0
                if not math.isfinite(threshold_c) or threshold_c < 0 or threshold_c > 80:
                    threshold_c = 30.0
                display_unit = _normalize_temperature_unit(temperature_alert.get("display_unit", "C"))
                cur.execute(
                    """
                    INSERT INTO temperature_alert_config(id, enabled, threshold_c, display_unit, updated_at)
                    VALUES(1, %s, %s, %s, NOW())
                    ON CONFLICT (id)
                    DO UPDATE SET enabled=EXCLUDED.enabled,
                                  threshold_c=EXCLUDED.threshold_c,
                                  display_unit=EXCLUDED.display_unit,
                                  updated_at=NOW()
                    """,
                    (bool(temperature_alert.get("enabled", False)), threshold_c, display_unit),
                )
                cur.execute("UPDATE temperature_alert_state SET alert_active=FALSE, updated_at=NOW()")

            if flood_alert is not None:
                cur.execute(
                    """
                    INSERT INTO flood_alert_config(id, enabled, updated_at)
                    VALUES(1, %s, NOW())
                    ON CONFLICT (id)
                    DO UPDATE SET enabled=EXCLUDED.enabled, updated_at=NOW()
                    """,
                    (bool(flood_alert.get("enabled", False)),),
                )
                cur.execute("UPDATE flood_alert_state SET alert_active=FALSE, updated_at=NOW()")

            # v0.322+: restore multiple administrators. Older backups without an
            # admins section are migrated from their legacy auth record below.
            if admins is not None:
                cur.execute("DELETE FROM app_admin_users")
                restored_admins = 0
                for a in admins:
                    if not isinstance(a, dict):
                        continue
                    admin_username = str(a.get("username") or "").strip()
                    admin_hash = _clean_imported_secret_hash(a.get("password_hash"))
                    if not admin_username or not admin_hash:
                        continue
                    cur.execute(
                        """
                        INSERT INTO app_admin_users(
                            id, username, password_hash, enabled, twofa_enabled, totp_secret,
                            recovery_codes_json, created_at, updated_at
                        ) VALUES (%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz,NOW()),COALESCE(%s::timestamptz,NOW()))
                        """,
                        (
                            int(a.get("id") or (restored_admins + 1)),
                            admin_username,
                            admin_hash,
                            bool(a.get("enabled", True)),
                            bool(a.get("twofa_enabled", False)),
                            seal_secret(str(a.get("totp_secret")) if a.get("totp_secret") else None),
                            _clean_imported_recovery_codes_json(a.get("recovery_codes_json")),
                            a.get("created_at"),
                            a.get("updated_at"),
                        ),
                    )
                    restored_admins += 1
                if restored_admins == 0:
                    raise HTTPException(status_code=400, detail="backup contains no usable administrator")
                if restored_admins:
                    cur.execute("SELECT COALESCE(MAX(id),1) FROM app_admin_users")
                    max_admin_id = int(cur.fetchone()[0] or 1)
                    cur.execute("SELECT setval(pg_get_serial_sequence('app_admin_users','id'), %s, true)", (max_admin_id,))
                    _sync_legacy_admin_mirror(cur)
            elif auth and isinstance(auth, dict):
                # Old backups must still contain a valid admin, not just
                # legacy enabled=false anonymous-access settings.
                if not (str(auth.get("username") or "").strip() and _clean_imported_secret_hash(auth.get("password_hash"))):
                    raise HTTPException(status_code=400, detail="backup contains no usable administrator")
                cur.execute("DELETE FROM app_admin_users")
                _migrate_legacy_admin_if_needed(cur)

            cur.execute("SELECT COALESCE(MAX(id), 1) FROM tents")
            max_id = int(cur.fetchone()[0] or 1)
            cur.execute("SELECT setval(pg_get_serial_sequence('tents','id'), %s, true)", (max_id,))

    imported_strains = _insert_strains_db(strains, replace=True)

    # Restoring authentication/admin configuration invalidates all existing sessions.
    SESSIONS.clear()
    TWOFA_ENROLL.clear()

    return {
        "ok": True,
        "imported_tents": len(tents),
        "imported_admins": len(_list_admin_users(include_disabled=True)),
        "imported_strains": imported_strains,
    }


@app.post("/tents")
def create_tent(payload: TentPayload):
    payload = payload.model_dump(exclude_unset=True)
    name = _clean_required_str(payload.get("name"))
    source_url = _clean_required_str(payload.get("source_url"))
    try:
        source_url = validate_source_url(source_url, resolve=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rtsp_url = _clean_optional_str(payload.get("rtsp_url"))
    try:
        rtsp_url = validate_rtsp_url(rtsp_url, resolve=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    shelly_main_user = _clean_optional_str(payload.get("shelly_main_user"))
    shelly_main_password = _clean_optional_str(payload.get("shelly_main_password"))
    pot_strains = _normalise_pot_strains(payload.get("pot_strains"))
    pot_strains_json = _pot_strains_json(pot_strains)
    soil_sensors_json = _soil_sensors_json(payload.get("soil_sensors"), validate_hosts=True)

    if not name or not source_url:
        raise HTTPException(status_code=400, detail="name and source_url are required")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tents(name, source_url, rtsp_url, shelly_main_user, shelly_main_password, pot_strains_json, soil_sensors_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_url) DO NOTHING
                RETURNING id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password IS NOT NULL, pot_strains_json, soil_sensors_json, created_at
                """,
                (name, source_url, seal_secret(rtsp_url), shelly_main_user, seal_secret(shelly_main_password), pot_strains_json, soil_sensors_json),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=409, detail="tent with same source_url already exists")
            return {"id": row[0], "name": row[1], "source_url": row[2], "rtsp_url": open_secret(row[3]), "shelly_main_user": row[4] or "", "has_shelly_main_password": bool(row[5]), "pot_strains": _normalise_pot_strains(row[6]), "soil_sensors": _normalise_soil_sensor_hosts(row[7]), "created_at": row[8].isoformat()}


@app.put("/tents/{tent_id}")
def update_tent(tent_id: int, payload: TentPayload):
    payload = payload.model_dump(exclude_unset=True)
    name = _clean_required_str(payload.get("name"))
    source_url = _clean_required_str(payload.get("source_url"))
    try:
        source_url = validate_source_url(source_url, resolve=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    rtsp_url = _clean_optional_str(payload.get("rtsp_url"))
    try:
        rtsp_url = validate_rtsp_url(rtsp_url, resolve=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    shelly_main_user = _clean_optional_str(payload.get("shelly_main_user"))
    shelly_main_password_raw = _clean_optional_str(payload.get("shelly_main_password")) or ""
    shelly_password_provided = "shelly_main_password" in payload and shelly_main_password_raw != ""
    shelly_password_clear = bool(payload.get("shelly_main_password_clear", False))
    shelly_main_password = shelly_main_password_raw or None
    pot_strains_provided = "pot_strains" in payload
    pot_strains_json = _pot_strains_json(payload.get("pot_strains")) if pot_strains_provided else None
    soil_sensors_provided = "soil_sensors" in payload
    soil_sensors_json = _soil_sensors_json(payload.get("soil_sensors"), validate_hosts=True) if soil_sensors_provided else None

    if not name or not source_url:
        raise HTTPException(status_code=400, detail="name and source_url are required")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tents
                SET name=%s,
                    source_url=%s,
                    rtsp_url=%s,
                    shelly_main_user=%s,
                    shelly_main_password=CASE
                        WHEN %s THEN NULL
                        WHEN %s THEN %s
                        ELSE shelly_main_password
                    END,
                    pot_strains_json=CASE WHEN %s::boolean THEN %s::text ELSE pot_strains_json END,
                    soil_sensors_json=CASE WHEN %s::boolean THEN %s::text ELSE soil_sensors_json END
                WHERE id=%s
                RETURNING id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password IS NOT NULL, pot_strains_json, soil_sensors_json, created_at
                """,
                (name, source_url, seal_secret(rtsp_url), shelly_main_user, shelly_password_clear, shelly_password_provided, seal_secret(shelly_main_password), pot_strains_provided, pot_strains_json, soil_sensors_provided, soil_sensors_json, tent_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="tent not found")
            return {"id": row[0], "name": row[1], "source_url": row[2], "rtsp_url": open_secret(row[3]), "shelly_main_user": row[4] or "", "has_shelly_main_password": bool(row[5]), "pot_strains": _normalise_pot_strains(row[6]), "soil_sensors": _normalise_soil_sensor_hosts(row[7]), "created_at": row[8].isoformat()}


def _irrigation_call(method, *args):
    from services.irrigation_service import IrrigationService
    from services.irrigation_client import IrrigationError
    try:
        return getattr(IrrigationService(), method)(*args)
    except IrrigationError as exc:
        raise HTTPException(status_code=exc.status, detail={
            "code": exc.code, "message": "ESP irrigation: " + exc.code,
            "retry_same_command": exc.uncertain, "command_id": getattr(exc,"command_id",None),
        })


@app.get("/tents/{tent_id}/irrigation-plan")
def get_irrigation_plan(tent_id: int):
    return _irrigation_call('get', tent_id)


@app.put("/tents/{tent_id}/irrigation-plan")
def update_irrigation_plan(tent_id: int, payload: IrrigationPlanPayload):
    return _irrigation_call('update', tent_id, payload.model_dump(exclude_unset=True))


@app.get("/tents/{tent_id}/exhaust-vpd-plan")
def get_exhaust_vpd_plan(tent_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT exhaust_vpd_plan_json, exhaust_vpd_triggered FROM tents WHERE id=%s", (tent_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="tent not found")
            plan = json.loads(row[0] or '{}') if row[0] else {}
            return {
                "tent_id": tent_id,
                "plan": {
                    "enabled": bool(plan.get("enabled", False)),
                    "min_vpd_kpa": max(0.1, float(plan.get("min_vpd_kpa", 0.6) or 0.6)),
                    "hysteresis_kpa": max(0.0, float(plan.get("hysteresis_kpa", 0.05) or 0.05)),
                },
                "triggered": bool(row[1]),
            }


@app.put("/tents/{tent_id}/exhaust-vpd-plan")
def update_exhaust_vpd_plan(tent_id: int, payload: ExhaustVpdPlanPayload):
    payload = payload.model_dump(exclude_unset=True)
    enabled = bool(payload.get("enabled", False))
    try:
        min_vpd_kpa = float(payload.get("min_vpd_kpa", 0.6))
        if min_vpd_kpa < 0.1:
            min_vpd_kpa = 0.1
    except Exception:
        raise HTTPException(status_code=400, detail="invalid min_vpd_kpa")

    try:
        hysteresis_kpa = float(payload.get("hysteresis_kpa", 0.05))
        if hysteresis_kpa < 0.0:
            hysteresis_kpa = 0.0
    except Exception:
        raise HTTPException(status_code=400, detail="invalid hysteresis_kpa")

    plan_json = json.dumps({"enabled": enabled, "min_vpd_kpa": min_vpd_kpa, "hysteresis_kpa": hysteresis_kpa})

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tents
                SET exhaust_vpd_plan_json=%s
                WHERE id=%s
                RETURNING id
                """,
                (plan_json, tent_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="tent not found")

    return {"ok": True, "tent_id": tent_id, "plan": {"enabled": enabled, "min_vpd_kpa": min_vpd_kpa, "hysteresis_kpa": hysteresis_kpa}}


@app.get("/tents/{tent_id}/shelly/light/schedule")
def shelly_light_schedule(tent_id: int, refresh: bool = Query(False)):
    """Read the light Shelly schedule on demand and cache the parsed ON time."""
    try:
        return _get_shelly_schedule_for_key(tent_id, "light", force_refresh=bool(refresh))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Shelly schedule unavailable")


@app.get("/tents/{tent_id}/camera-positions")
def get_tent_camera_positions(tent_id: int):
    """Current (not historical) three pot coordinates and strain labels."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pot_positions_json, pot_strains_json FROM tents WHERE id=%s", (tent_id,))
            row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="tent not found")
    return JSONResponse({"tentId": tent_id,
                         "positions": normalize_pot_positions(row[0]),
                         "pot_strains": _normalise_pot_strains(row[1]),
                         "source": "current_tent_configuration"},
                        headers={"Cache-Control": "no-store"})


@app.put("/tents/{tent_id}/camera-positions")
def put_tent_camera_positions(tent_id: int, payload: CameraPositionsPayload, request: Request):
    """Only administrators can save positions; never modify relay/ESP state."""
    session = get_session(request.cookies.get("caop_session"))
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    positions = normalize_pot_positions(payload.model_dump())
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE tents SET pot_positions_json=%s WHERE id=%s RETURNING id",
                        (json.dumps(positions, ensure_ascii=False, separators=(',', ':')), tent_id))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="tent not found")
    return JSONResponse({"ok": True, "tentId": tent_id, "positions": positions},
                        headers={"Cache-Control": "no-store"})


@app.get("/tents/{tent_id}/latest")
def latest_state(tent_id: int, request: Request):
    from services.secret_vault import open_secret  # Standalone route test extraction.
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT t.rtsp_url, t.pot_strains_json, s.captured_at, s.payload,
                       c.config, c.source_url, t.source_url
                FROM tents t
                LEFT JOIN LATERAL (
                  SELECT captured_at, payload
                  FROM tent_state
                  WHERE tent_id=t.id
                  ORDER BY captured_at DESC
                  LIMIT 1
                ) s ON true
                LEFT JOIN shelly_main_config c ON c.tent_id=t.id
                WHERE t.id=%s
                """,
                (tent_id,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="tent not found")

            rtsp_url = open_secret(row[0])
            pot_strains = _normalise_pot_strains(row[1])
            captured = row[2]
            payload = row[3]
            main_config = shelly_history.main_config_for_source(payload, row[4], row[5], row[6])

            # Never infer an external camera URL from the untrusted Host header.
            # An explicit external URL is optional and is admin-only; it must be
            # protected separately if the go2rtc HTTP service is made public.
            is_admin = (get_session(request.cookies.get("caop_session")) or {}).get("role") == "admin"
            player_base = (os.getenv("GO2RTC_PUBLIC_BASE_URL") or "").strip().rstrip("/")
            if player_base and (urlsplit(player_base).scheme not in ("https",)
                                or not urlsplit(player_base).hostname):
                player_base = ""
            webrtc_url = (f"{player_base}/api/webrtc?src=tent_{tent_id}"
                          if is_admin and player_base else None)
            player_url = (f"{player_base}/stream.html?src=tent_{tent_id}&muted=1&volume=0&audio=0&media=video&defaultMute=1"
                          if is_admin and player_base else None)
            preview_url = f"/tents/{tent_id}/preview"

            return {
                "tent_id": tent_id,
                "rtsp_url": rtsp_url if is_admin else None,
                "webrtc_url": webrtc_url,
                "player_url": player_url,
                "preview_url": preview_url,
                "pot_strains": pot_strains,
                "captured_at": captured.isoformat() if captured else None,
                "latest": _normalise_vpd_channels(payload),
                "main_config": main_config or None,
            }


@app.get("/tents/{tent_id}/preview")
def tent_preview(
    tent_id: int,
    w: int = Query(1280, ge=320, le=3840),
    h: int = Query(720, ge=180, le=2160),
    q: int = Query(85, ge=30, le=100),
    hdr: bool = Query(False),
):
    from services.secret_vault import open_secret  # Standalone route test extraction.
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT rtsp_url FROM tents WHERE id=%s", (tent_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="tent not found")
            rtsp_url = open_secret(row[0])

    # Prefer explicit RTSP source, fallback to named go2rtc stream.
    try:
        valid_rtsp_url = validate_rtsp_url(rtsp_url, resolve=True) if rtsp_url else None
    except ValueError:
        raise HTTPException(status_code=502, detail="Camera source is not a safe RTSP URL")
    src = f"{valid_rtsp_url}#media=video" if valid_rtsp_url else f"tent_{tent_id}"
    url = (
        f"{GO2RTC_BASE_URL}/api/frame.jpeg"
        f"?src={quote_plus(src)}&width={int(w)}&height={int(h)}&q={int(q)}"
    )
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.get(url)
            if r.status_code != 200:
                raise HTTPException(status_code=502, detail="preview unavailable")
            content_type = r.headers.get("content-type", "image/jpeg")
            if hdr:
                # Opt-in only: ordinary previews are not decoded/re-encoded.
                # Reuse exactly the single-frame tone mapping used by the ZIP.
                if (len(r.content) > MAX_CAMERA_FETCH_BYTES or
                        content_type.split(';')[0].strip().lower() != 'image/jpeg'):
                    raise HTTPException(status_code=502, detail="HDR preview unavailable")
                hdr_jpeg = _hdr_style_camera_jpeg(r.content)
                if hdr_jpeg is None:
                    raise HTTPException(status_code=502, detail="HDR preview unavailable")
                return Response(content=hdr_jpeg, media_type="image/jpeg",
                                headers={"Cache-Control": "no-store"})
            return Response(content=r.content, media_type=content_type)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="preview unavailable")


@app.get("/tents/{tent_id}/shelly/last-switches")
def shelly_last_switches(tent_id: int, max_rows: int = 5000):
    keys = ["main", "light", "humidifier", "heater", "heatmat", "fan", "exhaust"]

    def to_bool(v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return int(v) == 1
        s = str(v).strip().lower()
        return s in {"1", "true", "on", "yes"}

    def to_float(v):
        try:
            n = float(v)
            if math.isfinite(n):
                return n
        except Exception:
            pass
        return None

    max_rows = max(100, min(max_rows, 20000))
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT captured_at, payload
                FROM tent_state
                WHERE tent_id=%s
                ORDER BY captured_at DESC
                LIMIT %s
                """,
                (tent_id, max_rows),
            )
            rows = cur.fetchall()

    if not rows:
        return {
            "tent_id": tent_id,
            "last_switches": {k: None for k in keys},
            "last_activity": {k: None for k in keys},
        }

    # Process oldest -> newest.
    # - last_switch: last observed ON/OFF transition
    # - last_activity: last observed "device was active" sample
    #   (isOn=true or power draw > 0.5W). This helps with short ON pulses
    #   that may not always be captured as a clean state transition.
    prev = {k: None for k in keys}
    last_switch = {k: None for k in keys}
    last_activity = {k: None for k in keys}

    for captured_at, payload in reversed(rows):
        p = payload or {}
        for k in keys:
            cur_state = to_bool(p.get(f"cur.shelly.{k}.isOn"))
            watt = to_float(p.get(f"cur.shelly.{k}.Watt"))
            if prev[k] is None:
                prev[k] = cur_state
            else:
                if cur_state != prev[k]:
                    last_switch[k] = captured_at
                    prev[k] = cur_state

            if cur_state or (watt is not None and watt > 0.5):
                last_activity[k] = captured_at

    return {
        "tent_id": tent_id,
        "last_switches": {k: (last_switch[k].isoformat() if last_switch[k] else None) for k in keys},
        "last_activity": {k: (last_activity[k].isoformat() if last_activity[k] else None) for k in keys},
    }


def _despike_series(values: list, rel_jump: float, abs_jump: float):
    out = []
    prev = None
    for v in values:
        n = None
        try:
            n = float(v)
        except Exception:
            n = None

        if n is None:
            out.append(v)
            continue

        if prev is None:
            out.append(n)
            prev = n
            continue

        jump = abs(n - prev)
        rel = (jump / max(0.0001, abs(prev)))
        if jump > abs_jump and rel > rel_jump:
            out.append(prev)
            continue

        out.append(n)
        prev = n
    return out


# The 24-hour ESP heap export reads the already persisted successful polls.
# It deliberately does not use history_state(): that endpoint filters invalid
# climate samples and may discard useful heap readings during sensor trouble.
HEAP_EXPORT_FIELDS = (
    "timestamp_utc",
    "uptime_seconds",
    "free_heap_bytes",
    "min_free_heap_bytes",
    "largest_free_block_bytes",
    "heap_size_bytes",
    "largest_over_free_ratio",
)


def _heap_export_csv(rows) -> str:
    """Produce unfiltered, UTC-timestamped heap samples as standard CSV."""
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(HEAP_EXPORT_FIELDS)
    for captured_at, uptime, free, minimum, largest, total in rows:
        numeric = [_to_float(v) for v in (uptime, free, minimum, largest, total)]
        uptime_s, free_b, min_b, largest_b, total_b = numeric
        # Include samples with at least one valid heap metric, even when climate
        # sensor readings are missing. Reject non-finite and negative heap values.
        heap_metrics = (free_b, min_b, largest_b, total_b)
        if not any(v is not None and v >= 0 for v in heap_metrics):
            continue
        def byte_count(v):
            return int(v) if v is not None and v >= 0 else ""
        ratio = (
            round(largest_b / free_b, 5)
            if free_b is not None and free_b > 0 and largest_b is not None and largest_b >= 0
            else ""
        )
        # The DB stores timestamptz; normalize for diagnostic comparisons.
        ts = captured_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        timestamp_utc = ts.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        writer.writerow((
            timestamp_utc,
            int(uptime_s) if uptime_s is not None and uptime_s >= 0 else "",
            byte_count(free_b),
            byte_count(min_b),
            byte_count(largest_b),
            byte_count(total_b),
            ratio,
        ))
    return out.getvalue()


@app.get("/tents/{tent_id}/heap/export.csv")
def export_heap_24h_csv(tent_id: int, request: Request):
    """Admin-only download of the last 24h of existing ESP heap poll data."""
    # Require an actual administrator session, even if auth is globally disabled.
    session = get_session(request.cookies.get("caop_session"))
    if not session or session.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin required")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM tents WHERE id = %s", (tent_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="tent not found")
            # Project just the fields needed for diagnosis rather than loading
            # every sensor/Shelly value from potentially thousands of JSONB rows.
            cur.execute(
                """
                SELECT captured_at,
                       payload->>'sys.uptimeS',
                       payload->>'sys.freeHeap',
                       payload->>'sys.minFreeHeap',
                       payload->>'sys.largestFreeHeapBlock',
                       payload->>'sys.heapSize'
                FROM tent_state
                WHERE tent_id = %s
                  AND captured_at >= NOW() - INTERVAL '24 hours'
                  AND captured_at <= NOW()
                ORDER BY captured_at ASC, id ASC
                """,
                (tent_id,),
            )
            rows = cur.fetchall()

    filename = f"growtent-heap-tent-{tent_id}-24h-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.csv"
    content = _heap_export_csv(rows)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/tents/{tent_id}/history")
def history_state(tent_id: int, minutes: int = 360, filter_spikes: int = 1):
    # Limit query window to keep payload slim and responsive (max retention window).
    max_minutes = RETENTION_DAYS * 24 * 60
    minutes = max(5, min(minutes, max_minutes))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT captured_at, payload
                FROM tent_state
                WHERE tent_id=%s
                  AND captured_at >= NOW() - (%s || ' minutes')::interval
                ORDER BY captured_at ASC
                """,
                (tent_id, minutes),
            )
            rows = cur.fetchall()

    points = []
    for ts, payload in rows:
        d = payload or {}
        temp_raw = _finite_sensor_number(d.get("sensors.cur.temperatureRawC"))
        hum_raw = _finite_sensor_number(d.get("sensors.cur.humidityRawPct"))
        if temp_raw is None:
            temp_raw = _finite_sensor_number(d.get("sensors.raw.temperatureC"))
        if hum_raw is None:
            hum_raw = _finite_sensor_number(d.get("sensors.raw.humidityPct"))
        if temp_raw is not None and not (TEMP_MIN_C <= temp_raw <= TEMP_MAX_C):
            temp_raw = None
        if hum_raw is not None and not (0 <= hum_raw <= 100):
            hum_raw = None
        vpd_raw = _esp_raw_vpd(d)
        control_vpd = _esp_control_vpd(d)
        temperature_target = _finite_sensor_number(d.get("settings.grow.targetTemperature"))
        vpd_target = _finite_sensor_number(d.get("settings.grow.targetVPD"))
        if vpd_target is not None and vpd_target < 0:
            vpd_target = None

        soil_sensors = []
        raw_soil_sensors = d.get("soil.sensors")
        if isinstance(raw_soil_sensors, list):
            for sensor in raw_soil_sensors[:3]:
                cleaned = _clean_soil_sensor(sensor, len(soil_sensors) + 1)
                if cleaned:
                    soil_sensors.append(cleaned)

        # Keep timestamped null VPD points: deleting them would bridge outages
        # with an apparently continuous curve and hide missing ESP samples.
        points.append(
            {
                "t": ts.isoformat(),
                "temperature_raw": temp_raw,
                "humidity_raw": hum_raw,
                "vpd_raw": vpd_raw,
                "vpd_cur": control_vpd,
                "temperature_target": temperature_target,
                "vpd_target": vpd_target,
                "temperature_smoothed": _finite_sensor_number(d.get("sensors.smoothed.temperatureC")),
                "humidity_smoothed": _finite_sensor_number(d.get("sensors.smoothed.humidityPct")),
                "vpd_smoothed": control_vpd,
                "leafOffsetC": _finite_sensor_number(d.get("settings.grow.offsetLeafTemperature")),
                "effectiveAlfaTempC": _finite_sensor_number(d.get("sensors.cur.effectiveAlfaTempC")),
                "effectiveAlfaHumPct": _finite_sensor_number(d.get("sensors.cur.effectiveAlfaHumPct")),
                "extTemp": d.get("sensors.cur.extTempC"),
                "mainW": d.get("cur.shelly.main.Watt"),
                "lightW": d.get("cur.shelly.light.Watt"),
                "humidifierW": d.get("cur.shelly.humidifier.Watt") if d.get("cur.shelly.humidifier.Watt") is not None else d.get("cur.shelly.hum.Watt"),
                "heatmatW": d.get("cur.shelly.heatmat.Watt") if d.get("cur.shelly.heatmat.Watt") is not None else d.get("shelly.heatmat.watt"),
                "exhaustW": d.get("cur.shelly.exhaust.Watt") if d.get("cur.shelly.exhaust.Watt") is not None else d.get("shelly.exhaust.watt"),
                "mainWh": d.get("cur.shelly.main.Wh"),
                "mainCost": d.get("cur.shelly.main.Cost"),
                "sysFreeHeap": _finite_sensor_number(d.get("sys.freeHeap")),
                "sysMinFreeHeap": _finite_sensor_number(d.get("sys.minFreeHeap")),
                "sysLargestFreeHeapBlock": _finite_sensor_number(d.get("sys.largestFreeHeapBlock")),
                "sysHeapSize": _finite_sensor_number(d.get("sys.heapSize")),
                "soilSensors": soil_sensors,
            }
        )

    # Ensure smoothed values exist from controller channels.
    # Fallback chain: smoothed -> current -> raw (no backend EMA re-smoothing).
    temp_sm = []
    hum_sm = []
    for p in points:
        tsm = _finite_sensor_number(p.get("temperature_smoothed"))
        hsm = _finite_sensor_number(p.get("humidity_smoothed"))
        if tsm is None:
            tsm = _finite_sensor_number(p.get("temperature_raw"))
        if hsm is None:
            hsm = _finite_sensor_number(p.get("humidity_raw"))
        temp_sm.append(tsm)
        hum_sm.append(hsm)

    # Use the actual controller regulation channel without recalculation,
    # forward-filling, raw fallback or backend spike/EMA filtering.
    vpd_sm = [p["vpd_cur"] for p in points]

    if filter_spikes:
        temp_sm = _despike_series(temp_sm, rel_jump=0.35, abs_jump=8.0)
        hum_sm = _despike_series(hum_sm, rel_jump=0.50, abs_jump=25.0)
        ext_f = _despike_series([p.get("extTemp") for p in points], rel_jump=0.35, abs_jump=8.0)
    else:
        ext_f = [p.get("extTemp") for p in points]

    for i, p in enumerate(points):
        p["temperature_smoothed"] = temp_sm[i]
        p["humidity_smoothed"] = hum_sm[i]
        p["vpd_smoothed"] = vpd_sm[i]

        # Backward-compatible fields (existing frontend expects temp/hum/vpd)
        p["temperature"] = temp_sm[i]
        p["humidity"] = hum_sm[i]
        p["vpd"] = vpd_sm[i]
        p["temp"] = temp_sm[i]
        p["hum"] = hum_sm[i]
        p["extTemp"] = ext_f[i]

    return {"tent_id": tent_id, "minutes": minutes, "points": points,
            "power_points": _power_history(tent_id, minutes, points), "filter_spikes": bool(filter_spikes)}


def _resolve_tent_id_by_device_id(device_id: str) -> int | None:
    did = (device_id or "").strip()
    if not did:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, source_url
                FROM tents
                ORDER BY id
                """
            )
            rows = cur.fetchall()
    for tid, name, source_url in rows:
        if did == str(tid):
            return int(tid)
        if (name or "").strip() == did:
            return int(tid)
        if did and did in (source_url or ""):
            return int(tid)
    return None


def _iso_utc_z(ts: str | None):
    if not ts:
        return None
    try:
        s = str(ts).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


def api_history_for_device(device_id: str | None, hours: int | None = None, limit: int | None = None, from_ts: str | None = None, to_ts: str | None = None):
    if not bool(load_auth_config().get("history_api_enabled", True)):
        return JSONResponse(status_code=403, content={"error": "history API disabled"})

    def _err(status: int, msg: str):
        return JSONResponse(status_code=status, content={"error": msg})

    def _parse_iso(v: str | None):
        if not v:
            return None
        try:
            s = str(v).strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    if not device_id or not str(device_id).strip():
        LOGGER.warning("/api/history rejected: missing deviceId")
        return _err(400, "missing deviceId")

    did = str(device_id).strip()
    tid = _resolve_tent_id_by_device_id(did)
    if tid is None:
        LOGGER.info("/api/history no matching deviceId=%s", device_id)
        return _err(404, "device not found")

    from_dt = _parse_iso(from_ts)
    to_dt = _parse_iso(to_ts)
    if (from_ts and not from_dt) or (to_ts and not to_dt):
        return _err(400, "invalid time range")
    if from_dt and to_dt and from_dt > to_dt:
        return _err(400, "invalid time range")

    now_utc = datetime.now(timezone.utc)
    if from_dt is not None:
        base_start = from_dt
    elif isinstance(hours, int) and hours > 0:
        base_start = now_utc - timedelta(hours=max(1, min(hours, 24 * 365 * 5)))
    else:
        base_start = now_utc - timedelta(days=365)

    try:
        minutes = int((now_utc - base_start).total_seconds() // 60) + 5
    except Exception:
        minutes = 24 * 60
    minutes = max(5, min(minutes, 24 * 365 * 5 * 60))

    use_limit = 50

    try:
        hist = history_state(tid, minutes=minutes, filter_spikes=0)
        all_points = []
        for p in (hist.get("points") or []):
            ts = _iso_utc_z(p.get("t"))
            p_dt = _parse_iso(ts)
            if from_dt and p_dt and p_dt < from_dt:
                continue
            if to_dt and p_dt and p_dt > to_dt:
                continue
            all_points.append({
                "timestamp": ts,
                "temperature": p.get("temperature"),
                "humidity": p.get("humidity"),
                "vpd": p.get("vpd"),
                "temperature_target": p.get("temperature_target"),
                "vpd_target": p.get("vpd_target"),
                "temperature_raw": p.get("temperature_raw"),
                "humidity_raw": p.get("humidity_raw"),
                "vpd_raw": p.get("vpd_raw"),
                "temperature_smoothed": p.get("temperature_smoothed"),
                "humidity_smoothed": p.get("humidity_smoothed"),
                "vpd_smoothed": p.get("vpd_smoothed"),
                "effectiveAlphaTemp": p.get("effectiveAlfaTempC"),
                "effectiveAlphaHumidity": p.get("effectiveAlfaHumPct"),
            })

        all_points.sort(key=lambda x: x.get("timestamp") or "")
        points = all_points[-use_limit:]
        points.sort(key=lambda x: x.get("timestamp") or "")

        out_from = points[0].get("timestamp") if points else None
        out_to = points[-1].get("timestamp") if points else None
        count = len(points)

        LOGGER.info("/api/history ok: deviceId=%s tent_id=%s limit=%s count=%s", did, tid, use_limit, count)
        return {"deviceId": did, "from": out_from, "to": out_to, "count": count, "limit": use_limit, "points": points}
    except Exception:
        LOGGER.exception("/api/history failed for deviceId=%s", device_id)
        return _err(500, "internal error")


def export_history_csv(tent_id: int, range_key: str = "24h"):
    # Kept route/function name for compatibility; export format is JSON now.
    hist = history_state(tent_id, minutes=24 * 365 * 60, filter_spikes=0)
    points = []
    for p in (hist.get("points") or [])[-50:]:
        points.append({
            "timestamp": _iso_utc_z(p.get("t")),
            "temperature": p.get("temperature"),
            "humidity": p.get("humidity"),
            "vpd": p.get("vpd"),
            "temperature_target": p.get("temperature_target"),
            "vpd_target": p.get("vpd_target"),
            "temperature_raw": p.get("temperature_raw"),
            "humidity_raw": p.get("humidity_raw"),
            "vpd_raw": p.get("vpd_raw"),
            "temperature_smoothed": p.get("temperature_smoothed"),
            "humidity_smoothed": p.get("humidity_smoothed"),
            "vpd_smoothed": p.get("vpd_smoothed"),
            "effectiveAlphaTemp": p.get("effectiveAlfaTempC"),
            "effectiveAlphaHumidity": p.get("effectiveAlfaHumPct"),
        })
    points.sort(key=lambda x: x.get("timestamp") or "")

    payload = {
        "tentId": int(tent_id),
        "count": len(points),
        "limit": 50,
        "points": points,
    }
    return Response(
        content=json.dumps(payload, ensure_ascii=False, indent=2),
        media_type="application/json; charset=utf-8",
    )


def export_analysis_json(tent_id: int, range_key: str = "24h"):
    if range_key not in ANALYSIS_EXPORT_HOURS:
        raise HTTPException(status_code=400, detail="Unsupported export range")
    tent = get_tent_by_id(tent_id)
    if tent is None:
        raise HTTPException(status_code=404, detail="Tent not found")
    hours = ANALYSIS_EXPORT_HOURS[range_key]
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT captured_at, payload FROM tent_state WHERE tent_id=%s AND captured_at >= %s AND captured_at < %s ORDER BY captured_at ASC", (tent_id,start,end))
            rows = cur.fetchall()
            irrigation_rows = read_irrigation_events(cur,tent_id,start,end)
    max_points = 720
    while True:
        payload = build_analysis_export(tent_id,rows,end,hours,POLL_INTERVAL_SECONDS,max_points=max_points,irrigation_rows=irrigation_rows)
        # Current assignment from this tent's backend configuration, NOT a
        # reconstruction of which strain grew in each historical window.
        payload["tent_name"] = tent.get("name")
        payload["pot_strains"] = _normalise_pot_strains(tent.get("pot_strains"))
        payload["pot_strains_source"] = "current_tent_configuration"
        payload["pot_positions"] = normalize_pot_positions(tent.get("pot_positions"))
        payload["pot_positions_source"] = "current_tent_configuration"
        payload["sizeAdapted"] = max_points < 720
        encoded = json.dumps(payload,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        if len(encoded.encode("utf-8")) <= 1_000_000:
            break
        if max_points == 1:
            raise HTTPException(status_code=413, detail="Analysis export exceeds size limit; select a shorter period")
        max_points = max(1,max_points//2)
    filename = f"growtent-{int(tent_id)}_{end.strftime('%Y-%m-%d_%H%MZ')}_{range_key}.json"
    return Response(content=encoded,
        media_type="application/json",headers={"Content-Disposition":f'attachment; filename="{filename}"',"Cache-Control":"no-store"})



def export_analysis_zip(tent_id: int, range_key: str = "24h"):
    """Download the original historical JSON plus a *current* optional camera frame."""
    # Reuse all validation, read-only queries, and the 1 MB JSON bound.
    json_response = export_analysis_json(tent_id, range_key)
    json_filename = f"growtent-{int(tent_id)}_{range_key}.json"
    # Keep the existing fully qualified JSON export filename inside the ZIP.
    match = re.search(r'filename="([a-zA-Z0-9_.-]+\.json)"', json_response.headers.get('content-disposition', ''))
    if match:
        json_filename = match.group(1)
    tent = get_tent_by_id(tent_id)
    # A configured RTSP source is tried first, otherwise go2rtc's named stream.
    try:
        camera_source = validate_rtsp_url(tent.get('rtsp_url'), resolve=True) if tent and tent.get('rtsp_url') else None
    except ValueError:
        camera_source = None
        # A previously stored invalid source must not be sent to go2rtc.
        image = None
    else:
        image = get_camera_jpeg(GO2RTC_BASE_URL, tent_id, camera_source)
    retrieved_at = datetime.now(timezone.utc) if image is not None else None
    content = make_analysis_zip(json_response.body, json_filename, image, retrieved_at)
    return Response(
        content=content,
        media_type='application/zip',
        headers={
            'Content-Disposition': f'attachment; filename="{json_filename[:-5]}.zip"',
            'Cache-Control': 'no-store',
        },
    )

def get_tent_by_id(tent_id: int):
    from services.secret_vault import open_secret  # Standalone route test extraction.
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, source_url, rtsp_url, shelly_main_user, shelly_main_password, pot_strains_json, pot_positions_json FROM tents WHERE id=%s", (tent_id,))
            row = cur.fetchone()
            if not row:
                return None
            return {"id": row[0], "name": row[1], "source_url": row[2], "rtsp_url": open_secret(row[3]), "shelly_main_user": row[4] or "", "_shelly_main_password": open_secret(row[5]) or "",
                    "pot_strains": _normalise_pot_strains(row[6]), "pot_positions": normalize_pot_positions(row[7])}


def derive_controller_base_url(source_url: str) -> str:
    u = urlsplit(source_url)
    return f"{u.scheme}://{u.netloc}"


def get_latest_payload_for_tent(tent_id: int):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT s.payload, c.config, c.source_url, t.source_url
                FROM tents t
                LEFT JOIN LATERAL (
                    SELECT payload FROM tent_state WHERE tent_id=t.id
                    ORDER BY captured_at DESC LIMIT 1
                ) s ON true
                LEFT JOIN shelly_main_config c ON c.tent_id=t.id
                WHERE t.id=%s
            """, (tent_id,))
            row = cur.fetchone()
            if not row:
                return {}
            # Never reuse a previous controller's persisted switch after the
            # tent source has been explicitly changed.
            config = shelly_history.main_config_for_source(row[0], row[1], row[2], row[3])
            return shelly_history.merge_main_config(row[0], config)


def _get_shelly_direct_state_for_key(payload: dict, tent: dict | None, key: str) -> dict | None:
    ip = str((payload or {}).get(f"settings.shelly.{key}.ip") or "").strip()
    if not ip:
        return None
    gen = int((payload or {}).get(f"settings.shelly.{key}.gen") or 2)
    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    user = ((tent or {}).get("shelly_main_user") or "").strip() if tent else ""
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)
    with httpx.Client(timeout=4.0, follow_redirects=False) as client:
        for a in auth_candidates:
            try:
                if gen >= 2:
                    r = client.get(f"{base}/rpc/Shelly.GetStatus", auth=a)
                    r.raise_for_status()
                    j = r.json() or {}
                    reading = parse_rpc_status(j)
                    if reading is None:
                        return None
                    return {**reading, "ip": base, "gen": gen}
                r = client.get(f"{base}/status", auth=a)
                r.raise_for_status()
                j = r.json() or {}
                relays = j.get("relays") or [{}]
                meters = j.get("meters") or [{}]
                relay_on = (relays[0] or {}).get("ison")
                if not isinstance(relay_on, bool):
                    return None
                return {
                    "isOn": relay_on,
                    "Watt": (meters[0] or {}).get("power"),
                    "Wh": (meters[0] or {}).get("total"),
                    "ip": base,
                    "gen": gen,
                }
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403):
                    continue
                return None
            except Exception:
                return None
    return None


def _extract_main_shelly_conn(tent_id: int):
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    latest = get_latest_payload_for_tent(tent_id) or {}
    ip = str(latest.get("settings.shelly.main.ip") or "").strip()
    gen = int(latest.get("settings.shelly.main.gen") or 2)

    # Fallback: if latest cache does not contain Shelly main config,
    # fetch current controller state once and persist it.
    if not ip:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.get(validate_source_url(tent["source_url"], resolve=True))
                r.raise_for_status()
                fresh = r.json() or {}
                save_state(tent_id, fresh, source_url=tent["source_url"])
                latest = fresh
                ip = str(fresh.get("settings.shelly.main.ip") or "").strip()
                gen = int(fresh.get("settings.shelly.main.gen") or gen or 2)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"failed to fetch current controller state: {e}")

    if not ip:
        raise HTTPException(status_code=400, detail="main shelly ip missing in controller state")

    try:
        base, gen = shelly_history.device_target(latest, "main")
        validate_source_url(base, resolve=True)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid main Shelly target") from None
    user = (tent.get("shelly_main_user") or "").strip()
    pw = _stored_shelly_main_password(tent)
    auth = (user, pw) if user else None
    return base, gen, auth, latest


def get_main_shelly_direct_state(tent_id: int):
    base, gen, auth, latest = _extract_main_shelly_conn(tent_id)
    user = auth[0] if auth else ""
    pw = auth[1] if auth else ""
    auth_candidates = _shelly_auth_candidates(user, pw)
    with httpx.Client(timeout=5.0) as client:
        last_err = None
        for a in auth_candidates:
            try:
                if gen >= 2:
                    r = client.get(f"{base}/rpc/Shelly.GetStatus", auth=a)
                    r.raise_for_status()
                    j = r.json() or {}
                    reading = parse_rpc_status(j)
                    if reading is None:
                        raise ValueError("No valid Shelly Switch/PM1 sample")
                    is_on, watt, wh = reading["isOn"], reading["Watt"], reading["Wh"]
                    metering_only = reading["meteringOnly"]
                else:
                    r = client.get(f"{base}/status", auth=a)
                    r.raise_for_status()
                    j = r.json() or {}
                    relays = j.get("relays") or [{}]
                    meters = j.get("meters") or [{}]
                    metering_only = False
                    is_on = bool((relays[0] or {}).get("ison"))
                    watt = (meters[0] or {}).get("power")
                    wh = (meters[0] or {}).get("total")
                break
            except Exception as e:
                last_err = e
                continue
        else:
            raise last_err if last_err else RuntimeError("main shelly direct read failed")

    try:
        wh_num = float(wh)
    except Exception:
        wh_num = None
    kwh = (wh_num / 1000.0) if wh_num is not None else None

    return {
        "tent_id": tent_id,
        "isOn": is_on,
        "meteringOnly": metering_only,
        "Watt": watt,
        "Wh": wh_num,
        "kWh": kwh,
        "ip": base,
        "gen": gen,
        "cost": latest.get("cur.shelly.main.Cost"),
    }


def _toggle_shelly_direct_for_key(tent_id: int, key: str):
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    latest = get_latest_payload_for_tent(tent_id) or {}
    ip = str((latest or {}).get(f"settings.shelly.{key}.ip") or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail=f"shelly {key} ip missing in controller state")

    gen = int((latest or {}).get(f"settings.shelly.{key}.gen") or 2)
    base = ip if ip.startswith("http://") or ip.startswith("https://") else f"http://{ip}"
    user = (tent.get("shelly_main_user") or "").strip()
    pw = _stored_shelly_main_password(tent)
    auth_candidates = _shelly_auth_candidates(user, pw)

    with httpx.Client(timeout=5.0) as client:
        last_err = None
        for a in auth_candidates:
            try:
                if gen >= 2:
                    r = client.post(f"{base}/rpc/Switch.Toggle", json={"id": 0}, auth=a)
                    r.raise_for_status()
                else:
                    r = client.get(f"{base}/relay/0", params={"turn": "toggle"}, auth=a)
                    r.raise_for_status()
                break
            except Exception as e:
                last_err = e
                continue
        else:
            raise last_err if last_err else RuntimeError(f"{key} shelly toggle failed")

    state = _get_shelly_direct_state_for_key(get_latest_payload_for_tent(tent_id) or {}, tent, key)
    _remember_shelly_action_reading(tent_id, key, state)
    return {"tent_id": tent_id, "device": key, "direct": True, "state": state}


def toggle_main_shelly_direct(tent_id: int):
    base, gen, auth, _latest = _extract_main_shelly_conn(tent_id)
    if _latest.get("cur.shelly.main.meteringOnly") is True:
        raise HTTPException(status_code=400, detail="Main Shelly is metering-only")
    user = auth[0] if auth else ""
    pw = auth[1] if auth else ""
    auth_candidates = _shelly_auth_candidates(user, pw)
    with httpx.Client(timeout=5.0, follow_redirects=False) as client:
        last_err = None
        for a in auth_candidates:
            try:
                if gen >= 2:
                    r = client.post(f"{base}/rpc/Switch.Toggle", json={"id": 0}, auth=a)
                    r.raise_for_status()
                else:
                    r = client.get(f"{base}/relay/0", params={"turn": "toggle"}, auth=a)
                    r.raise_for_status()
                break
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (401, 403):
                    raise
                last_err = e
                continue
        else:
            raise last_err if last_err else RuntimeError("main shelly toggle failed")
    state = get_main_shelly_direct_state(tent_id)
    _remember_shelly_action_reading(tent_id, "main", state)
    return state


def proxy_post_to_tent_action(tent_id: int, path: str):
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    try:
        safe_source_url = validate_source_url(tent["source_url"], resolve=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid controller source URL")
    controller_base = derive_controller_base_url(safe_source_url)
    target_url = f"{controller_base}{path}"

    try:
        with httpx.Client(timeout=6.0, follow_redirects=False) as client:
            resp = client.post(target_url)
            # Re-check before refresh. Do not follow device redirects or
            # echo untrusted device response bodies back to the browser.
            if resp.is_success:
                try:
                    fresh = client.get(validate_source_url(safe_source_url, resolve=True))
                    fresh.raise_for_status()
                    save_state(tent_id, fresh.json(), source_url=tent["source_url"])
                except Exception:
                    print(f"[action-sync] tent #{tent_id} state refresh failed")
            return {"ok": resp.is_success, "tent_id": tent_id,
                    "status_code": resp.status_code}
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Controller action failed") from None


@app.get("/tents/{tent_id}/shelly/main/direct")
def shelly_main_direct_state(tent_id: int):
    try:
        return {"ok": True, "checked_at": datetime.now(timezone.utc).isoformat(), "state": get_main_shelly_direct_state(tent_id)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"main shelly direct read failed: {e}")


@app.get("/tents/{tent_id}/shelly/exhaust/direct")
def shelly_exhaust_direct_state(tent_id: int):
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    latest = get_latest_payload_for_tent(tent_id) or {}
    ip = str((latest or {}).get("settings.shelly.exhaust.ip") or "").strip()
    if not ip:
        raise HTTPException(status_code=400, detail="exhaust shelly ip missing in latest state")

    try:
        st = _get_exhaust_shelly_direct_state_from_payload(latest, tent)
        if not st:
            raise HTTPException(status_code=502, detail="exhaust shelly direct read failed")
        return {"ok": True, "checked_at": datetime.now(timezone.utc).isoformat(), "state": st}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"exhaust shelly direct read failed: {e}")


@app.get("/tents/{tent_id}/shelly/direct-all")
def shelly_direct_all_state(tent_id: int):
    tent = get_tent_by_id(tent_id)
    if not tent:
        raise HTTPException(status_code=404, detail="tent not found")

    latest = get_latest_payload_for_tent(tent_id) or {}
    # Dashboard only: a failed poll may retain the last successful status
    # until its original timestamp expires. The strict cache used for raw
    # measurement projections and the historian are unchanged.
    states = _latest_shelly_cache(tent_id, latest, dashboard_grace=True)
    checked_at = max((st["checked_at"] for st in states.values()), default=None)
    return {"ok": True, "checked_at": checked_at, "states": states,
            "server_time": datetime.now(timezone.utc).isoformat(),
            "main_config": shelly_history.main_config_from_payload(latest) or None}


@app.post("/tents/{tent_id}/actions/shelly/{device}/toggle")
def toggle_shelly_device(tent_id: int, device: str):
    allowed = {"main", "light", "humidifier", "heater", "fan", "exhaust"}
    if device not in allowed:
        raise HTTPException(status_code=400, detail="unsupported shelly device")

    if device == "main":
        try:
            st = toggle_main_shelly_direct(tent_id)
            return {"ok": True, "tent_id": tent_id, "device": "main", "direct": True, "state": st, "response": st}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"main shelly direct toggle failed: {e}")

    # Prefer direct Shelly switching for every configured Shelly device.
    # This avoids waiting for the controller action proxy when the browser toggles
    # Shelly devices from the dashboard. If the device has no Shelly IP in the
    # latest controller state, keep the legacy controller proxy as fallback.
    try:
        direct_result = _toggle_shelly_direct_for_key(tent_id, device)
        direct_state = direct_result.get("state") if isinstance(direct_result, dict) else None
        return {
            "ok": True,
            "tent_id": tent_id,
            "device": device,
            "direct": True,
            "state": direct_state,
            "response": direct_state if direct_state is not None else direct_result,
        }
    except HTTPException as e:
        if e.status_code != 400:
            raise
        # No direct Shelly IP configured for this device in the latest state.
        # Fall back to the controller action endpoint for legacy/controller-only setups.
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"{device} shelly direct toggle failed: {e}")

    result = proxy_post_to_tent_action(tent_id, f"/shelly/{device}/toggle")
    response = result.get("response") if isinstance(result, dict) else None
    response_ok = response.get("ok") if isinstance(response, dict) else None
    state = dict(response) if isinstance(response, dict) else {}
    state.pop("ok", None)

    normalized = {
        **result,
        "ok": bool(result.get("ok")) and response_ok is not False,
        "tent_id": tent_id,
        "device": device,
        "state": state,
        "response": response,
    }
    return normalized


@app.post("/tents/{tent_id}/actions/shelly/reset-energy")
def reset_shelly_energy(tent_id: int):
    return proxy_post_to_tent_action(tent_id, "/api/shelly/reset-energy")


def _pump_number_for_relay(active_count: int, relay_idx: int):
    """Return irrigation pump number for a relay, or None for a normal relay."""
    if active_count == 8 and relay_idx in (6, 7, 8):
        return relay_idx - 5
    if active_count == 6 and relay_idx in (1, 2, 3):
        return relay_idx
    return None


def _is_irrigation_pump_enabled(payload: dict, pump_number: int) -> bool:
    """Read irrigation.pumpX.enabled; missing flags stay enabled for older firmware."""
    raw_enabled = (payload or {}).get(f"irrigation.pump{pump_number}.enabled")
    if raw_enabled is None or raw_enabled == "":
        return True
    if isinstance(raw_enabled, str):
        return raw_enabled.strip().lower() not in ("0", "false", "off", "no", "disabled")
    return bool(raw_enabled)


@app.post("/tents/{tent_id}/actions/relay/{relay_idx}/toggle")
def toggle_relay(tent_id: int, relay_idx: int):
    latest_payload = get_latest_payload_for_tent(tent_id) or {}
    active_count = int(latest_payload.get("settings.active_relay_count") or 0)

    max_relay = active_count if active_count in (6, 8) else 5
    if relay_idx < 1 or relay_idx > max_relay:
        raise HTTPException(status_code=400, detail=f"relay index must be 1..{max_relay}")

    pump_number = _pump_number_for_relay(active_count, relay_idx)
    if pump_number is not None:
        if not _is_irrigation_pump_enabled(latest_payload, pump_number):
            raise HTTPException(status_code=409, detail=f"pump {pump_number} is disabled")
        raise HTTPException(
            status_code=400,
            detail=f"relay {relay_idx} is irrigation pump {pump_number}; use the timed pump action",
        )

    result = proxy_post_to_tent_action(tent_id, f"/relay/{relay_idx}/toggle")
    result["relay"] = relay_idx
    return result


@app.post("/tents/{tent_id}/actions/startWatering")
def start_watering(tent_id: int, payload: ManualIrrigationPayload):
    return _irrigation_call('start', tent_id, payload.command_id)


@app.post("/tents/{tent_id}/actions/pump/{pump_idx}/trigger10s")
def trigger_pump_10s(tent_id: int, pump_idx: int):
    latest_payload = get_latest_payload_for_tent(tent_id) or {}
    active_count = int(latest_payload.get("settings.active_relay_count") or 0)
    pump_number = _pump_number_for_relay(active_count, pump_idx)
    if pump_number is None:
        if active_count == 8:
            detail = "pump relay index must be 6, 7 or 8 for an 8-relay controller"
        elif active_count == 6:
            detail = "pump relay index must be 1, 2 or 3 for an ESP32-S3-Relay-6Ch controller"
        else:
            detail = "pump trigger is not available for this relay layout"
        raise HTTPException(status_code=400, detail=detail)

    if not _is_irrigation_pump_enabled(latest_payload, pump_number):
        raise HTTPException(status_code=409, detail=f"pump {pump_number} is disabled")

    return proxy_post_to_tent_action(tent_id, f"/pump/{pump_idx}/triggerPump10s")


@app.post("/tents/{tent_id}/actions/pingTank")
def ping_tank(tent_id: int):
    latest_payload = get_latest_payload_for_tent(tent_id) or {}
    active_count = int(latest_payload.get("settings.active_relay_count") or 0)
    if active_count != 8:
        raise HTTPException(status_code=400, detail="pingTank only available for 8x relay tents")
    return proxy_post_to_tent_action(tent_id, "/pingTank")


@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if request.query_params.get("embed") != "1":
        return RedirectResponse(url="/app?page=setup", status_code=302)
    return """
    <html>
      <head>
        <title>GrowTent Setup</title>
        <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
        __FAVICON_LINKS__
        <style>
          :root {
            --bg:#0f172a;
            --text:#e2e8f0;
            --card:#1e293b;
            --muted:#94a3b8;
            --grid:rgba(148,163,184,.15);
            --link:#93c5fd;
          }
          :root[data-theme='light'] {
            --bg:#eef2f5;
            --text:#0f172a;
            --card:#f8fafc;
            --muted:#475569;
            --grid:rgba(51,65,85,.18);
            --link:#1d4ed8;
          }
          body { font-family: Arial, sans-serif; margin: 0; background:var(--bg); color:var(--text); }
          .layout { display:flex; min-height:100vh; }
          .sidebar { width:220px; background:var(--card); border-right:1px solid var(--grid); padding:16px; box-sizing:border-box; display:flex; flex-direction:column; }
          .content { flex:1; padding:1.2rem; }
          body.embed .layout { display:block; min-height:auto; }
          body.embed .sidebar { display:none; }
          body.embed .content { padding:.8rem; }
          .navlink { display:block; padding:8px 10px; margin-bottom:8px; border-radius:8px; color:var(--text); text-decoration:none; }
          .navlink.active { background:rgba(59,130,246,.2); }
          .card { background:var(--card); border-radius:11px; padding:12px 14px; border:1px solid var(--grid); box-shadow:0 3px 12px rgba(2,6,23,.09); min-width:0; }
          .setup-content { display:flex; flex-direction:column; gap:11px; max-width:1720px; margin:0 auto; }
          .setup-overview-columns { display:grid; grid-template-columns:minmax(255px,.92fr) minmax(300px,1.13fr) minmax(300px,1.12fr); gap:12px; align-items:start; }
          .setup-column { display:flex; flex-direction:column; gap:12px; min-width:0; }
          .setup-column .setup-group { min-width:0; }
          .setup-column .setup-group-grid { display:flex; flex-direction:column; gap:9px; }
          .setup-column .setup-group-grid > *, .setup-column .setup-side-stack { width:100%; min-width:0; }
          .setup-column .setup-side-stack { display:flex; flex-direction:column; gap:9px; }
          .setup-column .card { box-sizing:border-box; }
          #pushoverCard input:not([type='checkbox']) { max-width:100%; }
          #backupCard input[type='file'] { max-width:100%; min-width:0; }
          @media (max-width:980px) {
            .setup-overview-columns { grid-template-columns:repeat(2,minmax(0,1fr)); }
            .setup-overview-columns > .setup-column:last-child { grid-column:1/-1; }
            .setup-column:last-child .setup-status-grid { display:grid; grid-template-columns:minmax(0,1.25fr) minmax(0,1fr); align-items:start; }
          }
          @media (max-width:700px) {
            .setup-overview-columns { grid-template-columns:minmax(0,1fr); }
            .setup-overview-columns > .setup-column:last-child { grid-column:auto; }
            .setup-column:last-child .setup-status-grid { display:flex; flex-direction:column; }
          }
          .setup-header { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:9px 16px; }
          .setup-header h1 { margin:0; font-size:1.5rem; }
          .setup-jump-links { display:flex; flex-wrap:wrap; gap:6px; }
          .setup-jump-links a { display:inline-flex; align-items:center; padding:6px 10px; font-size:.82rem; text-decoration:none; border:1px solid var(--grid); border-radius:9px; color:var(--text); background:var(--card); }
          .setup-jump-links a:hover, .setup-jump-links a:focus-visible { border-color:var(--link); }
          .setup-group { min-width:0; scroll-margin-top:20px; }
          .section-title { margin:0 0 7px 0; font-size:.85rem; letter-spacing:.035em; font-weight:700; text-transform:uppercase; color:var(--muted); }
          .setup-group-grid { display:grid; align-items:start; gap:10px; min-width:0; }
          .setup-display-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
          .setup-access-grid { grid-template-columns:minmax(290px,.9fr) minmax(350px,1.45fr); }
          .setup-status-grid { grid-template-columns:minmax(340px,1.45fr) minmax(260px,1fr); }
          .setup-side-stack { display:grid; gap:10px; min-width:0; }
          .setup-group .card { max-width:none !important; margin:0 !important; overflow-wrap:anywhere; }
          .setup-group .card > div:first-child:has(> strong) { margin-bottom:7px !important; }
          .setup-group .card input:not([type='checkbox']):not([type='file']), .setup-group .card select { max-width:100%; box-sizing:border-box; }
          .setup-group .card input[type='checkbox'] { flex:0 0 auto; }
          .chart-range-field { display:grid; grid-template-columns:minmax(0,1fr) minmax(86px,110px); align-items:center; gap:8px; margin:6px 0; min-width:0; }
          .chart-range-field input { box-sizing:border-box; width:100%; padding:6px 8px; border:1px solid var(--grid); border-radius:7px; background:var(--bg); color:var(--text); }
          #chartRangesHint, #growlightPowerAlertHint, #backendWriteHint { color:var(--muted); font-size:.8rem; line-height:1.35; }
          #chartRangesHint { margin:8px 0; }
          .setup-content button { padding:6px 10px; border-radius:8px; font-size:.82rem; }
          #appearanceCard { display:grid; grid-template-columns:minmax(110px,155px) minmax(0,1fr); align-items:center; gap:7px 12px; }
          #appearanceCard > div:first-child, #appearanceCard > div:has(> #saveBtn), #appearanceCard > #msg { grid-column:1/-1; }
          #appearanceCard select { margin:0 !important; width:min(100%,185px); min-width:100px; }
          #appearanceCard #labelTheme, #appearanceCard #labelLanguage, #appearanceCard #labelTempUnit { margin:0 !important; }
          #appearanceCard #saveBtn { margin-top:4px; }
          #pushoverCard input:not([type='checkbox']) { width:min(100%,320px) !important; margin-bottom:7px !important; }
          .setup-tent-list { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,310px),1fr)); gap:10px; }
          .setup-tent-item { border:1px solid var(--grid); border-radius:9px; padding:10px; min-width:0; background:rgba(148,163,184,.045); }
          .setup-tent-heading { display:flex; align-items:center; gap:8px; margin-bottom:6px; font-size:.94rem; }
          .setup-tent-id { font-size:.72rem; font-weight:700; padding:3px 6px; border-radius:6px; color:var(--muted); background:rgba(148,163,184,.13); }
          .setup-tent-source { font-size:.8rem; line-height:1.35; color:var(--muted); overflow-wrap:anywhere; }
          .setup-tent-actions { display:flex; flex-wrap:wrap; gap:6px; margin-top:9px; }
          .setup-tent-actions button { margin:0 !important; }
          .setup-tent-details { margin-top:8px; border-top:1px solid var(--grid); padding-top:8px; font-size:.79rem; }
          .setup-tent-details > summary, #tentEditor > summary { cursor:pointer; color:var(--link); font-weight:700; }
          .setup-tent-details > div { margin:4px 0; overflow-wrap:anywhere; }
          #tentEditor { margin-top:11px; padding:12px; border:1px solid var(--grid); border-radius:10px; background:rgba(148,163,184,.045); }
          #tentEditor > summary { font-size:.94rem; }
          #tentEditor[open] > summary { margin-bottom:10px; }
          .tent-basic-fields { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; }
          .tent-basic-fields input, .tent-security-fields input { margin:0 !important; width:100% !important; min-width:0 !important; }
          .tent-form-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; margin-top:10px; }
          .tent-config-panel { min-width:0; border:1px solid var(--grid); border-radius:9px; padding:10px; }
          .tent-config-panel-title { display:block; margin:0 0 8px !important; font-size:.85rem; font-weight:700; }
          .tent-config-panel .muted { font-size:.77rem; }
          .tent-security-fields { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:7px; }
          .tent-pot-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:7px; }
          .tent-pot-grid input, .tent-pot-grid select { width:100%; min-width:0 !important; margin:0 !important; }
          .tent-editor-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:10px; }
          #addTentBtn { margin-top:0 !important; }
          #cancelTentBtn { background:transparent; color:var(--text); border:1px solid var(--grid); box-shadow:none; }
          #cancelTentBtn:hover, #cancelTentBtn:focus-visible { border-color:var(--link); }
          @media (max-width:1040px) {
            .setup-access-grid { grid-template-columns:minmax(0,1fr) minmax(0,1.2fr); }
            .setup-status-grid { grid-template-columns:minmax(0,1fr) minmax(0,1fr); }
          }
          @media (max-width:750px) {
            body.embed .content { padding:10px; }
            .setup-display-grid, .setup-access-grid, .setup-status-grid, .tent-form-grid { grid-template-columns:minmax(0,1fr); }
            .setup-header { align-items:flex-start; }
            .setup-jump-links { gap:5px; }
            .setup-jump-links a { padding:5px 7px; font-size:.77rem; }
          }
          @media (max-width:460px) {
            .card { padding:10px; }
            .tent-basic-fields, .tent-security-fields, .tent-pot-grid { grid-template-columns:minmax(0,1fr); }
            .chart-range-field { grid-template-columns:minmax(0,1fr) 88px; }
            #appearanceCard #labelTheme, #appearanceCard #labelLanguage, #appearanceCard #labelTempUnit { min-width:115px; }
          }
          .admin-overview { border:1px solid var(--grid); border-radius:10px; padding:9px 10px; background:rgba(34,197,94,.06); }
          .admin-overview-title { font-weight:700; margin-bottom:5px; }
          .admin-overview-row { display:flex; justify-content:space-between; gap:10px; padding:2px 0; }
          .admin-account { border:1px solid var(--grid); border-radius:10px; padding:10px; margin-bottom:10px; background:rgba(148,163,184,.055); }
          .admin-account-head { display:flex; justify-content:space-between; gap:10px; align-items:center; margin-bottom:8px; flex-wrap:wrap; }
          .admin-account-title { font-weight:700; font-size:1rem; }
          .admin-status { font-size:.82rem; color:var(--muted); }
          .admin-fields { display:grid; grid-template-columns:minmax(150px,1fr) minmax(150px,1fr); gap:8px; align-items:end; }
          .admin-field-label { display:block; font-size:.78rem; color:var(--muted); margin-bottom:3px; }
          .admin-account input[type="text"], .admin-account input[type="password"] { box-sizing:border-box; width:100%; padding:7px 9px; border-radius:8px; }
          .admin-actions { display:flex; gap:6px; flex-wrap:wrap; margin-top:8px; }
          .admin-2fa-panel:empty { display:none; }
          .admin-2fa-panel { margin-top:10px; padding-top:10px; border-top:1px solid var(--grid); }
          @media (max-width: 560px) { .admin-fields { grid-template-columns:1fr; } }
          .input-missing { border:1px solid #ef4444 !important; box-shadow:0 0 0 2px rgba(239,68,68,.18); }
          select, button { padding:8px 10px; border-radius:10px; }
          button {
            border:1px solid var(--grid);
            background:linear-gradient(180deg, rgba(59,130,246,.28), rgba(37,99,235,.22));
            color:var(--text);
            font-weight:700;
            cursor:pointer;
            transition:transform .08s ease, box-shadow .15s ease, filter .15s ease;
            box-shadow:0 2px 10px rgba(2,6,23,.22);
          }
          button:hover { filter:brightness(1.06); box-shadow:0 4px 14px rgba(2,6,23,.28); }
          button:active { transform:translateY(1px) scale(.99); }
          a { color:var(--link); }
        </style>
      </head>
      <body class=\"embed\">
        <div class=\"layout\">
          <aside class=\"sidebar\">
            <div id=\"setupNavTitle\" style=\"font-size:.8rem; color:#94a3b8; margin-bottom:10px;\">Navigation</div>
            <div id=\"tentNavSetup\"></div>
            <a class=\"navlink active\" href=\"/app?page=setup\" id=\"setupNavSetup\">Setup</a>
            <a class=\"navlink\" href=\"/app?page=changelog\" id=\"setupNavChangelog\">About</a>
            <!-- sidebar image removed -->
          </aside>
          <main class=\"content setup-content\">
            <div class=\"setup-header\">
              <h1 id=\"setupTitle\">Setup</h1>
              <nav class=\"setup-jump-links\" aria-label=\"Setup sections\">
                <a id=\"jumpAppearance\" href=\"#setupGroupDisplay\">Appearance</a>
                <a id=\"jumpAccess\" href=\"#setupGroupAccess\">Access</a>
                <a id=\"jumpStatus\" href=\"#setupGroupStatus\">Alerts</a>
                <a id=\"jumpBackup\" href=\"#setupGroupBackup\">Backup</a>
                <a id=\"jumpDevices\" href=\"#setupGroupDevices\">Tents</a>
              </nav>
            </div>
            <div class=\"setup-overview-columns\">
              <div class=\"setup-column\">
            <section id=\"setupGroupDisplay\" class=\"setup-group\">
              <div id=\"rubricAppearance\" class=\"section-title\">Appearance</div>
              <div class=\"setup-group-grid setup-display-grid\">
            <div class=\"card\" id=\"appearanceCard\" style=\"margin-bottom:12px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"appearanceTitle\">Appearance</strong></div>

              <div id=\"labelTheme\" style=\"margin-bottom:8px;\">Theme</div>
              <select id=\"themeSelect\" style=\"margin-bottom:10px;\">
                <option value=\"dark\">Dark</option>
                <option value=\"light\">Light</option>
              </select>

              <div id=\"labelLanguage\" style=\"margin-bottom:8px;\">Language</div>
              <select id=\"langSelect\" style=\"margin-bottom:10px;\">
                <option value=\"en\">English</option>
                <option value=\"de\">Deutsch</option>
              </select>

              <div id=\"labelTempUnit\" style=\"margin-bottom:8px;\">Temperature Unit</div>
              <select id=\"tempUnitSelect\" style=\"margin-bottom:10px;\">
                <option value=\"C\">°C</option>
                <option value=\"F\">°F</option>
              </select>

              <!-- history range moved to dashboard -->
              <!-- removed from setup -->

              <div>
                <button id=\"saveBtn\">Save</button>
              </div>
              <div id=\"msg\" style=\"margin-top:10px;\"></div>
            </div>


            <form class=\"card\" id=\"chartRangesCard\">
              <strong id=\"chartRangesTitle\">Charts</strong>
              <div class=\"chart-range-field\"><label id=\"chartTemperatureLabel\" for=\"chartTemperatureRange\">Temperature: target ± (°C)</label><input id=\"chartTemperatureRange\" type=\"number\" min=\"0\" max=\"50\" step=\"0.1\" required></div>
              <div class=\"chart-range-field\"><label id=\"chartHumidityLabel\" for=\"chartHumidityRange\">Humidity: minimum width (percentage points)</label><input id=\"chartHumidityRange\" type=\"number\" min=\"0\" max=\"100\" step=\"0.1\" required></div>
              <div class=\"chart-range-field\"><label id=\"chartVpdLabel\" for=\"chartVpdRange\">VPD: minimum width (kPa)</label><input id=\"chartVpdRange\" type=\"number\" min=\"0\" max=\"10\" step=\"0.01\" required></div>
              <p id=\"chartRangesHint\">0 = automatic. Larger excursions stay visible. Applies to all tents in this browser on the next chart refresh; measurements and control are unchanged. Temperature spans convert automatically for °F.</p>
              <button id=\"saveChartRangesBtn\" type=\"submit\">Save</button>
              <div id=\"chartRangesMsg\" role=\"status\" style=\"margin-top:8px;\"></div>
            </form>

              </div>
            </section>
            <section id=\"setupGroupBackup\" class=\"setup-group\">
              <div id=\"rubricBackup\" class=\"section-title\">Backup</div>
            <!-- Legacy global 2FA/recovery UI removed in v0.323; 2FA is managed per administrator. -->
            <div class=\"card\" id=\"backupCard\" style=\"margin-bottom:12px; max-width:540px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"backupTitle\">Backup</strong></div>
              <div style=\"display:flex; gap:8px; flex-wrap:wrap; align-items:center;\">
                <button type=\"button\" id=\"exportBackupBtn\">Export backup</button>
                <input type=\"file\" id=\"importBackupFile\" accept=\"application/json\" />
                <button type=\"button\" id=\"importBackupBtn\">Import backup</button>
              </div>
              <div id=\"backupMsg\" style=\"margin-top:8px;\"></div>
            </div>

            </section>
              </div>
              <div class=\"setup-column\">
            <section id=\"setupGroupAccess\" class=\"setup-group\">
              <div id=\"rubricAccess\" class=\"section-title\">Access</div>
              <div class=\"setup-group-grid setup-access-grid\">
                <div class=\"setup-side-stack\">
            <div class=\"card\" id=\"accessCard\" style=\"margin-bottom:12px; max-width:540px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"accessTitle\">Access</strong></div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:10px;\">
                <input type=\"checkbox\" id=\"authEnabled\" checked disabled style=\"display:none;\" />
                <span id=\"authEnabledLabel\">Login always required</span>
              </label>
              <div id=\"accessAdminHint\" class=\"muted\" style=\"margin-bottom:10px;\">Administrator usernames, passwords and 2FA are managed per account below.</div>
              <button type=\"button\" id=\"saveAuthBtn\">Save</button>
              <div id=\"authMsg\" style=\"margin-top:10px;\"></div>
              <!-- Hidden legacy compatibility fields: kept only so older save paths and rollback mirrors remain safe. -->
              <form id=\"authForm\" autocomplete=\"off\" style=\"display:none;\">
                <input id=\"authUsername\" name=\"admin-username\" autocomplete=\"username\" />
                <input id=\"authPassword\" name=\"new-admin-password\" autocomplete=\"new-password\" type=\"password\" />
                <input id=\"authPasswordConfirm\" name=\"new-admin-password-confirm\" autocomplete=\"new-password\" type=\"password\" />
                <input type=\"checkbox\" id=\"auth2faEnabled\" />
                <input type=\"checkbox\" id=\"regenRecoveryCodes\" />
                <div id=\"auth2faInfo\"></div>
              </form>
            </div>

            <div class=\"card\" id=\"guestUsersCard\" style=\"margin-bottom:12px; max-width:760px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"guestUsersTitle\">Guest users</strong></div>
              <div id=\"guestUsersList\" style=\"font-size:.92rem; margin-bottom:10px;\"></div>
              <div style=\"display:flex; gap:6px; flex-wrap:wrap;\">
                <input id=\"guestNewUsername\" placeholder=\"guest-username\" style=\"padding:8px 10px; border-radius:8px; width:180px;\" />
                <input id=\"guestNewPassword\" type=\"password\" placeholder=\"password\" style=\"padding:8px 10px; border-radius:8px; width:180px;\" />
                <input id=\"guestNewExpiresAt\" type=\"datetime-local\" style=\"padding:8px 10px; border-radius:8px; width:220px;\" />
                <button type=\"button\" id=\"addGuestUserBtn\">Add guest</button>
              </div>
              <div id=\"guestUsersMsg\" style=\"margin-top:8px;\"></div>
            </div>

                </div>
            <div class=\"card\" id=\"adminsCard\" style=\"margin-bottom:12px; max-width:760px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"adminsTitle\">Administrators</strong></div>
              <div id=\"adminsHint\" class=\"muted\" style=\"margin-bottom:10px;\">Each administrator has an independent password and independent optional 2FA.</div>
              <div id=\"adminsOverview\" class=\"admin-overview\" style=\"margin-bottom:10px;\"></div>
              <div id=\"adminsList\" style=\"font-size:.92rem; margin-bottom:10px;\"></div>
              <div style=\"border-top:1px solid var(--grid); padding-top:10px;\">
                <div id=\"adminAddTitle\" style=\"font-weight:700; margin-bottom:7px;\">Add administrator</div>
                <div style=\"display:flex; gap:6px; flex-wrap:wrap; align-items:center;\">
                  <input id=\"adminNewUsername\" placeholder=\"admin username\" style=\"padding:8px 10px; border-radius:8px; width:180px;\" />
                  <input id=\"adminNewPassword\" type=\"password\" placeholder=\"password\" style=\"padding:8px 10px; border-radius:8px; width:180px;\" />
                  <button type=\"button\" id=\"addAdminUserBtn\">Add administrator</button>
                </div>
              </div>
              <div id=\"adminsMsg\" style=\"margin-top:8px;\"></div>
            </div>

              </div>
            </section>
              </div>
              <div class=\"setup-column\">
            <section id=\"setupGroupStatus\" class=\"setup-group\">
              <div id=\"rubricStatus\" class=\"section-title\">Status notifications</div>
              <div class=\"setup-group-grid setup-status-grid\">
            <div class=\"card\" id=\"pushoverCard\" style=\"margin-bottom:12px; max-width:540px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"pushoverTitle\">Pushover status notifications</strong></div>
              <div id=\"pushoverAppTokenLabel\" style=\"margin-bottom:6px;\">Pushover app token</div>
              <input id=\"pushoverAppToken\" placeholder=\"aPpToKen\" style=\"padding:8px 10px; border-radius:8px; width:300px; margin-bottom:10px;\" />
              <div id=\"pushoverUserKeyLabel\" style=\"margin-bottom:6px;\">Pushover user key</div>
              <input id=\"pushoverUserKey\" placeholder=\"uSeRkEy\" style=\"padding:8px 10px; border-radius:8px; width:300px; margin-bottom:10px;\" />
              <div id=\"pushoverDeviceLabel\" style=\"margin-bottom:6px;\">Pushover device (optional)</div>
              <input id=\"pushoverDevice\" placeholder=\"e.g. iphone\" style=\"padding:8px 10px; border-radius:8px; width:220px; margin-bottom:10px;\" />
              <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:6px;\">
                <input type=\"checkbox\" id=\"soilMoistureAlertEnabled\" checked />
                <span id=\"soilMoistureAlertEnabledLabel\">Low soil moisture warning (&lt;25%)</span>
              </label>
              <div id=\"soilMoistureAlertHint\" class=\"muted\" style=\"margin-bottom:10px;\">At most once per pot and day; disabled during drying.</div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:6px;\">
                <input type=\"checkbox\" id=\"temperatureAlertEnabled\" />
                <span id=\"temperatureAlertEnabledLabel\">High temperature warning</span>
              </label>
              <div id=\"temperatureAlertThresholdLabel\" style=\"margin-bottom:6px;\">Temperature threshold</div>
              <input id=\"temperatureAlertThreshold\" type=\"number\" min=\"0\" max=\"80\" step=\"0.1\" value=\"30.0\" style=\"padding:8px 10px; border-radius:8px; width:120px; margin-bottom:6px;\" />
              <div id=\"temperatureAlertHint\" class=\"muted\" style=\"margin-bottom:10px;\">Monitors BME280 and DS18B20 in all tents; one alert per over-threshold episode.</div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:6px;\">
                <input type=\"checkbox\" id=\"floodAlertEnabled\" />
                <span id=\"floodAlertEnabledLabel\">Flood water warning</span>
              </label>
              <div id=\"floodAlertHint\" class=\"muted\" style=\"margin-bottom:10px;\">One alert per continuous Flood alarm episode; rearms after the sensor reports dry again.</div>
              <div style=\"display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px;\">
                <button type=\"button\" id=\"savePushoverBtn\">Save Pushover</button>
              </div>
              <div id=\"pushoverMsg\" style=\"margin-top:8px;\"></div>
              <div class=\"muted\">Status messages for online/offline transitions and optional soil moisture, temperature and Flood warnings.</div>
            </div>

            <div class=\"card\" id=\"airSensorCard\" style=\"margin-bottom:12px; max-width:540px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"airSensorTitle\">Luftdatensensor</strong></div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:10px;\">
                <input type=\"checkbox\" id=\"airSensorEnabled\" />
                <span id=\"airSensorEnabledLabel\">Luftdatensensor aktivieren</span>
              </label>
              <div id=\"airSensorHostLabel\" style=\"margin-bottom:6px;\">Sensor Host/IP</div>
              <input id=\"airSensorHost\" placeholder=\"192.168.178.50\" style=\"padding:8px 10px; border-radius:8px; width:260px; margin-bottom:10px;\" />
              <div style=\"display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px;\">
                <button type=\"button\" id=\"saveAirSensorBtn\">Luftdatensensor speichern</button>
              </div>
              <div id=\"airSensorMsg\" style=\"margin-top:8px;\"></div>
            </div>

              </div>
            </section>
              </div>
            </div>
            <section id=\"setupGroupDevices\" class=\"setup-group\">
              <div id=\"rubricDevices\" class=\"section-title\">Devices & Tents</div>
            <div class=\"card\" id=\"setupTentsCard\" style=\"margin-bottom:12px; max-width:900px;\">
              <div style=\"margin-bottom:8px;\"><strong id=\"tentsTitle\">Tents</strong></div>
              <div id=\"tentList\" class=\"setup-tent-list\" style=\"margin-bottom:10px; font-size:.92rem;\"></div>
              <details id=\"tentEditor\">
                <summary id=\"tentEditorTitle\">Add or edit tent</summary>
                <div class=\"tent-basic-fields\">
              <input id=\"tentName\" placeholder=\"Tent name (e.g. Tent 2)\" style=\"padding:8px 10px; border-radius:8px; width:220px;\" />
              <input id=\"tentUrl\" placeholder=\"Source URL (http://.../api/state)\" style=\"padding:8px 10px; border-radius:8px; width:min(520px, 90%); margin-left:6px;\" />
              <input id=\"tentRtsp\" placeholder=\"RTSP URL (rtsp://...)\" style=\"padding:8px 10px; border-radius:8px; width:min(520px, 90%); margin-left:6px; margin-top:6px;\" />
              <input id=\"tentMainUser\" placeholder=\"Shelly Main User (optional)\" style=\"padding:8px 10px; border-radius:8px; width:220px; margin-left:6px; margin-top:6px;\" />
              <input id=\"tentMainPass\" type=\"password\" placeholder=\"Shelly Main Password (optional)\" style=\"padding:8px 10px; border-radius:8px; width:260px; margin-left:6px; margin-top:6px;\" />
                </div>
                <div class=\"tent-form-grid\">
                  <div class=\"tent-config-panel\">
              <label style=\"display:flex; align-items:center; gap:8px; margin-top:7px;\">
                <input type=\"checkbox\" id=\"tentHeapAlertEnabled\" checked />
                <span id=\"tentHeapAlertEnabledLabel\">Enable ESP heap notifications</span>
              </label>
              <div id=\"tentHeapAlertHint\" class=\"muted\" style=\"margin-top:6px;\">Controls heap warning and recovery notifications only. Heap monitoring remains active.</div>
              <div id=\"growlightPowerAlertConfigLabel\" class=\"tent-config-panel-title\" style=\"margin-top:12px; opacity:.95; font-weight:700;\">Growlight power warning</div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-top:7px;\">
                <input type=\"checkbox\" id=\"tentGrowlightPowerAlertEnabled\" />
                <span id=\"tentGrowlightPowerAlertEnabledLabel\">Enable Growlight power-drop warning</span>
              </label>
              <div style=\"display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-top:7px;\">
                <span id=\"tentGrowlightPowerDropLabel\">Warn when power drops by more than</span>
                <input id=\"tentGrowlightPowerDropW\" type=\"number\" min=\"1\" max=\"1000\" step=\"1\" value=\"20\" style=\"padding:8px 10px; border-radius:8px; width:110px;\" />
                <span>W</span>
              </div>
              <div id=\"growlightPowerAlertHint\" class=\"muted\" style=\"margin-top:6px;\">Compares consecutive backend polls while the Growlight remains ON. Normal switch-off does not trigger a warning. One alert per drop episode; it rearms after power recovers or the light turns off. Uses the existing Pushover configuration.</div>
                  </div>
                  <div class=\"tent-config-panel\">
              <div id=\"backendWriteConfigLabel\" class=\"tent-config-panel-title\" style=\"margin-top:12px; opacity:.95; font-weight:700;\">Backend Write API</div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-top:7px;\">
                <input type=\"checkbox\" id=\"tentBackendWriteEnabled\" />
                <span id=\"tentBackendWriteEnabledLabel\">Enable authenticated controller writes</span>
              </label>
              <div class=\"tent-security-fields\" style=\"margin-top:7px;\">
                <input id=\"tentBackendControllerUrl\" placeholder=\"Controller URL/IP (http://192.168.178.58:8080)\" style=\"padding:8px 10px; border-radius:8px; width:min(430px, 90%);\" />
                <input id=\"tentBackendHmacSecret\" type=\"password\" autocomplete=\"new-password\" placeholder=\"64-char lowercase HMAC secret\" style=\"padding:8px 10px; border-radius:8px; width:min(430px, 90%);\" />
              </div>
              <label style=\"display:flex; align-items:center; gap:8px; margin-top:7px;\">
                <input type=\"checkbox\" id=\"tentBackendHmacSecretClear\" />
                <span id=\"tentBackendHmacSecretClearLabel\">Remove stored HMAC secret</span>
              </label>
              <div id=\"backendWriteHint\" class=\"muted\" style=\"margin-top:6px;\">The GrowTent firmware must allow the TCP source IP it actually sees (with Docker NAT this is commonly the LAN IP of the Docker host). HTTP/8080 is authenticated with HMAC but is not encrypted.</div>
                  </div>
                  <div class=\"tent-config-panel\">
              <div id=\"potStrainsLabel\" class=\"tent-config-panel-title\" style=\"margin-top:10px; opacity:.9; font-weight:700;\">Pot strains</div>
              <div class=\"tent-pot-grid\" style=\"margin-top:6px;\">
                <select id=\"tentPot1Strain\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\"><option value=\"\">Pot 1 strain</option></select>
                <select id=\"tentPot2Strain\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\"><option value=\"\">Pot 2 strain</option></select>
                <select id=\"tentPot3Strain\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\"><option value=\"\">Pot 3 strain</option></select>
              </div>
                  </div>
                  <div class=\"tent-config-panel\">
              <div id=\"soilSensorsSetupLabel\" class=\"tent-config-panel-title\" style=\"margin-top:10px; opacity:.9; font-weight:700;\">Soil sensor IPs</div>
              <div class=\"tent-pot-grid\" style=\"margin-top:6px;\">
                <input id=\"tentSoilSensor1\" placeholder=\"Soil sensor 1 IP\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\" />
                <input id=\"tentSoilSensor2\" placeholder=\"Soil sensor 2 IP\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\" />
                <input id=\"tentSoilSensor3\" placeholder=\"Soil sensor 3 IP\" style=\"padding:8px 10px; border-radius:8px; min-width:180px;\" />
              </div>
                </div>
                </div>
              <div class=\"tent-editor-actions\">
                <button type=\"button\" id=\"addTentBtn\">Add tent</button>
                <button type=\"button\" id=\"cancelTentBtn\">Cancel</button>
              </div>
              <div id=\"tentMsg\" style=\"margin-top:10px;\"></div>
              </details>
            </div>

            </section>
            <div id=\"vpdAutoModal\" style=\"display:none;position:fixed;inset:0;background:rgba(2,6,23,.7);z-index:1100;align-items:center;justify-content:center;padding:16px;box-sizing:border-box;\">
              <div class=\"card\" role=\"dialog\" aria-modal=\"true\" aria-labelledby=\"vpdAutoTitle\" style=\"width:min(660px,100%);max-height:90vh;overflow:auto;\">
                <div style=\"display:flex;justify-content:space-between;align-items:center;gap:8px;\">
                  <strong id=\"vpdAutoTitle\">VPD-Automatik</strong>
                  <button id=\"vpdAutoCloseBtn\" type=\"button\" aria-label=\"Close\">✕</button>
                </div>
                <div id=\"vpdAutoTentLabel\" class=\"muted\" style=\"margin:8px 0;\"></div>
                <label style=\"display:flex;align-items:center;gap:8px;margin-bottom:8px;\"><input type=\"checkbox\" id=\"vpdAutoEnabled\"/><span id=\"vpdAutoEnabledLabel\">Automatisch nach Growphase und Woche</span></label>
                <div id=\"vpdAutoHint\" class=\"muted\" style=\"margin:8px 0 14px;\"></div>
                <div style=\"display:grid;gap:14px;\">
                  <div><strong id=\"vpdAutoVegTitle\">Vegetativ (kPa)</strong><div id=\"vpdAutoVegetative\" style=\"display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;\"></div><div style=\"display:flex;gap:6px;margin-top:6px;\"><button type=\"button\" data-vpd-add=\"vegetative\">+ Woche</button><button type=\"button\" data-vpd-remove=\"vegetative\">− Woche</button></div></div>
                  <div><strong id=\"vpdAutoFlowerTitle\">Blüte (kPa)</strong><div id=\"vpdAutoFlowering\" style=\"display:flex;flex-wrap:wrap;gap:8px;margin-top:8px;\"></div><div style=\"display:flex;gap:6px;margin-top:6px;\"><button type=\"button\" data-vpd-add=\"flowering\">+ Woche</button><button type=\"button\" data-vpd-remove=\"flowering\">− Woche</button></div></div>
                  <div><label for=\"vpdAutoDrying\"><strong id=\"vpdAutoDryTitle\">Trocknung · Soll-VPD in kPa</strong></label><div style=\"margin-top:8px;\"><input id=\"vpdAutoDrying\" type=\"number\" min=\"0.50\" max=\"3.50\" step=\"0.01\" value=\"0.90\" required style=\"padding:6px;width:90px;max-width:100%;\" /></div></div>
                </div>
                <div id=\"vpdAutoLast\" class=\"muted\" style=\"margin:12px 0;\"></div>
                <div style=\"display:flex;flex-wrap:wrap;gap:8px;\"><button type=\"button\" id=\"vpdAutoSaveBtn\">Speichern</button><button type=\"button\" id=\"vpdAutoCancelBtn\">Abbrechen</button></div>
                <div id=\"vpdAutoMsg\" role=\"status\" style=\"margin-top:10px;\"></div>
              </div>
            </div>

            <div id=\"irPlanModal\" style=\"display:none; position:fixed; inset:0; background:rgba(2,6,23,.65); z-index:1000; align-items:center; justify-content:center; padding:16px;\">
              <div class=\"card\" style=\"max-width:520px; width:100%;\">
                <div style=\"display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;\">
                  <strong id=\"irPlanTitle\">Bewässerungsplan</strong>
                  <button type=\"button\" id=\"irPlanCloseBtn\">✕</button>
                </div>
                <div id=\"irPlanTentLabel\" class=\"small\" style=\"margin-bottom:10px;\">-</div>
                <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:10px;\">
                  <input type=\"checkbox\" id=\"irPlanEnabled\" />
                  <span id=\"irPlanEnabledLabel\">Aktiv</span>
                </label>
                <div id=\"irPlanEveryDaysLabel\" style=\"margin-bottom:6px;\">Alle N Tage</div>
                <input id=\"irPlanEveryDays\" type=\"number\" min=\"1\" step=\"1\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
                <div id=\"irPlanOffsetLabel\" style=\"margin-bottom:6px;\">Minuten nach Licht an</div>
                <input id=\"irPlanOffset\" type=\"number\" min=\"0\" step=\"1\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
                <div id=\"irPlanLastRunDateLabel\" style=\"margin-bottom:6px;\">Letztes Bewässerungsdatum</div>
                <input id=\"irPlanLastRunDate\" type=\"date\" style=\"padding:8px 10px; border-radius:8px; width:220px; margin-bottom:10px;\" />
                <div style=\"display:flex; gap:8px; flex-wrap:wrap;\">
                  <button type=\"button\" id=\"irPlanSaveBtn\">Plan speichern</button>
                  <button type=\"button\" id=\"irPlanCancelBtn\">Abbrechen</button>
                </div>
                <div id=\"irPlanMsg\" style=\"margin-top:10px;\"></div>
              </div>
            </div>



        </div>
          </main>
        </div>

        <script>
          function chartRangeSettings(storage = localStorage){
            const defaults = {temperature:5, humidity:10, vpd:0};
            const limits = {temperature:50, humidity:100, vpd:10};
            let saved;
            try { saved = JSON.parse(storage.getItem('gt_chart_ranges') || '{}'); } catch { return defaults; }
            if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return defaults;
            const result = {...defaults};
            for (const key of Object.keys(defaults)) {
              const value = saved[key];
              if (typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= limits[key]) result[key] = value;
            }
            return result;
          }

          const isEmbed = new URLSearchParams(window.location.search).get('embed') === '1';
          if (isEmbed) document.body.classList.add('embed');

          const sel = document.getElementById('themeSelect');
          const langSel = document.getElementById('langSelect');
          const unitSel = document.getElementById('tempUnitSelect');
          const msg = document.getElementById('msg');

          // Five-minute security confirmation for sensitive administrator actions.
          // The backend enforces it independently; this dialog only makes the
          // 428 challenge usable, without placing credentials in a URL or logs.
          const nativeSetupFetch = window.fetch.bind(window);
          let pendingSecurityConfirmation = null;
          async function askSecurityConfirmation(){
            if (pendingSecurityConfirmation) return pendingSecurityConfirmation;
            const dialog = new Promise(async resolve => {
              const de = (langSel?.value || localStorage.getItem('gt_lang') || 'de') === 'de';
              const t = (d,e) => de ? d : e;
              let needsTotp = false;
              try {
                const status = await nativeSetupFetch('/auth/step-up/status', {cache:'no-store'});
                if (!status.ok) { resolve(false); return; }
                const state = await status.json();
                needsTotp = !!state.requires_totp;
              } catch { resolve(false); return; }
              const overlay = document.createElement('div');
              overlay.id = 'securityStepUpModal';
              overlay.style.cssText = 'position:fixed;inset:0;z-index:20000;display:flex;align-items:center;'+
                'justify-content:center;background:rgba(2,6,23,.78);padding:16px;box-sizing:border-box;';
              const panel = document.createElement('form');
              panel.setAttribute('role','dialog');
              panel.setAttribute('aria-modal','true');
              panel.setAttribute('aria-label',t('Sicherheitsbestätigung','Security confirmation'));
              panel.style.cssText = 'max-width:390px;width:100%;background:#16233a;color:#f8fafc;'+
                'padding:22px;border:1px solid #475569;border-radius:12px;box-sizing:border-box;'+
                'font:14px Arial,sans-serif;box-shadow:0 12px 35px #0009;';
              const heading=document.createElement('h3');
              heading.textContent=t('Sicherheitsbestätigung','Security confirmation');
              heading.style.cssText='margin:0 0 10px;font-size:18px;';
              panel.appendChild(heading);
              const description=document.createElement('p');
              description.textContent=t('Bitte bestätige deine Identität für diese Änderung (5 Minuten gültig).',
                'Confirm your identity for this action (valid for 5 minutes).');
              description.style.cssText='line-height:1.4;opacity:.85;';
              panel.appendChild(description);
              const makeField = (text, type, autocomplete) => {
                const label=document.createElement('label');
                label.style.cssText='display:block;margin:12px 0;';
                const title=document.createElement('span');
                title.textContent=text;
                title.style.cssText='display:block;margin-bottom:6px;';
                const field=document.createElement('input');
                field.type=type;field.required=true;field.autocomplete=autocomplete;
                field.style.cssText='width:100%;box-sizing:border-box;padding:9px;border-radius:6px;'+
                  'border:1px solid #64748b;background:#0f172a;color:#f8fafc;';
                label.appendChild(title);label.appendChild(field);panel.appendChild(label);
                return field;
              };
              const password=makeField(t('Aktuelles Passwort','Current password'),'password','current-password');
              password.maxLength=1024;
              const code=needsTotp?makeField(t('2FA-Code','2FA code'),'text','one-time-code'):null;
              if(code){code.inputMode='numeric';code.maxLength=12;}
              const error=document.createElement('div');
              error.setAttribute('role','alert');
              error.style.cssText='color:#fca5a5;min-height:1.25em;margin:6px 0;';
              panel.appendChild(error);
              const actions=document.createElement('div');
              actions.style.cssText='display:flex;gap:10px;justify-content:flex-end;';
              const cancel=document.createElement('button');cancel.type='button';
              cancel.textContent=t('Abbrechen','Cancel');
              const confirm=document.createElement('button');confirm.type='submit';
              confirm.textContent=t('Bestätigen','Confirm');
              for(const button of [cancel,confirm]){
                button.style.cssText='padding:9px 14px;min-height:36px;border-radius:6px;'+
                  'border:1px solid #64748b;background:#334155;color:#fff;cursor:pointer;';
              }
              actions.appendChild(cancel);actions.appendChild(confirm);panel.appendChild(actions);
              overlay.appendChild(panel);document.body.appendChild(overlay);
              let finished=false;
              const done=ok=>{if(finished)return;finished=true;document.removeEventListener('keydown',onKey);
                overlay.remove();password.value='';if(code)code.value='';resolve(ok);};
              const onKey=e=>{if(e.key==='Escape'){e.preventDefault();done(false);}};
              document.addEventListener('keydown',onKey);
              cancel.onclick=()=>done(false);
              panel.addEventListener('submit',async e=>{
                e.preventDefault();confirm.disabled=true;error.textContent='';
                try {
                  const response=await nativeSetupFetch('/auth/step-up',{
                    method:'POST',headers:{'Content-Type':'application/json'},cache:'no-store',
                    body:JSON.stringify({password:password.value,code:code?.value||null})
                  });
                  if(response.ok){done(true);return;}
                  error.textContent=response.status===429
                    ? t('Zu viele Fehlversuche – bitte später erneut versuchen.', 'Too many attempts – try again later.')
                    : t('Passwort oder 2FA-Code ungültig.', 'Invalid password or 2FA code.');
                } catch {error.textContent=t('Sicherheitsprüfung nicht erreichbar.','Security check unavailable.');}
                finally {confirm.disabled=false;}
              });
              password.focus();
            });
            pendingSecurityConfirmation=dialog;
            try {return await dialog;} finally {pendingSecurityConfirmation=null;}
          }
          window.fetch = async (...args) => {
            const response=await nativeSetupFetch(...args);
            if(response.status!==428 || response.headers.get('X-Step-Up-Required')!=='1') return response;
            if(!(await askSecurityConfirmation())) return response;
            // Reissue only the exact original request after backend confirmation.
            return nativeSetupFetch(...args);
          };
          const authEnabledEl = document.getElementById('authEnabled');
          const authUsernameEl = document.getElementById('authUsername');
          const authPasswordEl = document.getElementById('authPassword');
          const authPasswordConfirmEl = document.getElementById('authPasswordConfirm');
          const auth2faEnabledEl = document.getElementById('auth2faEnabled');
          const regenRecoveryCodesEl = document.getElementById('regenRecoveryCodes');
          const authMsgEl = document.getElementById('authMsg');
          const auth2faInfoEl = document.getElementById('auth2faInfo');
          const twofaMsgEl = document.getElementById('twofaMsg');
          const twofaInfoEl = document.getElementById('twofaInfo');
          const recoveryMsgEl = document.getElementById('recoveryMsg');
          const authFormEl = document.getElementById('authForm');
          const guestEnabledEl = document.getElementById('guestEnabled');
          const guestUsernameEl = document.getElementById('guestUsername');
          const guestPasswordEl = document.getElementById('guestPassword');
          const guestExpiresAtEl = document.getElementById('guestExpiresAt');
          const guestUsersListEl = document.getElementById('guestUsersList');
          const guestUsersMsgEl = document.getElementById('guestUsersMsg');
          const guestNewUsernameEl = document.getElementById('guestNewUsername');
          const guestNewPasswordEl = document.getElementById('guestNewPassword');
          const guestNewExpiresAtEl = document.getElementById('guestNewExpiresAt');
          const guestNewEnabledEl = document.getElementById('guestNewEnabled');
          const adminsOverviewEl = document.getElementById('adminsOverview');
          const adminsListEl = document.getElementById('adminsList');
          const adminsMsgEl = document.getElementById('adminsMsg');
          const adminNewUsernameEl = document.getElementById('adminNewUsername');
          const adminNewPasswordEl = document.getElementById('adminNewPassword');
          const pushoverAppTokenEl = document.getElementById('pushoverAppToken');
          const pushoverUserKeyEl = document.getElementById('pushoverUserKey');
          const pushoverDeviceEl = document.getElementById('pushoverDevice');
          const soilMoistureAlertEnabledEl = document.getElementById('soilMoistureAlertEnabled');
          const temperatureAlertEnabledEl = document.getElementById('temperatureAlertEnabled');
          const temperatureAlertThresholdEl = document.getElementById('temperatureAlertThreshold');
          const floodAlertEnabledEl = document.getElementById('floodAlertEnabled');
          const airSensorEnabledEl = document.getElementById('airSensorEnabled');
          const airSensorHostEl = document.getElementById('airSensorHost');
          const airSensorMsgEl = document.getElementById('airSensorMsg');
          let pending2faToken = '';
          let currentPlanTentId = 0;
          let authHasPassword = false;
          let setupTentsCache = [];
          let temperatureAlertUiUnit = (unitSel?.value === 'F') ? 'F' : 'C';

          function setupCToF(value){ return Number(value) * 9 / 5 + 32; }
          function setupFToC(value){ return (Number(value) - 32) * 5 / 9; }
          function temperatureAlertUnit(){ return unitSel?.value === 'F' ? 'F' : 'C'; }
          function updateTemperatureAlertThresholdUi(convertExisting = false){
            if (!temperatureAlertThresholdEl) return;
            const nextUnit = temperatureAlertUnit();
            if (convertExisting) {
              const current = Number(temperatureAlertThresholdEl.value);
              if (Number.isFinite(current) && nextUnit !== temperatureAlertUiUnit) {
                const c = temperatureAlertUiUnit === 'F' ? setupFToC(current) : current;
                temperatureAlertThresholdEl.value = (nextUnit === 'F' ? setupCToF(c) : c).toFixed(1);
              }
            }
            temperatureAlertUiUnit = nextUnit;
            temperatureAlertThresholdEl.min = nextUnit === 'F' ? '32' : '0';
            temperatureAlertThresholdEl.max = nextUnit === 'F' ? '176' : '80';
            const label = document.getElementById('temperatureAlertThresholdLabel');
            if (label) label.textContent = `${tSetup('temperatureAlertThreshold')} (°${nextUnit})`;
          }

          const I18N_SETUP = {
            en: {
              nav: 'Navigation',
              setup: 'Setup',
              appearance: 'Appearance',
              theme: 'Theme',
              language: 'Language',
              tempUnit: 'Temperature Unit',
              range: 'History range',
              tents: 'Tents',
              save: 'Save',
              access: 'Access',
              enableAuth: 'Login always required',
              username: 'Username',
              passwordHint: 'New password (leave empty to keep unchanged)',
              passwordConfirm: 'Repeat new password',
              passwordNote: 'Saving non-empty password fields changes the admin password. Use both fields to avoid accidental autofill changes.',
              saveAccess: 'Save',
              genPassword: 'Generate password',
              showPassword: 'Show password',
              pushoverAppToken: 'Pushover app token',
              pushoverUserKey: 'Pushover user key',
              pushoverDevice: 'Pushover device (optional)',
              soilMoistureAlertEnabled: 'Low soil moisture warning (<25%)',
              soilMoistureAlertHint: 'At most once per pot and day; disabled during drying.',
              temperatureAlertEnabled: 'High temperature warning',
              temperatureAlertThreshold: 'Temperature threshold',
              temperatureAlertHint: 'Monitors BME280 and DS18B20 in all tents; one alert per over-threshold episode.',
              floodAlertEnabled: 'Flood water warning',
              floodAlertHint: 'One alert per continuous Flood alarm episode; rearms after the sensor reports dry again.',
              gromateApiPassword: 'API-History-Password',
              twofa: 'Enable 2FA (TOTP)',
              regenRecovery: 'Regenerate recovery codes',
              recoveryTitle: 'Backup and Restore',
              saveRecovery: 'Save backup/restore',
              irrigationPlan: 'Irrigation plan',
              vpdAuto: 'VPD automation',
              everyDays: 'Every N days',
              offsetAfterLight: 'Minutes after light on',
              lastWateringDate: 'Last watering date',
              savePlan: 'Save plan',
              active: 'Active',
              guestTitle: 'Guest mode (read-only)',
              guestEnabled: 'Enable guest login (view-only)',
              guestUsername: 'Guest username',
              guestPassword: 'Guest password (leave empty to keep unchanged)',
              guestExpiresAt: 'Guest expires at',
              saveGuest: 'Save guest',
              guestUsersTitle: 'Guest users',
              guestCreateTitle: 'Create guest user',
              guestNewEnabled: 'Enabled',
              addGuestUser: 'Add guest user',
              guestDelete: 'Delete',
              backup: 'Backup',
              exportBackup: 'Export backup',
              importBackup: 'Import backup',
              rubricAppearance: 'Appearance',
              rubricAccess: 'Access',
              rubricStatus: 'Status notifications',
              rubricBackup: 'Backup',
              rubricDevices: 'Tents',
              tentEditorTitle: 'Add or edit tent',
              tentDetails: 'Details',
              pushoverTitle: 'Pushover status notifications',
              savePushover: 'Save Pushover',
              airSensorTitle: 'Air sensor',
              airSensorEnabled: 'Enable air sensor',
              airSensorHost: 'Sensor host/IP',
              saveAirSensor: 'Save air sensor',
              airSensorSaved: 'Air sensor saved.',
              airSensorSaveFailed: 'Failed to save air sensor.',
              apiHistoryPerTent: 'API History',
              potStrains: 'Pot strains',
              pot1Strain: 'Pot 1 strain',
              pot2Strain: 'Pot 2 strain',
              pot3Strain: 'Pot 3 strain',
              soilSensors: 'Soil sensor IPs',
              soilSensor1: 'Soil sensor 1 IP',
              soilSensor2: 'Soil sensor 2 IP',
              soilSensor3: 'Soil sensor 3 IP',
              noStrain: 'No strain',
              editTent: 'Edit',
              saveTent: 'Save tent',
              cancelTent: 'Cancel',
              addTent: 'Add tent',
              deleteTent: 'Delete',
              heapAlertEnabled: 'Enable ESP heap notifications',
              heapAlertHint: 'Controls heap warning and recovery notifications only. Heap monitoring remains active.',
              growlightPowerAlertConfig: 'Growlight power warning',
              growlightPowerAlertEnabled: 'Enable Growlight power-drop warning',
              growlightPowerDrop: 'Warn when power drops by more than',
              growlightPowerAlertHint: 'Compares consecutive backend polls while the Growlight remains ON. Normal switch-off does not trigger a warning. One alert per drop episode; it rearms after power recovers or the light turns off. Uses the existing Pushover configuration.',
              growlightPowerAlertStatus: 'Growlight power warning',
              backendWriteConfig: 'Backend Write API',
              backendWriteEnabled: 'Enable authenticated controller writes',
              backendWriteRemoveSecret: 'Remove stored HMAC secret',
              backendWriteHint: 'The firmware must allow the TCP source IP it actually sees. With Docker NAT this is commonly the LAN IP of the Docker host. HMAC protects authenticity/integrity/replay; HTTP/8080 is not encrypted.',
              backendWriteStatus: 'Controller write API',
              guestUsersTitle: 'Guest users',
              addGuestUser: 'Add guest',
              guestUsersNone: 'No guest users configured.',
              adminsTitle: 'Administrators',
              adminOverviewTitle: 'Active administrators',
              adminOverviewNone: 'No active administrators.',
              adminUsername: 'Username',
              adminPassword: 'New password',
              adminAdd: 'Add administrator',
              adminSave: 'Save',
              adminDelete: 'Delete',
              adminActive: 'Active',
              admin2faEnable: 'Enable 2FA',
              admin2faDisable: 'Disable 2FA',
              adminRecovery: 'New recovery codes',
              adminNone: 'No administrators configured.',
              adminHint: 'Each administrator has an independent password and independent optional 2FA.',
              adminAddTitle: 'Add administrator',
              admin2faOn: '2FA active',
              admin2faOff: '2FA off',
              adminCurrent: 'Current account',
              adminUsernameField: 'Username',
              adminPasswordField: 'New password (empty = unchanged)',
              accessAdminHint: 'Administrator usernames, passwords and 2FA are managed per account below.'
            },
            de: {
              nav: 'Navigation',
              setup: 'Setup',
              appearance: 'Darstellung',
              theme: 'Theme',
              language: 'Sprache',
              tempUnit: 'Temperatureinheit',
              range: 'Zeitraum Historie',
              tents: 'Zelte',
              save: 'Speichern',
              access: 'Zugriff',
              enableAuth: 'Anmeldung immer erforderlich',
              username: 'Benutzername',
              passwordHint: 'Neues Passwort (beide Felder leer = unverändert)',
              passwordConfirm: 'Neues Passwort wiederholen',
              passwordNote: 'Nicht-leere Passwortfelder ändern das Adminpasswort. Beide Felder verhindern versehentliche Autofill-Änderungen.',
              saveAccess: 'Speichern',
              genPassword: 'Passwort generieren',
              showPassword: 'Passwort anzeigen',
              pushoverAppToken: 'Pushover App-Token',
              pushoverUserKey: 'Pushover User-Key',
              pushoverDevice: 'Pushover-Gerät (optional)',
              soilMoistureAlertEnabled: 'Bodenfeuchtewarnung (<25 %)',
              soilMoistureAlertHint: 'Maximal einmal pro Topf und Tag; während Trocknung deaktiviert.',
              temperatureAlertEnabled: 'Temperaturalarm',
              temperatureAlertThreshold: 'Temperaturschwelle',
              temperatureAlertHint: 'Überwacht BME280 und DS18B20 in allen Zelten; eine Meldung pro Überschreitungsphase.',
              floodAlertEnabled: 'Wasseralarm (Flood)',
              floodAlertHint: 'Eine Meldung pro zusammenhängendem Flood-Alarm; wird nach trockenem Status wieder scharf.',
              gromateApiPassword: 'Passwort für Device-History-API',
              twofa: '2FA (TOTP) aktivieren',
              regenRecovery: 'Recovery-Codes neu erzeugen',
              recoveryTitle: 'Backup und Restore',
              saveRecovery: 'Backup/Restore speichern',
              irrigationPlan: 'Bewässerungsplan',
              vpdAuto: 'VPD-Automatik',
              everyDays: 'Alle N Tage',
              offsetAfterLight: 'Minuten nach Licht an',
              lastWateringDate: 'Letztes Bewässerungsdatum',
              savePlan: 'Plan speichern',
              active: 'Aktiv',
              guestTitle: 'Gastmodus (nur lesen)',
              guestEnabled: 'Gast-Login aktivieren (nur Ansicht)',
              guestUsername: 'Gast-Benutzername',
              guestPassword: 'Gast-Passwort (leer = unverändert)',
              guestExpiresAt: 'Gast gültig bis',
              saveGuest: 'Gast speichern',
              guestUsersTitle: 'Gastnutzer',
              guestCreateTitle: 'Gastnutzer anlegen',
              guestNewEnabled: 'Aktiv',
              addGuestUser: 'Gastnutzer hinzufügen',
              guestDelete: 'Löschen',
              backup: 'Backup',
              exportBackup: 'Backup exportieren',
              importBackup: 'Backup importieren',
              rubricAppearance: 'Darstellung',
              rubricAccess: 'Zugriff',
              rubricStatus: 'Statusmeldungen',
              rubricBackup: 'Backup',
              rubricDevices: 'Zelte',
              tentEditorTitle: 'Zelt hinzufügen oder bearbeiten',
              tentDetails: 'Details',
              pushoverTitle: 'Pushover-Statusmeldungen',
              savePushover: 'Pushover speichern',
              airSensorTitle: 'Luftdatensensor',
              airSensorEnabled: 'Luftdatensensor aktivieren',
              airSensorHost: 'Sensor Host/IP',
              saveAirSensor: 'Luftdatensensor speichern',
              airSensorSaved: 'Luftdatensensor gespeichert.',
              airSensorSaveFailed: 'Luftdatensensor konnte nicht gespeichert werden.',
              apiHistoryPerTent: 'API-History',
              potStrains: 'Topf-Sorten',
              pot1Strain: 'Topf 1 Sorte',
              pot2Strain: 'Topf 2 Sorte',
              pot3Strain: 'Topf 3 Sorte',
              soilSensors: 'Bodenfeuchte-Sensor-IPs',
              soilSensor1: 'Bodenfeuchte 1 IP',
              soilSensor2: 'Bodenfeuchte 2 IP',
              soilSensor3: 'Bodenfeuchte 3 IP',
              noStrain: 'Keine Sorte',
              editTent: 'Bearbeiten',
              saveTent: 'Zelt speichern',
              cancelTent: 'Abbrechen',
              addTent: 'Zelt hinzufügen',
              deleteTent: 'Löschen',
              heapAlertEnabled: 'ESP-Heap-Warnung aktivieren',
              heapAlertHint: 'Schaltet nur Heap-Warnungen und Entwarnungen ein oder aus. Die Heap-Überwachung bleibt aktiv.',
              growlightPowerAlertConfig: 'Growlight-Leistungswarnung',
              growlightPowerAlertEnabled: 'Warnung bei schnellem Growlight-Leistungsabfall aktivieren',
              growlightPowerDrop: 'Warnen, wenn die Leistung um mehr als',
              growlightPowerAlertHint: 'Vergleicht aufeinanderfolgende Backend-Abfragen, solange das Growlight eingeschaltet bleibt. Normales Ausschalten löst keine Warnung aus. Eine Meldung pro Abfall-Ereignis; nach Leistungserholung oder Licht-Aus wird wieder scharfgeschaltet. Nutzt die bestehende Pushover-Konfiguration.',
              growlightPowerAlertStatus: 'Growlight-Leistungswarnung',
              backendWriteConfig: 'Backend Write API',
              backendWriteEnabled: 'Authentifizierte Controller-Schreibzugriffe aktivieren',
              backendWriteRemoveSecret: 'Gespeichertes HMAC-Secret entfernen',
              backendWriteHint: 'In der Firmware muss die TCP-Quell-IP erlaubt sein, die der Controller tatsächlich sieht. Bei Docker-NAT ist das typischerweise die LAN-IP des Docker-Hosts. HMAC schützt Authentizität, Integrität und Replay; HTTP/8080 ist nicht verschlüsselt.',
              backendWriteStatus: 'Controller Write API',
              guestUsersTitle: 'Gastbenutzer',
              addGuestUser: 'Gast hinzufügen',
              guestUsersNone: 'Keine Gastbenutzer vorhanden.',
              adminsTitle: 'Administratoren',
              adminOverviewTitle: 'Aktive Administratoren',
              adminOverviewNone: 'Keine aktiven Administratoren.',
              adminUsername: 'Benutzername',
              adminPassword: 'Neues Passwort',
              adminAdd: 'Administrator hinzufügen',
              adminSave: 'Speichern',
              adminDelete: 'Löschen',
              adminActive: 'Aktiv',
              admin2faEnable: '2FA einrichten',
              admin2faDisable: '2FA deaktivieren',
              adminRecovery: 'Neue Recovery-Codes',
              adminNone: 'Keine Administratoren vorhanden.',
              adminHint: 'Jeder Administrator hat ein eigenes Passwort und eine eigene optionale 2FA.',
              adminAddTitle: 'Administrator hinzufügen',
              admin2faOn: '2FA aktiv',
              admin2faOff: '2FA aus',
              adminCurrent: 'Aktuelles Konto',
              adminUsernameField: 'Benutzername',
              adminPasswordField: 'Neues Passwort (leer = unverändert)',
              accessAdminHint: 'Benutzername, Passwort und 2FA werden unten direkt beim jeweiligen Administrator verwaltet.'
            }
          };

          function tSetup(key){
            const lang = (langSel?.value === 'de') ? 'de' : 'en';
            return (I18N_SETUP[lang] && I18N_SETUP[lang][key]) || I18N_SETUP.en[key] || key;
          }

          function applySetupI18n(){
            const set = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
            set('setupNavTitle', tSetup('nav'));
            set('setupNavSetup', tSetup('setup'));
            set('setupTitle', tSetup('setup'));
            set('rubricAppearance', tSetup('rubricAppearance'));
            set('rubricAccess', tSetup('rubricAccess'));
            set('rubricStatus', tSetup('rubricStatus'));
            set('rubricBackup', tSetup('rubricBackup'));
            set('rubricDevices', tSetup('rubricDevices'));
            set('jumpAppearance', tSetup('rubricAppearance'));
            set('jumpAccess', tSetup('rubricAccess'));
            set('jumpStatus', tSetup('rubricStatus'));
            set('jumpBackup', tSetup('rubricBackup'));
            set('jumpDevices', tSetup('rubricDevices'));
            set('tentEditorTitle', tSetup('tentEditorTitle'));
            set('cancelTentBtn', tSetup('cancelTent'));
            const tentSaveButton = document.getElementById('addTentBtn');
            if (tentSaveButton) tentSaveButton.textContent = tSetup(tentSaveButton.hasAttribute('data-edit-id') ? 'saveTent' : 'addTent');
            set('appearanceTitle', tSetup('appearance'));
            applyChartRangesI18n();
            set('labelTheme', tSetup('theme'));
            set('labelLanguage', tSetup('language'));
            set('labelTempUnit', tSetup('tempUnit'));
            set('tentsTitle', tSetup('tents'));
            set('potStrainsLabel', tSetup('potStrains'));
            set('soilSensorsSetupLabel', tSetup('soilSensors'));
            set('tentHeapAlertEnabledLabel', tSetup('heapAlertEnabled'));
            set('tentHeapAlertHint', tSetup('heapAlertHint'));
            set('growlightPowerAlertConfigLabel', tSetup('growlightPowerAlertConfig'));
            set('tentGrowlightPowerAlertEnabledLabel', tSetup('growlightPowerAlertEnabled'));
            set('tentGrowlightPowerDropLabel', tSetup('growlightPowerDrop'));
            set('growlightPowerAlertHint', tSetup('growlightPowerAlertHint'));
            set('backendWriteConfigLabel', tSetup('backendWriteConfig'));
            set('tentBackendWriteEnabledLabel', tSetup('backendWriteEnabled'));
            set('tentBackendHmacSecretClearLabel', tSetup('backendWriteRemoveSecret'));
            set('backendWriteHint', tSetup('backendWriteHint'));
            set('saveBtn', tSetup('save'));
            refreshPotStrainPlaceholders();
            refreshSoilSensorPlaceholders();
            set('accessTitle', tSetup('access'));
            set('authEnabledLabel', tSetup('enableAuth'));
            set('accessAdminHint', tSetup('accessAdminHint'));
            set('adminsHint', tSetup('adminHint'));
            set('adminAddTitle', tSetup('adminAddTitle'));
            set('authUserLabel', tSetup('username'));
            set('authPassLabel', tSetup('passwordHint'));
            set('authPassConfirmLabel', tSetup('passwordConfirm'));
            set('authPassNote', tSetup('passwordNote'));
            set('showAuthPasswordLabel', tSetup('showPassword'));
            set('showGuestPasswordLabel', tSetup('showPassword'));
            set('pushoverTitle', tSetup('pushoverTitle'));
            set('savePushoverBtn', tSetup('savePushover'));
            set('pushoverAppTokenLabel', tSetup('pushoverAppToken'));
            set('pushoverUserKeyLabel', tSetup('pushoverUserKey'));
            set('pushoverDeviceLabel', tSetup('pushoverDevice'));
            set('soilMoistureAlertEnabledLabel', tSetup('soilMoistureAlertEnabled'));
            set('soilMoistureAlertHint', tSetup('soilMoistureAlertHint'));
            set('temperatureAlertEnabledLabel', tSetup('temperatureAlertEnabled'));
            set('temperatureAlertThresholdLabel', tSetup('temperatureAlertThreshold'));
            set('temperatureAlertHint', tSetup('temperatureAlertHint'));
            set('floodAlertEnabledLabel', tSetup('floodAlertEnabled'));
            set('floodAlertHint', tSetup('floodAlertHint'));
            updateTemperatureAlertThresholdUi(false);
            set('airSensorTitle', tSetup('airSensorTitle'));
            set('airSensorEnabledLabel', tSetup('airSensorEnabled'));
            set('airSensorHostLabel', tSetup('airSensorHost'));
            set('saveAirSensorBtn', tSetup('saveAirSensor'));
            set('auth2faEnabledLabel', tSetup('twofa'));
            set('regenRecoveryCodesLabel', tSetup('regenRecovery'));
            set('recoveryTitle', tSetup('recoveryTitle'));
            set('saveRecoveryBtn', tSetup('saveRecovery'));
            set('genAuthPassBtn', tSetup('genPassword'));
            set('genGuestPassBtn', tSetup('genPassword'));
            set('saveAuthBtn', tSetup('saveAccess'));
            set('irPlanTitle', tSetup('irrigationPlan'));
            set('irPlanEnabledLabel', tSetup('active'));
            set('irPlanEveryDaysLabel', tSetup('everyDays'));
            set('irPlanOffsetLabel', tSetup('offsetAfterLight'));
            set('irPlanLastRunDateLabel', tSetup('lastWateringDate'));
            set('irPlanSaveBtn', tSetup('savePlan'));
            set('guestTitle', tSetup('guestTitle'));
            set('guestEnabledLabel', tSetup('guestEnabled'));
            set('guestUserLabel', tSetup('guestUsername'));
            set('guestPassLabel', tSetup('guestPassword'));
            set('guestExpLabel', tSetup('guestExpiresAt'));
            set('saveGuestBtn', tSetup('saveGuest'));
            set('adminsTitle', tSetup('adminsTitle'));
            set('addAdminUserBtn', tSetup('adminAdd'));
            set('guestUsersTitle', tSetup('guestUsersTitle'));
            set('guestCreateTitle', tSetup('guestCreateTitle'));
            set('guestNewEnabledLabel', tSetup('guestNewEnabled'));
            set('addGuestUserBtn', tSetup('addGuestUser'));
            set('backupTitle', tSetup('backup'));
            set('exportBackupBtn', tSetup('exportBackup'));
            set('importBackupBtn', tSetup('importBackup'));
            set('guestUsersTitle', tSetup('guestUsersTitle'));
            set('addGuestUserBtn', tSetup('addGuestUser'));
          }

          function applyTheme(theme){
            const t = theme === 'light' ? 'light' : 'dark';
            document.documentElement.setAttribute('data-theme', t);
          }

          const initialTheme = (localStorage.getItem('gt_theme') || 'dark');
          const browserLang = (navigator.language || 'en').toLowerCase();
          const initialLang = (localStorage.getItem('gt_lang') || (browserLang.startsWith('de') ? 'de' : 'en'));
          const initialUnit = (localStorage.getItem('gt_temp_unit') || 'C');
          let setupIsGuest = false;
          let setupStrainOptions = [];

          function potSelect(id){ return document.getElementById(id); }
          function potSelects(){ return [potSelect('tentPot1Strain'), potSelect('tentPot2Strain'), potSelect('tentPot3Strain')].filter(Boolean); }
          function refreshPotStrainPlaceholders(){
            const labels = [tSetup('pot1Strain'), tSetup('pot2Strain'), tSetup('pot3Strain')];
            potSelects().forEach((select, index) => {
              const first = select.querySelector('option[value=""]');
              if (first) first.textContent = labels[index] || tSetup('noStrain');
            });
          }
          function fillPotStrainSelects(selected = {}){
            const labels = [tSetup('pot1Strain'), tSetup('pot2Strain'), tSetup('pot3Strain')];
            potSelects().forEach((select, index) => {
              const key = `pot${index + 1}`;
              const current = selected[key] || select.value || '';
              select.replaceChildren();
              const empty = document.createElement('option');
              empty.value = '';
              empty.textContent = labels[index] || tSetup('noStrain');
              select.appendChild(empty);
              setupStrainOptions.forEach(name => {
                const option = document.createElement('option');
                option.value = name;
                option.textContent = name;
                select.appendChild(option);
              });
              select.value = current;
            });
          }
          function readPotStrainsFromForm(){
            return {
              pot1: (potSelect('tentPot1Strain')?.value || '').trim(),
              pot2: (potSelect('tentPot2Strain')?.value || '').trim(),
              pot3: (potSelect('tentPot3Strain')?.value || '').trim(),
            };
          }
          function clearPotStrainForm(){ fillPotStrainSelects({ pot1:'', pot2:'', pot3:'' }); }
          function soilSensorInputs(){
            return [1, 2, 3]
              .map(idx => document.getElementById(`tentSoilSensor${idx}`))
              .filter(Boolean);
          }
          function refreshSoilSensorPlaceholders(){
            const labels = [tSetup('soilSensor1'), tSetup('soilSensor2'), tSetup('soilSensor3')];
            soilSensorInputs().forEach((input, index) => {
              input.placeholder = labels[index] || tSetup('soilSensors');
            });
          }
          function fillSoilSensorInputs(values = []){
            const sensors = Array.isArray(values) ? values : [];
            soilSensorInputs().forEach((input, index) => {
              input.value = sensors[index] || '';
            });
          }
          function readSoilSensorsFromForm(){
            const slots = soilSensorInputs()
              .map(input => (input.value || '').trim())
              .slice(0, 3);
            while (slots.length < 3) slots.push('');
            return slots;
          }
          function clearSoilSensorForm(){ fillSoilSensorInputs([]); }
          function formatSoilSensors(values = []){
            const sensors = Array.isArray(values) ? values.filter(Boolean) : [];
            return sensors.length ? sensors.join(' · ') : '-';
          }
          function formatPotStrains(potStrains = {}){
            const parts = [1, 2, 3]
              .map(idx => `${tSetup(`pot${idx}Strain`)}: ${potStrains[`pot${idx}`] || '-'}`);
            return parts.join(' · ');
          }
          async function loadSetupStrainOptions(){
            try {
              const res = await fetch('/strains', { cache:'no-store' });
              if (!res.ok) throw new Error(`HTTP ${res.status}`);
              const strains = await res.json();
              setupStrainOptions = Array.isArray(strains)
                ? strains.map(item => String(item.name || '').trim()).filter(Boolean)
                : [];
            } catch {
              setupStrainOptions = [];
            }
            fillPotStrainSelects(readPotStrainsFromForm());
          }

          sel.value = initialTheme;
          langSel.value = (initialLang === 'de') ? 'de' : 'en';
          unitSel.value = (initialUnit === 'F') ? 'F' : 'C';
          temperatureAlertUiUnit = unitSel.value === 'F' ? 'F' : 'C';
          unitSel.addEventListener('change', () => updateTemperatureAlertThresholdUi(true));
          applyTheme(initialTheme);
          applySetupI18n();

          function applySetupGuestModeUi(){
            const keepIds = new Set(['setupTitle', 'rubricAppearance', 'appearanceCard']);
            document.querySelectorAll('.setup-content .section-title, .setup-content .card').forEach(el => {
              if (!setupIsGuest) {
                el.style.display = '';
                return;
              }
              el.style.display = keepIds.has(el.id) ? '' : 'none';
            });
            const navTents = document.getElementById('tentNavSetup');
            if (navTents) navTents.style.display = setupIsGuest ? 'none' : '';
          }

          langSel.addEventListener('change', () => {
            applySetupI18n();
            loadAdminUsers();
          });

          function closeIrrigationPlanModal(){
            const modal = document.getElementById('irPlanModal');
            if (modal) modal.style.display = 'none';
            currentPlanTentId = 0;
          }

          let irPlanRevision = null;
          let irPlanGeneration = 0;
          function irrigationMessage(code){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const messages={
              controller_unreachable:['ESP nicht erreichbar. Stand prüfen.','ESP unreachable. Verify the current state.'],
              unverified_source_ip_not_allowed:['ESP meldet eine nicht erlaubte Backend-IP (Antwort nicht signiert). Freigegebene Quell-IP prüfen.','ESP reports a disallowed backend IP (unsigned response). Check the allowed source IP.'],
              unverified_bad_signature:['ESP meldet eine ungültige HMAC-Signatur (Antwort nicht signiert). Schlüssel prüfen.','ESP reports an invalid HMAC signature (unsigned response). Check the key.'],
              unverified_time_not_synchronized:['ESP meldet eine fehlende Zeitsynchronisierung (Antwort nicht signiert).','ESP reports an unsynchronized clock (unsigned response).'],
              unverified_nonce_cache_full:['ESP-Authentifizierung ausgelastet (Antwort nicht signiert). Erneuten Abgleich abwarten.','ESP authentication cache is full (unsigned response). Wait for the next refresh.'],
              unverified_backend_write_disabled:['ESP meldet deaktivierten Backend-Zugriff (Antwort nicht signiert).','ESP reports disabled backend access (unsigned response).'],

              firmware_upgrade_required:['ESP-Firmware v0.5.10 oder neuer erforderlich.','ESP firmware v0.5.10 or newer is required.'],
              revision_conflict:['Plan wurde am ESP geändert. Neu laden und Änderungen erneut prüfen.','The ESP plan changed. Reload and review your changes.'],
              invalid_response_authentication:['HMAC-Antwort ungültig. Schlüssel und Uhrzeit prüfen.','Invalid HMAC response. Check key and clocks.'],
              invalid_response_signature:['HMAC-Antwortsignatur ungültig. Schlüssel prüfen.','Invalid HMAC response signature. Check the key.'],
              controller_apply_timeout:['Übernahme noch nicht bestätigt. Stand neu laden.','Application has not been confirmed. Reload the state.'],
              previous_manual_command_unresolved:['Vorheriger Start noch unbestätigt. Derselbe Auftrag wird erneut geprüft.','Previous start is unconfirmed. The same command will be checked again.'],
              manual_command_expired:['Startauftrag abgelaufen. Letzten Lauf prüfen, bevor ein neuer gestartet wird.','Start command expired. Check the last run before starting another.'],
              manual_command_aborted:['Bewässerung wurde abgebrochen.','Watering was aborted.'],
              manual_start_aborted:['Bewässerung wurde abgebrochen.','Watering was aborted.'],
              drying_phase:['Bewässerung ist in der Trocknung gesperrt.','Watering is blocked in Drying.'],
              watering_running:['Bewässerung läuft bereits.','Watering is already running.'],
              event_queue_full:['ESP-Ereignispuffer voll. Synchronisierung prüfen.','ESP event buffer is full. Check synchronization.'],
              backend_write_not_enabled:['HMAC-Backend-Zugriff ist für dieses Zelt nicht aktiviert.','HMAC backend access is not enabled for this tent.']
            };
            return messages[code]?.[de?0:1]||(de?'ESP-Auftrag fehlgeschlagen: ':'ESP request failed: ')+(code||'unknown');
          }

          function irrigationStatusText(status){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const parts=['ESP'];
            if(status?.drying_blocked)parts.push(de?'Trocknung: gesperrt':'Drying: blocked');
            if(status?.clock_valid===false)parts.push(de?'Uhrzeit ungültig':'Invalid clock');
            if(status?.schedule_stale)parts.push(de?'Shelly-Zeitplan veraltet':'Shelly schedule stale');
            if(Number.isInteger(status?.queued_events))parts.push((de?'Ereignispuffer: ':'Event buffer: ')+status.queued_events+'/64');
            return parts.join(' · ');
          }

          function irrigationSyncMessage(summary){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const parts=[];
            if(summary.stale)parts.push(de?'Stand veraltet – ESP nicht bestätigt.':'Stale state – ESP not confirmed.');
            if(summary.last_success_at){
              const date=new Date(summary.last_success_at);
              if(!Number.isNaN(date.getTime()))parts.push((de?'Letztes Update: ':'Last update: ')+date.toLocaleString(de?'de-DE':'en-GB',{timeZone:'Europe/Berlin',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'}));
            }
            if(summary.error)parts.push(irrigationMessage(summary.error)+' ['+summary.error+']');
            if(summary.event_sync_error)parts.push((de?'Ereignis-Abgleich: ':'Event synchronization: ')+summary.event_sync_error);
            if(summary.refresh_pending)parts.push(de?'Abgleich läuft':'Refresh in progress');
            return parts.join(' · ');
          }

          async function openIrrigationPlanModal(tent){
            const modal = document.getElementById('irPlanModal');
            const msg = document.getElementById('irPlanMsg');
            const title = document.getElementById('irPlanTentLabel');
            const enabledEl = document.getElementById('irPlanEnabled');
            const everyEl = document.getElementById('irPlanEveryDays');
            const offsetEl = document.getElementById('irPlanOffset');
            const lastRunDateEl = document.getElementById('irPlanLastRunDate');
            if (!modal || !enabledEl || !everyEl || !offsetEl || !lastRunDateEl) return;

            currentPlanTentId = Number(tent.id || 0);
            if (title) title.textContent = `#${tent.id} ${tent.name}`;
            if (msg) msg.textContent = '';
            modal.style.display = 'flex';
            irPlanRevision = null;
            const saveButton = document.getElementById('irPlanSaveBtn');
            if(saveButton) saveButton.disabled = true;
            [enabledEl,everyEl,offsetEl,lastRunDateEl].forEach(el=>el.disabled=true);

            const generation=++irPlanGeneration;
            const requestedTent=currentPlanTentId;
            document.getElementById('irPlanTransferBtn')?.remove();
            try {
              const res = await fetch(`/tents/${currentPlanTentId}/irrigation-plan`, { cache: 'no-store' });
              const j = await res.json();
              if(generation!==irPlanGeneration||requestedTent!==currentPlanTentId)return;
              if(!res.ok || !j?.plan || !Number.isInteger(j?.revision)) throw new Error(j?.error || 'controller_unavailable');
              irPlanRevision = j.stale ? null : j.revision;
              if(saveButton) saveButton.disabled = !!j.stale;
              [enabledEl,everyEl,offsetEl,lastRunDateEl].forEach(el=>el.disabled=!!j.stale);
              const p = j.plan;
              enabledEl.checked = !!p.enabled;
              everyEl.value = Number(p.every_n_days || 1);
              offsetEl.value = Number(p.offset_after_light_on_min || 0);
              lastRunDateEl.value = j?.last_run_date || '';
              const oldTransfer = document.getElementById('irPlanTransferBtn');
              if(oldTransfer) oldTransfer.remove();
              if(!j.stale && j.legacy_plan && j.revision===0){
                const transfer=document.createElement('button'); transfer.type='button'; transfer.id='irPlanTransferBtn';
                transfer.textContent=((localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Bisherigen Backend-Plan laden':'Transfer previous backend plan');
                transfer.onclick=()=>{
                  if(!confirm((localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Bisherigen Backend-Plan zur Prüfung laden?':'Load the previous backend plan for review?')) return;
                  const legacy=j.legacy_plan;
                  enabledEl.checked=!!legacy.plan?.enabled; everyEl.value=legacy.plan?.every_n_days||1;
                  offsetEl.value=legacy.plan?.offset_after_light_on_min||0; lastRunDateEl.value=legacy.last_run_date||'';
                  if(msg)msg.textContent=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Plan zur Prüfung geladen. Datum prüfen und mit Plan speichern übertragen.':'Plan loaded for review. Check the date, then choose Save plan to transfer.';
                };
                msg?.insertAdjacentElement('afterend',transfer);
              }

              if(msg)msg.textContent=irrigationSyncMessage(j);
              // Retry only a disabled/unconfirmed form; confirmed user edits are never refreshed away.
              if(j.stale)setTimeout(()=>{
                if(modal.style.display!=='none'&&generation===irPlanGeneration&&requestedTent===currentPlanTentId)openIrrigationPlanModal(tent);
              },j.error==='irrigation_busy'?2000:15000);
            } catch (error) {
              if(generation!==irPlanGeneration||requestedTent!==currentPlanTentId)return;
              enabledEl.checked = false;
              everyEl.value = 1;
              offsetEl.value = 0;
              lastRunDateEl.value = '';
              if (msg) msg.textContent = irrigationMessage(error.message);
              setTimeout(()=>{if(modal.style.display!=='none'&&generation===irPlanGeneration&&requestedTent===currentPlanTentId)openIrrigationPlanModal(tent);},15000);
            }
          }

          // Per-tent optional VPD auto-plan; the browser only edits configuration.
          // The backend alone observes live ESP phase/week and performs HMAC writes.
          let vpdAutoTentId = null;
          let vpdAutoValues = null;
          function vpdAutoGerman(){return (langSel?.value || localStorage.getItem('gt_lang') || 'de') === 'de';}
          function vpdAutoText(de,en){return vpdAutoGerman()?de:en;}
          function renderVpdAutoWeeks(){
            if(!vpdAutoValues)return;
            for(const key of ['vegetative','flowering']){
              const container=document.getElementById(key==='vegetative'?'vpdAutoVegetative':'vpdAutoFlowering');
              container.replaceChildren();
              vpdAutoValues[key].forEach((value,index)=>{
                const label=document.createElement('label');
                label.style.cssText='display:flex;flex-direction:column;gap:3px;font-size:.8rem;';
                label.textContent=vpdAutoText('Woche ','Week ')+(index+1);
                const input=document.createElement('input');
                input.type='number';input.step='0.01';input.min='0.50';input.max='3.50';
                input.required=true;input.value=Number(value).toFixed(2);
                input.style.cssText='padding:6px;width:75px;max-width:100%;';
                input.addEventListener('input',()=>{vpdAutoValues[key][index]=Number(input.value);});
                label.appendChild(input);container.appendChild(label);
              });
            }
          }
          async function openVpdAutoModal(tent){
            const dialog=document.getElementById('vpdAutoModal');
            vpdAutoTentId=tent.id;vpdAutoValues=null;
            document.getElementById('vpdAutoMsg').textContent='';
            dialog.style.display='flex';
            document.getElementById('vpdAutoTitle').textContent=vpdAutoText('VPD-Automatik','VPD automation');
            document.getElementById('vpdAutoTentLabel').textContent=tent.name;
            document.getElementById('vpdAutoEnabledLabel').textContent=vpdAutoText('Automatisch nach Phase und Woche','Automatically by phase and week');
            document.getElementById('vpdAutoVegTitle').textContent=vpdAutoText('Vegetativ · Zielwerte in kPa','Vegetative · targets in kPa');
            document.getElementById('vpdAutoFlowerTitle').textContent=vpdAutoText('Blüte · Zielwerte in kPa','Flowering · targets in kPa');
            document.getElementById('vpdAutoDryTitle').textContent=vpdAutoText('Trocknung · Soll-VPD in kPa','Drying · target VPD in kPa');
            document.getElementById('vpdAutoHint').textContent=vpdAutoText(
              'Standardmäßig AUS. Der Phasenwechsel erfolgt ausschließlich am ESP/manuell – das Backend wechselt niemals die Growphase. Die Automatik setzt nur den Soll-VPD für die gemeldete Phase und Woche. Bei einer verlängerten Vegi- oder Blütephase bleibt ab der letzten konfigurierten Woche deren Sollwert konstant, ohne weitere wöchentliche Schreibbefehle oder vorzeitige Blütewerte. Trocknung: fester Sollwert (Standard 0,90 kPa) erst bei tatsächlich gemeldeter Trocknungsphase. Erfordert aktivierten HMAC-Backendzugriff.',
              'OFF by default. Only the ESP/operator changes the grow phase; the backend never advances it. Automation updates only the VPD target for the reported phase/week. When vegetative or flowering growth lasts longer than the configured plan, its last target holds without further weekly writes or early flowering values. Drying: one fixed target (default 0.90 kPa) only when the ESP actually reports drying. Requires backend HMAC writes.');
            document.getElementById('vpdAutoSaveBtn').textContent=vpdAutoText('Plan speichern','Save plan');
            document.getElementById('vpdAutoCancelBtn').textContent=vpdAutoText('Abbrechen','Cancel');
            dialog.querySelectorAll('[data-vpd-add]').forEach(b=>b.textContent=vpdAutoText('+ Woche','+ Week'));
            dialog.querySelectorAll('[data-vpd-remove]').forEach(b=>b.textContent=vpdAutoText('− Woche','− Week'));
            try{
              const res=await fetch(`/tents/${tent.id}/vpd-auto`,{cache:'no-store'});
              if(!res.ok)throw Error(`HTTP ${res.status}`);
              const response=await res.json();
              if(vpdAutoTentId!==tent.id)return;
              vpdAutoValues={vegetative:[...response.plan.vegetative],flowering:[...response.plan.flowering]};
              document.getElementById('vpdAutoDrying').value=Number(response.plan.drying ?? 0.90).toFixed(2);
              document.getElementById('vpdAutoEnabled').checked=!!response.plan.enabled;
              const last=response.lastApplied;
              document.getElementById('vpdAutoLast').textContent=last
                ?vpdAutoText('Letzter Abgleich: ','Last sync: ')+`${last.phase===3?vpdAutoText('Trocknung','Drying'):last.phase===1?vpdAutoText('Vegetativ','Vegetative'):vpdAutoText('Blüte','Flowering')}${last.phase===3?'':` · ${vpdAutoText('Woche','Week')} ${last.week}`} · ${Number(last.targetVPD).toFixed(2)} kPa (${response.lastStatus || '-'})`
                :vpdAutoText('Noch kein automatischer Abgleich.','No automated sync yet.');
              renderVpdAutoWeeks();
            }catch{
              document.getElementById('vpdAutoMsg').textContent=vpdAutoText('Plan konnte nicht geladen werden.','Unable to load plan.');
            }
          }
          function closeVpdAutoModal(){
            vpdAutoTentId=null;vpdAutoValues=null;
            document.getElementById('vpdAutoModal').style.display='none';
          }
          document.getElementById('vpdAutoCloseBtn')?.addEventListener('click',closeVpdAutoModal);
          document.getElementById('vpdAutoCancelBtn')?.addEventListener('click',closeVpdAutoModal);
          document.querySelectorAll('[data-vpd-add]').forEach(button=>button.addEventListener('click',()=>{
            const key=button.dataset.vpdAdd;if(!vpdAutoValues||vpdAutoValues[key].length>=20)return;
            vpdAutoValues[key].push(vpdAutoValues[key].at(-1));renderVpdAutoWeeks();
          }));
          document.querySelectorAll('[data-vpd-remove]').forEach(button=>button.addEventListener('click',()=>{
            const key=button.dataset.vpdRemove;if(!vpdAutoValues||vpdAutoValues[key].length<=1)return;
            vpdAutoValues[key].pop();renderVpdAutoWeeks();
          }));
          document.getElementById('vpdAutoSaveBtn')?.addEventListener('click',async()=>{
            if(!vpdAutoTentId||!vpdAutoValues)return;
            const id=vpdAutoTentId,button=document.getElementById('vpdAutoSaveBtn');
            const body={enabled:document.getElementById('vpdAutoEnabled').checked,
              vegetative:[...vpdAutoValues.vegetative],flowering:[...vpdAutoValues.flowering],
              drying:Number(document.getElementById('vpdAutoDrying').value)};
            if([...body.vegetative,...body.flowering,body.drying].some(v=>!Number.isFinite(v)||v<.5||v>3.5||Math.round(v*100)/100!==v) || !document.getElementById('vpdAutoDrying').value.trim()){
              document.getElementById('vpdAutoMsg').textContent=vpdAutoText('Bitte gültige Sollwerte zwischen 0,50 und 3,50 kPa mit maximal zwei Nachkommastellen eingeben.','Enter valid targets between 0.50 and 3.50 kPa (max two decimals).');
              return;
            }
            button.disabled=true;
            try{
              const res=await fetch(`/tents/${id}/vpd-auto`,{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
              const response=await res.json().catch(()=>({}));
              if(id!==vpdAutoTentId)return;
              if(!res.ok){
                document.getElementById('vpdAutoMsg').textContent=res.status===409
                  ?vpdAutoText('Bitte zuerst im Zelt die Backend Write API mit Controller-Adresse und HMAC-Schlüssel aktivieren.','Enable Backend Write API with controller URL and HMAC key for this tent first.')
                  :typeof response.detail==='string'?response.detail:vpdAutoText('Speichern fehlgeschlagen.','Save failed.');
                return;
              }
              document.getElementById('vpdAutoMsg').textContent=body.enabled
                ?vpdAutoText('Plan gespeichert. Übertragung beim nächsten gültigen ESP-Abgleich.','Saved. Sync at next valid ESP poll.')
                :vpdAutoText('Plan gespeichert. Automatik ist ausgeschaltet.','Saved. Automation is OFF.');
              document.getElementById('vpdAutoLast').textContent=body.enabled
                ?vpdAutoText('Nächster Abgleich offen.','Awaiting next sync.')
                :vpdAutoText('Automatik deaktiviert.','Automation disabled.');
            }catch{document.getElementById('vpdAutoMsg').textContent=vpdAutoText('Netzwerkfehler.','Network error.');}
            finally{button.disabled=false;}
          });

          async function saveIrrigationPlan(){
            const msg = document.getElementById('irPlanMsg');
            const enabledEl = document.getElementById('irPlanEnabled');
            const everyEl = document.getElementById('irPlanEveryDays');
            const offsetEl = document.getElementById('irPlanOffset');
            const lastRunDateEl = document.getElementById('irPlanLastRunDate');
            if (!currentPlanTentId || !enabledEl || !everyEl || !offsetEl || !lastRunDateEl) return;

            if(!Number.isInteger(irPlanRevision)) return;
            const savingTent=currentPlanTentId;
            const savingGeneration=irPlanGeneration;
            const payload = {
              expected_revision: irPlanRevision,
              enabled: !!enabledEl.checked,
              every_n_days: Math.max(1, Number(everyEl.value || 1)),
              offset_after_light_on_min: Math.max(0, Number(offsetEl.value || 0)),
              last_run_date: (lastRunDateEl.value || '').trim() || null,
            };

            try {
              const res = await fetch(`/tents/${currentPlanTentId}/irrigation-plan`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
              });
              if(savingTent!==currentPlanTentId||savingGeneration!==irPlanGeneration)return;
              if (!res.ok) {
                const err = await res.json().catch(()=>({}));
                if (msg) msg.textContent = irrigationMessage(err.detail?.code);
                return;
              }
              const confirmed = await res.json();
              irPlanRevision=confirmed.revision;
              lastRunDateEl.value=confirmed.last_run_date||'';
              document.getElementById('irPlanTransferBtn')?.remove();
              if (msg) msg.textContent = (localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Im ESP gespeichert.':'Saved on ESP.';
              await loadTents();
            } catch {
              if (msg) msg.textContent = 'Save failed.';
            }
          }

          document.getElementById('irPlanCloseBtn')?.addEventListener('click', closeIrrigationPlanModal);
          document.getElementById('irPlanCancelBtn')?.addEventListener('click', closeIrrigationPlanModal);
          document.getElementById('irPlanSaveBtn')?.addEventListener('click', saveIrrigationPlan);

          function resetTentEditor({close = false, clearMessage = true} = {}) {
            // Only clear local form state: no backend request, and no modification of saved tents.
            for (const id of ['tentName', 'tentUrl', 'tentRtsp', 'tentMainUser', 'tentMainPass',
                              'tentBackendControllerUrl', 'tentBackendHmacSecret']) {
              const field = document.getElementById(id);
              if (field) field.value = '';
            }
            for (const id of ['tentGrowlightPowerAlertEnabled', 'tentBackendWriteEnabled', 'tentBackendHmacSecretClear']) {
              const field = document.getElementById(id);
              if (field) field.checked = false;
            }
            document.getElementById('tentHeapAlertEnabled').checked = true;
            document.getElementById('tentGrowlightPowerDropW').value = '20';
            document.getElementById('tentMainPass').placeholder = 'Optional Shelly password';
            document.getElementById('tentBackendHmacSecret').placeholder = '64-char lowercase HMAC secret';
            clearPotStrainForm();
            clearSoilSensorForm();
            const save = document.getElementById('addTentBtn');
            save.removeAttribute('data-edit-id');
            save.textContent = tSetup('addTent');
            if (clearMessage) document.getElementById('tentMsg').textContent = '';
            const editor = document.getElementById('tentEditor');
            if (editor && close) editor.open = false;
          }

          document.getElementById('cancelTentBtn')?.addEventListener('click', () => resetTentEditor({close:true}));

          async function loadTents(){
            const list = document.getElementById('tentList');
            if (!list) return;
            try {
              const res = await fetch('/tents', { cache: 'no-store' });
              const tents = await res.json();
              setupTentsCache = Array.isArray(tents) ? tents : [];
              if (!Array.isArray(tents) || tents.length === 0) {
                list.innerHTML = '<div>No tents configured.</div>';
                return;
              }
              list.innerHTML = tents.map(t => {
                const p = t.irrigation_plan || {};
                const planTxt = p.enabled
                  ? `${tSetup('everyDays')}: ${Number(p.every_n_days || 1)} · ${tSetup('offsetAfterLight')}: ${Number(p.offset_after_light_on_min || 0)}`
                  : '-';
                const potTxt = formatPotStrains(t.pot_strains || {});
                const soilTxt = formatSoilSensors(t.soil_sensors || []);
                return `
                <article class="setup-tent-item">
                  <div class="setup-tent-heading"><span class="setup-tent-id">#${escapeSetupHtml(t.id)}</span><strong>${escapeSetupHtml(t.name)}</strong></div>
                  <div class="setup-tent-source">API: ${escapeSetupHtml(t.source_url)}</div>
                  <div class="setup-tent-actions">
                    <button data-edit-tent="${escapeSetupHtml(t.id)}">${escapeSetupHtml(tSetup('editTent'))}</button>
                    <button data-plan-tent="${escapeSetupHtml(t.id)}">${escapeSetupHtml(tSetup('irrigationPlan'))}</button>
                    <button data-vpd-auto="${escapeSetupHtml(t.id)}">${escapeSetupHtml(tSetup('vpdAuto'))}</button>
                    <button data-delete-tent="${escapeSetupHtml(t.id)}" style="background:linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28)); border-color:rgba(239,68,68,.45);">${escapeSetupHtml(tSetup('deleteTent'))}</button>
                  </div>
                  <details class="setup-tent-details"><summary>${escapeSetupHtml(tSetup('tentDetails'))}</summary>
                    <div>RTSP: ${escapeSetupHtml(t.rtsp_url || '-')}</div>
                    <div>Shelly Main Auth: ${(t.shelly_main_user || t.has_shelly_main_password) ? 'set' : '-'}</div>
                    <div>${escapeSetupHtml(tSetup('potStrains'))}: ${escapeSetupHtml(potTxt)}</div>
                    <div>${escapeSetupHtml(tSetup('soilSensors'))}: ${escapeSetupHtml(soilTxt)}</div>
                    <div>${escapeSetupHtml(tSetup('irrigationPlan'))}: ${escapeSetupHtml(planTxt)}</div>
                    <div>${escapeSetupHtml(tSetup('growlightPowerAlertStatus'))}: ${t.growlight_power_alert_enabled ? ('&gt; ' + Number(t.growlight_power_drop_w || 20) + ' W') : '-'}</div>
                    <div>${escapeSetupHtml(tSetup('backendWriteStatus'))}: ${t.backend_write_enabled ? (escapeSetupHtml(t.backend_controller_url || '-') + (t.has_backend_hmac_secret ? ' · HMAC set' : ' · HMAC missing')) : '-'}</div>
                    <div style="font-family:monospace; word-break:break-all;">${escapeSetupHtml(tSetup('apiHistoryPerTent'))}: /api/history?deviceId=${encodeURIComponent(String(t.id))}</div>
                  </details>
                </article>
              `;
              }).join('');

              list.querySelectorAll('button[data-edit-tent]').forEach(btn => {
                btn.addEventListener('click', () => {
                  const id = Number(btn.getAttribute('data-edit-tent'));
                  const tent = tents.find(x => x.id === id);
                  if (!tent) return;
                  document.getElementById('tentName').value = tent.name;
                  document.getElementById('tentUrl').value = tent.source_url;
                  document.getElementById('tentRtsp').value = tent.rtsp_url || '';
                  document.getElementById('tentMainUser').value = tent.shelly_main_user || '';
                  document.getElementById('tentMainPass').value = '';
                  document.getElementById('tentMainPass').placeholder = tent.has_shelly_main_password ? 'Stored - leave blank to keep' : 'Optional Shelly password';
                  document.getElementById('tentHeapAlertEnabled').checked = tent.heap_alert_enabled !== false;
                  document.getElementById('tentGrowlightPowerAlertEnabled').checked = !!tent.growlight_power_alert_enabled;
                  document.getElementById('tentGrowlightPowerDropW').value = Number(tent.growlight_power_drop_w || 20);
                  document.getElementById('tentBackendWriteEnabled').checked = !!tent.backend_write_enabled;
                  document.getElementById('tentBackendControllerUrl').value = tent.backend_controller_url || '';
                  document.getElementById('tentBackendHmacSecret').value = '';
                  document.getElementById('tentBackendHmacSecret').placeholder = tent.has_backend_hmac_secret ? 'Stored - leave blank to keep' : '64-char lowercase HMAC secret';
                  document.getElementById('tentBackendHmacSecretClear').checked = false;
                  fillPotStrainSelects(tent.pot_strains || {});
                  fillSoilSensorInputs(tent.soil_sensors || []);
                  document.getElementById('tentMsg').textContent = '';
                  document.getElementById('addTentBtn').setAttribute('data-edit-id', String(id));
                  document.getElementById('addTentBtn').textContent = tSetup('saveTent');
                  const editor = document.getElementById('tentEditor');
                  if (editor) { editor.open = true; editor.scrollIntoView({block:'start', behavior:'smooth'}); }
                });
              });
              list.querySelectorAll('button[data-vpd-auto]').forEach(btn => {
                btn.addEventListener('click', () => {
                  const id = Number(btn.getAttribute('data-vpd-auto'));
                  const tent = tents.find(item => item.id === id);
                  if (tent) openVpdAutoModal(tent);
                });
              });
              list.querySelectorAll('button[data-plan-tent]').forEach(btn => {
                btn.addEventListener('click', () => {
                  const id = Number(btn.getAttribute('data-plan-tent'));
                  const tent = tents.find(x => x.id === id);
                  if (!tent) return;
                  openIrrigationPlanModal(tent);
                });
              });
              list.querySelectorAll('button[data-delete-tent]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-delete-tent'));
                  const tent = tents.find(x => x.id === id);
                  if (!tent) return;
                  const ok = confirm(`Delete tent #${tent.id} ${tent.name}?`);
                  if (!ok) return;
                  try {
                    const res = await fetch(`/tents/${id}`, { method: 'DELETE' });
                    if (!res.ok) {
                      tentMsg.textContent = 'Delete failed.';
                      return;
                    }
                    tentMsg.textContent = 'Tent deleted.';
                    await loadTents();
                  } catch {
                    tentMsg.textContent = 'Delete failed.';
                  }
                });
              });
            } catch (e) {
              list.textContent = 'Failed to load tents.';
            }
          }

          function applyChartRangesI18n(){
            const de = langSel.value === 'de';
            const labels = de ? {
              chartRangesTitle:'Diagramme', chartTemperatureLabel:'Temperatur: Sollwert ± (°C)',
              chartHumidityLabel:'Luftfeuchte: Mindestbreite (Prozentpunkte)', chartVpdLabel:'VPD: Mindestbreite (kPa)',
              chartRangesHint:'0 = automatisch. Größere Ausschläge bleiben sichtbar. Gilt für alle Zelte in diesem Browser ab der nächsten Diagrammaktualisierung; Messwerte und Regelung bleiben unverändert. Temperaturbereiche werden für °F automatisch umgerechnet.', saveChartRangesBtn:'Speichern'
            } : {
              chartRangesTitle:'Charts', chartTemperatureLabel:'Temperature: target ± (°C)',
              chartHumidityLabel:'Humidity: minimum width (percentage points)', chartVpdLabel:'VPD: minimum width (kPa)',
              chartRangesHint:'0 = automatic. Larger excursions stay visible. Applies to all tents in this browser on the next chart refresh; measurements and control are unchanged. Temperature spans convert automatically for °F.', saveChartRangesBtn:'Save'
            };
            for (const [id,text] of Object.entries(labels)) document.getElementById(id).textContent=text;
          }

          function bindChartRangeSettings(){
            const fields = {temperature:'chartTemperatureRange',humidity:'chartHumidityRange',vpd:'chartVpdRange'};
            const initial = chartRangeSettings();
            for (const [key,id] of Object.entries(fields)) document.getElementById(id).value=initial[key];
            document.getElementById('chartRangesCard').addEventListener('submit', event=>{
              event.preventDefault();
              const message=document.getElementById('chartRangesMsg');
              const values={};
              for (const [key,id] of Object.entries(fields)) {
                const input=document.getElementById(id);
                if (!input.checkValidity() || input.value.trim()==='') { input.reportValidity(); return; }
                values[key]=Number(input.value);
              }
              try {
                localStorage.setItem('gt_chart_ranges',JSON.stringify(values));
                message.textContent=langSel.value==='de'?'Gespeichert.':'Saved.';
              } catch {
                message.textContent=langSel.value==='de'?'Speichern fehlgeschlagen.':'Save failed.';
              }
            });
          }
          bindChartRangeSettings();

          document.getElementById('saveBtn').addEventListener('click', () => {
            const theme = sel.value === 'light' ? 'light' : 'dark';
            const lang = langSel.value === 'de' ? 'de' : 'en';
            const unit = unitSel.value === 'F' ? 'F' : 'C';
            localStorage.setItem('gt_theme', theme);
            localStorage.setItem('gt_lang', lang);
            localStorage.setItem('gt_temp_unit', unit);
            applyTheme(theme);
            msg.textContent = 'Saved.';
          });

          document.getElementById('exportBackupBtn')?.addEventListener('click', async () => {
            const output = document.getElementById('backupMsg');
            try {
              const res = await fetch('/config/backup/export', {cache:'no-store'});
              if(!res.ok) {
                if(output) output.textContent = (langSel?.value==='de' ? 'Backup-Export fehlgeschlagen: ' : 'Backup export failed: ')+res.status;
                return;
              }
              const filename = /filename=([\\w.-]+)/i.exec(res.headers.get('content-disposition')||'')?.[1]
                || 'canopyops-backup.json';
              const blob = await res.blob();
              const objectUrl = URL.createObjectURL(blob);
              const link = document.createElement('a');
              link.href = objectUrl;link.download = filename;
              document.body.appendChild(link);link.click();link.remove();
              setTimeout(()=>URL.revokeObjectURL(objectUrl),1000);
              if(output)output.textContent = langSel?.value==='de'?'Backup heruntergeladen.':'Backup downloaded.';
            } catch {
              if(output)output.textContent=langSel?.value==='de'?'Backup-Export fehlgeschlagen.':'Backup export failed.';
            }
          });

          document.getElementById('importBackupBtn')?.addEventListener('click', async () => {
            const fileEl = document.getElementById('importBackupFile');
            const msgEl = document.getElementById('backupMsg');
            const f = fileEl?.files?.[0];
            if (!f) {
              if (msgEl) msgEl.textContent = 'Please select a backup JSON file.';
              return;
            }
            try {
              const txt = await f.text();
              const data = JSON.parse(txt);
              const res = await fetch('/config/backup/import', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(data),
              });
              const j = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (msgEl) msgEl.textContent = `Import failed: ${j?.detail || res.status}`;
                return;
              }
              if (msgEl) msgEl.textContent = `Import ok. Tents: ${j?.imported_tents ?? 0}`;
              await loadTents();
              await loadAuthConfigUi();
              await loadAdminUsers();
            } catch (e) {
              if (msgEl) msgEl.textContent = 'Import failed.';
            }
          });

          function escapeSetupHtml(value){
            return String(value ?? '')
              .replaceAll('&','&amp;')
              .replaceAll('<','&lt;')
              .replaceAll('>','&gt;')
              .replaceAll('"','&quot;')
              .replaceAll("'",'&#39;');
          }

          async function startAdmin2faEnrollment(adminId){
            const infoEl = adminsListEl?.querySelector(`[data-admin-2fa-info="${adminId}"]`);
            if (infoEl) infoEl.innerHTML = '';
            const res = await fetch(`/config/admins/${adminId}/2fa`, {
              method:'POST', headers:{'Content-Type':'application/json'},
              body: JSON.stringify({enabled:true, regenerate_recovery_codes:false})
            });
            const body = await res.json().catch(() => ({}));
            if (!res.ok) {
              if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || '2FA setup failed.';
              return;
            }
            if (!body?.pending_2fa) {
              if (adminsMsgEl) adminsMsgEl.textContent = body?.twofa_enabled ? '2FA already active.' : '2FA setup failed.';
              await loadAdminUsers();
              return;
            }
            if (!infoEl) return;
            const token = body.verify_token || '';
            const qr = body.qr_png_url || '';
            const recovery = Array.isArray(body.recovery_codes) ? body.recovery_codes : [];
            infoEl.innerHTML = `
              <div style="margin-bottom:8px;"><strong>2FA – ${escapeSetupHtml(body?.username || '')}</strong></div>
              <div style="margin-bottom:8px;"><img src="${escapeSetupHtml(qr)}" alt="2FA QR" style="width:180px;height:180px;border-radius:8px;border:1px solid rgba(148,163,184,.3);"/></div>
              ${recovery.length ? `<div><strong>Recovery Codes</strong><br><code style="white-space:pre-wrap;word-break:break-word;">${escapeSetupHtml(recovery.join('\\n'))}</code></div>` : ''}
              <div style="margin-top:8px;"><input data-admin-verify-code="${adminId}" placeholder="2FA Code" style="padding:8px 10px;border-radius:8px;width:180px;" /> <button data-admin-verify-btn="${adminId}">Verify</button></div>`;
            infoEl.querySelector(`[data-admin-verify-btn="${adminId}"]`)?.addEventListener('click', async () => {
              const code = (infoEl.querySelector(`[data-admin-verify-code="${adminId}"]`)?.value || '').trim();
              const vr = await fetch('/config/auth/2fa/verify', {
                method:'POST', headers:{'Content-Type':'application/json'},
                body: JSON.stringify({token, code})
              });
              const vb = await vr.json().catch(() => ({}));
              if (!vr.ok) {
                if (adminsMsgEl) adminsMsgEl.textContent = vb?.detail || '2FA verification failed.';
                return;
              }
              if (adminsMsgEl) adminsMsgEl.textContent = '2FA verified and enabled.';
              infoEl.innerHTML = '';
              await loadAdminUsers();
              await loadAuthConfigUi();
            });
          }

          async function loadAdminUsers(){
            if (!adminsListEl) return;
            try {
              const res = await fetch('/config/admins', {cache:'no-store'});
              const body = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (adminsOverviewEl) adminsOverviewEl.innerHTML = '';
                adminsListEl.textContent = `${tSetup('adminsTitle')}: ${body?.detail || `HTTP ${res.status}`}`;
                return;
              }
              const items = Array.isArray(body?.items) ? body.items : [];
              const currentAdminId = Number(body?.current_admin_id || 0);
              const activeItems = items.filter(a => !!a.enabled);
              if (adminsOverviewEl) {
                adminsOverviewEl.innerHTML = `<div class="admin-overview-title">${escapeSetupHtml(tSetup('adminOverviewTitle'))} (${activeItems.length})</div>` +
                  (activeItems.length ? activeItems.map(a => `<div class="admin-overview-row"><span>${escapeSetupHtml(a.username || '')}</span><span class="admin-status">${escapeSetupHtml(a.twofa_enabled ? tSetup('admin2faOn') : tSetup('admin2faOff'))}</span></div>`).join('') : `<div class="muted">${escapeSetupHtml(tSetup('adminOverviewNone'))}</div>`);
              }
              if (!items.length) {
                adminsListEl.innerHTML = `<div>${escapeSetupHtml(tSetup('adminNone'))}</div>`;
                return;
              }
              adminsListEl.innerHTML = items.map(a => {
                const isCurrent = Number(a.id) === currentAdminId;
                const twofaState = a.twofa_enabled ? tSetup('admin2faOn') : tSetup('admin2faOff');
                return `
                <div class="admin-account" data-admin-row="${a.id}">
                  <div class="admin-account-head">
                    <div class="admin-account-title">${escapeSetupHtml(a.username || '')}${isCurrent ? ` <span class="admin-status">· ${escapeSetupHtml(tSetup('adminCurrent'))}</span>` : ''}</div>
                    <div class="admin-status">${escapeSetupHtml(twofaState)}</div>
                  </div>
                  <div class="admin-fields">
                    <label><span class="admin-field-label">${escapeSetupHtml(tSetup('adminUsernameField'))}</span><input type="text" data-admin-username="${a.id}" value="${escapeSetupHtml(a.username || '')}" /></label>
                    <label><span class="admin-field-label">${escapeSetupHtml(tSetup('adminPasswordField'))}</span><input data-admin-password="${a.id}" type="password" autocomplete="new-password" placeholder="********" /></label>
                  </div>
                  <label style="display:flex;align-items:center;gap:5px;margin-top:8px;"><input type="checkbox" data-admin-enabled="${a.id}" ${a.enabled ? 'checked' : ''}/> ${escapeSetupHtml(tSetup('adminActive'))}</label>
                  <div class="admin-actions">
                    <button data-admin-save="${a.id}">${escapeSetupHtml(tSetup('adminSave'))}</button>
                    <button data-admin-2fa="${a.id}" data-admin-2fa-enabled="${a.twofa_enabled ? '1' : '0'}">${escapeSetupHtml(a.twofa_enabled ? tSetup('admin2faDisable') : tSetup('admin2faEnable'))}</button>
                    ${a.twofa_enabled ? `<button data-admin-recovery="${a.id}">${escapeSetupHtml(tSetup('adminRecovery'))}</button>` : ''}
                    ${isCurrent ? '' : `<button data-admin-delete="${a.id}" style="background:linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28));border-color:rgba(239,68,68,.45);">${escapeSetupHtml(tSetup('adminDelete'))}</button>`}
                  </div>
                  <div class="admin-2fa-panel" data-admin-2fa-info="${a.id}"></div>
                </div>`;
              }).join('');

              adminsListEl.querySelectorAll('button[data-admin-save]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-admin-save'));
                  const username = (adminsListEl.querySelector(`[data-admin-username="${id}"]`)?.value || '').trim();
                  const password = adminsListEl.querySelector(`[data-admin-password="${id}"]`)?.value || '';
                  const enabled = !!adminsListEl.querySelector(`[data-admin-enabled="${id}"]`)?.checked;
                  const res = await fetch(`/config/admins/${id}`, {
                    method:'PUT', headers:{'Content-Type':'application/json'},
                    body: JSON.stringify({username, password: password || null, enabled})
                  });
                  const body = await res.json().catch(() => ({}));
                  if (!res.ok) { if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || 'Save failed.'; return; }
                  if (adminsMsgEl) adminsMsgEl.textContent = 'Administrator saved.';
                  await loadAdminUsers();
                  await loadAuthConfigUi();
                });
              });

              adminsListEl.querySelectorAll('button[data-admin-delete]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-admin-delete'));
                  if (!confirm('Delete administrator?')) return;
                  const res = await fetch(`/config/admins/${id}`, {method:'DELETE'});
                  const body = await res.json().catch(() => ({}));
                  if (!res.ok) { if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || 'Delete failed.'; return; }
                  if (adminsMsgEl) adminsMsgEl.textContent = 'Administrator deleted.';
                  await loadAdminUsers();
                  await loadAuthConfigUi();
                });
              });

              adminsListEl.querySelectorAll('button[data-admin-2fa]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-admin-2fa'));
                  const active = btn.getAttribute('data-admin-2fa-enabled') === '1';
                  if (!active) {
                    await startAdmin2faEnrollment(id);
                    return;
                  }
                  if (!confirm('Disable 2FA for this administrator?')) return;
                  const res = await fetch(`/config/admins/${id}/2fa`, {
                    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({enabled:false})
                  });
                  const body = await res.json().catch(() => ({}));
                  if (!res.ok) { if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || '2FA update failed.'; return; }
                  if (adminsMsgEl) adminsMsgEl.textContent = '2FA disabled.';
                  await loadAdminUsers();
                  await loadAuthConfigUi();
                });
              });

              adminsListEl.querySelectorAll('button[data-admin-recovery]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-admin-recovery'));
                  const res = await fetch(`/config/admins/${id}/2fa`, {
                    method:'POST', headers:{'Content-Type':'application/json'},
                    body:JSON.stringify({enabled:true, regenerate_recovery_codes:true})
                  });
                  const body = await res.json().catch(() => ({}));
                  if (!res.ok) { if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || 'Recovery code update failed.'; return; }
                  const codes = Array.isArray(body?.recovery_codes) ? body.recovery_codes : [];
                  const infoEl = adminsListEl.querySelector(`[data-admin-2fa-info="${id}"]`);
                  if (infoEl) infoEl.innerHTML = codes.length
                    ? `<div><strong>Recovery Codes</strong><br><code style="white-space:pre-wrap;word-break:break-word;">${escapeSetupHtml(codes.join('\\n'))}</code></div>`
                    : '';
                  if (adminsMsgEl) adminsMsgEl.textContent = 'Recovery codes regenerated.';
                });
              });
            } catch {
              if (adminsOverviewEl) adminsOverviewEl.innerHTML = '';
              adminsListEl.textContent = 'Failed to load administrators.';
            }
          }

          async function loadGuestUsers(){
            if (!guestUsersListEl) return;
            try {
              const res = await fetch('/config/guests', { cache: 'no-store' });
              const body = await res.json().catch(() => ({}));
              const items = Array.isArray(body?.items) ? body.items : [];
              if (!items.length) {
                guestUsersListEl.innerHTML = '<div>No guest users configured.</div>';
                return;
              }
              guestUsersListEl.innerHTML = items.map(g => `
                <div style="padding:6px 0; border-bottom:1px solid var(--grid);">
                  <strong>${escapeSetupHtml(g.username)}</strong> · ${g.enabled ? 'enabled' : 'disabled'}<br>
                  <span style="opacity:.85">expires: ${escapeSetupHtml(g.expires_at ? String(g.expires_at).slice(0,16).replace('T',' ') : '-')}</span><br>
                  <button data-delete-guest="${escapeSetupHtml(g.id)}" style="margin-top:6px; background:linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28)); border-color:rgba(239,68,68,.45);">${escapeSetupHtml(tSetup('guestDelete'))}</button>
                </div>
              `).join('');
              guestUsersListEl.querySelectorAll('button[data-delete-guest]').forEach(btn => {
                btn.addEventListener('click', async () => {
                  const id = Number(btn.getAttribute('data-delete-guest'));
                  if (!id) return;
                  if (!confirm('Delete guest user?')) return;
                  const dr = await fetch(`/config/guests/${id}`, { method: 'DELETE' });
                  if (!dr.ok) { if (guestUsersMsgEl) guestUsersMsgEl.textContent = 'Delete failed.'; return; }
                  if (guestUsersMsgEl) guestUsersMsgEl.textContent = 'Guest user deleted.';
                  await loadGuestUsers();
                });
              });
            } catch {
              guestUsersListEl.textContent = 'Failed to load guest users.';
            }
          }

          async function loadAuthConfigUi(){
            if (!authEnabledEl || !authUsernameEl) return;
            try {
              const res = await fetch('/config/auth', { cache: 'no-store' });
              const cfg = await res.json();
              authEnabledEl.checked = true;
              authUsernameEl.value = cfg.username || 'admin';
              authHasPassword = !!cfg.has_password;
              if (authPasswordEl) authPasswordEl.value = '';
              if (authPasswordConfirmEl) authPasswordConfirmEl.value = '';
              if (auth2faEnabledEl) auth2faEnabledEl.checked = !!cfg.twofa_enabled;
              if (guestEnabledEl) guestEnabledEl.checked = !!cfg.guest_enabled;
              if (guestUsernameEl) guestUsernameEl.value = cfg.guest_username || '';
              if (guestExpiresAtEl) {
                const iso = (cfg.guest_expires_at || '').toString();
                guestExpiresAtEl.value = iso ? iso.slice(0,16) : '';
              }
              if (pushoverAppTokenEl) pushoverAppTokenEl.value = cfg.pushover_app_token || '';
              if (pushoverUserKeyEl) pushoverUserKeyEl.value = cfg.pushover_user_key || '';
              if (pushoverDeviceEl) pushoverDeviceEl.value = cfg.pushover_device || '';
              if (soilMoistureAlertEnabledEl) soilMoistureAlertEnabledEl.checked = cfg.soil_moisture_alert_enabled !== false;
              authUsernameEl.classList.remove('input-missing');
              authPasswordEl?.classList.remove('input-missing');
              authPasswordConfirmEl?.classList.remove('input-missing');
              if (twofaInfoEl) {
                const parts = [];
                parts.push(`Password set: ${cfg.has_password ? 'yes' : 'no'}.`);
                if (cfg.twofa_enabled) parts.push('2FA active.');
                auth2faInfoEl.innerHTML = parts.join('<br>');
              }
            } catch {
              if (authMsgEl) authMsgEl.textContent = 'Failed to load access settings.';
            }
          }

          document.getElementById('showAuthPassword')?.addEventListener('change', (ev) => {
            const inputType = ev.target.checked ? 'text' : 'password';
            if (authPasswordEl) authPasswordEl.type = inputType;
            if (authPasswordConfirmEl) authPasswordConfirmEl.type = inputType;
          });

          document.getElementById('showGuestPassword')?.addEventListener('change', (ev) => {
            if (!guestPasswordEl) return;
            guestPasswordEl.type = ev.target.checked ? 'text' : 'password';
          });

          authFormEl?.addEventListener('submit', (ev) => ev.preventDefault());

          function trimAuthUsernameInput(){
            if (!authUsernameEl) return '';
            const value = (authUsernameEl.value || '').trim();
            authUsernameEl.value = value;
            return value;
          }

          authUsernameEl?.addEventListener('blur', trimAuthUsernameInput);

          auth2faEnabledEl?.addEventListener('change', () => {
            if (auth2faEnabledEl.checked && authEnabledEl) authEnabledEl.checked = true;
          });

          function generateStrongPassword(len = 20){
            const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@$%*+-_';
            let out = '';
            if (window.crypto && window.crypto.getRandomValues) {
              const arr = new Uint32Array(len);
              window.crypto.getRandomValues(arr);
              for (let i = 0; i < len; i++) out += alphabet[arr[i] % alphabet.length];
            } else {
              for (let i = 0; i < len; i++) out += alphabet[Math.floor(Math.random() * alphabet.length)];
            }
            return out;
          }

          document.getElementById('genAuthPassBtn')?.addEventListener('click', () => {
            if (!authPasswordEl) return;
            const generated = generateStrongPassword(20);
            authPasswordEl.value = generated;
            if (authPasswordConfirmEl) authPasswordConfirmEl.value = generated;
            if (authMsgEl) authMsgEl.textContent = 'Password generated. Please save access settings.';
          });

          document.getElementById('genGuestPassBtn')?.addEventListener('click', () => {
            if (!guestPasswordEl) return;
            guestPasswordEl.value = generateStrongPassword(20);
            if (authMsgEl) authMsgEl.textContent = 'Guest password generated. Please save access settings.';
          });

          document.getElementById('save2faBtn')?.addEventListener('click', async () => {
            try {
              const pre = await fetch('/config/auth');
              let pcfg = await pre.json().catch(() => ({}));
              if (!pcfg?.enabled || !pcfg?.has_password) {
                const u = trimAuthUsernameInput();
                const p = authPasswordEl?.value || '';
                const pc = authPasswordConfirmEl?.value || '';
                if (!u || !p) {
                  if (twofaMsgEl) twofaMsgEl.textContent = 'Bitte zuerst Username + Passwort eintragen (Access), dann Save 2FA.';
                  return;
                }
                if (p !== pc) {
                  if (twofaMsgEl) twofaMsgEl.textContent = 'Passwort und Wiederholung stimmen nicht überein.';
                  return;
                }
                const bootstrap = await fetch('/config/auth', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ enabled: true, username: u, password: p, password_confirm: pc })
                });
                const bbody = await bootstrap.json().catch(() => ({}));
                if (!bootstrap.ok) {
                  if (twofaMsgEl) twofaMsgEl.textContent = bbody?.detail || 'Access setup failed.';
                  return;
                }
                pcfg = { enabled: true, username: u, has_password: true };
                authEnabledEl.checked = true;
              }

              const res = await fetch('/config/auth/2fa', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: !!auth2faEnabledEl?.checked, regenerate_recovery_codes: false })
              });
              const body = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (twofaMsgEl) twofaMsgEl.textContent = body?.detail || 'Failed to save 2FA settings.';
                return;
              }
              if (auth2faInfoEl) {
                const parts = [];
                if (body?.pending_2fa && (body?.qr_png_url || body?.otpauth_url)) {
                  pending2faToken = body?.verify_token || '';
                  const qr = body?.qr_png_url || '';
                  parts.push(`<div style="margin-bottom:8px;"><strong>2FA QR Code</strong><br><img src="${escapeSetupHtml(qr)}" alt="2FA QR" style="width:180px;height:180px;border-radius:8px;border:1px solid rgba(148,163,184,.3);"/></div>`);
                  if (Array.isArray(body?.recovery_codes) && body.recovery_codes.length) {
                    parts.push(`<div><strong>Recovery Codes</strong><br><code style="white-space:pre-wrap;word-break:break-word;">${escapeSetupHtml(body.recovery_codes.join('\\n'))}</code></div>`);
                  }
                  parts.push(`<div style="margin-top:8px;"><input id="verify2faCode" placeholder="2FA Code aus App" style="padding:8px 10px; border-radius:8px; width:220px;" /> <button id="verify2faBtn" style="margin-top:8px;">2FA verifizieren</button></div>`);
                  twofaInfoEl.innerHTML = parts.join('');
                  document.getElementById('verify2faBtn')?.addEventListener('click', async () => {
                    const code = (document.getElementById('verify2faCode')?.value || '').trim();
                    const vr = await fetch('/config/auth/2fa/verify', {
                      method:'POST', headers:{'Content-Type':'application/json'},
                      body: JSON.stringify({ token: pending2faToken, code })
                    });
                    const vb = await vr.json().catch(() => ({}));
                    if (!vr.ok) { if (twofaMsgEl) twofaMsgEl.textContent = vb?.detail || '2FA verify failed'; return; }
                    if (twofaMsgEl) twofaMsgEl.textContent = '2FA verified and enabled.';
                    await loadAuthConfigUi();
                  });
                  if (twofaMsgEl) twofaMsgEl.textContent = 'Scan QR, then enter app code to verify 2FA.';
                  return;
                }
                twofaInfoEl.innerHTML = '';
              }
              if (twofaMsgEl) twofaMsgEl.textContent = body?.twofa_enabled ? '2FA enabled.' : '2FA disabled.';
              await loadAuthConfigUi();
            } catch {
              if (twofaMsgEl) twofaMsgEl.textContent = 'Failed to save 2FA settings.';
            }
          });

          document.getElementById('saveRecoveryBtn')?.addEventListener('click', async () => {
            try {
              const res = await fetch('/config/auth/2fa', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled: !!auth2faEnabledEl?.checked, regenerate_recovery_codes: !!regenRecoveryCodesEl?.checked })
              });
              const body = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (recoveryMsgEl) recoveryMsgEl.textContent = body?.detail || 'Failed to save recovery settings.';
                return;
              }
              if (Array.isArray(body?.recovery_codes) && body.recovery_codes.length && twofaInfoEl) {
                twofaInfoEl.innerHTML = `<div><strong>Recovery Codes</strong><br><code style="white-space:pre-wrap;word-break:break-word;">${escapeSetupHtml(body.recovery_codes.join('\\n'))}</code></div>`;
              }
              if (regenRecoveryCodesEl) regenRecoveryCodesEl.checked = false;
              if (recoveryMsgEl) recoveryMsgEl.textContent = 'Recovery codes updated.';
            } catch {
              if (recoveryMsgEl) recoveryMsgEl.textContent = 'Failed to save recovery settings.';
            }
          });

          document.getElementById('saveGuestBtn')?.addEventListener('click', async () => {
            document.getElementById('saveAuthBtn')?.click();
          });

          document.getElementById('addAdminUserBtn')?.addEventListener('click', async () => {
            const username = (adminNewUsernameEl?.value || '').trim();
            const password = adminNewPasswordEl?.value || '';
            if (!username || !password) {
              if (adminsMsgEl) adminsMsgEl.textContent = 'Username and password are required.';
              return;
            }
            const res = await fetch('/config/admins', {
              method:'POST', headers:{'Content-Type':'application/json'},
              body:JSON.stringify({username, password, enabled:true})
            });
            const body = await res.json().catch(() => ({}));
            if (!res.ok) {
              if (adminsMsgEl) adminsMsgEl.textContent = body?.detail || 'Failed to add administrator.';
              return;
            }
            if (adminNewUsernameEl) adminNewUsernameEl.value = '';
            if (adminNewPasswordEl) adminNewPasswordEl.value = '';
            if (adminsMsgEl) adminsMsgEl.textContent = 'Administrator added.';
            await loadAdminUsers();
            await loadAuthConfigUi();
          });

          document.getElementById('addGuestUserBtn')?.addEventListener('click', async () => {
            try {
              const username = (guestNewUsernameEl?.value || '').trim();
              const password = (guestNewPasswordEl?.value || '');
              const expires = guestNewExpiresAtEl?.value ? new Date(guestNewExpiresAtEl.value).toISOString() : '';
              const enabled = guestNewEnabledEl ? !!guestNewEnabledEl.checked : true;
              const res = await fetch('/config/guests', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username, password, expires_at: expires, enabled }),
              });
              const body = await res.json().catch(() => ({}));
              if (!res.ok) { if (guestUsersMsgEl) guestUsersMsgEl.textContent = body?.detail || 'Failed to create guest user.'; return; }
              if (guestNewUsernameEl) guestNewUsernameEl.value = '';
              if (guestNewPasswordEl) guestNewPasswordEl.value = '';
              if (guestNewExpiresAtEl) guestNewExpiresAtEl.value = '';
              if (guestUsersMsgEl) guestUsersMsgEl.textContent = 'Guest user created.';
              await loadGuestUsers();
            } catch {
              if (guestUsersMsgEl) guestUsersMsgEl.textContent = 'Failed to create guest user.';
            }
          });

          async function loadTemperatureAlertConfigUi(){
            if (!temperatureAlertEnabledEl || !temperatureAlertThresholdEl) return;
            try {
              const res = await fetch('/config/temperature-alert', { cache: 'no-store' });
              const cfg = await res.json().catch(() => ({}));
              if (!res.ok) return;
              temperatureAlertEnabledEl.checked = !!cfg.enabled;
              const thresholdC = Number(cfg.threshold_c);
              const unit = temperatureAlertUnit();
              const thresholdDisplay = Number.isFinite(thresholdC)
                ? (unit === 'F' ? setupCToF(thresholdC) : thresholdC)
                : (unit === 'F' ? 86.0 : 30.0);
              temperatureAlertThresholdEl.value = thresholdDisplay.toFixed(1);
              temperatureAlertUiUnit = unit;
              updateTemperatureAlertThresholdUi(false);
            } catch {}
          }

          async function saveTemperatureAlertConfig(){
            if (!temperatureAlertEnabledEl || !temperatureAlertThresholdEl) return { ok: true };
            const unit = temperatureAlertUnit();
            const thresholdDisplay = Number(temperatureAlertThresholdEl.value);
            const minDisplay = unit === 'F' ? 32 : 0;
            const maxDisplay = unit === 'F' ? 176 : 80;
            if (!Number.isFinite(thresholdDisplay) || thresholdDisplay < minDisplay || thresholdDisplay > maxDisplay) {
              return { ok: false, detail: `${tSetup('temperatureAlertThreshold')}: ${minDisplay}–${maxDisplay} °${unit}` };
            }
            const thresholdC = unit === 'F' ? setupFToC(thresholdDisplay) : thresholdDisplay;
            const res = await fetch('/config/temperature-alert', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                enabled: !!temperatureAlertEnabledEl.checked,
                threshold_c: thresholdC,
                display_unit: unit,
              }),
            });
            const body = await res.json().catch(() => ({}));
            if (res.ok) {
              temperatureAlertEnabledEl.checked = !!body.enabled;
              const savedC = Number(body.threshold_c);
              temperatureAlertThresholdEl.value = (unit === 'F' ? setupCToF(savedC) : savedC).toFixed(1);
              temperatureAlertUiUnit = unit;
              updateTemperatureAlertThresholdUi(false);
            }
            return { ok: res.ok, detail: body?.detail || '' };
          }

          async function loadFloodAlertConfigUi(){
            if (!floodAlertEnabledEl) return;
            try {
              const res = await fetch('/config/flood-alert', { cache: 'no-store' });
              const cfg = await res.json().catch(() => ({}));
              if (res.ok) floodAlertEnabledEl.checked = !!cfg.enabled;
            } catch {}
          }

          async function saveFloodAlertConfig(){
            if (!floodAlertEnabledEl) return { ok: true };
            const res = await fetch('/config/flood-alert', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ enabled: !!floodAlertEnabledEl.checked }),
            });
            const body = await res.json().catch(() => ({}));
            if (res.ok) floodAlertEnabledEl.checked = !!body.enabled;
            return { ok: res.ok, detail: body?.detail || '' };
          }

          document.getElementById('savePushoverBtn')?.addEventListener('click', async () => {
            const msgEl = document.getElementById('pushoverMsg');
            const tempResult = await saveTemperatureAlertConfig();
            if (!tempResult.ok) {
              if (msgEl) msgEl.textContent = tempResult.detail || ((langSel?.value === 'de') ? 'Temperaturalarm konnte nicht gespeichert werden.' : 'Temperature alert could not be saved.');
              return;
            }
            const floodResult = await saveFloodAlertConfig();
            if (!floodResult.ok) {
              if (msgEl) msgEl.textContent = floodResult.detail || ((langSel?.value === 'de') ? 'Flood-Alarm konnte nicht gespeichert werden.' : 'Flood alert could not be saved.');
              return;
            }
            document.getElementById('saveAuthBtn')?.click();
            if (msgEl) msgEl.textContent = (langSel?.value === 'de') ? 'Pushover gespeichert.' : 'Pushover saved.';
          });

          async function loadAirSensorConfigUi(){
            if (!airSensorEnabledEl || !airSensorHostEl) return;
            try {
              const res = await fetch('/config/air-sensor', { cache: 'no-store' });
              const cfg = await res.json().catch(() => ({}));
              airSensorEnabledEl.checked = !!cfg.enabled;
              airSensorHostEl.value = cfg.host || '';
            } catch {
              if (airSensorMsgEl) airSensorMsgEl.textContent = tSetup('airSensorSaveFailed');
            }
          }

          document.getElementById('saveAirSensorBtn')?.addEventListener('click', async () => {
            if (!airSensorEnabledEl || !airSensorHostEl) return;
            try {
              const res = await fetch('/config/air-sensor', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                  enabled: !!airSensorEnabledEl.checked,
                  host: (airSensorHostEl.value || '').trim() || null,
                }),
              });
              const body = await res.json().catch(() => ({}));
              if (!res.ok) {
                if (airSensorMsgEl) airSensorMsgEl.textContent = body?.detail || tSetup('airSensorSaveFailed');
                return;
              }
              airSensorEnabledEl.checked = !!body.enabled;
              airSensorHostEl.value = body.host || '';
              if (airSensorMsgEl) airSensorMsgEl.textContent = tSetup('airSensorSaved');
            } catch {
              if (airSensorMsgEl) airSensorMsgEl.textContent = tSetup('airSensorSaveFailed');
            }
          });

          document.getElementById('saveAuthBtn')?.addEventListener('click', async () => {
            if (!authEnabledEl || !authUsernameEl || !authPasswordEl) return;

            authUsernameEl.classList.remove('input-missing');
            authPasswordEl.classList.remove('input-missing');
            authPasswordConfirmEl?.classList.remove('input-missing');

            const trimmedUsername = trimAuthUsernameInput();

            // Validate required fields when auth is enabled.
            if (authEnabledEl.checked) {
              let hasError = false;
              if (!trimmedUsername) {
                authUsernameEl.classList.add('input-missing');
                hasError = true;
              }
              const passwordValue = authPasswordEl.value || '';
              const passwordConfirmValue = authPasswordConfirmEl?.value || '';
              const wantsPasswordChange = passwordValue !== '' || passwordConfirmValue !== '';
              if (!authHasPassword && !passwordValue) {
                authPasswordEl.classList.add('input-missing');
                if (authPasswordConfirmEl) authPasswordConfirmEl.classList.add('input-missing');
                hasError = true;
              }
              if (wantsPasswordChange && passwordValue !== passwordConfirmValue) {
                authPasswordEl.classList.add('input-missing');
                if (authPasswordConfirmEl) authPasswordConfirmEl.classList.add('input-missing');
                if (authMsgEl) authMsgEl.textContent = 'Passwort und Wiederholung stimmen nicht überein.';
                return;
              }
              if (hasError) {
                if (authMsgEl) authMsgEl.textContent = 'Bitte fehlende Pflichtfelder ausfüllen.';
                return;
              }
            }

            try {
              const guestExpiresIso = guestExpiresAtEl?.value ? new Date(guestExpiresAtEl.value).toISOString() : null;
              const res = await fetch('/config/auth', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                  enabled: true,
                  username: trimmedUsername,
                  password: (authPasswordEl.value || authPasswordConfirmEl?.value) ? authPasswordEl.value : '',
                  password_confirm: (authPasswordEl.value || authPasswordConfirmEl?.value) ? (authPasswordConfirmEl?.value || '') : '',
                  guest_enabled: !!guestEnabledEl?.checked,
                  guest_username: (guestUsernameEl?.value || '').trim(),
                  guest_password: guestPasswordEl?.value || '',
                  guest_expires_at: guestExpiresIso,
                  pushover_app_token: (pushoverAppTokenEl?.value || '').trim(),
                  pushover_user_key: (pushoverUserKeyEl?.value || '').trim(),
                  pushover_device: (pushoverDeviceEl?.value || '').trim(),
                  soil_moisture_alert_enabled: !!soilMoistureAlertEnabledEl?.checked,
                })
              });
              const body = await res.json().catch(() => ({}));
              if (!res.ok) {
                const detail = body?.detail || 'Failed to save access settings.';
                if (String(detail).toLowerCase().includes('username')) authUsernameEl.classList.add('input-missing');
                if (String(detail).toLowerCase().includes('password')) {
                  authPasswordEl.classList.add('input-missing');
                  authPasswordConfirmEl?.classList.add('input-missing');
                }
                if (authMsgEl) authMsgEl.textContent = detail;
                return;
              }
              authPasswordEl.value = '';
              if (authPasswordConfirmEl) authPasswordConfirmEl.value = '';
              if (body?.has_password !== undefined) authHasPassword = !!body.has_password;
              if (guestPasswordEl) guestPasswordEl.value = '';
              authEnabledEl.checked = true;
              authUsernameEl.value = (body?.username || trimmedUsername || authUsernameEl.value || '').trim();
              if (guestEnabledEl) guestEnabledEl.checked = !!body?.guest_enabled;
              if (guestUsernameEl) guestUsernameEl.value = body?.guest_username || guestUsernameEl.value;
              if (guestExpiresAtEl && body?.guest_expires_at) guestExpiresAtEl.value = String(body.guest_expires_at).slice(0,16);
              if (pushoverAppTokenEl) pushoverAppTokenEl.value = body?.pushover_app_token || pushoverAppTokenEl.value;
              if (pushoverUserKeyEl) pushoverUserKeyEl.value = body?.pushover_user_key || pushoverUserKeyEl.value;
              if (pushoverDeviceEl) pushoverDeviceEl.value = body?.pushover_device || pushoverDeviceEl.value;
              if (soilMoistureAlertEnabledEl && body?.soil_moisture_alert_enabled !== undefined) soilMoistureAlertEnabledEl.checked = !!body.soil_moisture_alert_enabled;
              if (regenRecoveryCodesEl) regenRecoveryCodesEl.checked = false;

              if (auth2faInfoEl) {
                const parts = [];
                if (body?.pending_2fa && (body?.qr_png_url || body?.otpauth_url)) {
                  pending2faToken = body?.verify_token || '';
                  const qr = body?.qr_png_url || '';
                  parts.push(`<div style="margin-bottom:8px;"><strong>2FA QR Code</strong><br><img src="${escapeSetupHtml(qr)}" alt="2FA QR" style="width:180px;height:180px;border-radius:8px;border:1px solid rgba(148,163,184,.3);"/></div>`);
                  if (Array.isArray(body?.recovery_codes) && body.recovery_codes.length) {
                    parts.push(`<div><strong>Recovery Codes</strong><br><code style="white-space:pre-wrap;word-break:break-word;">${escapeSetupHtml(body.recovery_codes.join('\\n'))}</code></div>`);
                  }
                  parts.push(`<div style="margin-top:8px;"><input id="verify2faCode" placeholder="2FA Code aus App" style="padding:8px 10px; border-radius:8px; width:220px;" /> <button id="verify2faBtn" style="margin-top:8px;">2FA verifizieren</button></div>`);
                  auth2faInfoEl.innerHTML = parts.join('');
                  document.getElementById('verify2faBtn')?.addEventListener('click', async () => {
                    const code = (document.getElementById('verify2faCode')?.value || '').trim();
                    const vr = await fetch('/config/auth/2fa/verify', {
                      method:'POST', headers:{'Content-Type':'application/json'},
                      body: JSON.stringify({ token: pending2faToken, code })
                    });
                    const vb = await vr.json().catch(() => ({}));
                    if (!vr.ok) { if (authMsgEl) authMsgEl.textContent = vb?.detail || '2FA verify failed'; return; }
                    if (authMsgEl) authMsgEl.textContent = '2FA verified and enabled.';
                    await loadAuthConfigUi();
                  });
                } else {
                  auth2faInfoEl.innerHTML = '';
                }
              }

              if (body?.pending_2fa) {
                if (authMsgEl) authMsgEl.textContent = 'Scan QR, then enter app code to verify 2FA.';
                return;
              }

              if (authMsgEl) authMsgEl.textContent = 'Saved. Login required. Reloading...';
              setTimeout(() => { window.top.location.href = '/app?page=setup'; }, 250);
              return;
            } catch {
              if (authMsgEl) authMsgEl.textContent = 'Failed to save access settings.';
            }
          });

          document.getElementById('addTentBtn')?.addEventListener('click', async () => {
            const tentMsg = document.getElementById('tentMsg');
            const btn = document.getElementById('addTentBtn');
            const editId = Number(btn.getAttribute('data-edit-id') || '0');
            const name = (document.getElementById('tentName')?.value || '').trim();
            const source_url = (document.getElementById('tentUrl')?.value || '').trim();
            const rtsp_url = (document.getElementById('tentRtsp')?.value || '').trim();
            const shelly_main_user = (document.getElementById('tentMainUser')?.value || '').trim();
            const shelly_main_password = (document.getElementById('tentMainPass')?.value || '').trim();
            const heap_alert_enabled = document.getElementById('tentHeapAlertEnabled')?.checked !== false;
            const growlight_power_alert_enabled = !!document.getElementById('tentGrowlightPowerAlertEnabled')?.checked;
            const growlight_power_drop_w = Number(document.getElementById('tentGrowlightPowerDropW')?.value || 20);
            if (!Number.isFinite(growlight_power_drop_w) || growlight_power_drop_w < 1 || growlight_power_drop_w > 1000) {
              tentMsg.textContent = langSel?.value === 'de' ? 'Growlight-Warnschwelle muss zwischen 1 und 1000 W liegen.' : 'Growlight warning threshold must be between 1 and 1000 W.';
              return;
            }
            const backend_write_enabled = !!document.getElementById('tentBackendWriteEnabled')?.checked;
            const backend_controller_url = (document.getElementById('tentBackendControllerUrl')?.value || '').trim();
            const backend_hmac_secret = (document.getElementById('tentBackendHmacSecret')?.value || '').trim();
            const backend_hmac_secret_clear = !!document.getElementById('tentBackendHmacSecretClear')?.checked;
            const pot_strains = readPotStrainsFromForm();
            const soil_sensors = readSoilSensorsFromForm();
            const hasSoilSensors = soil_sensors.some(Boolean);
            let effectiveEditId = editId;
            let effectiveName = name;
            let effectiveSourceUrl = source_url;
            let effectiveRtspUrl = rtsp_url;
            let effectiveShellyMainUser = shelly_main_user;
            let effectiveHeapAlertEnabled = heap_alert_enabled;
            let effectiveGrowlightPowerAlertEnabled = growlight_power_alert_enabled;
            let effectiveGrowlightPowerDropW = growlight_power_drop_w;
            let effectiveBackendWriteEnabled = backend_write_enabled;
            let effectiveBackendControllerUrl = backend_controller_url;
            let effectiveBackendHmacSecretClear = backend_hmac_secret_clear;
            let effectivePotStrains = pot_strains;

            if ((!effectiveName || !effectiveSourceUrl) && hasSoilSensors) {
              const fallbackTent = effectiveEditId > 0
                ? setupTentsCache.find(t => Number(t.id) === effectiveEditId)
                : (setupTentsCache.length === 1 ? setupTentsCache[0] : null);
              if (fallbackTent) {
                effectiveEditId = Number(fallbackTent.id || effectiveEditId);
                effectiveName = effectiveName || String(fallbackTent.name || '').trim();
                effectiveSourceUrl = effectiveSourceUrl || String(fallbackTent.source_url || '').trim();
                effectiveRtspUrl = effectiveRtspUrl || String(fallbackTent.rtsp_url || '').trim();
                effectiveShellyMainUser = effectiveShellyMainUser || String(fallbackTent.shelly_main_user || '').trim();
                effectiveHeapAlertEnabled = fallbackTent.heap_alert_enabled !== false;
                effectiveGrowlightPowerAlertEnabled = !!fallbackTent.growlight_power_alert_enabled;
                effectiveGrowlightPowerDropW = Number(fallbackTent.growlight_power_drop_w || 20);
                effectiveBackendWriteEnabled = !!fallbackTent.backend_write_enabled;
                effectiveBackendControllerUrl = effectiveBackendControllerUrl || String(fallbackTent.backend_controller_url || '').trim();
                effectiveBackendHmacSecretClear = false;
                effectivePotStrains = {
                  ...(fallbackTent.pot_strains || {}),
                  ...pot_strains,
                };
              }
            }

            if (!effectiveName || !effectiveSourceUrl) {
              tentMsg.textContent = hasSoilSensors
                ? (setupTentsCache.length > 1
                  ? (langSel?.value === 'de' ? 'Bitte zuerst ein Zelt über Bearbeiten auswählen.' : 'Please edit a tent first.')
                  : (langSel?.value === 'de' ? 'Bitte Zeltname und Source URL angeben.' : 'Please provide name and source URL.'))
                : 'Please provide name and source URL.';
              return;
            }

            try {
              const url = effectiveEditId > 0 ? `/tents/${effectiveEditId}` : '/tents';
              const method = effectiveEditId > 0 ? 'PUT' : 'POST';

              const res = await fetch(url, {
                method,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                  name: effectiveName,
                  source_url: effectiveSourceUrl,
                  rtsp_url: effectiveRtspUrl,
                  shelly_main_user: effectiveShellyMainUser,
                  shelly_main_password,
                  heap_alert_enabled: effectiveHeapAlertEnabled,
                  growlight_power_alert_enabled: effectiveGrowlightPowerAlertEnabled,
                  growlight_power_drop_w: effectiveGrowlightPowerDropW,
                  backend_write_enabled: effectiveBackendWriteEnabled,
                  backend_controller_url: effectiveBackendControllerUrl,
                  backend_hmac_secret,
                  backend_hmac_secret_clear: effectiveBackendHmacSecretClear,
                  pot_strains: effectivePotStrains,
                  soil_sensors,
                })
              });

              if (!res.ok) {
                const err = await res.text();
                tentMsg.textContent = (editId > 0 ? 'Update failed: ' : 'Add failed: ') + err;
                return;
              }

              tentMsg.textContent = effectiveEditId > 0 ? 'Tent updated.' : 'Tent added.';
              resetTentEditor({clearMessage:false});
              await loadTents();
            } catch (e) {
              tentMsg.textContent = effectiveEditId > 0 ? 'Update failed.' : 'Add failed.';
            }
          });

          async function loadSetupNavTents(){
            const nav = document.getElementById('tentNavSetup');
            if (!nav) return;
            try {
              const res = await fetch('/tents', { cache: 'no-store' });
              const tents = await res.json();
              if (!Array.isArray(tents) || tents.length === 0) {
                nav.innerHTML = '';
                return;
              }

              const enriched = await Promise.all(tents.map(async (t) => {
                try {
                  const lr = await fetch(`/tents/${t.id}/latest`, { cache: 'no-store' });
                  if (!lr.ok) return { ...t, navName: t.name };
                  const lj = await lr.json();
                  const boxName = (lj?.latest?.['settings.ui.boxName'] || '').toString().trim();
                  return { ...t, navName: boxName || t.name };
                } catch {
                  return { ...t, navName: t.name };
                }
              }));

              nav.innerHTML = enriched
                .map(t => `<a class="navlink" href="/app?page=dashboard&tent=${encodeURIComponent(String(t.id))}">${escapeSetupHtml(t.navName)}</a>`)
                .join('');
            } catch (e) {
              nav.innerHTML = '';
            }
          }

          (async () => {
            try {
              const r = await fetch('/auth/whoami', { cache: 'no-store' });
              const j = await r.json().catch(() => ({}));
              setupIsGuest = (j?.role === 'guest');
            } catch {
              setupIsGuest = false;
            }

            applySetupGuestModeUi();

            if (setupIsGuest) {
              return;
            }

            await loadSetupStrainOptions();
            loadTents();
            loadSetupNavTents();
            loadAuthConfigUi();
            loadAdminUsers();
            loadTemperatureAlertConfigUi();
            loadFloodAlertConfigUi();
            loadAirSensorConfigUi();
            loadGuestUsers();
          })();
        </script>
      </body>
    </html>
    """.replace("__FAVICON_LINKS__", FAVICON_LINKS)


@app.get("/download/project.zip")
def download_project_zip(request: Request):
    require_admin(request)
    if not PROJECT_DOWNLOAD_ENABLED:
        raise HTTPException(status_code=404, detail="project download disabled")
    project_root = os.path.realpath(PROJECT_ROOT)
    # The standard Compose installation does not mount the host checkout.
    # Never silently return an empty ZIP when downloads are explicitly enabled
    # without a dedicated, reviewed project-data mount.
    if not os.path.isdir(project_root):
        raise HTTPException(status_code=503, detail="project download source not mounted")
    out_path = os.path.join(tempfile.gettempdir(), "growtent-backend-project.zip")

    skip_dirs = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules", ".idea", ".vscode"}
    skip_suffixes = {".pyc", ".pyo", ".log", ".key", ".pem", ".p12", ".pfx"}
    skip_names = {".env", ".env.local", ".env.production", ".env.development", "secrets.json"}

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for directory, dirs, files in os.walk(project_root, followlinks=False):
            # A project ZIP is a source archive, never an export of private
            # bind-mounted paths. Ignore symlinks and known local/secret dirs.
            dirs[:] = [name for name in dirs
                       if name.lower() not in skip_dirs
                       and not os.path.islink(os.path.join(directory, name))]
            for name in files:
                lowered = name.lower()
                if lowered in skip_names or lowered.startswith(".env.") or any(lowered.endswith(sfx) for sfx in skip_suffixes):
                    continue
                full = os.path.join(directory, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                rel = os.path.relpath(full, project_root)
                zf.write(full, rel)

    return FileResponse(out_path, media_type="application/zip", filename="growtent-backend-project.zip")


@app.get("/changelog", response_class=HTMLResponse)
def changelog_page():
    # Prefer the changelog bundled with the running image. PROJECT_ROOT may be
    # a host-mounted checkout that is older than the deployed container image.
    changelog_candidates = [
        "/app/CHANGELOG.md",
        os.path.join(PROJECT_ROOT, "CHANGELOG.md"),
    ]
    content = ""
    for changelog_path in changelog_candidates:
        try:
            with open(changelog_path, "r", encoding="utf-8") as f:
                content = (f.read() or "").strip()
            if content:
                break
        except Exception:
            continue

    if not content:
        content = (
            "# Changelog\n\n"
            "No local changelog file found in this deployment.\n\n"
            "- GitHub: https://github.com/syschelle/growtent-backend\n"
            "- Releases/Tags: https://github.com/syschelle/growtent-backend/tags\n"
        )

    def esc(x: str) -> str:
        return x.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    lines = content.splitlines()
    cards = []
    card_records = []
    current_title = ""
    current_body = []
    in_ul = False

    def add_line(html: str):
        nonlocal current_body
        current_body.append(html)

    def close_ul():
        nonlocal in_ul
        if in_ul:
            add_line("</ul>")
            in_ul = False

    def flush_card():
        nonlocal current_title, current_body
        close_ul()
        if current_title or current_body:
            title_html = f"<h2>{esc(current_title)}</h2>" if current_title else ""
            card_html = f"<section class='entry-card'>{title_html}{''.join(current_body)}</section>"
            cards.append(card_html)
            card_records.append((current_title, card_html))
        current_title = ""
        current_body = []

    for raw in lines:
        line = raw.rstrip("\n")
        if not line.strip():
            close_ul()
            continue

        if line.startswith("# "):
            # title handled separately at page header
            continue

        if line.startswith("## "):
            flush_card()
            current_title = line[3:]
            continue

        if line.startswith("### "):
            close_ul()
            t = line[4:]
            cls = ""
            tl = t.lower()
            if "frage" in tl:
                cls = "section-question"
            elif "antwort" in tl:
                cls = "section-answer"
            elif "änderung" in tl or "aenderung" in tl or "changes" in tl:
                cls = "section-changes"
            add_line(f"<h3 class='{cls}'>{esc(t)}</h3>")
            continue

        if line.startswith("- "):
            if not in_ul:
                add_line("<ul>")
                in_ul = True
            add_line(f"<li>{esc(line[2:])}</li>")
            continue

        close_ul()
        add_line(f"<p>{esc(line)}</p>")

    flush_card()
    rendered_cards = "\n".join(cards)

    release_records = [(title, html) for title, html in card_records if str(title).strip().lower().startswith("v")]

    def release_version_key(record):
        title = str(record[0]).strip()
        match = re.match(r"^v(\d+)(?:\.(\d+))?(?:\.(\d+))?", title, re.IGNORECASE)
        if not match:
            return (-1, -1, -1)
        return tuple(int(part or 0) for part in match.groups())

    # Sort explicitly so 'Recent releases' is correct even if a changelog file
    # is manually reordered.
    release_records.sort(key=release_version_key, reverse=True)
    release_cards = [html for _, html in release_records]
    recent_cards_html = "\n".join(release_cards[:6])
    older_cards_html = "\n".join(release_cards[6:])

    release_highlights_html = f"""
            <section class="about-hero">
              <div>
                <div class="eyebrow">GrowTent Backend</div>
                <h1>About</h1>
                <p class="hero-text">Monitoring, automation and alerting for one or more grow tents.</p>
              </div>
              <div class="version-badge">
                <span>Installed version</span>
                <strong>{esc(APP_VERSION)}</strong>
              </div>
            </section>

            <section class="about-section">
              <div class="section-heading">
                <div>
                  <h2>At a glance</h2>
                  <p>Current capabilities grouped by topic.</p>
                </div>
              </div>
              <div class="summary-grid">
                <article class="summary-card">
                  <div class="summary-icon">🔐</div>
                  <h3>Security & access</h3>
                  <p>Multiple administrators, optional per-user 2FA, guest access controls, hardened sessions and protected administrative endpoints.</p>
                </article>
                <article class="summary-card">
                  <div class="summary-icon">🚨</div>
                  <h3>Monitoring & alerts</h3>
                  <p>Pushover alerts for high temperature, low soil moisture and Shelly Flood water events with anti-spam state handling.</p>
                </article>
                <article class="summary-card">
                  <div class="summary-icon">🌱</div>
                  <h3>Sensors & irrigation</h3>
                  <p>BME280, DS18B20, ESP8266 soil moisture sensors, Shelly Flood Gen4 and board-aware irrigation pump handling.</p>
                </article>
                <article class="summary-card">
                  <div class="summary-icon">💾</div>
                  <h3>Data & portability</h3>
                  <p>Configuration backup/restore plus strain-library CSV import/export for transferring data between instances.</p>
                </article>
              </div>
            </section>

            <section class="about-section">
              <div class="section-heading">
                <div>
                  <h2>Recent releases</h2>
                  <p>The six newest releases are shown directly.</p>
                </div>
              </div>
              <div class="release-grid">{recent_cards_html}</div>
            </section>

            <section class="about-section history-section">
              <details>
                <summary>
                  <span>Older releases</span>
                  <span class="history-hint">Show complete version history</span>
                </summary>
                <div class="older-grid">{older_cards_html}</div>
              </details>
            </section>
    """


    tent_links_html = ""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name FROM tents ORDER BY id")
                rows = cur.fetchall()
                tent_links_html = "".join(
                    [f'<a class="navlink" href="/app?page=dashboard&tent={int(r[0])}">{esc(str(r[1]))}</a>' for r in rows]
                )
    except Exception:
        tent_links_html = ""

    return f"""
    <html>
      <head>
        <title>GrowTent About</title>
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        {FAVICON_LINKS}
        <style>
          :root {{ --bg:#0f172a; --text:#e2e8f0; --card:#1e293b; --muted:#94a3b8; --grid:rgba(148,163,184,.15); }}
          :root[data-theme='light'] {{ --bg:#eef2f5; --text:#0f172a; --card:#f8fafc; --muted:#475569; --grid:rgba(51,65,85,.18); }}
          body {{ font-family: Arial, sans-serif; margin:0; background:var(--bg); color:var(--text); }}
          .layout {{ display:flex; min-height:100vh; }}
          .sidebar {{ width:220px; background:var(--card); border-right:1px solid var(--grid); padding:16px; box-sizing:border-box; display:flex; flex-direction:column; }}
          .content {{ flex:1; padding:1.2rem; }}
          body.embed .layout {{ display:block; min-height:auto; }}
          body.embed .sidebar {{ display:none; }}
          body.embed .content {{ padding:.8rem; }}
          .navlink {{ display:block; padding:8px 10px; margin-bottom:8px; border-radius:8px; color:var(--text); text-decoration:none; }}
          .navlink.active {{ background:rgba(59,130,246,.2); }}
          .about-hero {{ display:flex; align-items:flex-start; justify-content:space-between; gap:20px; background:linear-gradient(135deg, color-mix(in srgb, var(--card) 92%, #2563eb 8%), var(--card)); border:1px solid var(--grid); border-radius:14px; padding:20px; margin-bottom:16px; box-shadow:0 2px 12px rgba(0,0,0,.14); }}
          .about-hero h1 {{ margin:.15rem 0 .35rem; font-size:1.8rem; }}
          .eyebrow {{ color:#60a5fa; text-transform:uppercase; letter-spacing:.08em; font-size:.75rem; font-weight:800; }}
          .hero-text {{ margin:0; color:var(--muted); line-height:1.45; }}
          .version-badge {{ min-width:140px; border:1px solid var(--grid); border-radius:12px; padding:10px 12px; background:rgba(15,23,42,.18); text-align:right; }}
          .version-badge span {{ display:block; color:var(--muted); font-size:.75rem; margin-bottom:3px; }}
          .version-badge strong {{ font-size:1.2rem; color:#93c5fd; }}
          .about-section {{ margin-bottom:16px; }}
          .section-heading {{ display:flex; justify-content:space-between; align-items:end; gap:12px; margin-bottom:8px; }}
          .section-heading h2 {{ margin:0; font-size:1.18rem; }}
          .section-heading p {{ margin:3px 0 0; color:var(--muted); font-size:.88rem; }}
          .summary-grid {{ display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; }}
          .summary-card {{ background:var(--card); border:1px solid var(--grid); border-radius:12px; padding:13px; box-shadow:0 2px 10px rgba(0,0,0,.1); }}
          .summary-icon {{ font-size:1.2rem; margin-bottom:6px; }}
          .summary-card h3 {{ margin:0 0 6px; font-size:.96rem; color:#93c5fd; }}
          .summary-card p {{ margin:0; color:var(--muted); font-size:.86rem; line-height:1.4; }}
          .release-grid {{ display:grid; grid-template-columns:1fr; gap:10px; }}
          .older-grid {{ display:grid; grid-template-columns:1fr; gap:10px; padding-top:10px; }}
          .entry-card {{ background:var(--card); border:1px solid var(--grid); border-radius:12px; padding:12px; box-shadow:0 2px 10px rgba(0,0,0,.1); }}
          .entry-card h2 {{ font-size:1.02rem; margin:.05rem 0 .45rem; color:#93c5fd; }}
          .entry-card h3 {{ font-size:.92rem; margin:.65rem 0 .2rem; color:#34d399; }}
          .entry-card p, .entry-card li {{ line-height:1.4; font-size:.88rem; }}
          .entry-card ul {{ margin:.15rem 0 .25rem 1.05rem; padding:0; }}
          .entry-card li + li {{ margin-top:.2rem; }}
          .history-section details {{ background:var(--card); border:1px solid var(--grid); border-radius:12px; padding:0 12px 12px; }}
          .history-section summary {{ cursor:pointer; list-style:none; display:flex; justify-content:space-between; gap:12px; align-items:center; padding:12px 0 0; font-weight:800; }}
          .history-section summary::-webkit-details-marker {{ display:none; }}
          .history-section summary::after {{ content:'▾'; color:#93c5fd; transition:transform .15s ease; }}
          .history-section details[open] summary::after {{ transform:rotate(180deg); }}
          .history-hint {{ color:var(--muted); font-size:.8rem; font-weight:500; margin-left:auto; }}
          .about-links {{ display:flex; justify-content:flex-end; margin-top:4px; }}
          .about-link {{ color:#93c5fd; text-decoration:none; font-size:.9rem; font-weight:700; }}
          .about-link:hover {{ text-decoration:underline; }}
          .section-question {{ color:#facc15; }}
          .section-answer {{ color:#22d3ee; }}
          .section-changes {{ color:#34d399; }}
          @media (max-width: 1024px) {{
            .layout {{ display:block; }}
            .sidebar {{ width:100%; border-right:none; border-bottom:1px solid var(--grid); }}
            .summary-grid {{ grid-template-columns:repeat(2,minmax(0,1fr)); }}
          }}
          @media (max-width: 640px) {{
            .content {{ padding:.8rem; }}
            .about-hero {{ flex-direction:column; padding:14px; }}
            .version-badge {{ text-align:left; min-width:0; width:100%; box-sizing:border-box; }}
            .summary-grid, .release-grid, .older-grid {{ grid-template-columns:1fr; }}
            .history-hint {{ display:none; }}
          }}
        </style>
      </head>
      <body>
        <script>
          const theme = localStorage.getItem('gt_theme') || 'dark';
          document.documentElement.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
          const isEmbed = new URLSearchParams(window.location.search).get('embed') === '1';
          if (isEmbed) document.body.classList.add('embed');
        </script>
        <div class="layout">
          <aside class="sidebar">
            <div style="font-size:.8rem; color:#94a3b8; margin-bottom:10px;">Navigation</div>
            {tent_links_html}
            <a class="navlink" href="/app?page=setup">Setup</a>
            <a class="navlink active" href="/app?page=changelog">About</a>
          </aside>
          <main class="content">
            {release_highlights_html}
            <div class="about-links">
              <a class="about-link" href="https://github.com/syschelle/growtent-backend" target="_blank" rel="noopener noreferrer">GitHub Repository ↗</a>
            </div>
          </main>
        </div>
      </body>
    </html>
    """




@app.get("/strain-library", response_class=HTMLResponse)
def strain_library_page(request: Request):
    if request.query_params.get("embed") != "1":
        return RedirectResponse(url="/app?page=strains", status_code=302)

    return """
    <!doctype html>
    <html lang="en">
      <head>
        <meta charset="utf-8" />
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        <title>CanopyOps Strains</title>
        __FAVICON_LINKS__
        <style>
          :root { --bg:#0f172a; --text:#e2e8f0; --card:#1e293b; --muted:#94a3b8; --grid:rgba(148,163,184,.18); --accent:#3b82f6; --danger:#ef4444; }
          :root[data-theme='light'] { --bg:#eef2f5; --text:#0f172a; --card:#f8fafc; --muted:#475569; --grid:rgba(51,65,85,.18); --accent:#2563eb; --danger:#dc2626; }
          * { box-sizing:border-box; }
          body { margin:0; font-family:Arial,sans-serif; background:var(--bg); color:var(--text); }
          main { padding:1rem; max-width:1200px; margin:0 auto; }
          h1 { margin:.1rem 0 .35rem; }
          .lead { color:var(--muted); margin:0 0 1rem; line-height:1.45; }
          .layout { display:grid; grid-template-columns:minmax(320px, 430px) 1fr; gap:14px; align-items:start; }
          .card { background:var(--card); border:1px solid var(--grid); border-radius:12px; padding:14px; box-shadow:0 2px 10px rgba(0,0,0,.12); }
          .form-grid { display:grid; grid-template-columns:1fr 1fr; gap:0 10px; }
          .form-grid .wide { grid-column:1 / -1; }
          .form-row { margin-bottom:12px; }
          .field-hint { color:var(--muted); font-size:.8rem; margin-top:5px; }
          label { display:block; font-weight:700; margin-bottom:5px; }
          input, select, textarea { width:100%; color:var(--text); background:var(--bg); border:1px solid var(--grid); border-radius:8px; padding:9px 10px; font:inherit; }
          textarea { min-height:90px; resize:vertical; }
          .actions { display:flex; gap:8px; flex-wrap:wrap; }
          button, .button { border:1px solid var(--grid); border-radius:8px; padding:8px 12px; color:var(--text); background:rgba(59,130,246,.2); cursor:pointer; font:inherit; text-decoration:none; }
          button.primary { background:var(--accent); color:#fff; border-color:transparent; }
          button.danger { background:rgba(239,68,68,.15); color:var(--danger); }
          button:disabled { opacity:.55; cursor:not-allowed; }
          .status { min-height:1.2rem; margin-top:10px; color:var(--muted); }
          .status.ok { color:#22c55e; }
          .status.error { color:var(--danger); }
          .list-head { display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:10px; }
          .list-head h2 { margin:0; font-size:1.1rem; }
          .count { color:var(--muted); font-size:.9rem; }
          .strain-list { display:grid; gap:10px; }
          .strain { border:1px solid var(--grid); border-radius:10px; padding:12px; }
          .strain-head { display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
          .strain h3 { margin:0; color:#93c5fd; overflow-wrap:anywhere; }
          .details { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:8px 14px; margin-top:10px; }
          .detail.wide { grid-column:1 / -1; }
          .detail-label { color:var(--muted); font-size:.8rem; }
          .detail-value { margin-top:3px; white-space:pre-wrap; overflow-wrap:anywhere; line-height:1.45; }
          .empty { color:var(--muted); text-align:center; padding:30px 10px; }
          .guest-note { display:none; margin-bottom:12px; color:var(--muted); }
          body.guest .editor { display:none; }
          body.guest .guest-note { display:block; }
          body.guest .strain-actions, body.guest .admin-only { display:none !important; }
          @media (max-width:780px) { .layout { grid-template-columns:1fr; } }
          @media (max-width:480px) { .form-grid, .details { grid-template-columns:1fr; } .form-grid .wide, .detail.wide { grid-column:auto; } }
        </style>
      </head>
      <body>
        <script>
          const theme = localStorage.getItem('gt_theme') || 'dark';
          document.documentElement.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
        </script>
        <main>
          <h1 id="pageTitle">Strains</h1>
          <p class="lead" id="pageLead"></p>
          <div class="guest-note" id="guestNote"></div>
          <div class="layout">
            <section class="card editor">
              <h2 id="formTitle"></h2>
              <form id="strainForm">
                <div class="form-grid">
                  <div class="form-row wide">
                    <label for="strainName" id="nameLabel"></label>
                    <input id="strainName" maxlength="200" required autocomplete="off" />
                  </div>
                  <div class="form-row wide">
                    <label for="strainGenetics" id="geneticsLabel"></label>
                    <select id="strainGenetics" required>
                      <option value="Sativa">Sativa</option>
                      <option value="Indica">Indica</option>
                      <option value="Sativa-hybrid">Sativa-hybrid</option>
                      <option value="Indica-hybrid">Indica-hybrid</option>
                      <option value="50/50">50/50</option>
                    </select>
                  </div>
                  <div class="form-row">
                    <label for="strainThc" id="thcLabel"></label>
                    <input id="strainThc" maxlength="100" />
                  </div>
                  <div class="form-row">
                    <label for="strainCbd" id="cbdLabel"></label>
                    <input id="strainCbd" maxlength="100" />
                  </div>
                  <div class="form-row wide">
                    <label for="strainFloweringWeeks" id="floweringWeeksLabel"></label>
                    <select id="strainFloweringWeeks" aria-describedby="floweringWeeksHint">
                      <option value="" id="floweringWeeksNone"></option>
                      <option value="short" id="floweringWeeksShort"></option>
                      <option value="medium" id="floweringWeeksMedium"></option>
                      <option value="long" id="floweringWeeksLong"></option>
                    </select>
                    <div class="field-hint" id="floweringWeeksHint"></div>
                  </div>
                  <div class="form-row wide">
                    <label for="strainEffects" id="effectsLabel"></label>
                    <textarea id="strainEffects" maxlength="2000"></textarea>
                  </div>
                  <div class="form-row wide">
                    <label for="strainAroma" id="aromaLabel"></label>
                    <textarea id="strainAroma" maxlength="2000"></textarea>
                  </div>
                </div>
                <div class="actions">
                  <button class="primary" type="submit" id="saveBtn"></button>
                  <button type="button" id="cancelBtn" style="display:none;"></button>
                </div>
                <div class="status" id="formStatus" aria-live="polite"></div>
              </form>
            </section>
            <section class="card">
              <div class="list-head">
                <h2 id="listTitle"></h2>
                <div class="actions">
                  <input type="file" id="importCsvFile" accept=".csv,text/csv" style="display:none;" />
                  <button type="button" id="importCsvBtn" class="admin-only"></button>
                  <a class="button" href="/strains.csv" id="downloadCsv"></a>
                  <span class="count" id="strainCount"></span>
                </div>
              </div>
              <div class="strain-list" id="strainList"></div>
            </section>
          </div>
        </main>
        <script>
          const I18N = {
            en: {
              title: 'Strains',
              lead: 'Manage the CSV-backed strain library centrally through the web interface.',
              guestNote: 'Guest mode: the strain library is read-only.',
              addTitle: 'Add strain',
              editTitle: 'Edit strain',
              name: 'Strain name',
              genetics: 'Genetics',
              thc: 'THC',
              cbd: 'CBD',
              floweringWeeks: 'Flowering time (weeks)',
              floweringWeeksHint: 'Optional: typical flowering duration in weeks.',
              floweringWeeksNone: 'Not specified',
              floweringWeeksShort: 'Short – up to 8 weeks',
              floweringWeeksMedium: 'Medium – 9–10 weeks',
              floweringWeeksLong: 'Long – from 11 weeks',
              effects: 'Effects',
              aroma: 'Aroma',
              list: 'Strain library',
              importCsv: 'Import CSV',
              downloadCsv: 'Download CSV',
              importSuccess: 'CSV imported: {created} added, {updated} updated, {unchanged} unchanged.',
              importError: 'Could not import the CSV file.',
              importInvalid: 'Invalid CSV: {detail}',
              save: 'Save',
              update: 'Update',
              cancel: 'Cancel',
              edit: 'Edit',
              remove: 'Delete',
              empty: 'No strains have been added yet.',
              countOne: '1 strain',
              countMany: '{count} strains',
              saved: 'Strain saved.',
              updated: 'Strain updated.',
              deleted: 'Strain deleted.',
              duplicate: 'A strain with this name already exists.',
              loadError: 'Could not load the strain library.',
              saveError: 'Could not save the strain.',
              deleteError: 'Could not delete the strain.',
              confirmDelete: 'Delete "{name}"?',
              required: 'Please enter a strain name.'
            },
            de: {
              title: 'Sorten',
              lead: 'Verwalte die CSV-basierte Sortenbibliothek zentral über das Webinterface.',
              guestNote: 'Gastmodus: Die Sortenbibliothek kann nur angesehen werden.',
              addTitle: 'Sorte hinzufügen',
              editTitle: 'Sorte bearbeiten',
              name: 'Sortenname',
              genetics: 'Genetik',
              thc: 'THC',
              cbd: 'CBD',
              floweringWeeks: 'Blütezeit (Wochen)',
              floweringWeeksHint: 'Optional: typische Blütezeit in Wochen.',
              floweringWeeksNone: 'Keine Angabe',
              floweringWeeksShort: 'Kurz – bis 8 Wochen',
              floweringWeeksMedium: 'Mittel – 9–10 Wochen',
              floweringWeeksLong: 'Lang – ab 11 Wochen',
              effects: 'Effekte',
              aroma: 'Aroma',
              list: 'Sortenbibliothek',
              importCsv: 'CSV importieren',
              downloadCsv: 'CSV herunterladen',
              importSuccess: 'CSV importiert: {created} neu, {updated} aktualisiert, {unchanged} unverändert.',
              importError: 'Die CSV-Datei konnte nicht importiert werden.',
              importInvalid: 'Ungültige CSV: {detail}',
              save: 'Speichern',
              update: 'Aktualisieren',
              cancel: 'Abbrechen',
              edit: 'Bearbeiten',
              remove: 'Löschen',
              empty: 'Es wurden noch keine Sorten hinzugefügt.',
              countOne: '1 Sorte',
              countMany: '{count} Sorten',
              saved: 'Sorte gespeichert.',
              updated: 'Sorte aktualisiert.',
              deleted: 'Sorte gelöscht.',
              duplicate: 'Eine Sorte mit diesem Namen existiert bereits.',
              loadError: 'Die Sortenbibliothek konnte nicht geladen werden.',
              saveError: 'Die Sorte konnte nicht gespeichert werden.',
              deleteError: 'Die Sorte konnte nicht gelöscht werden.',
              confirmDelete: '"{name}" löschen?',
              required: 'Bitte einen Sortennamen eingeben.'
            }
          };
          const lang = (localStorage.getItem('gt_lang') || ((navigator.language || 'en').toLowerCase().startsWith('de') ? 'de' : 'en')) === 'de' ? 'de' : 'en';
          const tr = (key) => (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key;
          const listEl = document.getElementById('strainList');
          const form = document.getElementById('strainForm');
          const nameEl = document.getElementById('strainName');
          const fieldElements = {
            name: nameEl,
            genetics: document.getElementById('strainGenetics'),
            thc: document.getElementById('strainThc'),
            cbd: document.getElementById('strainCbd'),
            flowering_weeks: document.getElementById('strainFloweringWeeks'),
            effects: document.getElementById('strainEffects'),
            aroma: document.getElementById('strainAroma')
          };
          const statusEl = document.getElementById('formStatus');
          const cancelBtn = document.getElementById('cancelBtn');
          const saveBtn = document.getElementById('saveBtn');
          const importCsvBtn = document.getElementById('importCsvBtn');
          const importCsvFile = document.getElementById('importCsvFile');
          let items = [];
          let editingId = null;
          let isGuest = false;

          function text(id, value){ const el = document.getElementById(id); if (el) el.textContent = value; }
          function applyI18n(){
            document.documentElement.lang = lang;
            text('pageTitle', tr('title'));
            text('pageLead', tr('lead'));
            text('guestNote', tr('guestNote'));
            text('nameLabel', tr('name'));
            text('geneticsLabel', tr('genetics'));
            text('thcLabel', tr('thc'));
            text('cbdLabel', tr('cbd'));
            text('floweringWeeksLabel', tr('floweringWeeks'));
            text('floweringWeeksHint', tr('floweringWeeksHint'));
            ['None', 'Short', 'Medium', 'Long'].forEach(suffix => text('floweringWeeks' + suffix, tr('floweringWeeks' + suffix)));

            text('effectsLabel', tr('effects'));
            text('aromaLabel', tr('aroma'));
            text('listTitle', tr('list'));
            text('importCsvBtn', tr('importCsv'));
            text('downloadCsv', tr('downloadCsv'));
            text('cancelBtn', tr('cancel'));
            text('formTitle', editingId ? tr('editTitle') : tr('addTitle'));
            text('saveBtn', editingId ? tr('update') : tr('save'));
          }
          function setStatus(message = '', type = ''){
            statusEl.textContent = message;
            statusEl.className = `status ${type}`.trim();
          }
          function resetForm(){
            editingId = null;
            form.reset();
            cancelBtn.style.display = 'none';
            setStatus('');
            applyI18n();
          }
          function startEdit(item){
            editingId = item.id;
            Object.entries(fieldElements).forEach(([field, element]) => {
              element.value = item[field] || '';
            });
            cancelBtn.style.display = 'inline-block';
            setStatus('');
            applyI18n();
            nameEl.focus();
          }
          function render(){
            const count = items.length;
            text('strainCount', count === 1 ? tr('countOne') : tr('countMany').replace('{count}', String(count)));
            listEl.replaceChildren();
            if (!count) {
              const empty = document.createElement('div');
              empty.className = 'empty';
              empty.textContent = tr('empty');
              listEl.appendChild(empty);
              return;
            }
            items.forEach(item => {
              const card = document.createElement('article');
              card.className = 'strain';
              const head = document.createElement('div');
              head.className = 'strain-head';
              const title = document.createElement('h3');
              title.textContent = item.name || '';
              const actions = document.createElement('div');
              actions.className = 'actions strain-actions';
              const edit = document.createElement('button');
              edit.type = 'button';
              edit.textContent = tr('edit');
              edit.addEventListener('click', () => startEdit(item));
              const remove = document.createElement('button');
              remove.type = 'button';
              remove.className = 'danger';
              remove.textContent = tr('remove');
              remove.addEventListener('click', () => removeItem(item));
              actions.append(edit, remove);
              head.append(title, actions);
              const details = document.createElement('div');
              details.className = 'details';
              const detailFields = [
                ['genetics', 'genetics', false],
                ['thc', 'thc', false],
                ['cbd', 'cbd', false],
                ['flowering_weeks', 'floweringWeeks', false],
                ['effects', 'effects', true],
                ['aroma', 'aroma', true]
              ];
              detailFields.forEach(([field, labelKey, wide]) => {
                if (!item[field]) return;
                const detail = document.createElement('div');
                detail.className = `detail${wide ? ' wide' : ''}`;
                const label = document.createElement('div');
                label.className = 'detail-label';
                label.textContent = tr(labelKey);
                const value = document.createElement('div');
                value.className = 'detail-value';
                value.textContent = field === 'flowering_weeks' ? tr(({short:'floweringWeeksShort', medium:'floweringWeeksMedium', long:'floweringWeeksLong'})[item[field]] || 'floweringWeeksNone') : item[field];
                detail.append(label, value);
                details.appendChild(detail);
              });
              card.append(head, details);
              listEl.appendChild(card);
            });
          }
          async function load(){
            try {
              const res = await fetch('/strains', { cache:'no-store' });
              if (!res.ok) throw new Error(`HTTP ${res.status}`);
              items = await res.json();
              render();
            } catch {
              listEl.innerHTML = '';
              const error = document.createElement('div');
              error.className = 'empty';
              error.textContent = tr('loadError');
              listEl.appendChild(error);
            }
          }
          async function removeItem(item){
            if (isGuest || !confirm(tr('confirmDelete').replace('{name}', item.name || ''))) return;
            try {
              const res = await fetch(`/strains/${item.id}`, { method:'DELETE' });
              if (!res.ok) throw new Error(`HTTP ${res.status}`);
              if (editingId === item.id) resetForm();
              await load();
              setStatus(tr('deleted'), 'ok');
            } catch {
              setStatus(tr('deleteError'), 'error');
            }
          }
          if (importCsvBtn && importCsvFile) {
            importCsvBtn.addEventListener('click', () => {
              if (isGuest) return;
              importCsvFile.value = '';
              importCsvFile.click();
            });
            importCsvFile.addEventListener('change', async () => {
              if (isGuest) return;
              const file = importCsvFile.files && importCsvFile.files[0];
              if (!file) return;
              importCsvBtn.disabled = true;
              setStatus('');
              try {
                const payload = await file.arrayBuffer();
                const res = await fetch('/strains/import.csv', {
                  method: 'POST',
                  headers: { 'Content-Type': 'text/csv; charset=utf-8' },
                  body: payload
                });
                const data = await res.json().catch(() => ({}));
                if (!res.ok) {
                  const detail = String(data?.detail || `HTTP ${res.status}`);
                  setStatus(tr('importInvalid').replace('{detail}', detail), 'error');
                  return;
                }
                await load();
                setStatus(
                  tr('importSuccess')
                    .replace('{created}', String(data.created ?? 0))
                    .replace('{updated}', String(data.updated ?? 0))
                    .replace('{unchanged}', String(data.unchanged ?? 0)),
                  'ok'
                );
              } catch {
                setStatus(tr('importError'), 'error');
              } finally {
                importCsvBtn.disabled = false;
                importCsvFile.value = '';
              }
            });
          }

          form.addEventListener('submit', async (event) => {
            event.preventDefault();
            if (isGuest) return;
            const payload = Object.fromEntries(
              Object.entries(fieldElements).map(([field, element]) => [field, element.value.trim()])
            );
            if (!payload.name) {
              setStatus(tr('required'), 'error');
              return;
            }
            saveBtn.disabled = true;
            try {
              const res = await fetch(editingId ? `/strains/${editingId}` : '/strains', {
                method: editingId ? 'PUT' : 'POST',
                headers: { 'Content-Type':'application/json' },
                body: JSON.stringify(payload)
              });
              if (!res.ok) {
                if (res.status === 409) {
                  setStatus(tr('duplicate'), 'error');
                  return;
                }
                throw new Error(`HTTP ${res.status}`);
              }
              const wasEditing = editingId !== null;
              resetForm();
              await load();
              setStatus(wasEditing ? tr('updated') : tr('saved'), 'ok');
            } catch {
              setStatus(tr('saveError'), 'error');
            } finally {
              saveBtn.disabled = false;
            }
          });
          cancelBtn.addEventListener('click', resetForm);

          (async () => {
            applyI18n();
            try {
              const res = await fetch('/auth/whoami', { cache:'no-store' });
              const user = await res.json();
              isGuest = user?.role === 'guest';
              document.body.classList.toggle('guest', isGuest);
            } catch {}
            await load();
          })();
        </script>
      </body>
    </html>
    """.replace("__FAVICON_LINKS__", FAVICON_LINKS)


@app.get("/grow-guide", response_class=HTMLResponse)
def grow_guide_page(request: Request):
    if request.query_params.get("embed") != "1":
        return RedirectResponse(url="/app?page=grow-guide", status_code=302)

    guide_assets = Path(__file__).resolve().parent / "static"
    template = (guide_assets / "grow-guide-page.html").read_text(encoding="utf-8")
    return (template.replace("__FAVICON_LINKS__", FAVICON_LINKS)
            .replace("__GUIDE_DE__", (guide_assets / "grow-guide-de.html").read_text(encoding="utf-8"))
            .replace("__GUIDE_EN__", (guide_assets / "grow-guide-en.html").read_text(encoding="utf-8")))


@app.get("/grow-profile", response_class=HTMLResponse)
def grow_profile_page(request: Request):
    token = request.cookies.get("caop_session")
    session = get_session(token)
    if not session or (session.get("role") or "") != "admin":
        raise HTTPException(status_code=403, detail="admin required")
    try:
        tent_id = int(request.query_params.get("tent") or 0)
    except (TypeError, ValueError):
        tent_id = 0
    if tent_id <= 0:
        return RedirectResponse(url="/app?page=dashboard", status_code=302)
    if request.query_params.get("embed") != "1":
        section = request.query_params.get("section")
        suffix = f"&section={section}" if section in ("temperature", "vpd", "profile") else ""
        return RedirectResponse(url=f"/app?page=grow-profile&tent={tent_id}{suffix}", status_code=302)

    return r"""
    <html>
      <head>
        <title>Grow-Profil</title>
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        __FAVICON_LINKS__
        <style>
          :root { --bg:#0f172a; --text:#e2e8f0; --card:#1e293b; --muted:#94a3b8; --grid:rgba(148,163,184,.18); --ok:#22c55e; --err:#ef4444; }
          :root[data-theme='light'] { --bg:#eef2f5; --text:#0f172a; --card:#f8fafc; --muted:#475569; --grid:rgba(51,65,85,.18); --ok:#15803d; --err:#b91c1c; }
          * { box-sizing:border-box; }
          body { margin:0; font-family:Arial,sans-serif; background:var(--bg); color:var(--text); }
          .content { max-width:860px; margin:0 auto; padding:16px; }
          .head { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; margin-bottom:14px; }
          h1 { margin:0 0 4px; font-size:1.55rem; }
          .muted { color:var(--muted); font-size:.88rem; }
          .back { display:inline-block; text-decoration:none; color:var(--text); border:1px solid var(--grid); border-radius:9px; padding:8px 11px; white-space:nowrap; }
          .card { background:var(--card); border:1px solid var(--grid); border-radius:12px; padding:14px; margin-bottom:12px; box-shadow:0 2px 8px rgba(0,0,0,.12); }
          #editor .card[hidden] { display:none !important; }
          .label { font-size:.86rem; color:var(--muted); margin-bottom:5px; font-weight:700; }
          .current { font-size:1rem; margin-bottom:10px; }
          .edit-row { display:grid; grid-template-columns:minmax(0,1fr); gap:9px; align-items:center; }
          .date-row { grid-template-columns:minmax(0,1fr) auto; }
          input, select { width:100%; min-height:42px; border:1px solid var(--grid); border-radius:9px; background:var(--bg); color:var(--text); padding:9px 10px; font-size:1rem; }
          button { min-height:42px; border:1px solid rgba(14,165,233,.45); border-radius:9px; background:linear-gradient(180deg,rgba(14,165,233,.24),rgba(2,132,199,.18)); color:var(--text); padding:9px 14px; font-weight:700; cursor:pointer; }
          button.delete { border-color:rgba(239,68,68,.55); background:rgba(239,68,68,.12); }
          button:disabled { opacity:.55; cursor:not-allowed; }
          .status { min-height:1.3em; margin:4px 0 12px; font-size:.9rem; }
          .save-row { display:flex; align-items:center; justify-content:flex-end; flex-wrap:wrap; gap:10px; padding-top:7px; }
          .save-row .hint { color:var(--muted); font-size:.85rem; flex:1 1 auto; }
          #saveProfileBtn { background:linear-gradient(180deg,rgba(14,165,233,.42),rgba(2,132,199,.26)); }
          #saveProfileBtn:disabled { background:var(--card); color:var(--muted); border-color:var(--grid); opacity:.8; }
          .pending-delete { border-color:rgba(239,68,68,.75) !important; }
          .pending-delete-label { color:var(--err); font-weight:700; }
          .status.ok { color:var(--ok); }
          .status.err { color:var(--err); }
          .notice { display:none; }
          body.modal-editor { background:transparent; }
          /* Only the embedded modal is condensed; bookmarked standalone pages stay unchanged. */
          body.modal-editor .content { max-width:none; padding:2px; }
          body.modal-editor .head { display:none; }
          body.modal-editor #editor { display:grid; gap:7px; }
          body.modal-editor .card {
            display:grid;
            grid-template-columns:minmax(135px,.8fr) minmax(0,1.7fr);
            grid-template-rows:auto auto;
            align-items:center;
            column-gap:12px; row-gap:2px;
            box-shadow:none; margin:0; padding:9px 11px;
          }
          body.modal-editor .label { grid-column:1; grid-row:1; margin:0; font-size:.82rem; }
          body.modal-editor .current { grid-column:1; grid-row:2; margin:0; font-size:.85rem; }
          body.modal-editor .edit-row { grid-column:2; grid-row:1 / span 2; min-width:0; gap:6px; }
          body.modal-editor input, body.modal-editor select { min-height:36px; padding:6px 9px; font-size:.93rem; }
          body.modal-editor button { min-height:36px; padding:6px 10px; font-size:.87rem; white-space:nowrap; }
          body.modal-editor .status { min-height:0; margin:0 0 7px; }
          body.modal-editor .status:empty { display:none; }
          body.modal-editor .notice { display:none; margin:0; }
          body.modal-editor .save-row { padding:7px 1px 1px; }
          body.modal-editor .save-row button { min-height:40px; }
          @media (max-width:640px) {
            .content { padding:10px; }
            .head { align-items:center; }
            h1 { font-size:1.3rem; }
            body:not(.modal-editor) .edit-row { grid-template-columns:1fr; }
            body:not(.modal-editor) .date-row { grid-template-columns:minmax(0,1fr) auto; }
            body:not(.modal-editor) .save-row button { width:100%; }
            body:not(.modal-editor) .save-row .hint { flex-basis:100%; }
          }
          /* Embedded dialog switches to stacked rows only when space is genuinely narrow. */
          @media (max-width:530px) {
            body.modal-editor .card {
              grid-template-columns:minmax(0,1fr) auto;
              column-gap:8px; row-gap:6px; padding:9px;
            }
            body.modal-editor .label { grid-column:1; grid-row:1; }
            body.modal-editor .current { grid-column:2; grid-row:1; text-align:right; }
            body.modal-editor .edit-row {
              grid-column:1 / -1; grid-row:2;
              grid-template-columns:minmax(0,1fr);
            }
            body.modal-editor .edit-row button { width:auto; }
            body.modal-editor input, body.modal-editor select, body.modal-editor button { min-height:40px; }
            body.modal-editor .date-row {
              grid-template-columns:minmax(0,1fr) auto;
            }
          }
          @media (max-width:420px) {
            body.modal-editor .date-row { grid-template-columns:minmax(0,1fr) auto; }
            body.modal-editor .save-row { align-items:stretch; }
            body.modal-editor .save-row .hint { flex-basis:100%; }
            body.modal-editor #saveProfileBtn { width:100%; }
          }
        </style>
      </head>
      <body>
        <script>
          const theme = localStorage.getItem('gt_theme') || 'dark';
          document.documentElement.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
        </script>
        <main class="content">
          <div class="head">
            <div>
              <h1 id="pageTitle">Grow-Profil</h1>
              <div id="tentName" class="muted">-</div>
            </div>
            <a id="backBtn" class="back" href="#">← Dashboard</a>
          </div>

          <div id="pageStatus" class="status"></div>
          <div id="notReady" class="card notice"></div>
          <div id="editor">
            <section class="card" data-profile-field="targetTemperature">
              <div class="label" id="tempLabel">Solltemperatur</div>
              <div class="current"><span id="currentLabelTemp">Aktuell:</span> <strong id="tempCurrent">-</strong> °C</div>
              <div class="edit-row">
                <input id="tempInput" type="number" min="18" max="30" step="0.5" inputmode="decimal" />
              </div>
            </section>

            <section class="card" data-profile-field="targetVPD">
              <div class="label" id="vpdLabel">Soll-VPD</div>
              <div class="current"><span id="currentLabelVpd">Aktuell:</span> <strong id="vpdCurrent">-</strong> kPa</div>
              <div class="edit-row">
                <input id="vpdInput" type="number" min="0.5" max="3.5" step="0.01" inputmode="decimal" />
              </div>
            </section>

            <section class="card" data-profile-field="currentPhase">
              <div class="label" id="phaseLabel">Phase</div>
              <div class="current"><span id="currentLabelPhase">Aktuell:</span> <strong id="phaseCurrent">-</strong></div>
              <div class="edit-row">
                <select id="phaseInput">
                  <option value="1">1 – Wachstum</option>
                  <option value="2">2 – Blüte</option>
                  <option value="3">3 – Trocknung</option>
                </select>
              </div>
            </section>

            <section class="card" data-profile-field="floweringStart">
              <div class="label" id="flowerLabel">Blütestart</div>
              <div class="current"><span id="currentLabelFlower">Aktuell:</span> <strong id="flowerCurrent">-</strong></div>
              <div class="edit-row date-row">
                <input id="flowerInput" type="date" />
                <button type="button" class="delete" data-delete="floweringStart" id="flowerDelete">Löschen</button>
              </div>
            </section>

            <section class="card" data-profile-field="dryingStart">
              <div class="label" id="dryLabel">Trocknungsstart</div>
              <div class="current"><span id="currentLabelDry">Aktuell:</span> <strong id="dryCurrent">-</strong></div>
              <div class="edit-row date-row">
                <input id="dryInput" type="date" />
                <button type="button" class="delete" data-delete="dryingStart" id="dryDelete">Löschen</button>
              </div>
            </section>
            <div class="save-row">
              <span id="pendingChanges" class="hint" aria-live="polite"></span>
              <button type="button" id="saveProfileBtn" disabled>Änderungen speichern</button>
            </div>
          </div>
        </main>
        <script>
          const qs = new URLSearchParams(window.location.search);
          if (qs.get('modal') === '1') {
            document.body.classList.add('modal-editor');
            document.addEventListener('keydown', (event) => {
              if (event.key === 'Escape' && window.parent !== window) {
                event.preventDefault();
                window.parent.postMessage({type:'grow-profile-modal-close'}, window.location.origin);
              }
            });
          }
          let editorReady=false;
          let reportEditorReady=()=>{};
          // Keep the parent dialog hidden until loaded data and scoped fields have their final layout.
          if (document.body.classList.contains('modal-editor') && window.parent !== window) {
            const content = document.querySelector('.content');
            const reportHeight = () => {
              if (!content) return;
              window.parent.postMessage({
                type:'grow-profile-modal-height',
                ready:editorReady, view:qs.get('view')||'',
                height:Math.ceil(content.getBoundingClientRect().height) + 4
              }, window.location.origin);
            };
            reportEditorReady=()=>{editorReady=true;requestAnimationFrame(reportHeight);};
            if (window.ResizeObserver && content) new ResizeObserver(reportHeight).observe(content);
            window.addEventListener('load', reportHeight);
            window.addEventListener('resize', reportHeight);
            requestAnimationFrame(reportHeight);
          }
          const requestedSection = qs.get('section');
          const editSection = ['temperature','vpd','profile'].includes(requestedSection) ? requestedSection : 'all';
          function allowsField(field){
            if(editSection==='temperature') return field==='targetTemperature';
            if(editSection==='vpd') return field==='targetVPD';
            if(editSection==='profile') return ['currentPhase','floweringStart','dryingStart'].includes(field);
            return true;
          }
          document.querySelectorAll('[data-profile-field]').forEach(card=>{card.hidden=!allowsField(card.dataset.profileField);});
          const tentId = Number(qs.get('tent') || '0');
          const lang = (localStorage.getItem('gt_lang') || 'de') === 'en' ? 'en' : 'de';
          let original = {};
          const T = {
            de: {
              title:'Grow-Profil', back:'← Dashboard', current:'Aktuell:', temp:'Solltemperatur', vpd:'Soll-VPD', phase:'Phase', flower:'Blütestart', dry:'Trocknungsstart',
              save:'Änderungen speichern', del:'Löschen', undo:'Rückgängig', noChanges:'Keine Änderungen', changeCount:'Änderungen:', deleteMarked:'Zum Löschen vorgemerkt – erst beim Speichern wird der Wert gelöscht.', dateDeleteExplicit:'Ein vorhandenes Datum nur über „Löschen“ entfernen.', loading:'Werte werden geladen …', loaded:'', sending:'Wird gesendet …', saved:'Gespeichert und vom Controller bestätigt.',
              denied:'Nur Administratoren dürfen Grow-Einstellungen ändern.', notReady:'Die Backend Write API ist für dieses Zelt noch nicht vollständig eingerichtet. Bitte zuerst unter Setup die Controller-Adresse und das HMAC-Secret konfigurieren.',
              chooseDate:'Bitte zuerst ein Datum auswählen.', invalidValue:'Bitte einen gültigen Wert eingeben.', invalidTempStep:'Solltemperatur nur in 0,5-°C-Schritten von 18,0 bis 30,0 °C einstellen.', invalidVpdStep:'Soll-VPD nur in 0,01-kPa-Schritten von 0,5 bis 3,5 kPa einstellen.', deleteConfirm:'Diesen Datumswert wirklich löschen?',
              p1:'Wachstum', p2:'Blüte', p3:'Trocknung', loadFailed:'Werte konnten nicht geladen werden.'
            },
            en: {
              title:'Grow profile', back:'← Dashboard', current:'Current:', temp:'Target temperature', vpd:'Target VPD', phase:'Phase', flower:'Flowering start', dry:'Drying start',
              save:'Save changes', del:'Delete', undo:'Undo', noChanges:'No changes', changeCount:'Changes:', deleteMarked:'Marked for deletion – the value is only deleted when you save.', dateDeleteExplicit:'Use Delete to remove an existing date.', loading:'Loading values …', loaded:'', sending:'Sending …', saved:'Saved and confirmed by the controller.',
              denied:'Only administrators may change grow settings.', notReady:'The Backend Write API is not fully configured for this tent. Configure the controller address and HMAC secret in Setup first.',
              chooseDate:'Select a date first.', invalidValue:'Enter a valid value.', invalidTempStep:'Set target temperature only in 0.5 °C steps from 18.0 to 30.0 °C.', invalidVpdStep:'Set target VPD only in 0.01 kPa steps from 0.5 to 3.5 kPa.', deleteConfirm:'Delete this date value?',
              p1:'Vegetative', p2:'Flowering', p3:'Drying', loadFailed:'Values could not be loaded.'
            }
          }[lang];
          const $ = id => document.getElementById(id);
          function setText(id, value){ const el=$(id); if(el) el.textContent=value; }
          function setStatus(text='', kind=''){
            const el=$('pageStatus'); if(!el) return;
            el.textContent=text; el.className='status' + (kind ? ` ${kind}` : '');
          }
          function phaseText(v){ return Number(v)===1 ? `1 – ${T.p1}` : Number(v)===2 ? `2 – ${T.p2}` : Number(v)===3 ? `3 – ${T.p3}` : '-'; }
          function formatDate(v){
            if(!v) return '-';
            const m=String(v).match(/^(\d{4})-(\d{2})-(\d{2})$/);
            return m ? (lang==='de' ? `${m[3]}.${m[2]}.${m[1]}` : `${m[1]}-${m[2]}-${m[3]}`) : String(v);
          }
          function applyI18n(){
            setText('pageTitle',editSection==='temperature'?T.temp:editSection==='vpd'?T.vpd:T.title); setText('backBtn',T.back);
            setText('tempLabel',T.temp); setText('vpdLabel',T.vpd); setText('phaseLabel',T.phase); setText('flowerLabel',T.flower); setText('dryLabel',T.dry);
            ['Temp','Vpd','Phase','Flower','Dry'].forEach(x=>setText(`currentLabel${x}`,T.current));
            setText('saveProfileBtn',T.save);
            setText('pendingChanges',T.noChanges);
            ['flowerDelete','dryDelete'].forEach(x=>setText(x,T.del));
            $('phaseInput').options[0].text=`1 – ${T.p1}`; $('phaseInput').options[1].text=`2 – ${T.p2}`; $('phaseInput').options[2].text=`3 – ${T.p3}`;
          }
          function detailText(body, fallback){
            const detail=body?.detail;
            if(detail && typeof detail==='object') return detail.message || detail.code || fallback;
            return detail || body?.error || fallback;
          }
          let busy=false;
          let profileLoaded=false;
          let vpdDirty=false;
          const pendingDeletes=new Set();
          const dateInputs={floweringStart:'flowerInput',dryingStart:'dryInput'};
          const dateButtons={floweringStart:'flowerDelete',dryingStart:'dryDelete'};
          function syncDateActions(){
            for(const [field,buttonId] of Object.entries(dateButtons)){
              const btn=$(buttonId);
              const marked=pendingDeletes.has(field);
              btn.textContent=marked?T.undo:T.del;
              btn.classList.toggle('pending-delete',marked);
              btn.disabled=busy||(!marked&&!original?.[field]);
              $(dateInputs[field]).classList.toggle('pending-delete',marked);
            }
          }
          function setBusy(next){
            busy=next;
            document.querySelectorAll('#editor input, #editor select').forEach(el=>{el.disabled=busy;});
            syncDateActions();
            updateChanges();
          }
          function fill(state){
            original={...(state||{})};
            pendingDeletes.clear();
            profileLoaded=true;vpdDirty=false;
            const temp=Number(state?.targetTemperature), vpd=Number(state?.targetVPD), phase=Number(state?.currentPhase||1);
            setText('tempCurrent',Number.isFinite(temp)?temp.toFixed(1):'-'); $('tempInput').value=Number.isFinite(temp)?temp:'';
            setText('vpdCurrent',Number.isFinite(vpd)?vpd.toFixed(2):'-'); $('vpdInput').value=Number.isFinite(vpd)?vpd.toFixed(2):'';
            setText('phaseCurrent',phaseText(phase)); $('phaseInput').value=String([1,2,3].includes(phase)?phase:1);
            setText('flowerCurrent',formatDate(state?.floweringStart)); $('flowerInput').value=state?.floweringStart||'';
            setText('dryCurrent',formatDate(state?.dryingStart)); $('dryInput').value=state?.dryingStart||'';
            syncDateActions();
            updateChanges();
          }
          async function loadProfile(){
            setStatus(T.loading);
            try{
              const res=await fetch(`/tents/${tentId}/grow-profile`,{cache:'no-store'});
              const body=await res.json().catch(()=>({}));
              if(!res.ok) throw new Error(detailText(body,`HTTP ${res.status}`));
              fill(body?.state?.runtime||body?.state?.stored||{});
              setStatus(T.loaded,'ok');
            }catch(err){ setStatus(err?.message||T.loadFailed,'err'); }
          }
          function matchesStep(value, step, base){
            const units=(value-base)/step;
            return Math.abs(units-Math.round(units)) < 1e-9;
          }
          // Construct a true partial PATCH: unmodified fields never leave the browser.
          // A date is deleted only by an explicit click on its Delete action (JSON null).
          function buildPatch(){
            const patch={};
            if(!profileLoaded) return {patch,error:''};
            if(allowsField('targetTemperature')){
            const tempRaw=$('tempInput').value;
            if(tempRaw==='') return {patch,error:T.invalidValue};
            const temp=Number(tempRaw);
            if(temp!==Number(original.targetTemperature)){
              if(!Number.isFinite(temp)||temp<18||temp>30||!matchesStep(temp,0.5,18))
                return {patch,error:T.invalidTempStep};
              patch.targetTemperature=temp;
            }
            }
            if(allowsField('targetVPD')){
            const vpdRaw=$('vpdInput').value;
            if(vpdRaw==='') return {patch,error:T.invalidValue};
            const vpd=Number(vpdRaw);
            if(vpdDirty){
            if(vpd!==Number(original.targetVPD)){
              if(!Number.isFinite(vpd)||vpd<0.5||vpd>3.5||!matchesStep(vpd,0.01,0.5))
                return {patch,error:T.invalidVpdStep};
              patch.targetVPD=vpd;
            }
            }
            }
            if(allowsField('currentPhase')){
            const phase=Number($('phaseInput').value);
            if(![1,2,3].includes(phase)) return {patch,error:T.invalidValue};
            if(phase!==Number(original.currentPhase)) patch.currentPhase=phase;
            }
            for(const [field,inputId] of Object.entries(dateInputs)){
              if(!allowsField(field)) continue;
              const before=original[field]||'';
              const value=$(inputId).value;
              if(pendingDeletes.has(field)){
                if(before) patch[field]=null;
              }else if(!value && before){
                return {patch,error:T.dateDeleteExplicit};
              }else if(value!==before){
                if(!value) return {patch,error:T.chooseDate};
                patch[field]=value;
              }
            }
            return {patch,error:''};
          }
          function updateChanges(){
            const result=buildPatch();
            const count=Object.keys(result.patch).length;
            setText('pendingChanges',profileLoaded?(result.error|| (count?`${T.changeCount} ${count}`:T.noChanges)):T.noChanges);
            $('pendingChanges').classList.toggle('pending-delete-label',!!result.error);
            $('saveProfileBtn').disabled=busy||!profileLoaded||count===0||!!result.error;
            return result;
          }
          async function sendPatch(patch){
            setBusy(true); setStatus(T.sending);
            try{
              const res=await fetch(`/tents/${tentId}/grow-profile`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(patch)});
              const body=await res.json().catch(()=>({}));
              if(!res.ok) throw new Error(detailText(body,`HTTP ${res.status}`));
              const fallback={...original,...patch};
              for(const field of Object.keys(dateInputs)) if(fallback[field]===null) fallback[field]='';
              fill(body?.state?.runtime||body?.state?.stored||fallback);
              setStatus(T.saved,'ok');
            }catch(err){ setStatus(err?.message||'Error','err'); }
            finally{ setBusy(false); }
          }
          document.querySelectorAll('#editor input, #editor select').forEach(input=>{
            const changed=()=>{
              if(input.id==='vpdInput')vpdDirty=true;
              const field=Object.keys(dateInputs).find(f=>dateInputs[f]===input.id);
              if(field && input.value && pendingDeletes.has(field)){
                pendingDeletes.delete(field);
                syncDateActions();
              }
              updateChanges();
            };
            input.addEventListener('input',changed);
            input.addEventListener('change',changed);
            if(input.tagName==='INPUT') input.addEventListener('keydown',(event)=>{
              if(event.key==='Enter'){
                event.preventDefault();
                $('saveProfileBtn').click();
              }
            });
          });
          $('vpdInput').addEventListener('blur',()=>{
            const input=$('vpdInput'),value=Number(input.value);
            if(input.value!==''&&Number.isFinite(value)&&value>=0.5&&value<=3.5&&matchesStep(value,0.01,0.5))input.value=value.toFixed(2);
            updateChanges();
          });
          document.querySelectorAll('[data-delete]').forEach(btn=>btn.addEventListener('click',()=>{
            if(busy||!profileLoaded) return;
            const field=btn.dataset.delete;
            if(!allowsField(field)) return;
            if(pendingDeletes.has(field)){
              pendingDeletes.delete(field);
              $(dateInputs[field]).value=original[field]||'';
            }else{
              pendingDeletes.add(field);
              $(dateInputs[field]).value='';
              setStatus(T.deleteMarked);
            }
            syncDateActions();
            updateChanges();
          }));
          $('saveProfileBtn').addEventListener('click',()=>{
            if(busy||!profileLoaded) return;
            const {patch,error}=buildPatch();
            if(error){setStatus(error,'err');return;}
            if(Object.keys(patch).length===0) return;
            sendPatch(patch);
          });
          $('backBtn').addEventListener('click',ev=>{ ev.preventDefault(); const url=`/app?page=dashboard&tent=${encodeURIComponent(String(tentId))}`; if(window.parent&&window.parent!==window) window.parent.location.href=url; else window.location.href=url; });
          (async()=>{
            applyI18n();
            if(!tentId){ setStatus(T.loadFailed,'err'); reportEditorReady(); return; }
            try{
              const who=await fetch('/auth/whoami',{cache:'no-store'}).then(r=>r.json());
              if(who?.role!=='admin'){ $('editor').style.display='none'; setStatus(T.denied,'err'); return; }
              const tents=await fetch('/tents',{cache:'no-store'}).then(r=>r.json());
              const tent=Array.isArray(tents)?tents.find(x=>Number(x.id)===tentId):null;
              setText('tentName',tent?.name||`#${tentId}`);
              const ready=!!(tent?.backend_write_enabled&&tent?.backend_controller_url&&tent?.has_backend_hmac_secret);
              if(!ready){ $('editor').style.display='none'; const n=$('notReady'); n.style.display='block'; n.textContent=T.notReady; setStatus('',''); return; }
              await loadProfile();
            }catch{ setStatus(T.loadFailed,'err'); }
            finally{reportEditorReady();}
          })();
        </script>
      </body>
    </html>
    """.replace("__FAVICON_LINKS__", FAVICON_LINKS)


@app.get("/app", response_class=HTMLResponse)
def app_shell_page():
    return """
    <html>
      <head>
        <title>CanopyOps</title>
        <meta name="viewport" content="width=device-width, initial-scale=1" />
        __FAVICON_LINKS__
        <style>
          :root { --bg:#0f172a; --text:#e2e8f0; --card:#1e293b; --muted:#94a3b8; --grid:rgba(148,163,184,.15); }
          :root[data-theme='light'] { --bg:#eef2f5; --text:#0f172a; --card:#f8fafc; --muted:#475569; --grid:rgba(51,65,85,.18); }
          body { margin:0; font-family:Arial,sans-serif; background:var(--bg); color:var(--text); }
          .shell { display:grid; grid-template-columns:1fr; grid-template-rows:52px 1fr; min-height:100vh; }
          .header { position:relative; grid-column:1; display:flex; align-items:center; justify-content:space-between; padding:0 14px; background:var(--card); border-bottom:1px solid var(--grid); }
          .header-left { display:flex; align-items:center; gap:10px; }
          .menu-btn { display:inline-block; border:1px solid var(--grid); background:transparent; color:var(--text); border-radius:8px; padding:4px 8px; cursor:pointer; font-size:1.25rem; line-height:1; font-weight:700; }
          .sidebar {
            display:none;
            position:fixed;
            top:52px;
            left:0;
            width:min(320px, 92vw);
            height:calc(100vh - 52px);
            overflow:auto;
            padding:14px;
            background:var(--card);
            border-right:1px solid var(--grid);
            box-shadow:0 8px 24px rgba(0,0,0,.25);
            z-index:40;
            flex-direction:column;
          }
          .sidebar.open { display:flex; }
          .content { background:var(--bg); }
          .frame { width:100%; height:calc(100vh - 52px); border:0; display:block; }
          .navlink { display:block; padding:8px 10px; margin-bottom:8px; border-radius:8px; color:var(--text); text-decoration:none; }
          .navlink.active { background:rgba(59,130,246,.2); }
          .status-pill { display:inline-flex; align-items:center; margin-left:8px; padding:3px 6px; border-radius:999px; vertical-align:middle; }
          .status-dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
          .status-pill.online { color:#22c55e; background:rgba(34,197,94,.14); border:1px solid rgba(34,197,94,.35); }
          .status-pill.offline { color:#ef4444; background:rgba(239,68,68,.14); border:1px solid rgba(239,68,68,.35); }
          .status-pill.online .status-dot { background:#22c55e; }
          .status-pill.offline .status-dot { background:#ef4444; }
          .air-widget { display:none; align-items:center; gap:6px; padding:3px 8px; border:1px solid rgba(34,197,94,.34); border-radius:8px; background:rgba(34,197,94,.10); color:var(--text); font-size:.74rem; white-space:nowrap; }
          .air-widget.offline { border-color:rgba(239,68,68,.45); background:rgba(239,68,68,.12); color:#fecaca; }
          :root[data-theme='light'] .air-widget.offline { color:#7f1d1d; }
          .air-widget-symbol { color:#38bdf8; font-weight:800; }
          .air-widget-values { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
          .air-item { white-space:nowrap; }
          .muted { color:var(--muted); font-size:.84rem; margin-bottom:10px; }
          .header-btn { border:1px solid var(--grid); background:linear-gradient(180deg, rgba(59,130,246,.28), rgba(37,99,235,.22)); color:var(--text); border-radius:10px; padding:4px 8px; cursor:pointer; box-shadow:0 2px 10px rgba(2,6,23,.22); }
          .guest-badge-center { position:absolute; left:50%; top:50%; transform:translate(-50%, -50%); padding:4px 10px; border-radius:999px; border:1px solid rgba(239,68,68,.55); background:rgba(220,38,38,.22); color:#fecaca; font-size:.82rem; font-weight:700; white-space:nowrap; }
          :root[data-theme='light'] .guest-badge-center {
            border:1px solid rgba(185,28,28,.65);
            background:rgba(239,68,68,.18);
            color:#7f1d1d;
          }
          @media (max-width:1024px){
            .sidebar{
              width:100%;
              max-height:55vh;
              height:auto;
              border-right:none;
              border-bottom:1px solid var(--grid);
            }
          }
          @media (max-width:640px){
            .header { padding:0 8px; gap:6px; }
            .header-left { gap:6px; min-width:0; flex:1 1 auto; }
            .header-left strong { gap:6px !important; flex:0 0 auto; }
            .air-widget { max-width:150px; padding:2px 5px; gap:3px; border-radius:7px; font-size:.62rem; line-height:1.12; }
            .air-widget-symbol { font-size:.72rem; line-height:1; }
            .air-widget-values { display:grid; grid-template-columns:auto auto; gap:1px 5px; align-items:center; }
            .air-unit-pm { display:none; }
          }
        </style>
      </head>
      <body>
        <script>
          const theme = localStorage.getItem('gt_theme') || 'dark';
          document.documentElement.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
        </script>
        <div class="shell">
          <header class="header">
            <div class="header-left"><button class="menu-btn" id="menuBtn">☰</button><strong style="display:flex; align-items:center; gap:8px;"><img src="/favicon.svg" alt="CanopyOps" style="width:18px; height:18px;" />CanopyOps</strong><div id="airSensorWidget" class="air-widget" title=""><span class="air-widget-symbol">↗</span><span id="airSensorWidgetValues" class="air-widget-values"></span></div></div>
            <span id="guestModeBadge" class="guest-badge-center" style="display:none;">Gastmodus aktiv</span>
            <div style="display:flex; align-items:center; gap:10px;">
              <button class="header-btn" id="shellViewModeBtn">Mobile Ansicht</button>
              <button class="header-btn" id="logoutBtn">Logout</button>
              <div class="muted" style="margin:0;">__APP_VERSION__</div>
            </div>
          </header>
          <aside class="sidebar">
            <div class="muted" id="navTitle">Navigation</div>
            <div id="tentNav"></div>
            <a class="navlink" data-page="grow-guide" href="/app?page=grow-guide" id="shellNavGuide">Grow-Guide</a>
            <a class="navlink" data-page="strains" href="/app?page=strains" id="shellNavStrains">Sorten</a>
            <a class="navlink" data-page="setup" href="/app?page=setup" id="shellNavSetup">Setup</a>
            <a class="navlink" data-page="changelog" href="/app?page=changelog" id="shellNavAbout">About</a>
          </aside>
          <main class="content">
            <iframe id="contentFrame" class="frame" src="/dashboard?embed=1"></iframe>
          </main>
        </div>
        <script>
          const frame = document.getElementById('contentFrame');
          const sideNav = document.querySelector('.sidebar');
          const menuBtn = document.getElementById('menuBtn');
          const viewBtn = document.getElementById('shellViewModeBtn');
          const qp = new URLSearchParams(window.location.search);
          let page = (qp.get('page') || 'dashboard');
          const tent = qp.get('tent');
          let userRole = 'admin';

          function getLang(){ return (localStorage.getItem('gt_lang') || 'de') === 'de' ? 'de' : 'en'; }
          function fmtAir(value, suffix, digits = 1){
            const n = Number(value);
            return Number.isFinite(n) ? `${n.toFixed(digits)} ${suffix}` : `- ${suffix}`;
          }
          function fmtAirValue(value, digits = 1){
            const n = Number(value);
            return Number.isFinite(n) ? n.toFixed(digits) : '-';
          }
          function hideAirSensorWidget(){
            const widget = document.getElementById('airSensorWidget');
            const values = document.getElementById('airSensorWidgetValues');
            if (!widget) return;
            widget.style.display = 'none';
            widget.classList.remove('offline');
            widget.title = '';
            if (values) values.innerHTML = '';
          }
          function renderAirSensorWidget(data){
            const widget = document.getElementById('airSensorWidget');
            const values = document.getElementById('airSensorWidgetValues');
            if (!widget || !values) return;
            if (!data?.enabled || !data?.configured) {
              hideAirSensorWidget();
              return;
            }
            values.innerHTML = [
              `<span class="air-item">${fmtAirValue(data.temperature_c, 1)} <span class="air-unit">°C</span></span>`,
              `<span class="air-item">${fmtAirValue(data.humidity_percent, 0)} <span class="air-unit">%</span></span>`,
              `<span class="air-item">PM10 ${fmtAirValue(data.sds_p1, 1)} <span class="air-unit air-unit-pm">µg/m³</span></span>`,
              `<span class="air-item">PM2.5 ${fmtAirValue(data.sds_p2, 1)} <span class="air-unit air-unit-pm">µg/m³</span></span>`,
            ].join('');
            widget.classList.toggle('offline', !data.ok);
            widget.title = data.ok
              ? (data.cached ? 'Air sensor live values (cached)' : 'Air sensor live values')
              : (data.last_error || 'Air sensor offline');
            widget.style.display = 'inline-flex';
          }
          async function loadAirSensorWidget(){
            try {
              const res = await fetch('/air-sensor/current', { cache: 'no-store' });
              if (!res.ok) {
                hideAirSensorWidget();
                return;
              }
              const data = await res.json().catch(() => null);
              if (!data) {
                hideAirSensorWidget();
                return;
              }
              renderAirSensorWidget(data);
            } catch {
              hideAirSensorWidget();
            }
          }
          function applyShellI18n(){
            const de = getLang() === 'de';
            const labels = {
              navTitle: 'Navigation',
              shellNavGuide: 'Grow-Guide',
              shellNavStrains: de ? 'Sorten' : 'Strains',
              shellNavSetup: 'Setup',
              shellNavAbout: de ? 'Über' : 'About',
              logoutBtn: 'Logout'
            };
            Object.entries(labels).forEach(([id, value]) => {
              const el = document.getElementById(id);
              if (el) el.textContent = value;
            });
          }
          function updateViewBtnLabel(){
            if (!viewBtn) return;
            const mode = localStorage.getItem('gt_view_mode') || 'auto';
            const de = getLang() === 'de';
            viewBtn.textContent = mode === 'mobile'
              ? (de ? 'Desktop Ansicht' : 'Desktop view')
              : (de ? 'Mobile Ansicht' : 'Mobile view');
            viewBtn.style.display = (userRole === 'guest') ? 'inline-block' : 'none';
            const gb = document.getElementById('guestModeBadge');
            if (gb) gb.textContent = de ? 'Gastmodus aktiv' : 'Guest mode active';
          }

          function updateActive(){
            document.querySelectorAll('.sidebar .navlink[data-page]').forEach(a => {
              a.classList.toggle('active', a.dataset.page === page);
            });
          }

          function setFrame(){
            let src = '/dashboard?embed=1';
            if (page === 'setup') src = '/setup?embed=1';
            else if (page === 'changelog') src = '/changelog?embed=1';
            else if (page === 'grow-guide') src = '/grow-guide?embed=1';
            else if (page === 'grow-profile' && tent) src = `/grow-profile?embed=1&tent=${encodeURIComponent(tent)}`;
            else if (page === 'strains') src = '/strain-library?embed=1';
            if(page==='grow-profile' && ['temperature','vpd','profile'].includes(qp.get('section'))) src += '&section='+encodeURIComponent(qp.get('section'));
            else if (tent) src = `/dashboard?embed=1&tent=${encodeURIComponent(tent)}`;
            if (frame.getAttribute('src') !== src) frame.setAttribute('src', src);
            updateActive();
            if (window.matchMedia('(max-width:1024px)').matches) sideNav?.classList.remove('open');
          }

          function getTentOnlineState(capturedAt){
            if (!capturedAt) return false;
            const ts = Date.parse(String(capturedAt));
            if (!Number.isFinite(ts)) return false;
            return (Date.now() - ts) <= (2 * 60 * 1000);
          }

          function escapeShellHtml(value){
            return String(value ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;')
              .replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;');
          }
          async function loadTentNav(){
            const nav = document.getElementById('tentNav');
            const lang = getLang();
            const onlineText = lang === 'de' ? 'online' : 'online';
            const offlineText = lang === 'de' ? 'offline' : 'offline';
            try {
              const res = await fetch('/tents', { cache:'no-store' });
              const tents = await res.json();
              if (!Array.isArray(tents) || tents.length === 0){ nav.innerHTML=''; return; }

              const enriched = await Promise.all(tents.map(async (t) => {
                try {
                  const lr = await fetch(`/tents/${t.id}/latest`, { cache: 'no-store' });
                  if (!lr.ok) return { ...t, capturedAt: null };
                  const lj = await lr.json();
                  return { ...t, capturedAt: lj?.captured_at || null };
                } catch {
                  return { ...t, capturedAt: null };
                }
              }));

              nav.innerHTML = enriched.map(t => {
                const online = getTentOnlineState(t.capturedAt);
                const statusClass = online ? 'online' : 'offline';
                return `<a class="navlink" href="/app?page=dashboard&tent=${encodeURIComponent(String(t.id))}">${escapeShellHtml(t.name)}<span class="status-pill ${statusClass}" title="${online ? onlineText : offlineText}" aria-label="${online ? onlineText : offlineText}"><span class="status-dot"></span></span></a>`;
              }).join('');
            } catch { nav.innerHTML=''; }
          }

          window.addEventListener('popstate', () => {
            const q = new URLSearchParams(window.location.search);
            page = (q.get('page') || 'dashboard');
            setFrame();
          });

          document.getElementById('logoutBtn')?.addEventListener('click', async () => {
            try { await fetch('/auth/logout', { method:'POST' }); } catch {}
            window.location.href = '/auth/login';
          });

          // JSON export moved to tent window (dashboard title actions).

          menuBtn?.addEventListener('click', () => {
            sideNav?.classList.toggle('open');
          });

          viewBtn?.addEventListener('click', async () => {
            if (userRole !== 'guest') return;
            const cur = localStorage.getItem('gt_view_mode') || 'auto';
            const next = cur === 'mobile' ? 'desktop' : 'mobile';
            localStorage.setItem('gt_view_mode', next);
            try {
              await fetch('/ui/preferences', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ view_mode: next })
              });
            } catch {}
            updateViewBtnLabel();
            try { frame.contentWindow?.location.reload(); } catch { frame.setAttribute('src', frame.getAttribute('src') || '/dashboard?embed=1'); }
          });

          (async () => {
            try {
              const r = await fetch('/auth/whoami', { cache:'no-store' });
              const j = await r.json().catch(() => ({}));
              userRole = j?.role || 'admin';
              const guestBadge = document.getElementById('guestModeBadge');
              if (userRole === 'guest') {
                if (guestBadge) guestBadge.style.display = 'inline-block';
                try {
                  const pr = await fetch('/ui/preferences', { cache:'no-store' });
                  const pj = await pr.json().catch(() => ({}));
                  const vm = (pj?.view_mode === 'mobile' || pj?.view_mode === 'desktop') ? pj.view_mode : null;
                  if (vm) localStorage.setItem('gt_view_mode', vm);
                } catch {}
              } else {
                if (guestBadge) guestBadge.style.display = 'none';
                localStorage.removeItem('gt_view_mode');
              }
            } catch {}
            loadTentNav();
            loadAirSensorWidget();
            setInterval(loadAirSensorWidget, 30000);
            applyShellI18n();
            updateViewBtnLabel();
            setFrame();
          })();
        </script>
      </body>
    </html>
    """.replace("__APP_VERSION__", APP_VERSION).replace("__FAVICON_LINKS__", FAVICON_LINKS)


@app.get("/dashboard", response_class=HTMLResponse)
def dashboard_page(request: Request):
    if request.query_params.get("embed") != "1":
        return RedirectResponse(url="/app?page=dashboard", status_code=302)
    token = request.cookies.get("caop_session")
    session = get_session(token)
    is_admin = bool(session and (session.get("role") or "") == "admin")
    grow_profile_action = '<button id="openGrowProfileBtn" type="button" style="display:none;">Adjust</button>' if is_admin else ''
    temperature_target_action = '<div class="target-adjust-action"><button id="editTemperatureTargetBtn" type="button" style="display:none;">change</button></div>' if is_admin else ''
    vpd_target_action = '<div class="target-adjust-action"><button id="editVpdTargetBtn" type="button" style="display:none;">change</button></div>' if is_admin else ''
    # Native editing dialogs are rendered only for authenticated administrators.
    # Guest HTML must not expose the Grow Profile editor entry or its container.
    grow_profile_modal = '''
        <dialog id="dbProfileDialog" class="target-dialog profile-dialog" aria-labelledby="dbProfileTitle">
          <form id="dbProfileForm" novalidate>
            <h2 id="dbProfileTitle">Grow profile</h2>
            <label class="target-dialog-field"><span id="dbProfilePhaseLabel">Phase</span><select id="dbProfilePhase" disabled><option value=""></option><option value="1">Vegetative</option><option value="2">Flowering</option><option value="3">Drying</option></select></label>
            <label class="target-dialog-field"><span id="dbProfileFlowerLabel">Flowering start</span><span class="profile-date-row"><input id="dbProfileFlower" type="date" disabled><button id="dbProfileFlowerDelete" type="button" disabled>Delete</button></span></label>
            <label class="target-dialog-field"><span id="dbProfileDryLabel">Drying start</span><span class="profile-date-row"><input id="dbProfileDry" type="date" disabled><button id="dbProfileDryDelete" type="button" disabled>Delete</button></span></label>
            <fieldset id="dbFlowerSchedule" class="flower-schedule" hidden>
              <legend id="dbFlowerScheduleTitle">Light schedule</legend>
              <label id="dbFlowerOptional" hidden><input id="dbFlowerEditSchedule" type="checkbox"> <span id="dbFlowerEditLabel">Change light schedule</span></label>
              <div id="dbFlowerScheduleFields">
                <p id="dbFlowerCurrent" class="small"></p>
                <div id="dbFlowerTimeControls">
                <div class="flower-times">
                  <label><span id="dbFlowerOnLabel">Light ON</span><input id="dbFlowerOn" type="time" step="60" value="08:00"></label>
                  <label><span id="dbFlowerOffLabel">Light OFF</span><input id="dbFlowerOff" type="time" step="60" value="20:00"></label>
                </div>
                <button id="dbFlowerPreset" type="button">12 h / 12 h</button>
                <div id="dbFlowerTimeline" class="flower-timeline" role="img"></div>
                <div class="flower-ticks"><span>00:00</span><span>12:00</span><span>24:00</span></div>
                <p id="dbFlowerDuration" aria-live="polite"></p>
                </div>
                <p id="dbFlowerDryNotice" hidden></p>
                <p id="dbFlowerScheduleStatus" role="status"></p>
              </div>
            </fieldset>
            <p id="dbProfileStatus" role="status" aria-live="polite"></p>
            <div class="target-dialog-actions"><button id="dbProfileCancel" type="button">Cancel</button><button id="dbProfileSave" type="submit" disabled>Save</button></div>
          </form>
        </dialog>
        <dialog id="dbTargetDialog" class="target-dialog" aria-labelledby="dbTargetTitle">
          <form id="dbTargetForm" novalidate>
            <h2 id="dbTargetTitle">Target</h2>
            <div class="target-dialog-current"><span id="dbTargetCurrentLabel">Current:</span> <strong id="dbTargetCurrent">—</strong> <span id="dbTargetUnit"></span></div>
            <label class="target-dialog-field" for="dbTargetInput"><span id="dbTargetInputLabel">New value</span><input id="dbTargetInput" type="number" inputmode="decimal" required></label>
            <p id="dbTargetStatus" role="status" aria-live="polite"></p>
            <div class="target-dialog-actions"><button id="dbTargetCancel" type="button">Cancel</button><button id="dbTargetSave" type="submit" disabled>Save</button></div>
          </form>
        </dialog>
    ''' if is_admin else ''
    heap_export_action = '<button id="heapExportBtn" type="button">Download 24h CSV</button>' if is_admin else ''
    return """
    <html>
      <head>
        <title>GrowTent Dashboard</title>
        <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
        __FAVICON_LINKS__
        <script src=\"/static/chart.umd.js\"></script>
        <script src=\"/static/vpd-table.js?v=0.395\"></script>
        <style>
          :root {
            --bg:#0f172a;
            --text:#e2e8f0;
            --card:#1e293b;
            --muted:#94a3b8;
            --small:#cbd5e1;
            --grid:rgba(148,163,184,.15);
          }
          :root[data-theme='light'] {
            --bg:#eef2f5;
            --text:#0f172a;
            --card:#f8fafc;
            --muted:#475569;
            --small:#334155;
            --grid:rgba(51,65,85,.18);
          }
          body { font-family: Arial, sans-serif; margin: 0; background:var(--bg); color:var(--text); }
          .layout { display:flex; min-height:100vh; }
          .sidebar { width:220px; background:var(--card); border-right:1px solid var(--grid); padding:16px; box-sizing:border-box; display:flex; flex-direction:column; }
          .content { flex:1; padding:1.2rem; }
          body.embed .layout { display:block; min-height:auto; }
          body.embed .sidebar { display:none; }
          body.embed .content { padding:.8rem; }
          .navlink { display:block; padding:8px 10px; margin-bottom:8px; border-radius:8px; color:var(--text); text-decoration:none; background:transparent; }
          .navlink.active { background:rgba(59,130,246,.2); }
          .grid { display:grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 12px; margin-bottom: 12px; }
          #tankCurrentCard { position:relative; }
          .card { background:var(--card); border-radius:10px; padding:12px; box-shadow: 0 2px 8px rgba(0,0,0,.15); margin-bottom:12px; }
          .stream-card { width: min(100%, 500px); max-width: 500px; }
          .phase-card { display:flex; flex-direction:column; justify-content:space-between; min-height:280px; }
          .phase-heading-row { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; }
          .heap-heading-row { display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
          #heapExportBtn { width:auto !important; flex:0 0 auto; white-space:nowrap; padding:6px 10px; font-size:.85rem; }
          .phase-title { font-size:.85rem; color:var(--muted); margin-bottom:6px; }
          .hmac-badge { display:none; align-items:center; gap:5px; flex:0 0 auto; color:#22c55e; font-weight:800; font-size:.92rem; line-height:1; padding-top:1px; }
          .hmac-badge .hmac-hint { cursor:help; opacity:.92; font-weight:600; }
          .phase-main { font-size:2rem; font-weight:800; line-height:1.1; margin-bottom:10px; }
          .phase-veg { color:#22c55e; }
          .phase-flower { color:#ef4444; }
          .phase-dry { color:#9ca3af; }
          .phase-stats { display:grid; grid-template-columns:1fr; gap:10px; margin-bottom:12px; }
          .phase-chip { background:rgba(148,163,184,.12); border:1px solid var(--grid); border-radius:10px; padding:10px 12px; font-size:1.08rem; font-weight:600; line-height:1.25; }
          .phase-cost-label { font-size:.85rem; color:var(--muted); margin-top:8px; }
          .phase-cost { font-size:2rem; font-weight:800; line-height:1.1; }
          .card-head { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:4px; }
          .status-badge { padding:2px 8px; border-radius:999px; font-size:.75rem; font-weight:700; }
          .stream-open-btn { display:inline-block; padding:7px 11px; border-radius:9px; border:1px solid var(--grid); background:linear-gradient(180deg, rgba(59,130,246,.28), rgba(37,99,235,.22)); color:var(--text); text-decoration:none; font-size:.8rem; font-weight:700; box-shadow:0 2px 10px rgba(2,6,23,.22); transition:transform .08s ease, box-shadow .15s ease, filter .15s ease; }
          #espOpenBtn, #espStatsBtn, #pollErrorsBtn { font-weight:400; }
          .mobile-nav-toggle { display:none; }
          .title-row { display:flex; align-items:center; justify-content:space-between; gap:10px; }
          .title-actions { display:flex; align-items:center; gap:8px; flex-wrap:wrap; justify-content:flex-end; }
          .flood-status { display:none; flex-direction:column; align-items:flex-start; justify-content:center; padding:4px 8px; border-radius:8px; border:1px solid var(--grid); background:rgba(148,163,184,.10); line-height:1.15; min-width:0; }
          .flood-status.ok { border-color:rgba(34,197,94,.45); background:rgba(34,197,94,.12); }
          .flood-status.alarm { border-color:rgba(239,68,68,.58); background:rgba(239,68,68,.15); }
          .flood-status.battery-low { border-color:rgba(234,179,8,.65); background:rgba(234,179,8,.20); }
          .flood-status.unknown { border-color:rgba(148,163,184,.40); background:rgba(148,163,184,.10); }
          .flood-status-main { font-size:.78rem; font-weight:800; white-space:nowrap; }
          .flood-status.ok .flood-status-main { color:#22c55e; }
          .flood-status.alarm .flood-status-main { color:#ef4444; }
          .flood-status.battery-low .flood-status-main { color:#eab308; }
          .flood-status-meta { margin-top:2px; font-size:.70rem; color:var(--small); white-space:nowrap; }
          .stream-open-btn:hover { filter:brightness(1.06); box-shadow:0 4px 14px rgba(2,6,23,.28); }
          .stream-open-btn:active { transform:translateY(1px) scale(.99); }
          .pot-strains { margin-top:8px; line-height:1.45; }
          .pot-strain-link { width:auto !important; display:inline; padding:0; border:0; box-shadow:none; background:none; color:var(--link); font:inherit; font-weight:700; cursor:pointer; text-decoration:none; }
          .pot-strain-link:hover { filter:none; box-shadow:none; text-decoration:none; }
          button { padding:7px 11px; border-radius:9px; border:1px solid rgba(14,165,233,.45); background:linear-gradient(180deg, rgba(14,165,233,.22), rgba(2,132,199,.18)); color:var(--text); font-size:.8rem; font-weight:700; box-shadow:0 2px 8px rgba(2,6,23,.2); transition:transform .08s ease, box-shadow .15s ease, filter .15s ease; cursor:pointer; }
          body.role-pending button:not(#viewModeBtn):not(#mobileNavToggle):not(#closeStrainPopover):not(.pot-strain-link),
          body.role-guest button:not(#viewModeBtn):not(#mobileNavToggle):not(#closeStrainPopover):not(.pot-strain-link):not(#openVpdTableBtn):not(#closeVpdTableBtn) {
            pointer-events:none; opacity:.55; cursor:not-allowed;
          }
          body.role-pending #espOpenBtn, body.role-pending #espStatsBtn, body.role-pending #pollErrorsBtn,
          body.role-guest #espOpenBtn, body.role-guest #espStatsBtn, body.role-guest #pollErrorsBtn,
          body.role-pending .shelly-open-btn, body.role-guest .shelly-open-btn {
            pointer-events:none; opacity:.55; cursor:not-allowed;
          }
          button:hover { filter:brightness(1.06); box-shadow:0 4px 12px rgba(2,6,23,.26); }
          button:active { transform:translateY(1px) scale(.99); }
          .shelly-open-btn { display:inline-block; padding:7px 11px; border-radius:9px; border:1px solid rgba(14,165,233,.45); background:linear-gradient(180deg, rgba(14,165,233,.22), rgba(2,132,199,.18)); color:var(--text); text-decoration:none; font-size:.8rem; font-weight:700; box-shadow:0 2px 8px rgba(2,6,23,.2); transition:transform .08s ease, box-shadow .15s ease, filter .15s ease; }
          .shelly-open-btn:hover { filter:brightness(1.06); box-shadow:0 4px 12px rgba(2,6,23,.26); }
          .shelly-open-btn:active { transform:translateY(1px) scale(.99); }
          .shelly-actions { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-top:auto; padding-top:10px; }
          .status-on { background:#14532d; color:#bbf7d0; }
          .status-off { background:#7f1d1d; color:#fecaca; }
          .shelly-card-on { border:1px solid #16a34a; background:rgba(22,163,74,.18); }
          .shelly-card-off { border:1px solid #dc2626; background:rgba(220,38,38,.14); }
          .shelly-card-offline { border:1px solid #64748b; background:rgba(100,116,139,.14); }
          .status-offline { background:#475569; color:#f1f5f9; }
          #shellyDevices { display:grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap:12px; }
          #shellyDevices .card { min-width:0; display:flex; flex-direction:column; }
          #shellyDevices .small { word-break:break-word; }
          #shellyDevices .shelly-schedule { white-space:nowrap; font-weight:400; }
          /* Desktop: one column per configured Shelly, never a second row.
             Scroll this grid only if the available width cannot fit readable cards. */
          @media (min-width: 1025px){
            body:not(.force-mobile) .content { min-width:0; }
            body:not(.force-mobile) #shellyDevices {
              grid-template-columns:none;
              grid-auto-flow:column;
              grid-auto-columns:minmax(160px,1fr);
              overflow-x:auto;
              padding-bottom:4px;
            }
            body:not(.force-mobile) #shellyDevices .card-head,
            body:not(.force-mobile) #shellyDevices .value,
            body:not(.force-mobile) #shellyDevices .shelly-actions { flex-wrap:wrap; }
            body:not(.force-mobile) #shellyDevices .card-head > div { min-width:0; }
            body:not(.force-mobile) #shellyDevices .label { overflow-wrap:anywhere; }
            body:not(.force-mobile) #shellyDevices .shelly-schedule { white-space:normal; }
            body:not(.force-mobile) #shellyDevices .shelly-actions button { max-width:100%; overflow-wrap:anywhere; }
          }
          .label { font-size:.8rem; color:var(--muted); }
          .value { font-size:1.4rem; font-weight:700; margin-top:4px; }
          .small { font-size:.85rem; color:var(--small); }
          h1 { margin-top:0; }
          .row { display:flex; gap:8px; flex-wrap:wrap; }
          .top-cards { display:grid; grid-template-columns: repeat(3, minmax(0,1fr)); gap:12px; margin-bottom:12px; align-items:stretch; }
          .top-cards > .card { min-width:0; overflow:hidden; box-sizing:border-box; margin-bottom:0; min-height:clamp(280px, 30vw, 420px); }
          .top-cards .stream-card { width:100%; max-width:none; }
          .meta-card { width:100%; max-width:none; }
          .phase-card { min-height:0; height:auto; }
          #streamCard { display:flex; flex-direction:column; }
          #streamFrame { width:100%; max-width:100%; display:block; height:auto !important; aspect-ratio:16/9; }
          @media (max-width: 1400px){
            .top-cards { grid-template-columns: repeat(2, minmax(0,1fr)); }
          }

          @media (max-width: 1024px){
            .layout { display:block; }
            .sidebar {
              width:100%;
              border-right:none;
              border-bottom:1px solid var(--grid);
              padding:8px;
              max-height:52px;
              overflow:hidden;
              white-space:normal;
              transition:max-height .2s ease;
            }
            .sidebar.expanded { max-height:280px; overflow:auto; }
            .mobile-nav-toggle { display:inline-block; width:auto; padding:4px 8px; }
            .sidebar .navlink { display:block; margin:6px 0 0 0; }
            .content { padding:0.8rem; }
            .top-cards { grid-template-columns: 1fr; }
            .grid { grid-template-columns: repeat(2, minmax(0,1fr)); }
            .soil-sensors-grid { grid-template-columns: repeat(2, minmax(0,1fr)); }
            #shellyDevices { grid-template-columns: repeat(2, minmax(0,1fr)); }
            #exportCsvBtn, #espOpenBtn, #espStatsBtn, #pollErrorsBtn { display:none !important; }
          }

          @media (max-width: 640px){
            h1 { font-size:1.2rem; }
            .card { padding:10px; border-radius:9px; }
            .phase-main { font-size:1.6rem; }
            .phase-chip { font-size:.95rem; padding:8px 10px; }
            .value { font-size:1.15rem; }
            .grid { grid-template-columns: 1fr; }
            .soil-sensors-grid { grid-template-columns: 1fr; }
            .soil-card .card-head { flex-direction:column; align-items:flex-start; gap:2px; }
            .soil-card .card-head .label { white-space:nowrap; max-width:100%; }
            .soil-card .card-head .small { white-space:normal; overflow-wrap:anywhere; line-height:1.15; max-width:100%; }
            #shellyDevices { grid-template-columns: 1fr; }
            .row { gap:6px; }
            button, .stream-open-btn { width:100%; text-align:center; }
            .flood-status { max-width:100%; padding:4px 6px; }
            .flood-status-meta { white-space:normal; }
          }

          body.force-mobile .layout { display:block; }
          body.force-mobile .sidebar { width:100%; border-right:none; border-bottom:1px solid var(--grid); padding:8px; max-height:52px; overflow:hidden; white-space:normal; transition:max-height .2s ease; }
          body.force-mobile .sidebar.expanded { max-height:280px; overflow:auto; }
          body.force-mobile .mobile-nav-toggle { display:inline-block; width:auto; padding:4px 8px; }
          body.force-mobile .sidebar .navlink { display:block; margin:6px 0 0 0; }
          body.force-mobile .content { padding:0.8rem; }
          body.force-mobile .top-cards { grid-template-columns: 1fr; }
          body.force-mobile .grid { grid-template-columns: 1fr; }
          body.force-mobile .soil-sensors-grid { grid-template-columns: 1fr; }
          body.force-mobile .soil-card .card-head { flex-direction:column; align-items:flex-start; gap:2px; }
          body.force-mobile .soil-card .card-head .label { white-space:nowrap; max-width:100%; }
          body.force-mobile .soil-card .card-head .small { white-space:normal; overflow-wrap:anywhere; line-height:1.15; max-width:100%; }
          body.force-mobile #shellyDevices { grid-template-columns: 1fr; }

          button {
            border:1px solid var(--grid);
            background:linear-gradient(180deg, rgba(59,130,246,.28), rgba(37,99,235,.22));
            color:var(--text);
            font-weight:700;
            border-radius:10px;
            padding:6px 9px;
            cursor:pointer;
            transition:transform .08s ease, box-shadow .15s ease, filter .15s ease;
            box-shadow:0 2px 10px rgba(2,6,23,.22);
          }
          button:hover { filter:brightness(1.06); box-shadow:0 4px 14px rgba(2,6,23,.28); }
          button:active { transform:translateY(1px) scale(.99); }
          .relay {
            padding:8px 10px;
            border-radius:10px;
            font-size:.86rem;
            border:1px solid var(--grid);
            color:var(--text);
            font-weight:700;
            cursor:pointer;
            transition:transform .08s ease, box-shadow .15s ease, filter .15s ease;
            box-shadow:0 2px 10px rgba(2,6,23,.22);
            background:linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28));
          }
          .relay:hover { filter:brightness(1.06); box-shadow:0 4px 14px rgba(2,6,23,.28); }
          .relay:active { transform:translateY(1px) scale(.99); }
          .relay.pump-disabled,
          .relay.pump-disabled:hover,
          .relay.pump-disabled:active {
            background:linear-gradient(180deg, rgba(100,116,139,.28), rgba(71,85,105,.22));
            color:var(--muted);
            border-color:rgba(148,163,184,.28);
            cursor:not-allowed;
            opacity:.68;
            box-shadow:none;
            filter:none;
            transform:none;
          }
          .on { background:linear-gradient(180deg, rgba(34,197,94,.35), rgba(22,163,74,.28)); color:var(--text); }
          .off { background:linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28)); color:var(--text); }
          .status-pill { display:inline-flex; align-items:center; margin-left:8px; padding:2px 6px; border-radius:999px; vertical-align:middle; }
          .status-dot { width:8px; height:8px; border-radius:50%; display:inline-block; }
          .status-pill.online { background:rgba(34,197,94,.14); border:1px solid rgba(34,197,94,.35); }
          .status-pill.offline { background:rgba(239,68,68,.14); border:1px solid rgba(239,68,68,.35); }
          .status-pill.online .status-dot { background:#22c55e; }
          .status-pill.offline .status-dot { background:#ef4444; }
          .alpha-led { width:10px; height:10px; border-radius:50%; display:inline-block; margin-left:6px; box-shadow:0 0 6px rgba(0,0,0,.35) inset, 0 0 5px rgba(255,255,255,.15); vertical-align:middle; }
          .alpha-led-green { background:#22c55e; }
          .alpha-led-yellow { background:#facc15; }
          .alpha-led-red { background:#ef4444; }
          .alpha-led-off { background:#64748b; opacity:.55; }
          .status-meta { color:var(--muted); font-size:.92rem; font-weight:500; margin-left:8px; }
          .status-row {
            display:flex;
            align-items:stretch;
            margin-bottom:10px;
          }
          .target-adjust-card { display:flex; flex-direction:column; }
          .target-adjust-action { display:flex; justify-content:flex-end; margin-top:auto; padding-top:6px; }
          .target-adjust-action button { width:auto; min-height:26px; padding:3px 8px; font-size:.76rem; }
          #openGrowProfileBtn {
            display:none;
            align-items:center;
            justify-content:center;
            flex:0 0 auto;
            width:auto;
            max-width:max-content;
            min-height:26px;
            padding:4px 10px;
            white-space:nowrap;
          }
          #status {
            min-height:1.25em;
            max-height:3.1em;
            overflow:auto;
            display:flex;
            align-items:center;
            gap:8px;
            flex:1 1 auto;
            min-width:0;
            padding:6px 8px;
            border:1px solid var(--grid);
            border-radius:8px;
            background:color-mix(in srgb, var(--card) 88%, transparent);
          }
          #statusText { min-width:0; }
          #status .status-ok { color:#22c55e; font-weight:700; }
          #status .status-err { color:#ef4444; font-weight:700; }
          .target-dialog { box-sizing:border-box; width:min(280px,calc(100vw - 24px)); max-height:calc(100dvh - 24px); overflow:auto; margin:auto; padding:12px; border:1px solid var(--grid); border-radius:12px; background:var(--card); color:var(--text); }
          /* Unframed, opt-in VPD automation label: color-only text, no pill background or border. */
          #vpdAutoBadge:not([hidden]) { display:inline-flex;align-items:center;flex:none;line-height:1.25;
            font-size:.70rem;font-weight:750;margin-left:3px;letter-spacing:.01em; }
          #vpdAutoBadge[data-state="active"] { color:#4ade80; }
          #vpdAutoBadge[data-state="failed"] { color:#fdba74; }
          :root[data-theme='light'] #vpdAutoBadge[data-state="active"] { color:#15803d; }
          :root[data-theme='light'] #vpdAutoBadge[data-state="failed"] { color:#9a3412; }
          .vpd-card-actions { display:flex; align-items:center; justify-content:space-between; gap:8px; margin-top:auto; padding-top:6px; }
          .vpd-card-actions .target-adjust-action { margin-top:0; padding-top:0; }
          .vpd-card-actions .vpd-table-button { width:auto; min-height:26px; margin:0; padding:3px 8px; font-size:.76rem; }
          .vpd-table-dialog { width:min(1280px,calc(100vw - 24px)); max-height:calc(100dvh - 24px); }
          .vpd-table-head { display:flex; justify-content:space-between; align-items:center; gap:12px; }
          .vpd-table-head button { width:auto; flex:0 0 auto; padding:6px 10px; }
          .vpd-table-readings { display:grid; grid-template-columns:repeat(6,minmax(0,1fr)); gap:8px; margin:12px 0; }
          .vpd-table-readings>div { padding:8px; background:var(--bg); border-radius:8px; min-width:0; }
          .vpd-table-readings dt { color:var(--muted); font-size:.78rem; }
          .vpd-table-readings dd { margin:4px 0 0; font-weight:700; }
          .vpd-table-scroll { position:relative; max-height:52vh; overflow:auto; border:1px solid var(--grid); }
          #vpdReferenceTable { border-collapse:separate; border-spacing:0; width:100%; font-size:.75rem; font-variant-numeric:tabular-nums; }
          #vpdReferenceTable caption { position:absolute; width:1px; height:1px; overflow:hidden; clip-path:inset(50%); }
          #vpdReferenceTable td,#vpdReferenceTable th { min-width:46px; padding:6px 5px; text-align:center; border-right:1px solid rgba(0,0,0,.15); border-bottom:1px solid rgba(0,0,0,.15); white-space:nowrap; }
          #vpdReferenceTable th { background:var(--card); }
          #vpdReferenceTable thead th { position:sticky; top:0; z-index:2; }
          #vpdReferenceTable tbody th { position:sticky; left:0; z-index:1; }
          #vpdReferenceTable thead th:first-child { left:0; z-index:3; }
          #vpdReferenceTable .vpd-current-axis { background:#1d4ed8; color:#fff; }
          #vpdReferenceTable td[data-current] { box-shadow:inset 0 0 0 3px #111827,inset 0 0 0 5px #fff; font-weight:800; }
          .vpd-band-outer { background:#f8bbd0; color:#1f2937; }.vpd-band-low { background:#a7dedb; color:#1f2937; }.vpd-band-mid { background:#f9df62; color:#1f2937; }.vpd-band-high { background:#f7ad65; color:#1f2937; }.vpd-band-unknown { color:var(--muted); }
          #vpdTablePhase { margin:10px 0 4px; font-weight:700; }
          .vpd-value-row { display:flex; align-items:baseline; gap:8px; min-width:0; }
          .vpd-value-row .value { flex:none; }
          #vpdRangeAssessment { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:.72rem; }
          #vpdRangeAssessment[data-state='good'] { color:#4ade80; font-weight:700; }
          #vpdRangeAssessment[data-state='low'] { color:#7dd3fc; font-weight:700; }
          #vpdRangeAssessment[data-state='high'] { color:#fb923c; font-weight:700; }
          #vpdRangeAssessment[data-state='critical'] { color:#f87171; font-weight:700; }
          #vpdRangeAssessment[data-state='night'] { color:#5488f0; font-weight:700; }
          :root[data-theme='light'] #vpdRangeAssessment[data-state='good'] { color:#15803d; }
          :root[data-theme='light'] #vpdRangeAssessment[data-state='low'] { color:#0369a1; }
          :root[data-theme='light'] #vpdRangeAssessment[data-state='high'] { color:#c2410c; }
          :root[data-theme='light'] #vpdRangeAssessment[data-state='critical'] { color:#b91c1c; }
          :root[data-theme='light'] #vpdRangeAssessment[data-state='night'] { color:#1e40af; }
          #vpdTablePhaseAssessment { margin:0 0 8px; font-size:.85rem; }
          #vpdReferenceTable td[data-phase-range] { outline:2px solid #15803d; outline-offset:-2px; }
          #vpdReferenceTable.vpd-reference-active td:not([data-phase-range]):not([data-current]) { opacity:.5; }
          #vpdPhaseRangeKey { outline:2px solid #15803d; outline-offset:-2px; }
          .vpd-table-legend { display:flex; gap:10px; flex-wrap:wrap; margin:8px 0; font-size:.8rem; }
          .vpd-table-legend span { padding:4px 8px; border-radius:5px; }
          @media(max-width:800px){.vpd-table-readings{grid-template-columns:repeat(3,minmax(0,1fr));}}
          @media(max-width:480px){.vpd-table-readings{grid-template-columns:repeat(2,minmax(0,1fr));}}
          .target-dialog::backdrop { background:rgba(2,6,23,.72); }
          .target-dialog form { display:grid; gap:10px; margin:0; }
          .target-dialog h2 { margin:0; font-size:1.1rem; }
          .target-dialog-current { font-size:.85rem; }
          .target-dialog-field { display:grid; gap:5px; font-size:.85rem; }
          .target-dialog input, .target-dialog select { box-sizing:border-box; width:100%; min-width:0; min-height:38px; padding:7px 9px; border:1px solid var(--grid); border-radius:8px; background:var(--bg); color:var(--text); font-size:1rem; }
          #dbTargetStatus { margin:0; font-size:.85rem; overflow-wrap:anywhere; }
          #dbTargetStatus:empty { display:none; }
          #dbTargetStatus.error { color:#ef4444; }
          #dbTargetStatus.success { color:#22c55e; }
          .target-dialog-actions { display:flex; gap:8px; }
          .target-dialog-actions button { flex:1 1 0; min-width:0; width:auto; min-height:36px; padding:6px 9px; font-size:.85rem; }
          .target-dialog button:disabled { opacity:.55; cursor:not-allowed; }
          .phase-value-row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:10px; }
          .phase-value-row .phase-main { margin-bottom:0; }
          .phase-value-row #openGrowProfileBtn { font-size:.76rem; padding:3px 8px; }
          .profile-dialog { width:min(320px,calc(100vw - 24px)); }
          .flower-schedule { min-width:0; border:1px solid var(--grid); border-radius:8px; padding:8px; margin:4px 0; }
          .flower-schedule[hidden], .flower-schedule [hidden] { display:none !important; }
          .flower-times { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; }
          .flower-times label { display:grid; gap:4px; min-width:0; }
          .flower-times input { width:100%; min-width:0; box-sizing:border-box; }
          .flower-schedule legend { font-weight:600; }
          .flower-schedule #dbFlowerEditSchedule { width:auto; min-height:0; }
          .flower-schedule #dbFlowerPreset { width:100%; margin-top:8px; }
          .flower-timeline { height:16px; border-radius:4px; background:#344155; overflow:hidden; margin-top:10px; }
          .flower-ticks { display:flex; justify-content:space-between; color:var(--muted); font-size:.72rem; }
          #dbFlowerDuration, #dbFlowerCurrent, #dbFlowerScheduleStatus, #dbFlowerDryNotice { margin:5px 0; font-size:.8rem; }
          #dbFlowerScheduleStatus:empty, #dbFlowerCurrent:empty { display:none; }

          .profile-date-row { display:flex; gap:6px; min-width:0; }
          .profile-date-row input { flex:1; min-width:0; }
          .profile-date-row button { width:auto; flex:0 0 auto; padding:5px 8px; font-size:.8rem; }
          #dbProfileStatus { margin:0; font-size:.85rem; overflow-wrap:anywhere; }
          #dbProfileStatus { min-height:2.6em; }
          #dbProfileStatus.error { color:#ef4444; }
          #dbProfileStatus.success { color:#22c55e; }
          /* Current value colors aligned with history line colors */
          #temp { color:#22d3ee; }
          #hum { color:#a78bfa; }
          #vpd { color:#f59e0b; }
          #vpd.vpd-band-outer { background:transparent; color:#f8bbd0; }
          #vpd.vpd-band-low { background:transparent; color:#a7dedb; }
          #vpd.vpd-band-mid { background:transparent; color:#f9df62; }
          #vpd.vpd-band-high { background:transparent; color:#f7ad65; }
          #vpd.vpd-band-unknown { background:transparent; color:var(--muted); }
          #extTemp { color:#10b981; }
          #soilSensorsCards:empty { display:none; }
          .soil-sensors-grid { grid-template-columns:repeat(3, minmax(0,1fr)); align-items:start; }
          .soil-card { display:flex; flex-direction:column; align-self:start; height:auto; min-height:0; position:relative; }
          .soil-card .card-head .label,
          .soil-card .card-head .small { white-space:nowrap; }
          .soil-value { font-size:1.1rem; font-weight:800; white-space:nowrap; text-align:left; }
          .soil-meta { display:block; text-align:left; margin-top:2px; }
          .soil-meta > span { display:block; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
          .soil-actions { display:flex; justify-content:flex-end; margin-top:6px; padding-top:0; }
          .soil-actions button { padding:5px 10px; }
          @media (min-width: 1025px){
            .soil-card { padding-bottom:12px; }
            .soil-actions { position:absolute; right:12px; bottom:12px; margin-top:0; }
          }
          /* gauges removed */
          canvas { width:100%; max-height:320px; }
          .history-card { position:relative; }
          .history-overlay {
            position:absolute; inset:0; display:none;
            align-items:center; justify-content:center;
            pointer-events:none; text-align:center; padding:16px;
            color:#ef4444; font-weight:700; font-size:1rem;
          }
          .range-hint-error { color:#ef4444; font-weight:400; }
          .alpha-hint-popover {
            position: fixed;
            z-index: 1400;
            width: max-content;
            max-width: min(460px, calc(100vw - 24px));
            box-sizing: border-box;
            pointer-events: none;
            background: var(--bg);
            color: var(--text);
            border: 1px solid var(--grid);
            border-radius: 10px;
            box-shadow: 0 10px 30px rgba(0,0,0,.35);
            padding: 12px 14px;
            font-size: 17px;
            line-height: 1.5;
            white-space: normal;
            overflow-wrap: anywhere;
            display: none;
          }
          .strain-popover { width:350px; max-width:calc(100vw - 24px); max-height:calc(100dvh - 24px); padding:8px 10px; font-size:13px; line-height:1.35; pointer-events:auto; overflow:auto; overscroll-behavior:contain; }
          .strain-popover:not([hidden]) { display:block; }
          .strain-popover-header { display:flex; align-items:flex-start; gap:6px; justify-content:space-between; padding-bottom:6px; margin-bottom:6px; border-bottom:1px solid var(--grid); }
          .strain-popover-heading { min-width:0; }
          .strain-popover-pot { color:var(--muted); font-size:11px; }
          .strain-popover-title { display:block; font-size:15px; font-weight:700; }
          #closeStrainPopover { width:28px; height:28px; flex:0 0 28px; padding:0; margin:0; background:transparent; border:1px solid var(--grid); box-shadow:none; color:var(--text); font-size:17px; line-height:1; }
          .strain-popover-data { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:5px 10px; margin:0; }
          .strain-popover-data > div { min-width:0; }
          .strain-popover-data dt, .strain-popover-section-title { color:var(--muted); font-size:11px; font-weight:700; margin:0; }
          .strain-popover-data dd { margin:1px 0 0; }
          .strain-popover-section { margin-top:7px; padding-top:5px; border-top:1px solid var(--grid); }
          .strain-popover-section-text { margin:2px 0 0; white-space:pre-wrap; overflow-wrap:anywhere; }
        </style>
      </head>
      <body>
        <div class=\"layout\">
          <aside class=\"sidebar\" id=\"sideNav\">
            <button id=\"mobileNavToggle\" type=\"button\" class=\"mobile-nav-toggle\">Menü</button>
            <div class=\"label\" style=\"margin-bottom:10px;\" id=\"navTitle\">Navigation</div>
            <div id=\"tentNav\"></div>
            <a class=\"navlink\" href=\"/app?page=strains\" id=\"navStrains\">Sorten</a>
            <a class=\"navlink\" href=\"/app?page=setup\" id=\"navSetup\">Setup</a>
            <a class=\"navlink\" href=\"/app?page=changelog\" id=\"navChangelog\">About</a>
          </aside>
          <main class=\"content\">
        <div class=\"title-row\">
          <h1 id=\"titleMain\">GrowTent Dashboard</h1>
          <div class=\"title-actions\">
            <div id=\"floodStatusWidget\" class=\"flood-status unknown\" style=\"display:none;\"><div id=\"floodStatusMain\" class=\"flood-status-main\"></div><div id=\"floodStatusMeta\" class=\"flood-status-meta\"></div></div>
            <span id=\"uptimeBadge\" class=\"small\" style=\"display:none;\">-</span>
            <button id=\"exportCsvBtn\" type=\"button\">Export ZIP</button>
            <a id=\"espOpenBtn\" class=\"stream-open-btn\" href=\"#\" target=\"_blank\" rel=\"noopener noreferrer\" style=\"display:none;\">Open ESP</a>
            <a id=\"espStatsBtn\" class=\"stream-open-btn\" href=\"#\" target=\"_blank\" rel=\"noopener noreferrer\" style=\"display:none;\">Open stats</a>
            <a id=\"pollErrorsBtn\" class=\"stream-open-btn\" href=\"#\" rel=\"noopener noreferrer\" style=\"display:none;\">Poll errors</a>
          </div>
        </div>
        <div class=\"small\" id=\"sourceText\">Source: -</div>
        <!-- language moved to setup -->
        <!-- temperature unit moved to setup -->
        <div class=\"status-row\">
          <div id=\"status\" class=\"small\"><span id=\"statusText\">Loading…</span></div>
        </div>

        <div class=\"top-cards\">
          <div class=\"card stream-card\" id=\"streamCard\" style=\"margin-bottom:0;\">
            <div class=\"card-head\">
              <div class=\"label\" id=\"lblStream\">Camera Stream</div>
              <a id=\"streamOpenBtn\" class=\"stream-open-btn\" href=\"#\" target=\"_blank\" rel=\"noopener\" style=\"display:none;\">Open Player</a>
            </div>
            <div class=\"small\" id=\"streamInfo\">No RTSP configured for this tent.</div>
            <img id=\"streamPreview\" alt=\"Stream preview\" style=\"width:100%; height:280px; border:0; margin-top:8px; display:none; border-radius:8px; object-fit:cover; background:#000;\" />
            <iframe id=\"streamFrame\" style=\"width:100%; height:280px; border:0; margin-top:8px; display:none;\" allow=\"autoplay; fullscreen\"></iframe>
            <div class=\"small pot-strains\" id=\"streamPotStrains\"></div>
          </div>

          <div class=\"card stream-card meta-card phase-card\" style=\"margin-bottom:0;\">
            <div>
              <div class=\"phase-heading-row\">
                <div class=\"phase-title\" id=\"lblGrowPhase\">Grow Phase</div>
                <div id=\"hmacBadge\" class=\"hmac-badge\" aria-hidden=\"true\">HMAC <span id=\"hmacMeaningHint\" class=\"hmac-hint\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
              </div>
              <div class=\"phase-value-row\"><div class=\"phase-main\" id=\"growPhaseValue\">-</div> __GROW_PROFILE_ACTION__</div>
              <div class=\"phase-stats\">
                <div class=\"phase-chip\" id=\"growTotals\">-</div>
                <div class=\"phase-chip\" id=\"growPhaseStats\">-</div>
              </div>
            </div>
            <div>
              <div class=\"phase-cost-label\" id=\"lblMainEnergy\">Energie</div>
              <div class=\"phase-chip\" id=\"mainEnergyValue\">-</div>
              <div class=\"phase-cost-label\" id=\"lblMainKwhToday\">Verbrauch heute (0-24)</div>
              <div class=\"phase-chip\" id=\"mainKwhTodayValue\">-</div>
              <div class=\"phase-cost-label\" id=\"lblMainCost\">Gesamtkosten</div>
              <div class=\"phase-chip\" id=\"mainCostValue\">-</div>
              <div class=\"row\" id=\"phaseActions\" style=\"margin-top:10px;\"></div>
            </div>
          </div>

          <div class=\"card stream-card meta-card phase-card\" id=\"irrigationCard\" style=\"margin-bottom:0; display:none;\">
            <div>
              <div class=\"phase-title\" id=\"lblIrrigationCardWrap\"><span id=\"lblIrrigationCard\">Bewässerung</span> <span id=\"irActiveBadge\" style=\"display:none; color:#ef4444; font-weight:700;\">aktiv</span></div>
              <div class=\"phase-stats\">
                <div class=\"phase-chip\" id=\"irNextRun\">Next irrigation: -</div>
                <div class=\"phase-chip\" id=\"irRunsLeft\">Runs left: -</div>
                <div class=\"phase-chip\" id=\"irTimeLine\">Time left: - · End time: -</div>
                <div class=\"phase-chip\" id=\"irAmount\">Amount: -</div>
                <div class=\"phase-chip\" id=\"irTimePerTask\">Time/task: -</div>
                <div class=\"phase-chip\" id=\"irBetweenTasks\">Between tasks: -</div>
                <div class=\"phase-chip\" id=\"irAmountTotal\">Amount total: -</div>
              </div>
              <div class=\"row\" id=\"irrigationCardActions\" style=\"margin-top:10px;\"></div>
            </div>
          </div>
        </div>

        <div class=\"grid\" id=\"currentValuesGrid\">
          <div class=\"card target-adjust-card\">
            <div class=\"card-head\">
              <div class=\"label\"><span>🌡️</span> <span id=\"lblTemp\">Temperature</span> <span id=\"tempMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span><span id=\"tempAlphaLed\" class=\"alpha-led alpha-led-off\"></span></div>
              <div class=\"small\" id=\"tempLastChange\">Last change: -</div>
            </div>
            <div class=\"value\" id=\"temp\">-</div>
            <div class=\"small\" id=\"tempRaw\">Raw: -</div>
            <div class=\"small\" id=\"tempTarget\">Target: -</div>
            __TEMPERATURE_TARGET_ACTION__
            <!-- gauge removed -->
          </div>
          <div class=\"card\"><div class=\"card-head\"><div class=\"label\"><span>💧</span> <span id=\"lblHum\">Humidity</span> <span id=\"humMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span><span id=\"humAlphaLed\" class=\"alpha-led alpha-led-off\"></span></div><div class=\"small\" id=\"humLastChange\">Last change: -</div></div><div class=\"value\" id=\"hum\">-</div><div class=\"small\" id=\"humRaw\">Raw: -</div><!-- gauge removed --></div>
          <div class=\"card target-adjust-card\">
            <div class=\"card-head\">
              <div class=\"label\"><span>🫧</span> <span id=\"lblVpd\">VPD</span> <span id=\"vpdMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span><span id=\"vpdAutoBadge\" hidden aria-label=\"\" title=\"\">auto</span></div>
              <div class=\"small\" id=\"vpdLastChange\">Last change: -</div>
            </div>
            <div class=\"vpd-value-row\"><div class=\"value\" id=\"vpd\">-</div><span id=\"vpdRangeAssessment\" class=\"small\" role=\"status\"></span></div>
            <div class=\"small\" id=\"vpdTarget\">Target: -</div>
            <div class=\"vpd-card-actions\"><button id=\"openVpdTableBtn\" type=\"button\" class=\"vpd-table-button\">VPD table</button>
            __VPD_TARGET_ACTION__</div>
            <!-- gauge removed -->
          </div>
          <div class=\"card\">
            <div class=\"card-head\">
              <div class=\"label\"><span>🌡️</span> <span id=\"lblExtTemp\">DS18B20</span></div>
              <div class=\"small\" id=\"extTempLastChange\">Last change: -</div>
            </div>
            <div class=\"value\" id=\"extTemp\">-</div>
          </div>
          <div class=\"card\" id=\"tankCurrentCard\" style=\"display:none;\">
            <div class=\"card-head\">
              <div class=\"label\"><span>🛢️</span> <span id=\"lblTankLevel\">Tank level</span></div>
              <div class=\"small\" id=\"tankLastChange\">Last change: -</div>
            </div>
            <div class=\"value\" id=\"tankPercent\">- %</div>
            <div class=\"small\" id=\"tankLevelSub\" style=\"position:absolute; left:12px; bottom:12px;\">Distance: - cm</div>
            <div class=\"row\" id=\"tankCurrentActions\" style=\"position:absolute; right:12px; bottom:8px; margin-top:0;\"></div>
          </div>
          <!-- main power tile removed (covered by Main Switch tile) -->
        </div>

        <div class=\"grid soil-sensors-grid\" id=\"soilSensorsCards\"></div>

        <div class=\"card\">
          <div class=\"label\" id=\"lblRelays\">Relays</div>
          <div class=\"row\" id=\"relays\"></div>
        </div>

        <div class=\"card\" id=\"relaysExtraCard\" style=\"display:none;\">
          <div class=\"label\" id=\"lblRelaysExtra\">Irrigation relays</div>
          <div class=\"row\" id=\"relaysExtra\"></div>
        </div>

        <div class=\"card\">
          <div class=\"label\" id=\"lblShelly\">Shelly Devices</div>
          <div id=\"shellyDevices\" class=\"grid\"></div>
        </div>

        <div class=\"small\" style=\"margin:4px 0 8px 0; display:flex; align-items:center; gap:8px; flex-wrap:wrap;\">
          <span id=\"rangeLabelLive\">Range for history:</span>
          <select id=\"rangeSelectLive\" style=\"padding:4px 8px; border-radius:8px;\">
            <option value=\"60\">1h</option>
            <option value=\"720\">12h</option>
            <option value=\"1440\">24h</option>
            <option value=\"2880\">48h</option>
          </select>
          <span id=\"rangeHintLive\"></span>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblTempHistory\"><span id=\"lblTempHistoryText\">Temperature History</span> <span id=\"tempHistoryMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
          <canvas id=\"tempChart\"></canvas>
          <div id=\"historyOverlayTemp\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblHumHistory\"><span id=\"lblHumHistoryText\">Humidity History</span> <span id=\"humHistoryMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
          <canvas id=\"humChart\"></canvas>
          <div id=\"historyOverlayHum\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblVpdHistory\"><span id=\"lblVpdHistoryText\">VPD History</span> <span id=\"vpdHistoryMeaningHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
          <canvas id=\"vpdChart\"></canvas>
          <div id=\"historyOverlayVpd\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\" id=\"soilMoistureHistoryCard\" style=\"display:none;\">
          <div class=\"label\" id=\"lblSoilMoistureHistory\">Soil moisture history</div>
          <canvas id=\"soilMoistureChart\"></canvas>
          <div id=\"historyOverlaySoilMoisture\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblExtTempHistory\">DS18B20 History</div>
          <canvas id=\"extTempChart\"></canvas>
          <div id=\"historyOverlayExtTemp\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblAlphaHistory\"><span id=\"lblAlphaHistoryText\">Alpha History</span> <span id=\"alphaHistoryHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
          <canvas id=\"alphaChart\"></canvas>
          <div id=\"historyOverlayAlpha\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblMainWHistory\">Total consumption</div>
          <canvas id=\"mainWChart\"></canvas>
          <div id=\"historyOverlayMainW\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblLightWHistory\">Light consumption</div>
          <canvas id=\"lightWChart\"></canvas>
          <div id=\"historyOverlayLightW\" class=\"history-overlay\"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"label\" id=\"lblHumidifierWHistory\">Humidifier consumption</div>
          <canvas id=\"humidifierWChart\"></canvas>
          <div id=\"historyOverlayHumidifierW\" class=\"history-overlay\"></div>
        </div>

        <div class="card history-card" id="heatmatWCard" style="display:none;">
          <div class="label" id="lblHeatmatWHistory">Heat mat consumption history</div>
          <canvas id="heatmatWChart"></canvas>
          <div id="historyOverlayHeatmatW" class="history-overlay"></div>
        </div>

        <div class="card history-card" id="exhaustWCard" style="display:none;">
          <div class="label" id="lblExhaustWHistory">Exhaust history</div>
          <canvas id="exhaustWChart"></canvas>
          <div id="historyOverlayExhaustW" class="history-overlay"></div>
        </div>

        <div class=\"card history-card\">
          <div class=\"heap-heading-row\">
            <div class=\"label\" id=\"lblHeapHistory\"><span id=\"lblHeapHistoryText\">ESP Heap history</span> <span id=\"heapHistoryHint\" style=\"cursor:help; opacity:.9;\" aria-label=\"hint\" title=\"\">ℹ️</span></div>
            __HEAP_EXPORT_ACTION__
          </div>
          <canvas id=\"heapChart\"></canvas>
        </div>

        <div id=\"alphaHintPopover\" class=\"alpha-hint-popover\"></div>
        <div id=\"strainPopover\" class=\"alpha-hint-popover strain-popover\" role=\"dialog\" aria-labelledby=\"strainPopoverTitle\" hidden></div>

        <div id=\"pollErrorsModal\" style=\"display:none; position:fixed; inset:0; background:rgba(2,6,23,.65); z-index:1300; align-items:center; justify-content:center; padding:16px;\">
          <div class=\"card\" style=\"width:min(1100px, 96vw); max-width:1100px; margin-bottom:0;\">
            <div style=\"display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;\">
              <strong id=\"pollErrorsModalTitle\">Polling-Fehler (Live)</strong>
              <button type=\"button\" id=\"pollErrorsModalCloseBtn\">✕</button>
            </div>
            <iframe id=\"pollErrorsFrame\" style=\"width:100%; height:min(72vh, 760px); border:0; border-radius:8px; background:#0b1220;\" src=\"about:blank\"></iframe>
            <div class=\"small\" id=\"pollErrorsModalHint\" style=\"margin-top:8px;\">Aktualisiert sich automatisch.</div>
          </div>
        </div>

        <dialog id=\"analysisExportDialog\" class=\"target-dialog\" aria-labelledby=\"analysisExportTitle\">
          <form id=\"analysisExportForm\">
            <h2 id=\"analysisExportTitle\">Export ZIP</h2>
            <label class=\"target-dialog-field\"><span id=\"analysisExportRangeLabel\">Period</span>
              <select id=\"analysisExportRange\"><option value=\"1h\">1 h</option><option value=\"6h\">6 h</option><option value=\"12h\">12 h</option><option value=\"24h\" selected>24 h</option><option value=\"48h\">48 h</option></select>
            </label>
            <p id=\"analysisExportHint\" class=\"small\" style=\"margin:0;\"></p>
            <div id=\"analysisExportStatus\" class=\"small\" role=\"status\"></div>
            <div class=\"target-dialog-actions\"><button id=\"analysisExportCancel\" type=\"button\">Cancel</button><button id=\"analysisExportDownload\" type=\"submit\">Download</button></div>
          </form>
        </dialog>

        <dialog id=\"vpdTableDialog\" class=\"target-dialog vpd-table-dialog\" aria-labelledby=\"vpdTableTitle\">
          <div class=\"vpd-table-head\"><h2 id=\"vpdTableTitle\">VPD table</h2><button type=\"button\" id=\"closeVpdTableBtn\">Close</button></div>
          <p id=\"vpdTablePhase\" aria-live=\"polite\"></p>
          <p id=\"vpdTablePhaseAssessment\"></p>
          <dl id=\"vpdTableReadings\" class=\"vpd-table-readings\"></dl>
          <p id=\"vpdTableState\" class=\"small\" role=\"status\"></p>
          <p id=\"vpdTableGridCaption\" class=\"small\"></p>
          <div class=\"vpd-table-scroll\" tabindex=\"0\"><table id=\"vpdReferenceTable\"></table></div>
          <p id=\"vpdTableLegendText\" class=\"small\"></p>
          <div class=\"vpd-table-legend\"><span id=\"vpdPhaseRangeKey\">Current phase range</span><span class=\"vpd-band-outer\">&lt;0.4 / &gt;1.6</span><span class=\"vpd-band-low\">0.4–0.8</span><span class=\"vpd-band-mid\">0.8–1.2</span><span class=\"vpd-band-high\">1.2–1.6</span></div>
          <p id=\"vpdTableHint\" class=\"small\"></p>
        </dialog>

        __GROW_PROFILE_MODAL__

        <div id=\"dbIrPlanModal\" style=\"display:none; position:fixed; inset:0; background:rgba(2,6,23,.65); z-index:1200; align-items:center; justify-content:center; padding:16px;\">
          <div class=\"card\" style=\"max-width:520px; width:100%; margin-bottom:0;\">
            <div style=\"display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;\">
              <strong id=\"dbIrPlanTitle\">Irrigation plan</strong>
              <button type=\"button\" id=\"dbIrPlanCloseBtn\">✕</button>
            </div>
            <div id=\"dbIrPlanTentLabel\" class=\"small\" style=\"margin-bottom:10px;\">-</div>
            <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:10px;\">
              <input type=\"checkbox\" id=\"dbIrPlanEnabled\" />
              <span id=\"dbIrPlanEnabledLabel\">Active</span>
            </label>
            <div id=\"dbIrPlanEveryDaysLabel\" style=\"margin-bottom:6px;\">Every N days</div>
            <input id=\"dbIrPlanEveryDays\" type=\"number\" min=\"1\" step=\"1\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
            <div id=\"dbIrPlanOffsetLabel\" style=\"margin-bottom:6px;\">Minutes after light on</div>
            <input id=\"dbIrPlanOffset\" type=\"number\" min=\"0\" step=\"1\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
            <div id=\"dbIrPlanLastRunDateLabel\" style=\"margin-bottom:6px;\">Last watering date</div>
            <input id=\"dbIrPlanLastRunDate\" type=\"date\" style=\"padding:8px 10px; border-radius:8px; width:220px; margin-bottom:10px;\" />
            <div style=\"display:flex; gap:8px; flex-wrap:wrap;\">
              <button type=\"button\" id=\"dbIrPlanSaveBtn\">Save plan</button>
              <button type=\"button\" id=\"dbIrPlanCancelBtn\">Cancel</button>
            </div>
            <div id=\"dbIrPlanMsg\" style=\"margin-top:10px;\"></div>
          </div>
        </div>

        <div id=\"dbExhPlanModal\" style=\"display:none; position:fixed; inset:0; background:rgba(2,6,23,.65); z-index:1200; align-items:center; justify-content:center; padding:16px;\">
          <div class=\"card\" style=\"max-width:520px; width:100%; margin-bottom:0;\">
            <div style=\"display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;\">
              <strong id=\"dbExhPlanTitle\">Exhaust VPD plan</strong>
              <button type=\"button\" id=\"dbExhPlanCloseBtn\">✕</button>
            </div>
            <div id=\"dbExhPlanTentLabel\" class=\"small\" style=\"margin-bottom:10px;\">-</div>
            <label style=\"display:flex; align-items:center; gap:8px; margin-bottom:10px;\">
              <input type=\"checkbox\" id=\"dbExhPlanEnabled\" />
              <span id=\"dbExhPlanEnabledLabel\">Active</span>
            </label>
            <div id=\"dbExhPlanMinVpdLabel\" style=\"margin-bottom:6px;\">Min VPD (kPa)</div>
            <input id=\"dbExhPlanMinVpd\" type=\"number\" min=\"0.1\" step=\"0.05\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
            <div id=\"dbExhPlanHystLabel\" style=\"margin-bottom:6px;\">Hysteresis (kPa)</div>
            <input id=\"dbExhPlanHyst\" type=\"number\" min=\"0\" step=\"0.01\" style=\"padding:8px 10px; border-radius:8px; width:160px; margin-bottom:10px;\" />
            <div style=\"display:flex; gap:8px; justify-content:flex-end;\">
              <button type=\"button\" id=\"dbExhPlanSaveBtn\">Save plan</button>
              <button type=\"button\" id=\"dbExhPlanCancelBtn\">Cancel</button>
            </div>
            <div id=\"dbExhPlanMsg\" style=\"margin-top:10px;\"></div>
          </div>
        </div>
        <div id="dbMinVpdInfoModal" style="display:none; position:fixed; inset:0; background:rgba(2,6,23,.65); z-index:1200; align-items:center; justify-content:center; padding:16px;">
          <div class="card" style="max-width:520px; width:100%; margin-bottom:0;">
            <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;">
              <strong id="dbMinVpdInfoTitle">min. VPD monitoring ESP</strong>
              <button type="button" id="dbMinVpdInfoCloseBtn">✕</button>
            </div>
            <div id="dbMinVpdInfoTentLabel" class="small" style="margin-bottom:10px;">-</div>
            <div id="dbMinVpdMonStateLine" style="margin-bottom:6px; display:flex; align-items:center; gap:8px; font-size:1rem;"><span id="dbMinVpdMonStateLabel">minVPDMonitoring:</span><input id="dbMinVpdMonStateChk" type="checkbox" disabled /></div>
            <div id="dbMinVpdTargetLine" style="margin-bottom:6px;">Target VPD: -</div>
            <div id="dbMinVpdOffsetLine" style="margin-bottom:6px; font-size:1rem;">Offset: -</div>
            <div id="dbMinVpdEffectiveLine" style="margin-bottom:6px;">Min. VPD (target - offset): -</div>
            <div id="dbMinVpdHystLine" style="margin-bottom:10px; font-size:1rem;">Hysterese: -</div>
            <div style="display:flex; gap:8px; justify-content:flex-end;">
              <button type="button" id="dbMinVpdInfoOkBtn">OK</button>
            </div>
          </div>
        </div>

          </main>
        </div>

        <script>
          const isEmbed = new URLSearchParams(window.location.search).get('embed') === '1';
          if (isEmbed) document.body.classList.add('embed');
          document.body.classList.add('role-pending');

          const I18N = {
            en: {
              title: 'Dashboard',
              openPlayer: 'Open Player',
              openPreview: 'Open fullscreen',
              openEsp: 'Open ESP',
              openEspStats: 'Open stats',
              openPollErrors: 'Poll errors',
              pollErrorsModalTitle: 'Polling errors (live)',
              pollErrorsModalHint: 'Auto-refreshes automatically.',
              uptime: 'Uptime',
              uptimeDay: 'd',
              uptimeHour: 'h',
              uptimeMinute: 'min',
              uptimeSecond: 's',
              viewMobile: 'Mobile view',
              viewDesktop: 'Desktop view',
              navOpen: 'Menu',
              navClose: 'Close',
              source: 'Source',
              strains: 'Strains',
              setup: 'Setup',
              nav: 'Navigation',
              tents: 'Tents',
              language: 'Language:',
              range: 'Range:',
              tempUnit: 'Temperature Unit:',
              temperature: 'Temperature',
              humidity: 'Humidity',
              soilMoisture: 'Soil moisture',
              soilMoistureHistory: 'Soil moisture history',
              rawValue: 'Raw',
              vpd: 'VPD',
              extTemp: 'Tank temperature',
              extTempSensor: 'Sensor',
              // mainPower removed
              target: 'Target',
              average: 'Average',
              relays: 'Relays',
              relaysExtra: 'Irrigation relays',
              shelly: 'Shelly Devices',
              tempHistory: 'Temperature History',
              humHistory: 'Humidity History',
              vpdHistory: 'VPD History',
              alphaHistory: 'Alpha History',
              alphaHint: 'Adaptive alpha of smoothing: lower α = stronger smoothing (slower), higher α = faster reaction (more sensitive). α Temp applies to temperature smoothing, α Hum to humidity smoothing.',
              vpdMeaningHint: 'VPD means Vapor Pressure Deficit. It describes the difference between the moisture in the air and the maximum moisture the air could hold. In practice: higher VPD = drier air and stronger transpiration demand; lower VPD = more humid air and lower transpiration demand. VPD is the key climate value because it reflects what the plant actually feels.',
              humMeaningHint: 'Humidity (RH) is the relative moisture content in the air. It strongly influences transpiration and disease pressure. Risks: if RH is too high for too long (especially in bloom), mold risk increases; if RH is too low for too long, plants dry out and get stress. Strong RH swings also stress plants and indicate unstable control.',
              tempMeaningHint: 'Temperature defines how much moisture air can hold and therefore directly affects VPD. At the same humidity, higher temperature increases VPD; lower temperature decreases VPD. So temperature and RH must always be considered together: stable temperature helps keep VPD stable and reduces plant stress.',
              extTempHistory: 'Tank Temperature History',
              totalConsumption: 'Total consumption',
              totalConsumptionHistory: 'Total consumption history',
              lightConsumption: 'Light consumption',
              lightConsumptionHistory: 'Light consumption history',
              humidifierConsumption: 'Humidifier consumption',
              humidifierConsumptionHistory: 'Humidifier consumption history',
              heatmatConsumption: 'Heat mat',
              heatmatConsumptionHistory: 'Heat mat consumption history',
              exhaustHistory: 'Exhaust history',
              exhaustConsumption: 'Exhaust',
              heapHistory: 'ESP Heap history',
              heapExport24h: 'Download 24h CSV',
              heapFree: 'Free heap',
              heapMin: 'Min free heap',
              heapLargest: 'Largest free block',
              heapSize: 'Heap size',
              heapHistoryHint: 'Shows ESP memory trends over time. Free heap = currently available RAM; Min free heap = lowest value since boot; Largest free block = biggest contiguous memory block. Warnings trigger when values stay below configured limits for multiple samples (defaults: free < 120000 B, largest block < 60000 B, or largest/free < 0.35). Recovery is sent only after several stable samples and with cooldown to avoid spam.',
              exportCsv: 'Export ZIP',
              consumptionToday: 'Consumption / cost today (0-24)',
              tankLevel: 'Tank level',
              tankDistance: 'Distance',
              floodDry: 'Flood: dry',
              floodWater: 'Flood: WATER',
              floodUnknown: 'Flood: unknown',
              floodBattery: 'Battery',
              floodLastSeen: 'Last seen',
              updated: 'Updated',
              apiOk: 'API: OK',
              online: 'online',
              offline: 'offline',
              lastSuccess: 'Last successful GET',
              lastUpdate: 'Last update',
              relay: 'Relay',
              on: 'ON',
              off: 'OFF',
              loadFailed: 'Load failed',
              noShelly: 'No Shelly devices with configured IP found.',
              cameraStream: 'Camera Stream',
              noRtsp: 'No stream configured for this tent.',
              streamReady: 'Stream ready.',
              streamUpdate: 'Stream update',
              potStrains: 'Pot strains',
              pot1: 'Pot 1',
              pot2: 'Pot 2',
              pot3: 'Pot 3',
              noPotStrains: 'No pot strains assigned.',
              strainNotFound: 'No strain library entry found for this name.',
              strainDetails: 'Strain details',
              strainClose: 'Close',
              strainFloweringLabel: 'Flowering time',
              strainGenetics: 'Genetics',
              strainThc: 'THC',
              strainCbd: 'CBD',
              strainFloweringWeeks: 'Flowering time (weeks)',
              strainFloweringShort: 'Short – up to 8 weeks',
              strainFloweringMedium: 'Medium – 9–10 weeks',
              strainFloweringLong: 'Long – from 11 weeks',
              strainEffects: 'Effects',
              strainAroma: 'Aroma',
              historyBuilding: 'History is still building up…',
              lblIp: 'IP',
              lblGen: 'Gen',
              lblState: 'State',
              lblEnergy: 'Energy',
              lblCost: 'Cost',
              openShelly: 'Open Shelly',
              openDevice: 'Open',
              lastChange: 'Update',
              agoMinute: 'min',
              agoHour: 'h',
              agoDay: 'd',
              agoPrefix: 'ago',
              shellyMain: 'Main Switch',
              shellyLight: 'Light',
              shellyHumidifier: 'Humidifier',
              shellyHeater: 'Heater',
              shellyHeatmat: 'Heat mat',
              shellyFan: 'Fan',
              shellyExhaust: 'Exhaust',
              growPhase: 'Grow Phase',
              hmacHint: 'Adjust and the target-temperature/VPD tile buttons can change selected grow values directly on the GrowTent controller. These write requests use HMAC (Hash-based Message Authentication Code): the backend and controller share a secret key used to sign every request. This lets the controller verify that the request is unchanged and comes from the authorized backend. HMAC does not encrypt the HTTP connection.',
              growProfileTitle: 'Grow profile',
              profilePhase:'Phase',profileFlower:'Flowering start',profileDry:'Drying start',profilePhase1:'Vegetative',profilePhase2:'Flowering',profilePhase3:'Drying',profileDelete:'Delete',profileUndo:'Undo',profileInvalid:'Select a valid phase and date.',profileExplicitDelete:'Use Delete to remove an existing date.',flowerSchedule:'Light schedule',flowerEditSchedule:'Change light schedule',flowerOn:'Light ON',flowerOff:'Light OFF',flowerDay:'Day',flowerNight:'Night',flowerCurrent:'Current Shelly schedule',flowerMissing:'Not configured',flowerLoading:'Reading Shelly schedule…',flowerConfirm:'Confirm and save',flowerConfirmText:'Apply this daily light schedule immediately and save the flowering date? The relay will keep its current state until the next scheduled switch.',flowerReopen:'Reopen the dialog to read the current schedule again.',flowerDryNotice:'Disable light schedules and switch the light OFF.',flowerDryConfirm:'Disable the light schedules, switch the light OFF and save the drying date now?',flowerVegConfirm:'Apply this daily light schedule immediately and save the vegetative phase? The relay will keep its current state until the next scheduled switch.',flowerSchedulesDisabled:'Disabled',flowerSchedulesEnabled:'Enabled',flowerVerified:'Shelly schedule and grow profile verified',flowerDryVerified:'Light OFF, schedules disabled and drying profile verified',
              close: 'Close',
              editGrowProfile: 'Adjust',
              growProfileLoading: 'Loading…',
              growProfileLoadError: 'Editor could not be loaded.',
              targetCurrent: "Current",
              targetSave: "Save",
              targetSaving: "Saving…",
              targetSaved: "Saved and confirmed by the controller.",
              targetUnavailable: "The controller is not available for editing.",
              targetNotConfirmed: "The controller did not confirm this value.",
              targetInvalidTemperature: "Use 18–30 °C in 0.5 °C steps.",
              targetInvalidTemperatureF: "Use 64.4–86 °F in 0.9 °F steps.",
              targetInvalidVpd: "Use 0.50–3.50 kPa in 0.01 kPa steps.",
              changeTarget: 'change',
              editTemperatureTarget: 'Target temperature',
              editVpdTarget: 'Target VPD',
              growLoadFailed: 'Failed to load controller state.',
              growNotConfigured: 'Backend Write API is not fully configured for this tent.',
              mainSwitchCost: 'Total Cost',
              mainEnergy: 'Energy',
              resetCounter: 'Reset counter',
              confirmResetCounter: 'Really reset energy counters?',
              minVpdInfo: 'min. VPD monitoring',
              minVpdMonLabel: 'minVPDMonitoring',
              minVpdOffsetLabel: 'Offset',
              minVpdHystLabel: 'Hysteresis',
              minVpd: 'Min VPD',
              minShort: 'min',
              hysteresis: 'Hysteresis (kPa)',
              leafOffset: 'Leaf offset',
              irrigationCard: 'Irrigation',
              irNextRun: 'Next',
              irRunsLeft: 'Runs left',
              irTimeLeft: 'Time left',
              irEndAt: 'End time',
              irLastRun: 'Last irrigation',
              irLightScheduleMissing: 'light schedule missing',
              irLightOnScheduleNotFound: 'no light ON schedule found',
              lastShort: 'Last',
              irAmount: 'Amount per 10s',
              irTimePerTask: 'Time/task',
              irBetweenTasks: 'Between tasks',
              irAmountTotal: 'Amount per pot',
              active: 'active',
              growSince: 'Grow since',
              lightCycle: 'Light cycle',
              day: 'Day',
              week: 'Week',
              phaseVegetative: 'Vegetative',
              phaseFlower: 'Flower',
              phaseDry: 'Dry',
              toggle: 'Toggle',
              actionFailed: 'Action failed',
              relayToggle: 'Toggle relay',
              disabled: 'Disabled',
              startWatering: 'Start watering',
              pingTank: 'Ping tank',
              irrigationPlan: 'Irrigation plan',
              vpdAuto: 'VPD automation',
              everyDays: 'Every N days',
              offsetAfterLight: 'Minutes after light on',
              lastWateringDate: 'Last watering date',
              savePlan: 'Save plan',
              cancel: 'Cancel',
              active: 'Active',
              scheduleOn: 'ON',
              scheduleOff: 'OFF'
            },
            de: {
              title: 'Dashboard',
              openPlayer: 'Player öffnen',
              openPreview: 'Vollbild öffnen',
              openEsp: 'ESP öffnen',
              openEspStats: 'Stats öffnen',
              openPollErrors: 'Polling-Fehler',
              pollErrorsModalTitle: 'Polling-Fehler (Live)',
              pollErrorsModalHint: 'Aktualisiert sich automatisch.',
              uptime: 'Laufzeit',
              uptimeDay: 'Tg',
              uptimeHour: 'Std',
              uptimeMinute: 'Min',
              uptimeSecond: 'Sek',
              viewMobile: 'Mobile Ansicht',
              viewDesktop: 'Desktop Ansicht',
              navOpen: 'Menü',
              navClose: 'Schließen',
              source: 'Quelle',
              strains: 'Sorten',
              setup: 'Setup',
              nav: 'Navigation',
              tents: 'Zelte',
              language: 'Sprache:',
              range: 'Zeitraum:',
              tempUnit: 'Temperatureinheit:',
              temperature: 'Temperatur',
              humidity: 'Luftfeuchte',
              soilMoisture: 'Bodenfeuchte',
              soilMoistureHistory: 'Bodenfeuchteverlauf',
              rawValue: 'Rohwert',
              vpd: 'VPD',
              extTemp: 'Wassertanktemperatur',
              extTempSensor: 'Sensor',
              // mainPower removed
              target: 'Sollwert',
              average: 'Durchschnitt',
              relays: 'Relais',
              relaysExtra: 'Bewässerungsrelais',
              shelly: 'Shelly-Geräte',
              tempHistory: 'Temperaturverlauf',
              humHistory: 'Luftfeuchteverlauf',
              vpdHistory: 'VPD-Verlauf',
              alphaHistory: 'Alpha-Verlauf',
              alphaHint: 'Adaptives Alpha der Glättung: kleineres α = stärkere Glättung (träge), größeres α = schnellere Reaktion (empfindlicher). α Temp gilt für Temperatur-Glättung, α Hum für Luftfeuchte-Glättung.',
              vpdMeaningHint: 'VPD bedeutet Vapour Pressure Deficit (Dampfdruckdefizit). Es beschreibt die Differenz zwischen der aktuellen Feuchte in der Luft und der maximal möglichen Feuchte. Praktisch: höherer VPD = trockenere Luft und stärkerer Transpirationsdruck; niedrigerer VPD = feuchtere Luft und geringerer Transpirationsdruck. VPD ist der zentrale Klimawert, weil er abbildet, was die Pflanze tatsächlich fühlt.',
              humMeaningHint: 'Luftfeuchte (RH) ist der relative Feuchteanteil der Luft. Sie beeinflusst Transpiration und Krankheitsdruck stark. Gefahren: Ist RH zu lange zu hoch (besonders in der Blüte), steigt das Schimmelrisiko; ist RH zu lange zu niedrig, trocknen Pflanzen aus und geraten in Stress. Starke RH-Schwankungen stressen zusätzlich und deuten auf instabile Regelung hin.',
              tempMeaningHint: 'Temperatur bestimmt, wie viel Feuchtigkeit die Luft aufnehmen kann und beeinflusst damit den VPD direkt. Bei gleicher Luftfeuchte gilt: höhere Temperatur erhöht den VPD, niedrigere Temperatur senkt den VPD. Temperatur und RH müssen daher immer zusammen betrachtet werden: stabile Temperatur hilft, den VPD stabil zu halten und reduziert Pflanzenstress.',
              extTempHistory: 'Wassertank-Temperaturverlauf',
              totalConsumption: 'Gesamtverbrauch',
              totalConsumptionHistory: 'Gesamtverbrauchsverlauf',
              lightConsumption: 'Lichtverbrauch',
              lightConsumptionHistory: 'Lichtverbrauchsverlauf',
              humidifierConsumption: 'Luftbefeuchterverbrauch',
              humidifierConsumptionHistory: 'Luftbefeuchterverbrauchsverlauf',
              heatmatConsumption: 'Heizmatte',
              heatmatConsumptionHistory: 'Heizmattenverbrauchsverlauf',
              exhaustHistory: 'Abluftverlauf',
              exhaustConsumption: 'Abluft',
              heapHistory: 'ESP-Heap Verlauf',
              heapExport24h: '24h CSV herunterladen',
              heapFree: 'Freier Heap',
              heapMin: 'Min. freier Heap',
              heapLargest: 'Größter freier Block',
              heapSize: 'Heap-Größe',
              heapHistoryHint: 'Zeigt den ESP-Speicherverlauf über die Zeit. Freier Heap = aktuell verfügbarer RAM; Min. freier Heap = niedrigster Wert seit dem Boot; Größter freier Block = größter zusammenhängender Speicherblock. Warnungen kommen nur, wenn Werte über mehrere Messungen unter den Schwellwerten bleiben (Standard: free < 120000 B, largest block < 60000 B oder largest/free < 0.35). Recovery wird erst nach mehreren stabilen Messungen und mit Cooldown gesendet, damit es nicht spammt.',
              exportCsv: 'ZIP exportieren',
              consumptionToday: 'Verbrauch / Kosten heute (0-24)',
              tankLevel: 'Tankfüllstand',
              tankDistance: 'Abstand',
              floodDry: 'Flood: trocken',
              floodWater: 'Flood: WASSER',
              floodUnknown: 'Flood: unbekannt',
              floodBattery: 'Batterie',
              floodLastSeen: 'Zuletzt',
              updated: 'Aktualisiert',
              apiOk: 'API: OK',
              online: 'online',
              offline: 'offline',
              lastSuccess: 'Letzter erfolgreicher GET',
              lastUpdate: 'Letztes Update',
              relay: 'Relais',
              on: 'AN',
              off: 'AUS',
              loadFailed: 'Laden fehlgeschlagen',
              noShelly: 'Keine Shelly-Geräte mit konfigurierter IP gefunden.',
              cameraStream: 'Kamera-Stream',
              noRtsp: 'Kein Stream für dieses Zelt konfiguriert.',
              streamReady: 'Stream bereit.',
              streamUpdate: 'Stream update',
              potStrains: 'Topf-Sorten',
              pot1: 'Topf 1',
              pot2: 'Topf 2',
              pot3: 'Topf 3',
              noPotStrains: 'Keine Topf-Sorten zugeordnet.',
              strainNotFound: 'Kein Eintrag in der Sortenbibliothek für diesen Namen gefunden.',
              strainDetails: 'Sortenwerte',
              strainClose: 'Schließen',
              strainFloweringLabel: 'Blütezeit',
              strainGenetics: 'Genetik',
              strainThc: 'THC',
              strainCbd: 'CBD',
              strainFloweringWeeks: 'Blütezeit (Wochen)',
              strainFloweringShort: 'Kurz – bis 8 Wochen',
              strainFloweringMedium: 'Mittel – 9–10 Wochen',
              strainFloweringLong: 'Lang – ab 11 Wochen',
              strainEffects: 'Effekte',
              strainAroma: 'Aroma',
              historyBuilding: 'Historie wird noch aufgebaut…',
              lblIp: 'IP',
              lblGen: 'Gen',
              lblState: 'Status',
              lblEnergy: 'Energie',
              lblCost: 'Kosten',
              openShelly: 'Shelly öffnen',
              openDevice: 'Öffnen',
              lastChange: 'Update',
              agoMinute: 'Min',
              agoHour: 'Std',
              agoDay: 'Tg',
              agoPrefix: 'vor',
              shellyMain: 'Hauptschalter',
              shellyLight: 'Licht',
              shellyHumidifier: 'Luftbefeuchter',
              shellyHeater: 'Heizung',
              shellyHeatmat: 'Heizmatte',
              shellyFan: 'Lüfter',
              shellyExhaust: 'Abluft',
              growPhase: 'Growphase',
              hmacHint: 'Über „Anpassen“, „Solltemperatur“ und „Soll-VPD“ können ausgewählte Grow-Werte direkt im GrowTent-Controller geändert werden. Diese Schreibzugriffe nutzen HMAC (Hash-based Message Authentication Code): Backend und Controller teilen einen geheimen Schlüssel, mit dem jede Anfrage signiert wird. So kann der Controller prüfen, dass die Anfrage unverändert und vom berechtigten Backend stammt. HMAC verschlüsselt die HTTP-Verbindung nicht.',
              growProfileTitle: 'Grow-Profil',
              profilePhase:'Phase',profileFlower:'Blütestart',profileDry:'Trocknungsstart',profilePhase1:'Wachstum',profilePhase2:'Blüte',profilePhase3:'Trocknung',profileDelete:'Löschen',profileUndo:'Rückgängig',profileInvalid:'Bitte eine gültige Phase und ein Datum wählen.',profileExplicitDelete:'Ein vorhandenes Datum nur über Löschen entfernen.',flowerSchedule:'Lichtzeitplan',flowerEditSchedule:'Lichtzeitplan ändern',flowerOn:'Licht AN',flowerOff:'Licht AUS',flowerDay:'Tag',flowerNight:'Nacht',flowerCurrent:'Aktueller Shelly-Zeitplan',flowerMissing:'Nicht eingerichtet',flowerLoading:'Shelly-Zeitplan wird gelesen…',flowerConfirm:'Bestätigen und speichern',flowerConfirmText:'Diesen täglichen Lichtzeitplan jetzt übernehmen und das Blütedatum speichern? Der aktuelle Schaltzustand bleibt bis zum nächsten Schaltzeitpunkt bestehen.',flowerReopen:'Dialog erneut öffnen, um den aktuellen Zeitplan einzulesen.',flowerDryNotice:'Lichtzeitpläne deaktivieren und Licht ausschalten.',flowerDryConfirm:'Lichtzeitpläne deaktivieren, Licht ausschalten und den Trocknungsstart jetzt speichern?',flowerVegConfirm:'Diesen täglichen Lichtzeitplan jetzt übernehmen und die Wachstumsphase speichern? Der aktuelle Schaltzustand bleibt bis zum nächsten Schaltzeitpunkt bestehen.',flowerSchedulesDisabled:'Deaktiviert',flowerSchedulesEnabled:'Aktiv',flowerVerified:'Shelly-Zeitplan und Grow-Profil bestätigt',flowerDryVerified:'Licht AUS, Zeitpläne deaktiviert und Trocknungsprofil bestätigt',
              close: 'Schließen',
              editGrowProfile: 'Anpassen',
              growProfileLoading: 'Wird geladen…',
              growProfileLoadError: 'Editor konnte nicht geladen werden.',
              targetCurrent: "Aktuell",
              targetSave: "Speichern",
              targetSaving: "Wird gespeichert…",
              targetSaved: "Gespeichert und vom Controller bestätigt.",
              targetUnavailable: "Der Controller ist derzeit nicht zum Ändern verfügbar.",
              targetNotConfirmed: "Der Controller hat diesen Wert nicht bestätigt.",
              targetInvalidTemperature: "18–30 °C in 0,5-°C-Schritten einstellen.",
              targetInvalidTemperatureF: "64,4–86 °F in 0,9-°F-Schritten einstellen.",
              targetInvalidVpd: "0,50–3,50 kPa in 0,01-kPa-Schritten einstellen.",
              changeTarget: 'ändern',
              editTemperatureTarget: 'Solltemperatur',
              editVpdTarget: 'Soll-VPD',
              growLoadFailed: 'Controllerzustand konnte nicht geladen werden.',
              growNotConfigured: 'Die Backend Write API ist für dieses Zelt noch nicht vollständig konfiguriert.',
              mainSwitchCost: 'Gesamtkosten',
              mainEnergy: 'Energie',
              resetCounter: 'Zähler zurücksetzen',
              confirmResetCounter: 'Energiezähler wirklich zurücksetzen?',
              minVpdInfo: 'min. VPD Überwachung',
              minVpdMonLabel: 'minVPDMonitoring',
              minVpdOffsetLabel: 'Offset',
              minVpdHystLabel: 'Hysterese',
              minVpd: 'Min. VPD',
              minShort: 'min',
              hysteresis: 'Hysterese (kPa)',
              leafOffset: 'Blatt-Offset',
              irrigationCard: 'Bewässerung',
              irNextRun: 'Nächste',
              irRunsLeft: 'Durchläufe übrig',
              irTimeLeft: 'Restzeit',
              irEndAt: 'Endzeit',
              irLastRun: 'Letzte Bewässerung',
              irLightScheduleMissing: 'Licht-Zeitplan fehlt',
              irLightOnScheduleNotFound: 'kein Licht-ON-Schedule gefunden',
              lastShort: 'Letzte',
              irAmount: 'Menge pro 10s',
              irTimePerTask: 'Zeit/Task',
              irBetweenTasks: 'Pause zwischen Tasks',
              irAmountTotal: 'Menge pro Topf',
              active: 'aktiv',
              growSince: 'Grow seit',
              lightCycle: 'Lichtzyklus',
              day: 'Tag',
              week: 'Woche',
              phaseVegetative: 'Vegetativ',
              phaseFlower: 'Blüte',
              phaseDry: 'Trocknung',
              toggle: 'Umschalten',
              actionFailed: 'Aktion fehlgeschlagen',
              relayToggle: 'Relais schalten',
              disabled: 'Deaktiviert',
              startWatering: 'Bewässerung starten',
              pingTank: 'Tank anpingen',
              irrigationPlan: 'Bewässerungsplan',
              vpdAuto: 'VPD-Automatik',
              everyDays: 'Alle N Tage',
              offsetAfterLight: 'Minuten nach Licht an',
              lastWateringDate: 'Letztes Bewässerungsdatum',
              savePlan: 'Plan speichern',
              cancel: 'Abbrechen',
              active: 'Aktiv',
              scheduleOn: 'AN',
              scheduleOff: 'AUS'
            }
          };

          let currentLang = localStorage.getItem('gt_lang') || 'en';
          let currentTempUnit = localStorage.getItem('gt_temp_unit') || 'C';
          const qTent = Number(new URLSearchParams(window.location.search).get('tent') || '0');
          let currentTentId = Number.isFinite(qTent) && qTent > 0 ? qTent : Number(localStorage.getItem('gt_tent_id') || '1');
          let currentTentMeta = null;
          let currentUserRole = 'none';
          let currentEspOnline = false;
          let currentStatusOk = false;
          let shellyLastSwitches = {};
          let shellyLastActivity = {};
          let shellyLastActivityDirect = {};
          let shellyMainDirectTs = null;
          let currentIrPlan = null;
          let currentIrForecastState = null;
          let currentIrLastRunDate = null;
          let lightScheduleCache = { tentId: null, ts: 0, data: null };
          let currentMinVpdMonitoring = null;
          let currentMinVpdOffset = null;
          let currentMinVpdTarget = null;
          let currentMinVpdEffective = null;
          let currentMinVpdHysteresis = null;
          let isGuestMode = false;
          let viewMode = localStorage.getItem('gt_view_mode') || 'auto';
          let mobileNavExpanded = false;

          function applyThemeFromStorage(){
            const theme = localStorage.getItem('gt_theme') || 'dark';
            document.documentElement.setAttribute('data-theme', theme === 'light' ? 'light' : 'dark');
          }

          function syncMobileNavUi(){
            const side = document.getElementById('sideNav');
            const btn = document.getElementById('mobileNavToggle');
            if (!side || !btn) return;
            const forcedMobile = document.body.classList.contains('force-mobile');
            const narrow = window.matchMedia('(max-width: 1024px)').matches;
            const mobileActive = forcedMobile || narrow;
            if (!mobileActive) {
              side.classList.remove('expanded');
              btn.style.display = 'none';
              return;
            }
            btn.style.display = 'inline-block';
            side.classList.toggle('expanded', mobileNavExpanded);
            btn.textContent = mobileNavExpanded ? tr('navClose') : tr('navOpen');
          }

          function applyViewMode(){
            document.body.classList.remove('force-mobile', 'force-desktop');
            if (viewMode === 'mobile') document.body.classList.add('force-mobile');
            if (viewMode === 'desktop') document.body.classList.add('force-desktop');
            const btn = document.getElementById('viewModeBtn');
            if (btn) {
              btn.textContent = viewMode === 'mobile' ? tr('viewDesktop') : tr('viewMobile');
              btn.style.display = isGuestMode ? 'inline-block' : 'none';
            }
            if (viewMode !== 'mobile') mobileNavExpanded = false;
            syncMobileNavUi();
          }

          function tr(key){
            return (I18N[currentLang] && I18N[currentLang][key]) || I18N.en[key] || key;
          }

          function syncHmacBadge(){
            const badge = document.getElementById('hmacBadge');
            if (!badge) return;
            const configured = !!(currentTentMeta?.backend_write_enabled && currentTentMeta?.backend_controller_url && currentTentMeta?.has_backend_hmac_secret);
            badge.style.display = configured ? 'inline-flex' : 'none';
            badge.setAttribute('aria-hidden', configured ? 'false' : 'true');
          }

          // Native target dialogs: no iframe, content-height messaging or opening loader.
          let targetSnapshot={tentId:0};
          let targetDialogContext=null;
          function targetNumber(value){
            if(!['number','string'].includes(typeof value)||String(value).trim()==='')return null;
            const n=Number(value);return Number.isFinite(n)?n:null;
          }
          function cacheTargetValuesFromPayload(tentId,data){
            if(Number(tentId)!==Number(currentTentId))return;
            const first=keys=>{for(const key of keys){const n=targetNumber(data?.[key]);if(n!==null)return n;}return null;};
            targetSnapshot={tentId:Number(tentId),
              targetTemperature:first(['settings.grow.targetTemperature','settings.targetTemperature','target.targetTempC']),
              targetVPD:first(['settings.grow.targetVPD','settings.targetVPD','target.targetVpdKpa'])};
          }
          function targetSpec(section){
            if(section==='temperature'){const f=currentTempUnit==='F';return {field:'targetTemperature',min:f?64.4:18,max:f?86:30,step:f?0.9:0.5,decimals:1,unit:f?'°F':'°C',label:'editTemperatureTarget',invalid:f?'targetInvalidTemperatureF':'targetInvalidTemperature'};}
            if(section==='vpd')return {field:'targetVPD',min:0.5,max:3.5,step:0.01,decimals:2,unit:'kPa',label:'editVpdTarget',invalid:'targetInvalidVpd'};
            return null;
          }
          function canEditTarget(tentId){
            return currentUserRole==='admin'&&Number(tentId)===Number(currentTentId)&&currentEspOnline&&currentStatusOk&&
              !!(currentTentMeta?.backend_write_enabled&&currentTentMeta?.backend_controller_url&&currentTentMeta?.has_backend_hmac_secret);
          }
          function targetDialogActive(ctx){return targetDialogContext===ctx&&document.getElementById('dbTargetDialog')?.open&&Number(currentTentId)===ctx.tentId;}
          function targetStatus(message='',kind=''){
            const el=document.getElementById('dbTargetStatus');if(el){el.textContent=message;el.className=kind;}
          }
          function targetError(body,fallback){const d=body?.detail;return typeof d==='string'?d:(d?.message||body?.error||fallback);}
          function targetDisplayValue(ctx,value){return ctx.spec.field==='targetTemperature'&&ctx.spec.unit==='°F'?value*1.8+32:value;}
          function targetCanonicalValue(ctx,value){return ctx.spec.field==='targetTemperature'&&ctx.spec.unit==='°F'?Math.round(((value-32)/1.8)*1e8)/1e8:value;}
          function formatTargetInput(ctx,value){return ctx.spec.field==='targetVPD'?Number(value).toFixed(2):ctx.spec.unit==='°F'?targetDisplayValue(ctx,Number(value)).toFixed(1):String(value);}
          function targetValueValid(ctx,value){const units=(value-ctx.spec.min)/ctx.spec.step;return Number.isFinite(value)&&value>=ctx.spec.min&&value<=ctx.spec.max&&Math.abs(units-Math.round(units))<1e-9;}
          function syncTargetDialogActions(){
            const ctx=targetDialogContext;if(!ctx)return;
            const input=document.getElementById('dbTargetInput'),raw=input.value,value=Number(raw);
            document.getElementById('dbTargetSave').disabled=ctx.busy||!ctx.loaded||!ctx.dirty||!canEditTarget(ctx.tentId)||raw===''||targetCanonicalValue(ctx,value)===ctx.current||!targetValueValid(ctx,value);
            input.disabled=ctx.busy;
            txt('dbTargetCancel',tr(ctx.saved?'close':'cancel'));
          }
          function renderTargetDialog(){
            const ctx=targetDialogContext;if(!ctx)return;
            txt('dbTargetTitle',tr(ctx.spec.label));txt('dbTargetInputLabel',`${tr(ctx.spec.label)} (${ctx.spec.unit})`);
            txt('dbTargetCurrentLabel',tr('targetCurrent')+':');txt('dbTargetUnit',ctx.spec.unit);
            txt('dbTargetCurrent',ctx.current===null?'—':targetDisplayValue(ctx,ctx.current).toFixed(ctx.spec.decimals));
            txt('dbTargetSave',tr('targetSave'));syncTargetDialogActions();
          }
          function closeTargetDialog(){
            const dialog=document.getElementById('dbTargetDialog'),ctx=targetDialogContext;
            targetDialogContext=null;
            if(dialog?.open)dialog.close();
            if(!ctx)return;
            document.body.style.overflow=ctx.previousOverflow;
            if(ctx.busy)targetSnapshot={tentId:0};
            if(ctx.focus?.isConnected)ctx.focus.focus();
            if(ctx.tentId===Number(currentTentId))loadLatest().catch(()=>{});
          }
          async function readTargetDialog(ctx){
            try{
              const res=await fetch(`/tents/${ctx.tentId}/grow-profile`,{cache:'no-store'}),body=await res.json().catch(()=>({}));
              if(!res.ok)throw new Error(targetError(body,tr('growLoadFailed')));
              if(!targetDialogActive(ctx))return;
              const value=targetNumber((body?.state?.runtime||body?.state?.stored||{})[ctx.spec.field]);
              if(value===null)throw new Error(tr('growLoadFailed'));
              ctx.current=value;ctx.loaded=true;
              targetSnapshot={...(targetSnapshot.tentId===ctx.tentId?targetSnapshot:{}),tentId:ctx.tentId,[ctx.spec.field]:value};
              if(!ctx.dirty)document.getElementById('dbTargetInput').value=formatTargetInput(ctx,value);
              renderTargetDialog();
            }catch(error){if(targetDialogActive(ctx)){targetStatus(error.message,'error');syncTargetDialogActions();}}
          }
          function openTargetDialog(section){
            const spec=targetSpec(section),dialog=document.getElementById('dbTargetDialog');
            if(!spec||!dialog||!canEditTarget(currentTentId))return;
            if(dialog.open)closeTargetDialog();
            const value=targetSnapshot.tentId===Number(currentTentId)?targetNumber(targetSnapshot[spec.field]):null;
            const ctx={tentId:Number(currentTentId),spec,current:value,loaded:value!==null,dirty:false,busy:false,saved:false,focus:document.activeElement,previousOverflow:document.body.style.overflow};
            targetDialogContext=ctx;
            const input=document.getElementById('dbTargetInput');
            input.min=String(spec.min);input.max=String(spec.max);input.step=String(spec.step);input.value=value===null?'':formatTargetInput(ctx,value);
            targetStatus();renderTargetDialog();dialog.showModal();document.body.style.overflow='hidden';input.focus();input.select();
            if(!ctx.loaded)readTargetDialog(ctx);
          }
          async function saveTargetDialog(event){
            event.preventDefault();const ctx=targetDialogContext,input=document.getElementById('dbTargetInput');
            if(!ctx||ctx.busy||!ctx.loaded||!ctx.dirty)return;
            if(!canEditTarget(ctx.tentId)){targetStatus(tr('targetUnavailable'),'error');syncTargetDialogActions();return;}
            const displayValue=Number(input.value);
            if(input.value===''||!targetValueValid(ctx,displayValue)){targetStatus(tr(ctx.spec.invalid),'error');return;}
            const value=targetCanonicalValue(ctx,displayValue);
            if(value===ctx.current)return;
            ctx.busy=true;targetStatus(tr('targetSaving'));syncTargetDialogActions();
            try{
              const res=await fetch(`/tents/${ctx.tentId}/grow-profile`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({[ctx.spec.field]:value})});
              const body=await res.json().catch(()=>({}));
              if(!res.ok)throw new Error(targetError(body,tr('targetNotConfirmed')));
              const confirmed=targetNumber((body?.state?.runtime||body?.state?.stored||{})[ctx.spec.field]);
              if(body?.verified!==true||confirmed===null||Math.abs(confirmed-value)>1e-6)throw new Error(tr('targetNotConfirmed'));
              if(!targetDialogActive(ctx))return;
              ctx.current=confirmed;ctx.saved=true;ctx.dirty=false;input.value=formatTargetInput(ctx,confirmed);
              targetSnapshot={...(targetSnapshot.tentId===ctx.tentId?targetSnapshot:{}),tentId:ctx.tentId,[ctx.spec.field]:confirmed};
              renderTargetDialog();targetStatus(tr('targetSaved'),'success');
            }catch(error){if(targetDialogActive(ctx))targetStatus(error.message,'error');}
            finally{if(targetDialogActive(ctx)){ctx.busy=false;syncTargetDialogActions();}}
          }
          document.getElementById('dbTargetForm')?.addEventListener('submit',saveTargetDialog);
          document.getElementById('dbTargetInput')?.addEventListener('input',()=>{const ctx=targetDialogContext;if(!ctx)return;ctx.dirty=true;ctx.saved=false;targetStatus();syncTargetDialogActions();});
          for(const eventName of ['change','blur'])document.getElementById('dbTargetInput')?.addEventListener(eventName,()=>{
            const ctx=targetDialogContext,input=document.getElementById('dbTargetInput');
            if(ctx?.spec.field==='targetVPD'&&input.value!==''&&targetValueValid(ctx,Number(input.value)))input.value=formatTargetInput(ctx,Number(input.value));
            syncTargetDialogActions();
          });
          document.getElementById('dbTargetCancel')?.addEventListener('click',closeTargetDialog);
          document.getElementById('dbTargetDialog')?.addEventListener('cancel',event=>{event.preventDefault();closeTargetDialog();});
          document.getElementById('dbTargetDialog')?.addEventListener('close',()=>{if(targetDialogContext&&!document.getElementById('dbTargetDialog').open)closeTargetDialog();});
          document.getElementById('dbTargetDialog')?.addEventListener('click',event=>{if(event.target!==event.currentTarget)return;const r=event.currentTarget.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)closeTargetDialog();});

          function syncGrowProfileAction(){
            const isAdmin = currentUserRole === 'admin';
            const ready = !!(currentTentMeta?.backend_write_enabled && currentTentMeta?.backend_controller_url && currentTentMeta?.has_backend_hmac_secret);
            const visible = isAdmin && ready && currentEspOnline && currentStatusOk;
            for(const [id,key] of [['openGrowProfileBtn','editGrowProfile'],['editTemperatureTargetBtn','editTemperatureTarget'],['editVpdTargetBtn','editVpdTarget']]){
              const btn=document.getElementById(id);
              if(!btn) continue;
              btn.style.display = visible ? 'inline-flex' : 'none';
              btn.disabled = !visible;
              btn.title = visible ? tr(key) : '';
            }
            syncTargetDialogActions();syncProfileDialog();
          }

          let profileDialogContext=null;
          const profileDateInputs={floweringStart:'dbProfileFlower',dryingStart:'dbProfileDry'};
          function profileActive(ctx){return profileDialogContext===ctx&&document.getElementById('dbProfileDialog')?.open&&Number(currentTentId)===ctx.tentId;}
          function profileStatus(message='',kind=''){
            const el=document.getElementById('dbProfileStatus');if(el){el.textContent=message;el.className=kind;}
          }
          function profilePatch(){
            const ctx=profileDialogContext,patch={};if(!ctx?.loaded)return {patch,error:''};
            const phase=Number(document.getElementById('dbProfilePhase').value);
            if(![1,2,3].includes(phase))return {patch,error:tr('profileInvalid')};
            if(phase!==ctx.original.currentPhase)patch.currentPhase=phase;
            for(const [field,id] of Object.entries(profileDateInputs)){
              const value=document.getElementById(id).value,before=ctx.original[field]||'';
              if(ctx.deletes.has(field)){if(before)patch[field]=null;}
              else if(!value&&before)return {patch,error:tr('profileExplicitDelete')};
              else if(value!==before){if(!/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value))return {patch,error:tr('profileInvalid')};patch[field]=value;}
            }
            return {patch,error:''};
          }
          // BEGIN FLOWERING SCHEDULE UI
          function floweringMinutes(value){
            if(!/^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(value||''))return null;
            const [h,m]=value.split(':').map(Number);return h*60+m;
          }
          function floweringTime(minutes){
            const n=(minutes+1440)%1440;return String(Math.floor(n/60)).padStart(2,'0')+':'+String(n%60).padStart(2,'0');
          }
          function floweringCycle(on,off){
            const a=floweringMinutes(on),b=floweringMinutes(off);
            if(a===null||b===null||a===b)return null;
            const day=(b-a+1440)%1440;
            return {day,night:1440-day,on:a,off:b};
          }
          function floweringDuration(n){return Math.floor(n/60)+' h'+(n%60?' '+n%60+' min':'');}
          function floweringToday(){
            const now=new Date();return now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');
          }
          function floweringActive(ctx){
            if(!document.getElementById('dbFlowerSchedule')||!ctx?.loaded)return false;
            const phase=Number(document.getElementById('dbProfilePhase').value);
            return [1,2,3].includes(phase)&&(ctx.original.currentPhase!==phase||document.getElementById('dbFlowerEditSchedule').checked);
          }
          async function readFloweringSchedule(ctx,phase){
            const request={phase};ctx.flowerLoading=request;
            const active=()=>profileActive(ctx)&&ctx.flowerLoading===request;
            try{
              const response=await fetch(`/tents/${ctx.tentId}/phase-transition?phase=${phase}`,{cache:'no-store'}),body=await response.json().catch(()=>({}));
              if(!response.ok)throw new Error(targetError(body,tr('targetUnavailable')));
              if(!active())return;
              if(!body.revision||!body.profile||Number(body.profile.currentPhase)!==ctx.original.currentPhase||(body.profile.floweringStart||'')!==ctx.original.floweringStart||(body.profile.dryingStart||'')!==ctx.original.dryingStart)throw new Error(tr('flowerReopen'));
              ctx.flowerPreview=body;
              if(phase!==3){
                const on=body.on_time||'08:00';
                document.getElementById('dbFlowerOn').value=on;
                document.getElementById('dbFlowerOff').value=ctx.original.currentPhase===phase&&body.enabled&&body.off_time?body.off_time:floweringTime(floweringMinutes(on)+(phase===1?1080:720));
              }
            }catch(error){if(active())ctx.flowerError=error.message;}
            finally{if(active()){ctx.flowerLoading=null;syncProfileDialog();}}
          }
          function syncFloweringControls(ctx){
            const box=document.getElementById('dbFlowerSchedule');if(!box)return false;
            const phase=Number(document.getElementById('dbProfilePhase').value);
            box.hidden=!ctx.loaded||![1,2,3].includes(phase);
            if(box.hidden)return false;
            if(ctx.flowerPhase!==phase){ctx.flowerPhase=phase;ctx.flowerPreview=null;ctx.flowerError='';ctx.flowerLoading=null;ctx.flowerDateInitialized=false;}
            const existing=ctx.original.currentPhase===phase;
            document.getElementById('dbFlowerOptional').hidden=!existing;
            document.getElementById('dbFlowerEditSchedule').disabled=ctx.busy;
            const active=floweringActive(ctx);
            document.getElementById('dbFlowerScheduleFields').hidden=!active;
            if(!active)return false;
            const dateField=phase===2?'floweringStart':phase===3?'dryingStart':null;
            if(!existing&&dateField&&!ctx.deletes.has(dateField)&&!document.getElementById(profileDateInputs[dateField]).value&&!ctx.flowerDateInitialized){
              document.getElementById(profileDateInputs[dateField]).value=floweringToday();ctx.flowerDateInitialized=true;
            }
            if(!ctx.flowerPreview&&!ctx.flowerLoading&&!ctx.flowerError&&!ctx.busy)readFloweringSchedule(ctx,phase);
            const dry=phase===3;
            document.getElementById('dbFlowerTimeControls').hidden=dry;
            document.getElementById('dbFlowerDryNotice').hidden=!dry;
            txt('dbFlowerDryNotice',tr('flowerDryNotice'));
            txt('dbFlowerPreset',phase===1?'18 h / 6 h':'12 h / 12 h');
            const on=document.getElementById('dbFlowerOn'),off=document.getElementById('dbFlowerOff');
            for(const input of [on,off,document.getElementById('dbFlowerPreset')])input.disabled=ctx.busy||!ctx.flowerPreview;
            const c=floweringCycle(on.value,off.value),bar=document.getElementById('dbFlowerTimeline');
            const dayColor='#eab308',nightColor='#344155';
            if(c){
              const points=[...new Set([0,c.on,c.off,1440])].sort((a,b)=>a-b);
              const stops=points.slice(0,-1).map((a,i)=>{
                const b=points[i+1],lit=((a-c.on+1440)%1440)<c.day;
                return (lit?dayColor:nightColor)+' '+a/14.4+'% '+b/14.4+'%';
              });
              bar.style.background='linear-gradient(to right,'+stops.join(',')+')';
            }else bar.style.background=nightColor;
            const summary=c?tr('flowerDay')+': '+floweringDuration(c.day)+' · '+tr('flowerNight')+': '+floweringDuration(c.night):'—';
            bar.setAttribute('aria-label',summary);txt('dbFlowerDuration',summary);
            const preview=ctx.flowerPreview;
            const current=preview?(dry?(preview.enabled?tr('flowerSchedulesEnabled'):tr('flowerSchedulesDisabled'))+' · '+tr(preview.output?'flowerOn':'flowerOff'):(preview.on_time||'—')+' – '+(preview.off_time||'—')+(preview.enabled?'':' ('+tr('flowerSchedulesDisabled')+')')):'';
            txt('dbFlowerCurrent',preview?tr('flowerCurrent')+': '+current:'');
            txt('dbFlowerScheduleStatus',ctx.flowerError||(ctx.flowerLoading?tr('flowerLoading'):''));
            return !ctx.flowerPreview||!!ctx.flowerLoading||!!ctx.flowerError||(!dry&&!c)||(dateField&&!document.getElementById(profileDateInputs[dateField]).value);
          }
          // END FLOWERING SCHEDULE UI
          function syncProfileDialog(){
            const ctx=profileDialogContext;if(!ctx)return;
            const flowerBlocked=syncFloweringControls(ctx),flowerActive=floweringActive(ctx);
            const result=profilePatch();
            txt('dbProfileSave',tr(flowerActive?'flowerConfirm':'targetSave'));
            document.getElementById('dbProfileSave').disabled=ctx.busy||!ctx.loaded||!canEditTarget(ctx.tentId)||!!result.error||flowerBlocked||(!flowerActive&&!Object.keys(result.patch).length);
            document.getElementById('dbProfilePhase').disabled=ctx.busy||!ctx.loaded;
            for(const [field,id] of Object.entries(profileDateInputs)){
              const input=document.getElementById(id),button=document.getElementById(id+'Delete');
              input.disabled=ctx.busy||!ctx.loaded||ctx.deletes.has(field);
              button.disabled=ctx.busy||!ctx.loaded||!ctx.original?.[field];
              button.textContent=tr(ctx.deletes.has(field)?'profileUndo':'profileDelete');
            }
            txt('dbProfileCancel',tr(ctx.saved?'close':'cancel'));
          }
          function renderProfileDialog(){
            txt('dbProfileTitle',tr('growProfileTitle'));txt('dbProfilePhaseLabel',tr('profilePhase'));
            txt('dbProfileFlowerLabel',tr('profileFlower'));txt('dbProfileDryLabel',tr('profileDry'));
            const select=document.getElementById('dbProfilePhase');
            if(select)for(const n of [1,2,3])select.querySelector(`[value="${n}"]`).textContent=tr('profilePhase'+n);
            for(const [id,key] of [['dbFlowerScheduleTitle','flowerSchedule'],['dbFlowerEditLabel','flowerEditSchedule'],['dbFlowerOnLabel','flowerOn'],['dbFlowerOffLabel','flowerOff']])txt(id,tr(key));
            txt('dbProfileSave',tr('targetSave'));syncProfileDialog();
          }
          function fillProfileDialog(ctx,state){
            const phase=targetNumber(state?.currentPhase);
            if(![1,2,3].includes(phase)||!['floweringStart','dryingStart'].every(field=>Object.hasOwn(state,field)&&(state[field]===null||state[field]===''||/^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(state[field]))))throw new Error(tr('growLoadFailed'));
            ctx.original={currentPhase:phase,floweringStart:state.floweringStart||'',dryingStart:state.dryingStart||''};
            ctx.loaded=true;ctx.deletes.clear();
            document.getElementById('dbProfilePhase').value=String(phase);
            for(const [field,id] of Object.entries(profileDateInputs))document.getElementById(id).value=ctx.original[field];
            renderProfileDialog();
          }
          function closeGrowProfileModal(){
            const dialog=document.getElementById('dbProfileDialog'),ctx=profileDialogContext;
            if(ctx?.busy)return;
            profileDialogContext=null;if(dialog?.open)dialog.close();if(!ctx)return;
            document.body.style.overflow=ctx.previousOverflow;
            if(ctx.focus?.isConnected)ctx.focus.focus();
            if(ctx.tentId===Number(currentTentId))loadLatest().catch(()=>{});
          }
          async function readProfileDialog(ctx){
            try{
              const res=await fetch(`/tents/${ctx.tentId}/grow-profile`,{cache:'no-store'}),body=await res.json().catch(()=>({}));
              if(!res.ok)throw new Error(targetError(body,tr('growLoadFailed')));
              if(!profileActive(ctx))return;
              fillProfileDialog(ctx,body?.state?.runtime||body?.state?.stored||{});profileStatus();
            }catch(error){if(profileActive(ctx)){profileStatus(error.message,'error');syncProfileDialog();}}
          }
          function openGrowProfilePage(){openGrowProfileEditor('profile');}
          function openGrowProfileEditor(section){
            if(section==='temperature'||section==='vpd'){openTargetDialog(section);return;}
            const dialog=document.getElementById('dbProfileDialog');
            if(section!=='profile'||!dialog||!canEditTarget(currentTentId))return;
            if(dialog.open)closeGrowProfileModal();
            const ctx={tentId:Number(currentTentId),original:{},deletes:new Set(),loaded:false,busy:false,saved:false,focus:document.activeElement,previousOverflow:document.body.style.overflow};
            profileDialogContext=ctx;
            const edit=document.getElementById('dbFlowerEditSchedule');if(edit)edit.checked=false;
            document.getElementById('dbProfilePhase').value='';
            for(const id of Object.values(profileDateInputs))document.getElementById(id).value='';
            profileStatus(tr('growProfileLoading'));renderProfileDialog();dialog.showModal();document.body.style.overflow='hidden';document.getElementById('dbProfileCancel').focus();readProfileDialog(ctx);
          }
          async function saveProfileDialog(event){
            event.preventDefault();const ctx=profileDialogContext;
            if(!ctx||ctx.busy||!ctx.loaded)return;
            if(!canEditTarget(ctx.tentId)){profileStatus(tr('targetUnavailable'),'error');syncProfileDialog();return;}
            const {patch,error}=profilePatch();if(error){profileStatus(error,'error');return;}
            const flower=floweringActive(ctx);
            let requestBody=patch;
            if(flower){
              if(syncFloweringControls(ctx))return;
              const phase=Number(document.getElementById('dbProfilePhase').value),dry=phase===3;
              const on=dry?null:document.getElementById('dbFlowerOn').value,off=dry?null:document.getElementById('dbFlowerOff').value;
              const cycle=dry?null:floweringCycle(on,off);
              if((!dry&&!cycle)||!ctx.flowerPreview)return;
              patch.currentPhase=phase;
              if(phase===2)patch.floweringStart=document.getElementById('dbProfileFlower').value;
              if(dry)patch.dryingStart=document.getElementById('dbProfileDry').value;
              let confirmation=tr(dry?'flowerDryConfirm':phase===1?'flowerVegConfirm':'flowerConfirmText')+'\\n\\n'+tr('profilePhase')+': '+tr('profilePhase'+phase);
              if(phase===2)confirmation+='\\n'+tr('profileFlower')+': '+patch.floweringStart;
              if(dry)confirmation+='\\n'+tr('profileDry')+': '+patch.dryingStart;
              else confirmation+='\\n'+tr('flowerOn')+': '+on+'\\n'+tr('flowerOff')+': '+off+'\\n'+tr('flowerDay')+': '+floweringDuration(cycle.day)+' / '+tr('flowerNight')+': '+floweringDuration(cycle.night);
              if(!window.confirm(confirmation))return;
              requestBody={revision:ctx.flowerPreview.revision,expected_profile:ctx.flowerPreview.profile,on_time:on,off_time:off,patch,confirmed:true};
            }else if(!Object.keys(patch).length)return;
            ctx.busy=true;profileStatus(tr('targetSaving'));syncProfileDialog();
            try{
              const res=await fetch(`/tents/${ctx.tentId}/${flower?'phase-transition':'grow-profile'}`,{method:flower?'POST':'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify(requestBody)}),body=await res.json().catch(()=>({}));
              if(!res.ok)throw new Error(targetError(body,tr('targetNotConfirmed')));
              const state=body?.state?.runtime||body?.state?.stored||{};
              if(body.verified!==true||!Object.entries(patch).every(([field,value])=>Object.hasOwn(state,field)&&(field==='currentPhase'?targetNumber(state[field])===value:(state[field]||null)===(value||null))))throw new Error(tr('targetNotConfirmed'));
              if(flower&&(body.schedule?.verified!==true||body.schedule.enabled!==(patch.currentPhase!==3)||body.schedule.on_time!==requestBody.on_time||body.schedule.off_time!==requestBody.off_time||(patch.currentPhase===3&&body.schedule.output_off!==true)))throw new Error(tr('targetNotConfirmed'));
              if(!profileActive(ctx))return;
              if(flower){
                const cycle=floweringCycle(requestBody.on_time,requestBody.off_time);
                lightScheduleCache={tentId:ctx.tentId,ts:Date.now(),data:cycle?{ok:true,on_time:requestBody.on_time,off_time:requestBody.off_time,on_minutes:cycle.on,off_minutes:cycle.off,light_hours:cycle.day/60,dark_hours:cycle.night/60}:{ok:true,on_time:null,off_time:null}};
                ctx.flowerPreview=null;ctx.flowerError='';document.getElementById('dbFlowerEditSchedule').checked=false;
              }
              fillProfileDialog(ctx,state);ctx.saved=true;profileStatus(flower?(patch.currentPhase===3?tr('flowerDryVerified'):tr('flowerVerified')+': '+requestBody.on_time+' – '+requestBody.off_time):tr('targetSaved'),'success');
            }catch(error){if(profileActive(ctx)){profileStatus(error.message,'error');if(flower){ctx.flowerPreview=null;ctx.flowerError=tr('flowerReopen');lightScheduleCache={tentId:null,ts:0,data:null};}}}
            finally{if(profileActive(ctx)){ctx.busy=false;syncProfileDialog();}}
          }
          document.getElementById('dbProfileForm')?.addEventListener('submit',saveProfileDialog);
          for(const id of ['dbFlowerOn','dbFlowerOff','dbFlowerEditSchedule'])document.getElementById(id)?.addEventListener('input',()=>{if(profileDialogContext){profileDialogContext.saved=false;profileStatus();syncProfileDialog();}});
          document.getElementById('dbFlowerPreset')?.addEventListener('click',()=>{
            const on=floweringMinutes(document.getElementById('dbFlowerOn').value);
            if(on!==null){document.getElementById('dbFlowerOff').value=floweringTime(on+(Number(document.getElementById('dbProfilePhase').value)===1?1080:720));syncProfileDialog();}
          });

          for(const id of ['dbProfilePhase',...Object.values(profileDateInputs)])for(const event of ['input','change'])document.getElementById(id)?.addEventListener(event,()=>{if(!profileDialogContext)return;profileDialogContext.saved=false;profileStatus();syncProfileDialog();});
          for(const [field,id] of Object.entries(profileDateInputs))document.getElementById(id+'Delete')?.addEventListener('click',()=>{
            const ctx=profileDialogContext;if(!ctx?.loaded||ctx.busy)return;
            if(ctx.deletes.has(field)){ctx.deletes.delete(field);document.getElementById(id).value=ctx.original[field];}
            else if(ctx.original[field]){ctx.deletes.add(field);document.getElementById(id).value='';}
            ctx.saved=false;profileStatus();syncProfileDialog();
          });
          document.getElementById('dbProfileCancel')?.addEventListener('click',closeGrowProfileModal);
          document.getElementById('dbProfileDialog')?.addEventListener('cancel',event=>{event.preventDefault();closeGrowProfileModal();});
          document.getElementById('dbProfileDialog')?.addEventListener('close',()=>{if(profileDialogContext&&!document.getElementById('dbProfileDialog').open)closeGrowProfileModal();});
          document.getElementById('dbProfileDialog')?.addEventListener('click',event=>{if(event.target!==event.currentTarget)return;const r=event.currentTarget.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)closeGrowProfileModal();});

          function applyI18n(){
            txt('titleMain', tr('title'));
            txt('openGrowProfileBtn', tr('editGrowProfile'));
            txt('editTemperatureTargetBtn',tr('changeTarget'));
            txt('editVpdTargetBtn',tr('changeTarget'));
            window.GrowTentVpdTable?.refresh();
            renderTargetDialog();renderProfileDialog();
            txt('sourceText', '');
            txt('navTitle', tr('nav'));
            txt('navStrains', tr('strains'));
            txt('navSetup', tr('setup'));
            txt('langLabel', tr('language'));
            txt('rangeLabel', tr('range'));
            txt('rangeLabelLive', currentLang === 'de' ? 'Zeitraum für Verläufe:' : 'Range for history:');
            txt('rangeHintLive', '');
            txt('tempUnitLabel', tr('tempUnit'));
            txt('lblTemp', tr('temperature'));
            txt('lblHum', tr('humidity'));
            txt('lblVpd', tr('vpd'));
            txt('lblExtTemp', 'DS18B20');
            txt('lblSoilSensors', tr('soilMoisture'));
            txt('soilSensorsLastChange', `${tr('lastChange')}: -`);
            txt('lblTankLevel', tr('tankLevel'));
            txt('tankLevelSub', `${tr('tankDistance')}: - cm`);
            txt('tankPercent', '- %');
            // main power label removed
            txt('tempTarget', `${tr('target')}: -`);
            txt('tempRaw', `${tr('rawValue')}: -`);
            txt('humRaw', `${tr('rawValue')}: -`);
            html('vpdTarget', `<span style="display:flex; justify-content:space-between; gap:8px;"><span style="display:flex; flex-direction:column; gap:2px;"><span>${tr('target')}: -</span><span>${tr('minShort')}: -</span></span><span>${tr('leafOffset')}: -</span></span>`);
            txt('lblRelays', tr('relays'));
            txt('lblRelaysExtra', tr('relaysExtra'));
            txt('lblShelly', tr('shelly'));
            txt('lblTempHistoryText', tr('tempHistory'));
            txt('lblHumHistoryText', tr('humHistory'));
            txt('lblVpdHistoryText', tr('vpdHistory'));
            txt('lblSoilMoistureHistory', tr('soilMoistureHistory'));
            txt('lblAlphaHistoryText', tr('alphaHistory'));
            const showInfoPopover = (anchorEl, text) => {
              const pop = document.getElementById('alphaHintPopover');
              if (!pop || !anchorEl) return;
              pop.textContent = text || '';
              pop.style.display = 'block';
              pop.style.left = '12px';
              pop.style.top = '12px';

              const r = anchorEl.getBoundingClientRect();
              const vv = window.visualViewport;
              const viewportLeft = vv ? vv.offsetLeft : 0;
              const viewportTop = vv ? vv.offsetTop : 0;
              const viewportWidth = vv ? vv.width : window.innerWidth;
              const viewportHeight = vv ? vv.height : window.innerHeight;
              const margin = 12;
              const gap = 10;
              const pr = pop.getBoundingClientRect();

              const minLeft = viewportLeft + margin;
              const maxLeft = Math.max(minLeft, viewportLeft + viewportWidth - pr.width - margin);
              let left = Math.min(maxLeft, Math.max(minLeft, r.left));

              let top = r.bottom + gap;
              const maxBottom = viewportTop + viewportHeight - margin;
              if (top + pr.height > maxBottom) top = r.top - pr.height - gap;
              top = Math.max(viewportTop + margin, Math.min(top, maxBottom - pr.height));

              pop.style.left = `${Math.round(left)}px`;
              pop.style.top = `${Math.round(top)}px`;
            };
            const vpdMeaningEl = document.getElementById('vpdMeaningHint');
            if (vpdMeaningEl) {
              const hint = tr('vpdMeaningHint');
              vpdMeaningEl.removeAttribute('title');
              vpdMeaningEl.setAttribute('aria-label', hint);
              vpdMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(vpdMeaningEl, hint); };
            }
            const tempMeaningEl = document.getElementById('tempMeaningHint');
            if (tempMeaningEl) {
              const hint = tr('tempMeaningHint');
              tempMeaningEl.removeAttribute('title');
              tempMeaningEl.setAttribute('aria-label', hint);
              tempMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(tempMeaningEl, hint); };
            }
            const humMeaningEl = document.getElementById('humMeaningHint');
            if (humMeaningEl) {
              const hint = tr('humMeaningHint');
              humMeaningEl.removeAttribute('title');
              humMeaningEl.setAttribute('aria-label', hint);
              humMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(humMeaningEl, hint); };
            }
            const hmacMeaningEl = document.getElementById('hmacMeaningHint');
            if (hmacMeaningEl) {
              const hint = tr('hmacHint');
              hmacMeaningEl.removeAttribute('title');
              hmacMeaningEl.setAttribute('aria-label', hint);
              hmacMeaningEl.onclick = (ev) => { ev.preventDefault(); ev.stopPropagation(); showInfoPopover(hmacMeaningEl, hint); };
            }
            const humHistoryMeaningEl = document.getElementById('humHistoryMeaningHint');
            if (humHistoryMeaningEl) {
              const hint = tr('humMeaningHint');
              humHistoryMeaningEl.removeAttribute('title');
              humHistoryMeaningEl.setAttribute('aria-label', hint);
              humHistoryMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(humHistoryMeaningEl, hint); };
            }
            const tempHistoryMeaningEl = document.getElementById('tempHistoryMeaningHint');
            if (tempHistoryMeaningEl) {
              const hint = tr('tempMeaningHint');
              tempHistoryMeaningEl.removeAttribute('title');
              tempHistoryMeaningEl.setAttribute('aria-label', hint);
              tempHistoryMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(tempHistoryMeaningEl, hint); };
            }
            const vpdHistoryMeaningEl = document.getElementById('vpdHistoryMeaningHint');
            if (vpdHistoryMeaningEl) {
              const hint = tr('vpdMeaningHint');
              vpdHistoryMeaningEl.removeAttribute('title');
              vpdHistoryMeaningEl.setAttribute('aria-label', hint);
              vpdHistoryMeaningEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(vpdHistoryMeaningEl, hint); };
            }
            const alphaHintEl = document.getElementById('alphaHistoryHint');
            if (alphaHintEl) {
              const hint = tr('alphaHint');
              alphaHintEl.removeAttribute('title');
              alphaHintEl.setAttribute('aria-label', hint);
              alphaHintEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(alphaHintEl, hint); };
            }
            txt('lblExtTempHistory', `${extTempLabelBase()} ${currentLang === 'de' ? 'Verlauf' : 'History'}`);
            txt('lblMainWHistory', tr('totalConsumptionHistory'));
            txt('lblLightWHistory', tr('lightConsumptionHistory'));
            txt('lblHumidifierWHistory', tr('humidifierConsumptionHistory'));
            txt('lblHeatmatWHistory', tr('heatmatConsumptionHistory'));
            txt('lblExhaustWHistory', tr('exhaustHistory'));
            txt('lblSoilMoistureHistory', tr('soilMoistureHistory'));
            txt('lblHeapHistoryText', tr('heapHistory'));
            txt('heapExportBtn', tr('heapExport24h'));
            const heapHistoryHintEl = document.getElementById('heapHistoryHint');
            if (heapHistoryHintEl) {
              const hint = tr('heapHistoryHint');
              heapHistoryHintEl.removeAttribute('title');
              heapHistoryHintEl.setAttribute('aria-label', hint);
              heapHistoryHintEl.onclick = (ev) => { ev.preventDefault(); showInfoPopover(heapHistoryHintEl, hint); };
            }
            txt('lblStream', tr('cameraStream'));
            txt('streamInfo', tr('noRtsp'));
            txt('streamOpenBtn', tr('openPreview'));
            txt('exportCsvBtn', tr('exportCsv'));
            txt('espOpenBtn', tr('openEsp'));
            txt('espStatsBtn', tr('openEspStats'));
            txt('pollErrorsBtn', tr('openPollErrors'));
            txt('pollErrorsModalTitle', tr('pollErrorsModalTitle'));
            txt('pollErrorsModalHint', tr('pollErrorsModalHint'));
            txt('uptimeBadge', `${tr('uptime')}: -`);
            applyViewMode();
            txt('lblGrowPhase', tr('growPhase'));
            syncHmacBadge();
            txt('lblMainEnergy', tr('mainEnergy'));
            txt('lblMainCost', tr('mainSwitchCost'));
            txt('lblMainKwhToday', tr('consumptionToday'));
            txt('lblIrrigationCard', tr('irrigationCard'));
            txt('irActiveBadge', tr('active'));
            txt('irNextRun', `${tr('irNextRun')}: -`);
            txt('dbIrPlanTitle', tr('irrigationPlan'));
            txt('dbIrPlanEnabledLabel', tr('active'));
            txt('dbIrPlanEveryDaysLabel', tr('everyDays'));
            txt('dbIrPlanOffsetLabel', tr('offsetAfterLight'));
            txt('dbIrPlanLastRunDateLabel', tr('lastWateringDate'));
            txt('dbIrPlanSaveBtn', tr('savePlan'));
            txt('dbIrPlanCancelBtn', tr('cancel'));
            txt('dbExhPlanTitle', tr('exhaustVpdPlan'));
            txt('dbExhPlanEnabledLabel', tr('active'));
            txt('dbExhPlanMinVpdLabel', tr('minVpd'));
            txt('dbExhPlanHystLabel', tr('hysteresis'));
            txt('dbExhPlanSaveBtn', tr('savePlan'));
            txt('dbExhPlanCancelBtn', tr('cancel'));
            txt('dbMinVpdInfoTitle', tr('minVpdInfo') + ' ESP');
            txt('dbMinVpdMonStateLabel', tr('minVpdMonLabel') + ':');
            const irActiveBadge = document.getElementById('irActiveBadge');
            if (irActiveBadge) irActiveBadge.style.display = 'none';
            txt('mainKwhTodayValue', '- kWh / - €');
            const phaseActions = document.getElementById('phaseActions');
            if (phaseActions) {
              phaseActions.innerHTML = `<button id="resetEnergyBtn" type="button">${tr('resetCounter')}</button><button id="openMinVpdInfoBtn" type="button">${tr('minVpdInfo')}</button>`;
              document.getElementById('resetEnergyBtn')?.addEventListener('click', async () => {
                if (!window.confirm(tr('confirmResetCounter'))) return;
                await resetShellyEnergy();
              });
              document.getElementById('openMinVpdInfoBtn')?.addEventListener('click', async () => {
                await openDashboardMinVpdInfoModal();
              });
              syncGrowProfileAction();
              syncHmacBadge();
            }
            txt('tempLastChange', `${tr('lastChange')} -`);
            txt('humLastChange', `${tr('lastChange')} -`);
            txt('vpdLastChange', `${tr('lastChange')} -`);
            txt('extTempLastChange', `${tr('lastChange')} -`);
            txt('tankLastChange', `${tr('lastChange')} -`);
            renderTentHeader();
          }

          document.addEventListener('click', (ev) => {
            const pop = document.getElementById('alphaHintPopover');
            const triggerAlpha = document.getElementById('alphaHistoryHint');
            const triggerVpd = document.getElementById('vpdMeaningHint');
            const triggerTemp = document.getElementById('tempMeaningHint');
            const triggerHum = document.getElementById('humMeaningHint');
            const triggerHmac = document.getElementById('hmacMeaningHint');
            const triggerHumHistory = document.getElementById('humHistoryMeaningHint');
            const triggerTempHistory = document.getElementById('tempHistoryMeaningHint');
            const triggerVpdHistory = document.getElementById('vpdHistoryMeaningHint');
            const triggerHeapHistory = document.getElementById('heapHistoryHint');
            if (!pop || pop.style.display !== 'block') return;
            if (ev.target === triggerAlpha || triggerAlpha?.contains(ev.target)) return;
            if (ev.target === triggerVpd || triggerVpd?.contains(ev.target)) return;
            if (ev.target === triggerTemp || triggerTemp?.contains(ev.target)) return;
            if (ev.target === triggerHum || triggerHum?.contains(ev.target)) return;
            if (ev.target === triggerHmac || triggerHmac?.contains(ev.target)) return;
            if (ev.target === triggerHumHistory || triggerHumHistory?.contains(ev.target)) return;
            if (ev.target === triggerTempHistory || triggerTempHistory?.contains(ev.target)) return;
            if (ev.target === triggerVpdHistory || triggerVpdHistory?.contains(ev.target)) return;
            if (ev.target === triggerHeapHistory || triggerHeapHistory?.contains(ev.target)) return;
            if (pop.contains(ev.target)) return;
            pop.style.display = 'none';
          });

          document.getElementById('pollErrorsBtn')?.addEventListener('click', (ev) => {
            ev.preventDefault();
            openPollErrorsModal();
          });
          document.getElementById('pollErrorsModalCloseBtn')?.addEventListener('click', closePollErrorsModal);
          document.getElementById('pollErrorsModal')?.addEventListener('click', (ev) => {
            if (ev.target?.id === 'pollErrorsModal') closePollErrorsModal();
          });

          function txt(id, val){
            const el=document.getElementById(id);
            if(!el) return;
            if (id === 'status') {
              if (typeof window.__statusKnown !== 'boolean') window.__statusKnown = false;
              const esc = (v) => String(v ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;');
              const statusText = document.getElementById('statusText') || el;
              const s = String(val ?? '').trim();
              if (s) {
                window.__statusKnown = true;
                currentStatusOk = false;
                statusText.innerHTML = `Status: <span class="status-err">${esc(s)}</span>`;
              } else if (window.__statusKnown) {
                currentStatusOk = true;
                statusText.innerHTML = `Status: <span class="status-ok">OK</span>`;
              } else {
                currentStatusOk = false;
                statusText.innerHTML = `Status:`;
              }
              syncGrowProfileAction();
              syncHmacBadge();
              return;
            }
            el.textContent = val;
          }
          function html(id, val){ const el=document.getElementById(id); if(el) el.innerHTML=val; }
          function escHtml(v){ return String(v ?? '').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;'); }

          function getTentOnlineState(capturedAt){
            if (!capturedAt) return false;
            const ts = Date.parse(capturedAt);
            if (!Number.isFinite(ts)) return false;
            // Mark tent as offline if last successful poll is older than 2 minutes.
            return (Date.now() - ts) <= 120000;
          }

          function formatLastSuccess(capturedAt){
            return formatShellyChangeTime(capturedAt);
          }

          function formatShellyChangeTime(ts){
            if (!ts) return '-';
            const d = new Date(ts);
            if (Number.isNaN(d.getTime())) return '-';

            const diffMs = Date.now() - d.getTime();
            if (!Number.isFinite(diffMs) || diffMs < 0) return '-';

            const diffMin = Math.floor(diffMs / 60000);
            if (diffMin < 1) return `${tr('agoPrefix')} 1 ${tr('agoMinute')}`;
            if (diffMin < 60) return `${tr('agoPrefix')} ${diffMin} ${tr('agoMinute')}`;

            const diffHour = Math.floor(diffMin / 60);
            if (diffHour < 24) return `${tr('agoPrefix')} ${diffHour} ${tr('agoHour')}`;

            const diffDay = Math.floor(diffHour / 24);
            return `${tr('agoPrefix')} ${diffDay} ${tr('agoDay')}`;
          }

          function formatUptimeSingleUnit(secondsRaw){
            const s = Number(secondsRaw);
            if (!Number.isFinite(s) || s < 0) return '-';
            const days = Math.floor(s / 86400);
            if (days >= 1) return `${days} ${tr('uptimeDay')}`;
            const hours = Math.floor(s / 3600);
            if (hours >= 1) return `${hours} ${tr('uptimeHour')}`;
            const minutes = Math.floor(s / 60);
            if (minutes >= 1) return `${minutes} ${tr('uptimeMinute')}`;
            return `${Math.floor(s)} ${tr('uptimeSecond')}`;
          }

          function getLastMetricChangeTimestamp(points, key){
            if (!Array.isArray(points) || points.length < 2) return null;
            let prev = null;
            let lastTs = null;
            for (const p of points) {
              const cur = Number(p?.[key]);
              if (!Number.isFinite(cur)) continue;
              if (prev === null) {
                prev = cur;
                continue;
              }
              if (Math.abs(cur - prev) > 1e-9) {
                lastTs = p.t || null;
              }
              prev = cur;
            }
            return lastTs;
          }

          function getControllerBaseUrl(sourceUrl){
            try {
              const u = new URL(String(sourceUrl || ''), window.location.origin);
              return `${u.protocol}//${u.host}`;
            } catch {
              return null;
            }
          }

          function closePollErrorsModal(){
            const modal = document.getElementById('pollErrorsModal');
            const frame = document.getElementById('pollErrorsFrame');
            if (modal) modal.style.display = 'none';
            if (frame) frame.src = 'about:blank';
          }

          function openPollErrorsModal(){
            const modal = document.getElementById('pollErrorsModal');
            const frame = document.getElementById('pollErrorsFrame');
            if (!modal || !frame || !currentTentMeta?.id) return;
            frame.src = `/poll-errors?tent=${encodeURIComponent(currentTentMeta.id)}`;
            modal.style.display = 'flex';
          }

          function floodBool(value){
            if (value === true || value === 1) return true;
            const s = String(value ?? '').trim().toLowerCase();
            return s === 'true' || s === '1' || s === 'yes' || s === 'on';
          }

          function formatFloodLastSeen(value){
            const raw = String(value || '').trim();
            if (!raw) return '';
            const ms = Date.parse(raw);
            if (!Number.isFinite(ms)) return raw;
            const locale = currentLang === 'de' ? 'de-DE' : 'en-GB';
            return new Date(ms).toLocaleString(locale, {day:'2-digit', month:'2-digit', year:'numeric', hour:'2-digit', minute:'2-digit'});
          }

          function renderFloodStatus(payload){
            const widget = document.getElementById('floodStatusWidget');
            const main = document.getElementById('floodStatusMain');
            const meta = document.getElementById('floodStatusMeta');
            if (!widget || !main || !meta) return;
            const configured = floodBool(payload?.['sensors.flood.configured']);
            if (!configured) {
              widget.style.display = 'none';
              main.textContent = '';
              meta.textContent = '';
              return;
            }
            const status = String(payload?.['sensors.flood.status'] || '').trim().toLowerCase();
            const alarm = floodBool(payload?.['sensors.flood.alarm']) || status === 'alarm';
            const batteryRaw = payload?.['sensors.flood.batteryPct'];
            const battery = (batteryRaw !== null && batteryRaw !== undefined && batteryRaw !== '') ? Number(batteryRaw) : NaN;
            const batteryLow = Number.isFinite(battery) && battery <= 7;
            let state = 'unknown';
            let label = tr('floodUnknown');
            if (alarm) {
              state = 'alarm';
              label = `⚠ ${tr('floodWater')}`;
            } else if (status === 'ok') {
              state = batteryLow ? 'battery-low' : 'ok';
              label = `✓ ${tr('floodDry')}`;
            } else if (batteryLow) {
              state = 'battery-low';
            }
            widget.classList.remove('ok', 'alarm', 'battery-low', 'unknown');
            widget.classList.add(state);
            main.textContent = label;
            const parts = [];
            if (Number.isFinite(battery)) parts.push(`${tr('floodBattery')} ${Math.round(battery)} %`);
            const lastSeen = formatFloodLastSeen(payload?.['sensors.flood.lastSeen']);
            if (lastSeen) parts.push(`${tr('floodLastSeen')} ${lastSeen}`);
            meta.textContent = parts.join(' · ');
            meta.style.display = parts.length ? 'block' : 'none';
            widget.title = parts.length ? `${label} — ${parts.join(' · ')}` : label;
            widget.style.display = 'inline-flex';
          }

          function renderTentHeader(){
            const espBtn = document.getElementById('espOpenBtn');
            const espStatsBtn = document.getElementById('espStatsBtn');
            const pollErrorsBtn = document.getElementById('pollErrorsBtn');
            const uptimeEl = document.getElementById('uptimeBadge');
            if (!currentTentMeta) {
              if (espBtn) { espBtn.style.display = 'none'; espBtn.removeAttribute('href'); }
              if (espStatsBtn) { espStatsBtn.style.display = 'none'; espStatsBtn.removeAttribute('href'); }
              if (pollErrorsBtn) { pollErrorsBtn.style.display = 'none'; pollErrorsBtn.removeAttribute('href'); }
              if (uptimeEl) { uptimeEl.style.display = 'none'; uptimeEl.textContent = `${tr('uptime')}: -`; }
              return;
            }
            const online = getTentOnlineState(currentTentMeta.capturedAt);
            const statusLabel = online ? tr('online') : tr('offline');
            const statusClass = online ? 'online' : 'offline';
            const last = formatLastSuccess(currentTentMeta.capturedAt);
            html('titleMain', `${escHtml(currentTentMeta.navName)} <span class="status-pill ${statusClass}" title="${escHtml(statusLabel)}" aria-label="${escHtml(statusLabel)}"><span class="status-dot"></span></span><span class="status-meta">${tr('lastChange')} ${escHtml(last)}</span>`);
            html('sourceText', '');

            const espUrl = getControllerBaseUrl(currentTentMeta.source_url);
            if (espBtn && espUrl) {
              espBtn.href = espUrl;
              espBtn.style.display = 'inline-block';
            } else if (espBtn) {
              espBtn.style.display = 'none';
              espBtn.removeAttribute('href');
            }
            if (espStatsBtn && espUrl) {
              const base = espUrl.endsWith('/') ? espUrl.slice(0, -1) : espUrl;
              espStatsBtn.href = `${base}/api/state`;
              espStatsBtn.style.display = 'inline-block';
            } else if (espStatsBtn) {
              espStatsBtn.style.display = 'none';
              espStatsBtn.removeAttribute('href');
            }

            if (pollErrorsBtn && currentTentMeta?.id) {
              pollErrorsBtn.href = `/poll-errors?tent=${encodeURIComponent(currentTentMeta.id)}`;
              pollErrorsBtn.style.display = 'inline-block';
            } else if (pollErrorsBtn) {
              pollErrorsBtn.style.display = 'none';
              pollErrorsBtn.removeAttribute('href');
            }
          }

          function finiteNumber(value){
            if(value===null || value===undefined || typeof value==='boolean' || !['number','string'].includes(typeof value) || String(value).trim()==='')return null;
            const n=Number(value);return Number.isFinite(n)?n:null;
          }
          function espControlVpd(payload){
            if(Object.hasOwn(payload||{},'sensors.climate.fresh') && payload['sensors.climate.fresh']!==true)return null;
            if(Object.hasOwn(payload||{},'sensors.climate.status') && payload['sensors.climate.status']!=='ok')return null;
            const n=finiteNumber(payload?.['sensors.cur.vpdKpa']);return n!==null && n>=0?n:null;
          }
          function vpdHistoryValue(point){const n=finiteNumber(point?.vpd);return n!==null && n>=0?n:null;}
          function fmtNum(value, decimals){
            const n = finiteNumber(value);
            return Number.isFinite(n) ? n.toFixed(decimals) : '-';
          }

          function setAlphaLed(id, alphaVal){
            const el = document.getElementById(id);
            if (!el) return;
            el.classList.remove('alpha-led-green', 'alpha-led-yellow', 'alpha-led-red', 'alpha-led-off');
            const a = Number(alphaVal);
            if (!Number.isFinite(a)) {
              el.classList.add('alpha-led-off');
              el.title = 'α: -';
              return;
            }
            if (a < 0.10) el.classList.add('alpha-led-green');
            else if (a <= 0.20) el.classList.add('alpha-led-yellow');
            else el.classList.add('alpha-led-red');
            el.title = `α: ${a.toFixed(2)}`;
          }

          function setHistoryOverlays(message){
            const ids = [
              'historyOverlayTemp', 'historyOverlayHum', 'historyOverlayVpd',
              'historyOverlaySoilMoisture', 'historyOverlayAlpha', 'historyOverlayExtTemp', 'historyOverlayMainW',
              'historyOverlayLightW', 'historyOverlayHumidifierW', 'historyOverlayHeatmatW', 'historyOverlayExhaustW'
            ];
            ids.forEach((id) => {
              const el = document.getElementById(id);
              if (!el) return;
              if (message) {
                el.textContent = message;
                el.style.display = 'flex';
              } else {
                el.textContent = '';
                el.style.display = 'none';
              }
            });
          }

          function arcPath(cx, cy, r){
            return `M ${cx-r} ${cy} A ${r} ${r} 0 0 1 ${cx+r} ${cy}`;
          }

          function pointOnSemi(cx, cy, r, p){
            const clamped = Math.max(0, Math.min(1, Number.isFinite(p) ? p : 0));
            const angle = Math.PI - (Math.PI * clamped);
            return { x: cx + Math.cos(angle) * r, y: cy - Math.sin(angle) * r };
          }

          function renderSemiGauge(wrapId, fillClass, value, min, max, targetValue = null, valueLabel = ''){
            const wrap = document.getElementById(wrapId);
            if (!wrap) return;

            const cx = 80, cy = 76, r = 56;
            const p = (Number(value) - min) / (max - min);
            const valPoint = pointOnSemi(cx, cy, r, p);
            const basePath = arcPath(cx, cy, r);
            const pClamped = Math.max(0, Math.min(1, Number.isFinite(p) ? p : 0));
            const fillPath = finiteNumber(value)===null ? '' : `M ${cx-r} ${cy} A ${r} ${r} 0 0 1 ${valPoint.x} ${valPoint.y}`;

            let targetDot = '';
            if (Number.isFinite(Number(targetValue))) {
              const tp = (Number(targetValue) - min) / (max - min);
              const tPoint = pointOnSemi(cx, cy, r, tp);
              targetDot = `<circle class="g-target" cx="${tPoint.x}" cy="${tPoint.y}" r="4"></circle>`;
            }

            wrap.innerHTML = `
              <svg viewBox="0 0 160 92" role="img" aria-label="gauge">
                <path class="g-track" d="${basePath}"></path>
                <path class="${fillClass}" d="${fillPath}"></path>
                ${targetDot}
                <text class="g-value" x="80" y="88">${valueLabel}</text>
              </svg>
            `;
          }

          function updateCurrentGauges(tempValue, humValue, vpdValue, tempTarget, vpdTarget){
            const tMin = currentTempUnit === 'F' ? 32 : 0;
            const tMax = currentTempUnit === 'F' ? 104 : 40;
            const tempLabel = Number.isFinite(Number(tempValue)) ? `${Number(tempValue).toFixed(1)}°${currentTempUnit}` : '-';
            const humLabel = Number.isFinite(Number(humValue)) ? `${Number(humValue).toFixed(1)}%` : '-';
            const vpdLabel = Number.isFinite(finiteNumber(vpdValue)) ? `${Number(vpdValue).toFixed(2)} kPa` : '-';
            renderSemiGauge('gaugeTempWrap', 'g-fill-temp', tempValue, tMin, tMax, tempTarget, tempLabel);
            renderSemiGauge('gaugeHumWrap', 'g-fill-hum', humValue, 0, 100, null, humLabel);
            renderSemiGauge('gaugeVpdWrap', 'g-fill-vpd', vpdValue, 0, 3, vpdTarget, vpdLabel);
          }

          function firstNum(obj, keys){
            for (const k of keys) {
              const n = finiteNumber(obj?.[k]);
              if (Number.isFinite(n)) return n;
            }
            return null;
          }

          function hasTextValue(value){
            return String(value ?? '').trim().length > 0;
          }

          function isHeatmatDefined(payload = {}){
            if (!payload || typeof payload !== 'object') return false;
            if (hasTextValue(payload['settings.shelly.heatmat.ip'])) return true;
            if (payload['settings.shelly.heatmat.enabled'] === true) return true;
            if (payload['cur.shelly.heatmat.isOn'] !== undefined) return true;
            return firstNum(payload, ['cur.shelly.heatmat.Watt', 'cur.shelly.heatmat.watt', 'shelly.heatmat.watt']) !== null;
          }

          function setHeatmatHistoryVisible(visible){
            const card = document.getElementById('heatmatWCard');
            if (!card) return;
            const show = !!visible;
            card.style.display = show ? '' : 'none';
            if (!show && heatmatWChart) {
              try { heatmatWChart.destroy(); } catch {}
              heatmatWChart = null;
            }
          }

          function isHeatmatHistoryVisible(){
            const card = document.getElementById('heatmatWCard');
            return !!card && card.style.display !== 'none';
          }

          function isExhaustDefined(payload = {}){
            if (!payload || typeof payload !== 'object') return false;
            if (hasTextValue(payload['settings.shelly.exhaust.ip'])) return true;
            if (payload['settings.shelly.exhaust.enabled'] === true) return true;
            if (payload['cur.shelly.exhaust.isOn'] !== undefined) return true;
            return firstNum(payload, ['cur.shelly.exhaust.Watt', 'cur.shelly.exhaust.watt', 'shelly.exhaust.watt']) !== null;
          }

          function setExhaustHistoryVisible(visible){
            const card = document.getElementById('exhaustWCard');
            if (!card) return;
            const show = !!visible;
            card.style.display = show ? '' : 'none';
            if (!show && exhaustWChart) {
              try { exhaustWChart.destroy(); } catch {}
              exhaustWChart = null;
            }
          }

          function isExhaustHistoryVisible(){
            const card = document.getElementById('exhaustWCard');
            return !!card && card.style.display !== 'none';
          }

          function cToF(c){
            const n = Number(c);
            return Number.isFinite(n) ? (n * 9/5) + 32 : null;
          }

          function convertTempFromC(c){
            if (currentTempUnit === 'F') return cToF(c);
            return Number(c);
          }

          function parseDurationToSeconds(v){
            const s = String(v || '').trim();
            if (!s) return null;
            const p = s.split(':').map(x => Number(x));
            if (p.some(n => !Number.isFinite(n))) return null;
            if (p.length === 2) {
              // Firmware value is interpreted as h:mm (e.g. 0:22 = 22 minutes).
              return (p[0] * 3600) + (p[1] * 60);
            }
            if (p.length === 3) {
              return (p[0] * 3600) + (p[1] * 60) + p[2];
            }
            return null;
          }

          function calcEndTimeLabel(timeLeft){
            const sec = parseDurationToSeconds(timeLeft);
            if (!Number.isFinite(sec)) return '-';
            const end = new Date(Date.now() + (sec * 1000));
            // Display as h:min (hour without forced leading zero).
            return end.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
          }

          function parseLightOnMinFromLine(line){
            const s = String(line || '');
            const m = /ON\\s*(\\d{1,2}):(\\d{2})/i.exec(s);
            if (!m) return null;
            const h = Number(m[1]);
            const mi = Number(m[2]);
            if (!Number.isFinite(h) || !Number.isFinite(mi) || h < 0 || h > 23 || mi < 0 || mi > 59) return null;
            return (h * 60) + mi;
          }

          function parseLightOffMinFromLine(line){
            const s = String(line || '');
            const m = /OFF\\s*(\\d{1,2}):(\\d{2})/i.exec(s);
            if (!m) return null;
            const h = Number(m[1]);
            const mi = Number(m[2]);
            if (!Number.isFinite(h) || !Number.isFinite(mi) || h < 0 || h > 23 || mi < 0 || mi > 59) return null;
            return (h * 60) + mi;
          }

          function formatCycleHours(minutes){
            const n = Number(minutes);
            if (!Number.isFinite(n)) return null;
            const hours = n / 60;
            if (Math.abs(hours - Math.round(hours)) < 0.01) return String(Math.round(hours));
            return hours.toFixed(1).replace(/\\.0$/, '');
          }

          function lightCycleFromMinutes(onMin, offMin){
            if(onMin===null||onMin===undefined||offMin===null||offMin===undefined)return null;
            const on = Number(onMin);
            const off = Number(offMin);
            if (!Number.isFinite(on) || !Number.isFinite(off)) return null;
            let lightMin = (off - on + (24 * 60)) % (24 * 60);
            if (!Number.isFinite(lightMin) || lightMin <= 0) return null;
            const darkMin = (24 * 60) - lightMin;
            const light = formatCycleHours(lightMin);
            const dark = formatCycleHours(darkMin);
            return (light && dark) ? `${light}/${dark}` : null;
          }

          function lightCycleFromLine(line){
            return lightCycleFromMinutes(parseLightOnMinFromLine(line), parseLightOffMinFromLine(line));
          }

          function lightCycleFromSchedule(schedule){
            if (!schedule || typeof schedule !== 'object') return null;
            if (schedule.cycle_label) return String(schedule.cycle_label);
            const lightHours = Number(schedule.light_hours);
            const darkHours = Number(schedule.dark_hours);
            if (Number.isFinite(lightHours) && Number.isFinite(darkHours)) {
              const light = formatCycleHours(lightHours * 60);
              const dark = formatCycleHours(darkHours * 60);
              if (light && dark) return `${light}/${dark}`;
            }
            return lightCycleFromMinutes(schedule.on_minutes, schedule.off_minutes);
          }

          function formatNextRunDate(dt){
            if (!(dt instanceof Date) || Number.isNaN(dt.getTime())) return '-';
            return dt.toLocaleString(currentLang === 'de' ? 'de-DE' : 'en-GB', {
              weekday: 'short', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
            });
          }

          function formatLastRunDate(isoDate){
            if (!isoDate) return '-';
            const dt = new Date(`${isoDate}T00:00:00`);
            if (Number.isNaN(dt.getTime())) return '-';
            return dt.toLocaleDateString(currentLang === 'de' ? 'de-DE' : 'en-GB', {
              weekday: 'short', year: 'numeric', month: '2-digit', day: '2-digit'
            });
          }

          function formatGrowDateFromDay(dayNumber){
            const day = Number(dayNumber);
            if (!Number.isFinite(day) || day < 1) return '-';
            const dt = new Date();
            dt.setHours(0, 0, 0, 0);
            dt.setDate(dt.getDate() - (Math.floor(day) - 1));
            return dt.toLocaleDateString(currentLang === 'de' ? 'de-DE' : 'en-GB', {
              year: 'numeric', month: '2-digit', day: '2-digit'
            });
          }

          function formatGrowDayWeekDate(dayNumber, weekNumber){
            const dayText = Number.isFinite(dayNumber) ? Number(dayNumber) : '-';
            const weekText = Number.isFinite(weekNumber) ? Number(weekNumber) : '-';
            return `${tr('day')} ${dayText} / ${tr('week')} ${weekText} / ${formatGrowDateFromDay(dayNumber)}`;
          }

          function irrigationNextLabel(summary){
            const de=currentLang==='de';
            if(!summary)return de?'Nicht verfügbar':'Unavailable';
            const reasons={
              disabled:['Deaktiviert','Disabled'],drying_blocked:['Trocknung: gesperrt','Drying: blocked'],
              clock_invalid:['Uhrzeit nicht synchronisiert','Clock not synchronized'],storage_error:['Speicherfehler','Storage error'],
              watering_running:['Bewässerung läuft','Watering in progress'],event_queue_full:['Ereignispuffer voll','Event buffer full'],
              flood_blocked:['Flood-Sperre aktiv','Flood interlock active'],no_pumps:['Keine Pumpe verfügbar','No pump available'],
              invalid_configuration:['Bewässerungsparameter prüfen','Check irrigation settings'],
              waiting_for_shelly:['Warte auf Shelly-Zeitplan','Waiting for Shelly schedule'],
              no_schedule:['Kein Licht-an-Termin im Zeitplan','No light-on occurrence in schedule'],
              firmware_update_required:['ESP-Update für Terminanzeige erforderlich','ESP update required for next-run display'],
              unavailable:['Nicht verfügbar','Unavailable']
            };
            const status=summary.next_run_status;
            const at=summary.next_run_at;
            const date=typeof at==='number'&&Number.isFinite(at)&&at>0?new Date(at*1000):null;
            if(summary.stale)return (de?'Stand veraltet':'Stale state')+(date?' · '+(de?'zuletzt geplant: ':'last planned: ')+formatNextRunDate(date):'');
            if(status==='ready'||status==='stale_shelly'){
              if(!date)return de?'Nicht verfügbar':'Unavailable';
              if(date.getTime()<Date.now()-60000)return de?'Aktualisierung vom ESP ausstehend':'Awaiting ESP refresh';
              return formatNextRunDate(date)+(status==='stale_shelly'?(de?' (Shelly-Zeitplan veraltet)':' (Shelly schedule stale)'):'');
            }
            return reasons[status]?.[de?0:1]||(de?'Nicht verfügbar':'Unavailable');
          }

          async function readLightScheduleOnDemand(force=false){
            if (!currentTentId) return null;
            const now = Date.now();
            if (!force && lightScheduleCache.tentId === currentTentId && lightScheduleCache.data && (now - lightScheduleCache.ts) < 10 * 60 * 1000) {
              return lightScheduleCache.data;
            }
            try {
              const qs = force ? '?refresh=1' : '';
              const res = await fetch(`/tents/${currentTentId}/shelly/light/schedule${qs}`, { cache: 'no-store' });
              const data = await res.json().catch(() => null);
              if (!res.ok && !data) return null;
              lightScheduleCache = { tentId: currentTentId, ts: now, data };
              return data;
            } catch {
              return null;
            }
          }

          function phaseLabel(phase){
            const p = Number(phase);
            if (p === 1) return tr('phaseVegetative');
            if (p === 2) return tr('phaseFlower');
            if (p === 3) return tr('phaseDry');
            return '-';
          }

          function phaseClass(phase){
            const p = Number(phase);
            if (p === 1) return 'phase-veg';
            if (p === 2) return 'phase-flower';
            if (p === 3) return 'phase-dry';
            return '';
          }

          function applyDirectShellyReading(data,key,state){
            if(!state || typeof state.isOn!=='boolean')return;
            data[`cur.shelly.${key}.isOn`]=state.isOn;
            data[`cur.shelly.${key}.meteringOnly`]=state.meteringOnly===true;
            if(finiteNumber(state.Watt)!==null)data[`cur.shelly.${key}.Watt`]=state.Watt;
            if(finiteNumber(state.Wh)!==null)data[`cur.shelly.${key}.Wh`]=state.Wh;
          }

          function applyMainShellyConfig(data,config,state){
            if (!config || !config.ip) {
              delete data['settings.shelly.main.ip'];
              return;
            }
            data['settings.shelly.main.ip'] = config.ip;
            data['settings.shelly.main.gen'] = config.gen;
            data['cur.shelly.main.meteringOnly'] = config.meteringOnly === true;
            data['cur.shelly.main.isOn'] = null;
            data['cur.shelly.main.Watt'] = null;
            data['cur.shelly.main.Wh'] = null;
            if (state) applyDirectShellyReading(data,'main',state);
          }

          function recentShellyStates(data, states, now=Date.now()){
            const recent = {};
            const origin = value => {
              const raw = String(value || '').trim();
              if (!raw) return '';
              let base = raw.startsWith('http://') || raw.startsWith('https://') ? raw : `http://${raw}`;
              while (base.endsWith('/')) base=base.slice(0,-1);
              return base;
            };
            for (const [key, state] of Object.entries(states || {})) {
              const age = now - Date.parse(state?.checked_at);
              if (typeof state?.isOn !== 'boolean' || !Number.isFinite(age) || age < 0 || age > 120000) continue;
              const ip = origin(data[`settings.shelly.${key}.ip`]);
              if (!ip || ip !== origin(state.ip) || Number(data[`settings.shelly.${key}.gen`] || 2) !== Number(state.gen)) continue;
              recent[key] = state;
            }
            return recent;
          }

          function normalizeShellyDeviceFromPayload(d, key, directStates){
            const ip = d[`settings.shelly.${key}.ip`];
            if (!ip || String(ip).trim() === '') return null;

            // Direct observations remain usable for the two-minute grace
            // window. After that, no old ESP wattage or relay state is used.
            const reading = directStates && Object.prototype.hasOwnProperty.call(directStates,key)
              ? directStates[key] : null;
            const online = typeof reading?.isOn === 'boolean';
            return {
              key,
              ip: String(ip),
              gen: d[`settings.shelly.${key}.gen`] ?? '-',
              line: d[`settings.shelly.${key}.line`] ?? '',
              online,
              isOn: online ? reading.isOn : null,
              meteringOnly: online ? reading.meteringOnly === true : d[`cur.shelly.${key}.meteringOnly`] === true,
              // Zero for an unavailable card is presentation only, never a
              // measurement or a value written into the ESP/history payload.
              watt: online ? finiteNumber(reading.Watt) : 0,
              wh: online && finiteNumber(reading.Wh) !== null ? reading.Wh : d[`cur.shelly.${key}.Wh`],
              cost: d[`cur.shelly.${key}.Cost`]
            };
          }

          function shellyIcon(key){
            switch(key){
              case 'main': return '🔌';
              case 'light': return '💡';
              case 'humidifier': return '💧';
              case 'heater': return '🔥';
              case 'heatmat': return '♨️';
              case 'fan': return '🌀';
              case 'exhaust': return '🌬️';
              default: return '🔘';
            }
          }

          function shellyName(key){
            const map = {
              main: tr('shellyMain'),
              light: tr('shellyLight'),
              humidifier: tr('shellyHumidifier'),
              heater: tr('shellyHeater'),
              heatmat: tr('shellyHeatmat'),
              fan: tr('shellyFan'),
              exhaust: tr('shellyExhaust')
            };
            return map[key] || (key.charAt(0).toUpperCase() + key.slice(1));
          }

          async function runPostAction(url){
            try {
              const r = await fetch(url, { method: 'POST' });
              let body = null;
              try { body = await r.json(); } catch {}

              if (!r.ok || (body && body.ok === false)) {
                const detail = body?.detail || body?.status_code || r.status;
                alert(`${tr('actionFailed')}: ${detail}`);
                return false;
              }
              // Avoid full-page data refresh to keep stream iframe stable.
              await loadLatest();
              return true;
            } catch (e) {
              alert(`${tr('actionFailed')}: ${e}`);
              return false;
            }
          }

          function closeDashboardIrPlanModal(){
            const modal = document.getElementById('dbIrPlanModal');
            if (modal) modal.style.display = 'none';
          }

          let dbIrPlanRevision = null;
          let dbIrPlanGeneration = 0;
          function irrigationMessage(code){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const messages={
              controller_unreachable:['ESP nicht erreichbar. Stand prüfen.','ESP unreachable. Verify the current state.'],
              unverified_source_ip_not_allowed:['ESP meldet eine nicht erlaubte Backend-IP (Antwort nicht signiert). Freigegebene Quell-IP prüfen.','ESP reports a disallowed backend IP (unsigned response). Check the allowed source IP.'],
              unverified_bad_signature:['ESP meldet eine ungültige HMAC-Signatur (Antwort nicht signiert). Schlüssel prüfen.','ESP reports an invalid HMAC signature (unsigned response). Check the key.'],
              unverified_time_not_synchronized:['ESP meldet eine fehlende Zeitsynchronisierung (Antwort nicht signiert).','ESP reports an unsynchronized clock (unsigned response).'],
              unverified_nonce_cache_full:['ESP-Authentifizierung ausgelastet (Antwort nicht signiert). Erneuten Abgleich abwarten.','ESP authentication cache is full (unsigned response). Wait for the next refresh.'],
              unverified_backend_write_disabled:['ESP meldet deaktivierten Backend-Zugriff (Antwort nicht signiert).','ESP reports disabled backend access (unsigned response).'],

              firmware_upgrade_required:['ESP-Firmware v0.5.10 oder neuer erforderlich.','ESP firmware v0.5.10 or newer is required.'],
              revision_conflict:['Plan wurde am ESP geändert. Neu laden und Änderungen erneut prüfen.','The ESP plan changed. Reload and review your changes.'],
              invalid_response_authentication:['HMAC-Antwort ungültig. Schlüssel und Uhrzeit prüfen.','Invalid HMAC response. Check key and clocks.'],
              invalid_response_signature:['HMAC-Antwortsignatur ungültig. Schlüssel prüfen.','Invalid HMAC response signature. Check the key.'],
              controller_apply_timeout:['Übernahme noch nicht bestätigt. Stand neu laden.','Application has not been confirmed. Reload the state.'],
              previous_manual_command_unresolved:['Vorheriger Start noch unbestätigt. Derselbe Auftrag wird erneut geprüft.','Previous start is unconfirmed. The same command will be checked again.'],
              manual_command_expired:['Startauftrag abgelaufen. Letzten Lauf prüfen, bevor ein neuer gestartet wird.','Start command expired. Check the last run before starting another.'],
              manual_command_aborted:['Bewässerung wurde abgebrochen.','Watering was aborted.'],
              manual_start_aborted:['Bewässerung wurde abgebrochen.','Watering was aborted.'],
              drying_phase:['Bewässerung ist in der Trocknung gesperrt.','Watering is blocked in Drying.'],
              watering_running:['Bewässerung läuft bereits.','Watering is already running.'],
              event_queue_full:['ESP-Ereignispuffer voll. Synchronisierung prüfen.','ESP event buffer is full. Check synchronization.'],
              backend_write_not_enabled:['HMAC-Backend-Zugriff ist für dieses Zelt nicht aktiviert.','HMAC backend access is not enabled for this tent.']
            };
            return messages[code]?.[de?0:1]||(de?'ESP-Auftrag fehlgeschlagen: ':'ESP request failed: ')+(code||'unknown');
          }

          function irrigationStatusText(status){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const parts=['ESP'];
            if(status?.drying_blocked)parts.push(de?'Trocknung: gesperrt':'Drying: blocked');
            if(status?.clock_valid===false)parts.push(de?'Uhrzeit ungültig':'Invalid clock');
            if(status?.schedule_stale)parts.push(de?'Shelly-Zeitplan veraltet':'Shelly schedule stale');
            if(Number.isInteger(status?.queued_events))parts.push((de?'Ereignispuffer: ':'Event buffer: ')+status.queued_events+'/64');
            return parts.join(' · ');
          }

          function irrigationSyncMessage(summary){
            const de=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de';
            const parts=[];
            if(summary.stale)parts.push(de?'Stand veraltet – ESP nicht bestätigt.':'Stale state – ESP not confirmed.');
            if(summary.last_success_at){
              const date=new Date(summary.last_success_at);
              if(!Number.isNaN(date.getTime()))parts.push((de?'Letztes Update: ':'Last update: ')+date.toLocaleString(de?'de-DE':'en-GB',{timeZone:'Europe/Berlin',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'}));
            }
            if(summary.error)parts.push(irrigationMessage(summary.error)+' ['+summary.error+']');
            if(summary.event_sync_error)parts.push((de?'Ereignis-Abgleich: ':'Event synchronization: ')+summary.event_sync_error);
            if(summary.refresh_pending)parts.push(de?'Abgleich läuft':'Refresh in progress');
            return parts.join(' · ');
          }

          async function openDashboardIrPlanModal(){
            const modal = document.getElementById('dbIrPlanModal');
            const msg = document.getElementById('dbIrPlanMsg');
            const title = document.getElementById('dbIrPlanTentLabel');
            const enabledEl = document.getElementById('dbIrPlanEnabled');
            const everyEl = document.getElementById('dbIrPlanEveryDays');
            const offsetEl = document.getElementById('dbIrPlanOffset');
            const lastRunDateEl = document.getElementById('dbIrPlanLastRunDate');
            if (!modal || !enabledEl || !everyEl || !offsetEl || !lastRunDateEl || !currentTentId) return;

            if (title) title.textContent = `#${currentTentId}`;
            if (msg) msg.textContent = '';
            modal.style.display = 'flex';
            dbIrPlanRevision = null;
            const saveButton = document.getElementById('dbIrPlanSaveBtn');
            if(saveButton) saveButton.disabled = true;
            [enabledEl,everyEl,offsetEl,lastRunDateEl].forEach(el=>el.disabled=true);

            const generation=++dbIrPlanGeneration;
            const requestedTent=currentTentId;
            document.getElementById('dbIrPlanTransferBtn')?.remove();
            try {
              const res = await fetch(`/tents/${currentTentId}/irrigation-plan`, { cache: 'no-store' });
              const j = await res.json();
              if(generation!==dbIrPlanGeneration||requestedTent!==currentTentId)return;
              if(!res.ok || !j?.plan || !Number.isInteger(j?.revision)) throw new Error(j?.error || 'controller_unavailable');
              dbIrPlanRevision = j.stale ? null : j.revision;
              if(saveButton) saveButton.disabled = !!j.stale;
              [enabledEl,everyEl,offsetEl,lastRunDateEl].forEach(el=>el.disabled=!!j.stale);
              const p = j.plan;
              enabledEl.checked = !!p.enabled;
              everyEl.value = Number(p.every_n_days || 1);
              offsetEl.value = Number(p.offset_after_light_on_min || 0);
              lastRunDateEl.value = j?.last_run_date || '';
              const oldTransfer = document.getElementById('dbIrPlanTransferBtn');
              if(oldTransfer) oldTransfer.remove();
              if(!j.stale && j.legacy_plan && j.revision===0){
                const transfer=document.createElement('button'); transfer.type='button'; transfer.id='dbIrPlanTransferBtn';
                transfer.textContent=((localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Bisherigen Backend-Plan laden':'Transfer previous backend plan');
                transfer.onclick=()=>{
                  if(!confirm((localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Bisherigen Backend-Plan zur Prüfung laden?':'Load the previous backend plan for review?')) return;
                  const legacy=j.legacy_plan;
                  enabledEl.checked=!!legacy.plan?.enabled; everyEl.value=legacy.plan?.every_n_days||1;
                  offsetEl.value=legacy.plan?.offset_after_light_on_min||0; lastRunDateEl.value=legacy.last_run_date||'';
                  if(msg)msg.textContent=(localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Plan zur Prüfung geladen. Datum prüfen und mit Plan speichern übertragen.':'Plan loaded for review. Check the date, then choose Save plan to transfer.';
                };
                msg?.insertAdjacentElement('afterend',transfer);
              }

              if(msg)msg.textContent=irrigationSyncMessage(j);
              // Retry only a disabled/unconfirmed form; confirmed user edits are never refreshed away.
              if(j.stale)setTimeout(()=>{
                if(modal.style.display!=='none'&&generation===dbIrPlanGeneration&&requestedTent===currentTentId)openDashboardIrPlanModal();
              },j.error==='irrigation_busy'?2000:15000);
            } catch (error) {
              if(generation!==dbIrPlanGeneration||requestedTent!==currentTentId)return;
              enabledEl.checked = false;
              everyEl.value = 1;
              offsetEl.value = 0;
              lastRunDateEl.value = '';
              if (msg) msg.textContent = irrigationMessage(error.message);
              setTimeout(()=>{if(modal.style.display!=='none'&&generation===dbIrPlanGeneration&&requestedTent===currentTentId)openDashboardIrPlanModal();},15000);
            }
          }

          async function saveDashboardIrPlan(){
            const msg = document.getElementById('dbIrPlanMsg');
            const enabledEl = document.getElementById('dbIrPlanEnabled');
            const everyEl = document.getElementById('dbIrPlanEveryDays');
            const offsetEl = document.getElementById('dbIrPlanOffset');
            const lastRunDateEl = document.getElementById('dbIrPlanLastRunDate');
            if (!currentTentId || !enabledEl || !everyEl || !offsetEl || !lastRunDateEl) return;

            if(!Number.isInteger(dbIrPlanRevision)) return;
            const savingTent=currentTentId;
            const savingGeneration=dbIrPlanGeneration;
            const payload = {
              expected_revision: dbIrPlanRevision,
              enabled: !!enabledEl.checked,
              every_n_days: Math.max(1, Number(everyEl.value || 1)),
              offset_after_light_on_min: Math.max(0, Number(offsetEl.value || 0)),
              last_run_date: (lastRunDateEl.value || '').trim() || null,
            };

            try {
              const res = await fetch(`/tents/${currentTentId}/irrigation-plan`, {
                method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
              });
              if(savingTent!==currentTentId||savingGeneration!==dbIrPlanGeneration)return;
              if (!res.ok) {
                const error=await res.json().catch(()=>({}));
                if (msg) msg.textContent = irrigationMessage(error.detail?.code);
                return;
              }
              const j = await res.json().catch(() => ({}));
              dbIrPlanRevision=j.revision;
              document.getElementById('dbIrPlanTransferBtn')?.remove();
              currentIrPlan = j?.plan || payload;
              currentIrLastRunDate = j?.last_run_date || null;
              if (msg) msg.textContent = currentLang === 'de' ? 'Plan gespeichert.' : 'Plan saved.';
              await loadLatest();
            } catch {
              if (msg) msg.textContent = tr('actionFailed');
            }
          }

          document.getElementById('dbIrPlanCloseBtn')?.addEventListener('click', closeDashboardIrPlanModal);
          document.getElementById('dbIrPlanCancelBtn')?.addEventListener('click', closeDashboardIrPlanModal);
          document.getElementById('dbIrPlanSaveBtn')?.addEventListener('click', saveDashboardIrPlan);

          function closeDashboardMinVpdInfoModal(){
            const modal = document.getElementById('dbMinVpdInfoModal');
            if (modal) modal.style.display = 'none';
          }

          async function openDashboardMinVpdInfoModal(){
            const modal = document.getElementById('dbMinVpdInfoModal');
            if (!modal) return;
            const tentLabel = document.getElementById('dbMinVpdInfoTentLabel');
            const offsetLine = document.getElementById('dbMinVpdOffsetLine');
            const targetLine = document.getElementById('dbMinVpdTargetLine');
            const effLine = document.getElementById('dbMinVpdEffectiveLine');
            const hystLine = document.getElementById('dbMinVpdHystLine');
            if (tentLabel) tentLabel.textContent = `#${currentTentId || '-'}`;
            const monChk = document.getElementById('dbMinVpdMonStateChk');
            if (monChk) monChk.checked = (currentMinVpdMonitoring === true);
            if (offsetLine) offsetLine.textContent = `${tr('minVpdOffsetLabel')}: ${Number.isFinite(Number(currentMinVpdOffset)) ? Number(currentMinVpdOffset).toFixed(2) : '-'} kPa`;
            if (targetLine) targetLine.textContent = `${tr('target')}: ${Number.isFinite(Number(currentMinVpdTarget)) ? Number(currentMinVpdTarget).toFixed(2) : '-'} kPa`;
            if (effLine) effLine.textContent = `${tr('minVpd')}: ${Number.isFinite(Number(currentMinVpdEffective)) ? Number(currentMinVpdEffective).toFixed(2) : '-'} kPa (${tr('target')} - ${tr('minVpdOffsetLabel').toLowerCase()})`;
            if (hystLine) hystLine.textContent = `${tr('minVpdHystLabel')}: ${Number.isFinite(Number(currentMinVpdHysteresis)) ? Number(currentMinVpdHysteresis).toFixed(2) : '-'} kPa`;
            modal.style.display = 'flex';
          }

          document.getElementById('dbMinVpdInfoCloseBtn')?.addEventListener('click', closeDashboardMinVpdInfoModal);
          document.getElementById('dbMinVpdInfoOkBtn')?.addEventListener('click', closeDashboardMinVpdInfoModal);

          async function refreshPlanButtonStates(){
            const irBtn = document.getElementById('openIrPlanBtn');
            const minBtn = document.getElementById('openMinVpdInfoBtn');
            const activeStyle = 'linear-gradient(180deg, rgba(34,197,94,.35), rgba(22,163,74,.28))';
            const inactiveStyle = 'linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28))';
            currentIrForecastState = null;
            currentIrPlan = null;
            currentIrLastRunDate = null;
            if (!currentTentId) return;
            if (minBtn) minBtn.style.background = (currentMinVpdMonitoring === true) ? activeStyle : inactiveStyle;

            const forecastTentId=currentTentId;
            try {
              const r = await fetch(`/tents/${currentTentId}/irrigation-plan`, { cache:'no-store' });
              const j = await r.json().catch(() => ({}));
              if(forecastTentId!==currentTentId)return;
              if (r.ok) {
                currentIrForecastState=j;
                currentIrPlan = j?.plan || null;
                currentIrLastRunDate = j?.last_run_date || null;
                if (irBtn) {irBtn.style.background = j?.plan?.enabled ? activeStyle : inactiveStyle;irBtn.title=j.stale?(currentLang==='de'?'ESP: Stand veraltet':'ESP: stale state'):'ESP';}
              }
            } catch {}
          }

          async function toggleShelly(deviceKey){
            const allowed = ['main', 'light', 'humidifier', 'heater', 'fan', 'exhaust'];
            if (!allowed.includes(deviceKey)) return;
            await runPostAction(`/tents/${currentTentId}/actions/shelly/${deviceKey}/toggle`);
          }

          async function toggleRelay(idx){
            await runPostAction(`/tents/${currentTentId}/actions/relay/${idx}/toggle`);
          }

          let wateringCommandInFlight=false;
          async function startWatering(){
            if(wateringCommandInFlight)return;
            const storageKey=`irrigation-command:${currentTentId}`;
            let commandId=sessionStorage.getItem(storageKey);
            if(!commandId){if(!confirm((localStorage.getItem('gt_lang')||document.documentElement.lang)==='de'?'Komplette Bewässerung jetzt starten?':'Start a complete watering cycle now?'))return;commandId=Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');sessionStorage.setItem(storageKey,commandId);}
            wateringCommandInFlight=true;
            try{
              const response=await fetch(`/tents/${currentTentId}/actions/startWatering`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command_id:commandId})});
              const result=await response.json();
              if(!response.ok||!result.ok){
                if(result.detail?.command_id)sessionStorage.setItem(storageKey,result.detail.command_id);
                if(result.detail?.retry_same_command===false)sessionStorage.removeItem(storageKey);
                throw new Error(irrigationMessage(result.detail?.code));
              }
              sessionStorage.removeItem(storageKey);
              await loadLatest();
            }catch(error){alert(String(error.message||'Start nicht bestätigt. Gleichen Auftrag erneut prüfen.'));}
            finally{wateringCommandInFlight=false;}
          }

          async function triggerPump10s(idx){
            await runPostAction(`/tents/${currentTentId}/actions/pump/${idx}/trigger10s`);
          }

          function irrigationPumpNumberForRelay(payload, relayIdx){
            const activeCount = Number(payload?.['settings.active_relay_count']);
            const relay = Number(relayIdx);
            if (activeCount === 8 && relay >= 6 && relay <= 8) return relay - 5;
            if (activeCount === 6 && relay >= 1 && relay <= 3) return relay;
            return null;
          }

          function isIrrigationPumpEnabled(payload, relayIdx){
            const pumpNumber = irrigationPumpNumberForRelay(payload, relayIdx);
            if (!pumpNumber) return true;
            const key = `irrigation.pump${pumpNumber}.enabled`;
            const raw = payload?.[key];
            if (raw === undefined || raw === null || raw === '') return true;
            if (typeof raw === 'string') {
              return !['0', 'false', 'off', 'no', 'disabled'].includes(raw.trim().toLowerCase());
            }
            return !(raw === false || raw === 0);
          }

          async function pingTank(){
            await runPostAction(`/tents/${currentTentId}/actions/pingTank`);
          }

          async function resetShellyEnergy(){
            await runPostAction(`/tents/${currentTentId}/actions/shelly/reset-energy`);
          }

          function ensureMutedPlayerUrl(url){
            if (!url) return url;
            try {
              const u = new URL(url, window.location.origin);
              const rawSrc = u.searchParams.get('src') || '';
              if (rawSrc) {
                let decoded = rawSrc;
                try { decoded = decodeURIComponent(rawSrc); } catch {}
                if (!decoded.includes('#media=video')) decoded += '#media=video';
                u.searchParams.set('src', decoded);
              }
              u.searchParams.set('muted', '1');
              u.searchParams.set('volume', '0');
              u.searchParams.set('audio', '0');
              u.searchParams.set('media', 'video');
              u.searchParams.set('defaultMute', '1');
              return u.toString();
            } catch {
              const sep = url.includes('?') ? '&' : '?';
              const withVideo = url.includes('#media=video') ? url : `${url}#media=video`;
              return `${withVideo}${sep}muted=1&volume=0&audio=0&media=video&defaultMute=1`;
            }
          }

          let dashboardStrainMap = null;

          async function getDashboardStrainByName(name){
            const key = String(name || '').trim().toLowerCase();
            if (!key) return null;
            if (!dashboardStrainMap) {
              dashboardStrainMap = new Map();
              try {
                const res = await fetch('/strains', { cache:'no-store' });
                const rows = await res.json();
                if (Array.isArray(rows)) {
                  rows.forEach(row => {
                    const n = String(row?.name || '').trim();
                    if (n) dashboardStrainMap.set(n.toLowerCase(), row);
                  });
                }
              } catch {
                dashboardStrainMap = new Map();
              }
            }
            return dashboardStrainMap.get(key) || null;
          }

          let strainPopoverAnchor = null;
          let strainPopoverRequest = 0;

          function closeStrainPopover(restoreFocus = false){
            strainPopoverRequest++;
            const pop = document.getElementById('strainPopover');
            if (pop) pop.hidden = true;
            if (strainPopoverAnchor) {
              strainPopoverAnchor.setAttribute('aria-expanded', 'false');
              if (restoreFocus && strainPopoverAnchor.isConnected) strainPopoverAnchor.focus({preventScroll:true});
            }
            strainPopoverAnchor = null;
          }

          function positionStrainPopover(){
            const pop = document.getElementById('strainPopover');
            if (!pop || pop.hidden || !strainPopoverAnchor) return;
            if (!strainPopoverAnchor.isConnected) { closeStrainPopover(); return; }
            const vv = window.visualViewport;
            const x = vv?.offsetLeft ?? 0, y = vv?.offsetTop ?? 0;
            const w = vv?.width ?? window.innerWidth, h = vv?.height ?? window.innerHeight;
            const margin = 12, gap = 6;
            pop.style.maxWidth = `${Math.max(1, w - 2 * margin)}px`;
            pop.style.maxHeight = `${Math.max(1, h - 2 * margin)}px`;
            const r = strainPopoverAnchor.getBoundingClientRect();
            const pr = pop.getBoundingClientRect();
            const left = Math.max(x + margin, Math.min(r.left, x + w - margin - pr.width));
            let top = r.bottom + gap;
            if (top + pr.height > y + h - margin) top = r.top - gap - pr.height;
            top = Math.max(y + margin, Math.min(top, y + h - margin - pr.height));
            pop.style.left = `${Math.round(left)}px`;
            pop.style.top = `${Math.round(top)}px`;
          }

          function showStrainPopover(anchorEl, potLabel, strainName, strain){
            const pop = document.getElementById('strainPopover');
            if (!pop || !anchorEl || !anchorEl.isConnected) return;
            closeStrainPopover();
            const hint = document.getElementById('alphaHintPopover');
            if (hint) hint.style.display = 'none';
            const node = (tag, className, text) => {
              const el = document.createElement(tag);
              if (className) el.className = className;
              if (text !== undefined) el.textContent = text;
              return el;
            };
            const header = node('div', 'strain-popover-header');
            const heading = node('div', 'strain-popover-heading');
            const title = node('strong', 'strain-popover-title', strainName);
            title.id = 'strainPopoverTitle';
            heading.append(node('div', 'strain-popover-pot', potLabel), title);
            const close = node('button', '', '×');
            close.id = 'closeStrainPopover';
            close.type = 'button';
            close.setAttribute('aria-label', tr('strainClose'));
            close.addEventListener('click', () => closeStrainPopover(true));
            header.append(heading, close);
            pop.replaceChildren(header);
            if (strain) {
              const data = node('dl', 'strain-popover-data');
              const addField = (label, value) => {
                const field = node('div');
                field.append(node('dt', '', label), node('dd', '', value || '–'));
                data.appendChild(field);
              };
              addField(tr('strainThc'), strain.thc);
              addField(tr('strainCbd'), strain.cbd);
              addField(tr('strainGenetics'), strain.genetics);
              const floweringKey = ({short:'strainFloweringShort', medium:'strainFloweringMedium', long:'strainFloweringLong'})[strain.flowering_weeks];
              if (floweringKey) addField(tr('strainFloweringLabel'), tr(floweringKey));
              pop.appendChild(data);
              for (const [label, value] of [[tr('strainEffects'), strain.effects], [tr('strainAroma'), strain.aroma]]) {
                const section = node('section', 'strain-popover-section');
                section.append(node('h3', 'strain-popover-section-title', label), node('p', 'strain-popover-section-text', value || '–'));
                pop.appendChild(section);
              }
            } else {
              pop.appendChild(node('p', 'strain-popover-section-text', tr('strainNotFound')));
            }
            strainPopoverAnchor = anchorEl;
            anchorEl.setAttribute('aria-expanded', 'true');
            pop.hidden = false;
            pop.scrollTop = 0;
            positionStrainPopover();
            close.focus({preventScroll:true});
          }

          document.addEventListener('click', ev => {
            const pop = document.getElementById('strainPopover');
            if (!pop?.contains(ev.target)) closeStrainPopover();
          });
          document.addEventListener('keydown', ev => {
            const pop = document.getElementById('strainPopover');
            if (ev.key === 'Escape' && pop && !pop.hidden) { ev.preventDefault(); closeStrainPopover(true); }
          });
          window.addEventListener('resize', positionStrainPopover);
          window.visualViewport?.addEventListener('resize', positionStrainPopover);

          function renderPotStrains(potStrains = {}){
            const el = document.getElementById('streamPotStrains');
            if (!el) return;
            const parts = [1, 2, 3]
              .map(idx => ({ label: tr(`pot${idx}`), value: String(potStrains[`pot${idx}`] || '').trim() }))
              .filter(item => item.value);
            const signature = JSON.stringify([tr('noPotStrains'), parts]);
            if (el.dataset.strainSignature === signature) return;
            el.dataset.strainSignature = signature;
            closeStrainPopover();
            el.replaceChildren();
            if (!parts.length) {
              el.textContent = tr('noPotStrains');
              return;
            }
            parts.forEach((item, index) => {
              if (index > 0) el.appendChild(document.createTextNode(' · '));
              el.appendChild(document.createTextNode(`${item.label}: `));
              const btn = document.createElement('button');
              btn.type = 'button';
              btn.className = 'pot-strain-link';
              btn.textContent = item.value;
              btn.setAttribute('aria-haspopup', 'dialog');
              btn.setAttribute('aria-controls', 'strainPopover');
              btn.setAttribute('aria-expanded', 'false');
              btn.addEventListener('click', async (ev) => {
                ev.preventDefault();
                ev.stopPropagation();
                const wasOpen = strainPopoverAnchor === btn;
                closeStrainPopover();
                if (wasOpen) return;
                const request = strainPopoverRequest;
                const strain = await getDashboardStrainByName(item.value);
                if (request === strainPopoverRequest && btn.isConnected) showStrainPopover(btn, item.label, item.value, strain);
              });
              el.appendChild(btn);
            });
          }

          function renderStream(rtspUrl, webrtcUrl, playerUrl, previewUrl){
            const info = document.getElementById('streamInfo');
            const openBtn = document.getElementById('streamOpenBtn');
            const frame = document.getElementById('streamFrame');
            const preview = document.getElementById('streamPreview');
            if (!info || !openBtn || !frame || !preview) return;

            if (previewTimer) {
              clearInterval(previewTimer);
              previewTimer = null;
            }

            const basePreview = String(previewUrl || '').trim();
            const withPreviewParams = (url, w, h, q) => {
              const sep = url.includes('?') ? '&' : '?';
              return `${url}${sep}w=${w}&h=${h}&q=${q}`;
            };
            const inlinePreviewBase = basePreview ? withPreviewParams(basePreview, 1280, 720, 80) : '';
            const fullscreenPreviewBaseReduced = basePreview ? withPreviewParams(basePreview, 1920, 1080, 88) : '';
            // Smart-zoom source: pull 2K with max JPEG quality to reduce input artifacts.
            const fullscreenPreviewBaseZoomSource2k = basePreview ? withPreviewParams(basePreview, 2560, 1440, 100) : '';
            if (!basePreview) {
              info.textContent = tr('noRtsp');
              currentPreviewBase = '';
              openBtn.style.display = 'none';
              openBtn.removeAttribute('href');
              openBtn.onclick = null;
              preview.style.display = 'none';
              preview.removeAttribute('src');
              frame.style.display = 'none';
              frame.removeAttribute('src');
              return;
            }

            let lastPreviewOkTs = 0;
            const updateStreamInfo = () => {
              if (!lastPreviewOkTs) {
                info.textContent = `${tr('streamUpdate')}: -`;
                return;
              }
              info.textContent = `${tr('streamUpdate')}: ${new Date(lastPreviewOkTs).toLocaleTimeString()}`;
            };
            updateStreamInfo();
            currentPreviewBase = fullscreenPreviewBaseReduced;
            openBtn.href = '#';
            openBtn.style.display = 'inline-block';
            openBtn.onclick = (ev) => {
              ev.preventDefault();
              if (!currentPreviewBase) return;

              const w = window.open('about:blank', '_blank', 'width=1200,height=800');
              if (!w) return;
              const popupTentId = Number(currentTentId); // stable if the dashboard changes tents

              w.document.title = 'CanopyOps Preview';
              const doc = w.document;
              const theme = (localStorage.getItem('gt_theme') || 'dark') === 'light' ? 'light' : 'dark';
              const colors = theme === 'light'
                ? {
                    bodyBg: '#eef2f5', bodyText: '#0f172a', headerBg: '#f8fafc',
                    border: 'rgba(51,65,85,.2)', muted: '#475569', stageBg: '#e2e8f0',
                    btnBorder: 'rgba(51,65,85,.35)', btnBg: 'rgba(29,78,216,.12)', btnText: '#0f172a'
                  }
                : {
                    bodyBg: '#0f172a', bodyText: '#e2e8f0', headerBg: '#1e293b',
                    border: 'rgba(148,163,184,.2)', muted: '#94a3b8', stageBg: '#020617',
                    btnBorder: 'rgba(148,163,184,.35)', btnBg: 'rgba(59,130,246,.25)', btnText: '#e2e8f0'
                  };

              doc.body.style.margin = '0';
              doc.body.style.background = colors.bodyBg;
              doc.body.style.color = colors.bodyText;
              doc.body.style.fontFamily = 'Arial, sans-serif';
              doc.body.style.height = '100vh';
              doc.body.style.display = 'grid';
              doc.body.style.gridTemplateRows = '48px 1fr';
              doc.body.style.gridTemplateColumns = 'minmax(0, 1fr)';
              doc.body.style.width = '100vw';
              doc.body.style.overflow = 'hidden';

              const header = doc.createElement('div');
              header.style.display = 'flex';
              header.style.alignItems = 'center';
              header.style.justifyContent = 'space-between';
              header.style.padding = '0 12px';
              header.style.background = colors.headerBg;
              header.style.borderBottom = `1px solid ${colors.border}`;
              header.style.minWidth = '0';
              header.style.overflowX = 'auto'; // Keep toolbar usable on narrow screens.
              header.style.boxSizing = 'border-box';

              const titleWrap = doc.createElement('div');
              titleWrap.style.display = 'flex';
              titleWrap.style.alignItems = 'center';
              titleWrap.style.gap = '10px';

              const title = doc.createElement('div');
              title.textContent = currentLang === 'de' ? 'CanopyOps · Vorschau' : 'CanopyOps · Preview';
              title.style.fontWeight = '700';

              const helpBtn = doc.createElement('span');
              helpBtn.textContent = 'ℹ️';
              helpBtn.setAttribute('role', 'button');
              helpBtn.setAttribute('tabindex', '0');
              helpBtn.setAttribute('aria-label', currentLang === 'de' ? 'Anleitung' : 'Help');
              helpBtn.style.cursor = 'help';
              helpBtn.style.opacity = '.9';
              helpBtn.style.userSelect = 'none';
              helpBtn.title = currentLang === 'de' ? 'Anleitung anzeigen' : 'Show instructions';

              const helpPopover = doc.createElement('div');
              helpPopover.style.position = 'fixed';
              helpPopover.style.zIndex = '9999';
              helpPopover.style.display = 'none';
              helpPopover.style.maxWidth = '460px';
              helpPopover.style.padding = '10px 12px';
              helpPopover.style.borderRadius = '10px';
              helpPopover.style.border = `1px solid ${colors.border}`;
              helpPopover.style.background = colors.headerBg;
              helpPopover.style.color = colors.bodyText;
              helpPopover.style.boxShadow = '0 8px 24px rgba(0,0,0,.25)';
              helpPopover.style.fontSize = '.9rem';
              helpPopover.style.lineHeight = '1.45';
              helpPopover.style.whiteSpace = 'pre-wrap';
              doc.body.appendChild(helpPopover);

              const showHelpHint = () => {
                const msg = currentLang === 'de'
                  ? 'Vollbild-Hinweis:\\n• Original/HDR: Bildmodus (HDR-ähnliche Optimierung, kein echtes HDR)\\n• Mausrad/Pinch: Zoomen\\n• Ziehen: Bild verschieben\\n• Doppelklick: Reset\\n• Ab ~180% Zoom wird automatisch ein 2K-Frame geladen, intern auf 4K hochskaliert und als Standbild gehalten.'
                  : 'Fullscreen hint:\\n• Original/HDR: image mode (HDR-style enhancement, not true HDR)\\n• Wheel/pinch: zoom\\n• Drag: pan image\\n• Double click: reset\\n• From ~180% zoom a 2K frame is fetched, upscaled to 4K and held as a still image.';
                helpPopover.textContent = msg;
                helpPopover.style.display = 'block';
                const r = helpBtn.getBoundingClientRect();
                const top = Math.min(w.innerHeight - 20, r.bottom + 10);
                const left = Math.min(w.innerWidth - 20, Math.max(10, r.left));
                helpPopover.style.top = `${top}px`;
                helpPopover.style.left = `${left}px`;
              };
              helpBtn.onclick = (e) => { e.preventDefault(); e.stopPropagation(); showHelpHint(); };
              helpBtn.onkeydown = (e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  showHelpHint();
                }
              };
              doc.addEventListener('click', (e) => {
                if (e.target === helpBtn || helpBtn.contains(e.target)) return;
                if (helpPopover.contains(e.target)) return;
                helpPopover.style.display = 'none';
              });

              titleWrap.appendChild(title);
              titleWrap.appendChild(helpBtn);

              const liveMetrics = doc.createElement('div');
              liveMetrics.style.fontSize = '.9rem';
              liveMetrics.style.fontWeight = '700';
              liveMetrics.style.color = colors.bodyText;
              liveMetrics.style.padding = '4px 8px';
              liveMetrics.style.borderRadius = '8px';
              liveMetrics.style.border = `1px solid ${colors.border}`;
              liveMetrics.style.background = theme === 'light' ? 'rgba(37,99,235,.08)' : 'rgba(15,23,42,.75)';
              liveMetrics.style.whiteSpace = 'nowrap';
              liveMetrics.textContent = `${tr('temperature')}: - · ${tr('vpd')}: -`;

              const stamp = doc.createElement('div');
              stamp.style.fontSize = '.82rem';
              stamp.style.color = colors.muted;
              stamp.textContent = `${tr('streamUpdate')}: -`;

              const closeBtn = doc.createElement('button');
              closeBtn.textContent = currentLang === 'de' ? 'Schließen' : 'Close';
              closeBtn.style.marginLeft = '10px';
              closeBtn.style.padding = '5px 9px';
              closeBtn.style.borderRadius = '8px';
              closeBtn.style.border = `1px solid ${colors.btnBorder}`;
              closeBtn.style.background = colors.btnBg;
              closeBtn.style.color = colors.btnText;
              closeBtn.style.cursor = 'pointer';
              closeBtn.onclick = () => w.close();

              const asmrAudio = new w.Audio(`${window.location.origin}/static/thunderstorm.mp3`);
              asmrAudio.loop = true;
              asmrAudio.preload = 'none';
              asmrAudio.volume = 0.5;

              const asmrBtn = doc.createElement('button');
              const updateAsmrButton = () => {
                const isPlaying = !asmrAudio.paused;
                asmrBtn.textContent = isPlaying ? 'ASMR ⏸' : 'ASMR ▶';
                asmrBtn.setAttribute('aria-pressed', isPlaying ? 'true' : 'false');
                asmrBtn.title = currentLang === 'de'
                  ? (isPlaying ? 'Gewitter pausieren' : 'Gewitter abspielen')
                  : (isPlaying ? 'Pause thunderstorm' : 'Play thunderstorm');
              };
              asmrBtn.type = 'button';
              asmrBtn.style.marginLeft = '10px';
              asmrBtn.style.padding = '5px 9px';
              asmrBtn.style.borderRadius = '8px';
              asmrBtn.style.border = `1px solid ${colors.btnBorder}`;
              asmrBtn.style.background = colors.btnBg;
              asmrBtn.style.color = colors.btnText;
              asmrBtn.style.cursor = 'pointer';
              asmrBtn.onclick = async () => {
                if (asmrAudio.paused) {
                  try {
                    await asmrAudio.play();
                  } catch {
                    asmrBtn.title = currentLang === 'de'
                      ? 'Audio konnte nicht gestartet werden'
                      : 'Audio could not be started';
                  }
                } else {
                  asmrAudio.pause();
                }
                updateAsmrButton();
              };
              asmrAudio.addEventListener('play', updateAsmrButton);
              asmrAudio.addEventListener('pause', updateAsmrButton);
              updateAsmrButton();

              const volumeWrap = doc.createElement('label');
              volumeWrap.style.marginLeft = '10px';
              volumeWrap.style.display = 'flex';
              volumeWrap.style.alignItems = 'center';
              volumeWrap.style.gap = '6px';
              volumeWrap.style.color = colors.btnText;
              volumeWrap.style.fontSize = '.78rem';
              volumeWrap.title = currentLang === 'de' ? 'ASMR-Lautstärke' : 'ASMR volume';

              const volumeIcon = doc.createElement('span');
              volumeIcon.textContent = '🔊';
              volumeIcon.setAttribute('aria-hidden', 'true');

              const volumeSlider = doc.createElement('input');
              volumeSlider.type = 'range';
              volumeSlider.min = '0';
              volumeSlider.max = '100';
              volumeSlider.step = '1';
              volumeSlider.value = String(Math.round(asmrAudio.volume * 100));
              volumeSlider.style.width = '90px';
              volumeSlider.style.cursor = 'pointer';
              volumeSlider.setAttribute(
                'aria-label',
                currentLang === 'de' ? 'ASMR-Lautstärke' : 'ASMR volume',
              );

              const volumeValue = doc.createElement('span');
              volumeValue.style.minWidth = '34px';
              volumeValue.style.textAlign = 'right';
              const updateVolume = () => {
                const volume = Number(volumeSlider.value);
                asmrAudio.volume = volume / 100;
                volumeValue.textContent = `${volume}%`;
              };
              volumeSlider.addEventListener('input', updateVolume);
              updateVolume();

              volumeWrap.appendChild(volumeIcon);
              volumeWrap.appendChild(volumeSlider);
              volumeWrap.appendChild(volumeValue);

              const right = doc.createElement('div');
              right.style.display = 'flex';
              right.style.alignItems = 'center';
              right.appendChild(stamp);
              right.appendChild(asmrBtn);
              right.appendChild(volumeWrap);
              right.appendChild(closeBtn);

              header.appendChild(titleWrap);
              header.appendChild(liveMetrics);
              header.appendChild(right);

              const stage = doc.createElement('div');
              stage.style.position = 'relative';
              stage.style.display = 'flex';
              stage.style.alignItems = 'center';
              stage.style.justifyContent = 'center';
              stage.style.background = colors.stageBg;
              stage.style.overflow = 'hidden';
              stage.style.touchAction = 'none';
              stage.style.minWidth = '0'; // Long header may not expand the image stage.

              const img = doc.createElement('img');
              img.alt = 'Preview';
              img.style.maxWidth = '100vw';
              img.style.maxHeight = 'calc(100vh - 132px)';
              img.style.objectFit = 'contain';
              img.style.transformOrigin = 'center center';
              img.style.userSelect = 'none';
              img.style.webkitUserDrag = 'none';
              img.draggable = false;

              const zoomBadge = doc.createElement('div');
              zoomBadge.style.position = 'absolute';
              zoomBadge.style.left = '12px';
              zoomBadge.style.bottom = '12px';
              zoomBadge.style.padding = '4px 8px';
              zoomBadge.style.fontSize = '.78rem';
              zoomBadge.style.borderRadius = '8px';
              zoomBadge.style.border = `1px solid ${colors.btnBorder}`;
              zoomBadge.style.background = colors.btnBg;
              zoomBadge.style.color = colors.btnText;
              zoomBadge.style.pointerEvents = 'none';
              zoomBadge.textContent = '100%';

              // An image-sized layer ensures percentage markers stay attached
              // to the actual camera pixels through aspect-ratio changes, HDR
              // switching, panning and zooming (not to letterbox margins).
              const pictureLayer = doc.createElement('div');
              pictureLayer.id = 'cameraPictureLayer';
              pictureLayer.style.cssText = 'position:relative;display:inline-block;flex:none;'+
                'max-width:100vw;max-height:calc(100vh - 132px);transform-origin:center center';
              img.style.display = 'block';
              const markersLayer = doc.createElement('div');
              markersLayer.id = 'cameraPotMarkers';
              markersLayer.style.cssText = 'position:absolute;inset:0;pointer-events:none;';
              pictureLayer.appendChild(img);
              pictureLayer.appendChild(markersLayer);
              stage.appendChild(pictureLayer);
              stage.appendChild(zoomBadge);

              // Preview-only, opt-in HDR look. Never modifies camera settings,
              // inline preview or the separately packaged analysis images.
              const modeGroup = doc.createElement('div');
              modeGroup.id = 'previewImageModes';
              modeGroup.setAttribute('role', 'group');
              modeGroup.setAttribute('aria-label', currentLang === 'de' ? 'Bildmodus' : 'Image mode');
              modeGroup.style.cssText = `position:absolute;top:12px;right:12px;display:flex;gap:3px;`+
                `padding:3px;border-radius:9px;background:${colors.headerBg};border:1px solid ${colors.btnBorder};z-index:5`;
              const makeModeButton = (id, name) => {
                const btn = doc.createElement('button');
                btn.id = id;
                btn.type = 'button';
                btn.textContent = name;
                btn.style.cssText = `padding:6px 9px;border-radius:6px;border:0;cursor:pointer;`+
                  `font:600 12px Arial,sans-serif;min-height:30px;color:${colors.btnText}`;
                modeGroup.appendChild(btn);
                return btn;
              };
              const originalModeButton = makeModeButton('previewModeOriginal', 'Original');
              const hdrModeButton = makeModeButton('previewModeHDR', 'HDR');
              hdrModeButton.title = currentLang === 'de'
                ? 'HDR-ähnliche Tonwertkorrektur aus einem Einzelbild (kein echtes HDR)'
                : 'HDR-style tone mapping from a single frame (not true HDR)';
              const updateModeButtons = () => {
                for (const [button, selected] of [[originalModeButton, !hdrEnabled], [hdrModeButton, hdrEnabled]]) {
                  button.setAttribute('aria-pressed', selected ? 'true' : 'false');
                  button.style.background = selected ? 'rgba(59,130,246,.65)' : 'transparent';
                  button.style.fontWeight = selected ? '700' : '600';
                }
              };
              stage.appendChild(modeGroup);

              // Pot labels are a read-only overlay by default, stored as
              // normalized x/y coordinates separately for each tent.
              const potKeys = ['pot1', 'pot2', 'pot3'];
              const colorsPot = ['#3b82f6', '#06b6d4', '#f59e0b'];
              const emptyPositions = () => ({pot1:null, pot2:null, pot3:null});
              const clonePositions = positions => JSON.parse(JSON.stringify(positions));
              const clampPot = value => Math.max(0, Math.min(1, value));
              let potPositions = emptyPositions();
              let draftPositions = emptyPositions();
              let potStrains = {pot1:'', pot2:'', pot3:''};
              let potEdit = false;
              let potsVisible = true;
              const canEditPots = typeof currentUserRole !== 'undefined' && currentUserRole === 'admin';

              // Pot controls live in their own toolbar OUTSIDE the image so the
              // camera pixels remain unobstructed. Only numbered markers stay on the picture.
              const potToolbar = doc.createElement('div');
              potToolbar.id = 'cameraPotToolbar';
              potToolbar.style.cssText = `display:flex;flex-wrap:wrap;align-items:center;gap:6px;`+
                `box-sizing:border-box;min-width:0;padding:6px 12px;`+
                `background:${colors.headerBg};border-bottom:1px solid ${colors.border}`;
              const potButton = (parent, id, label) => {
                const button = doc.createElement('button');
                button.id = id;
                button.type = 'button';
                button.textContent = label;
                button.style.cssText = `border-radius:6px;padding:5px 8px;min-height:32px;`+
                  `border:1px solid ${colors.btnBorder};background:${colors.btnBg};`+
                  `color:${colors.btnText};font:600 12px Arial,sans-serif;cursor:pointer;`;
                parent.appendChild(button);
                return button;
              };
              const showPotsBtn = potButton(potToolbar,'cameraShowPots',currentLang==='de'?'Töpfe':'Pots');
              const editPotsBtn = potButton(potToolbar,'cameraEditPots',currentLang==='de'?'Positionen bearbeiten':'Edit positions');
              const savePotsBtn = potButton(potToolbar,'cameraSavePots',currentLang==='de'?'Speichern':'Save');
              const cancelPotsBtn = potButton(potToolbar,'cameraCancelPots',currentLang==='de'?'Abbrechen':'Cancel');
              const potFeedback = doc.createElement('span');
              potFeedback.id = 'cameraPotFeedback';
              potFeedback.setAttribute('role','status');
              potFeedback.style.cssText = `font:12px Arial,sans-serif;color:${colors.btnText};flex:1 1 160px;min-width:0`;
              potToolbar.appendChild(potFeedback);

              // The toolbar occupies its own grid row; it never covers camera pixels.
              doc.body.style.gridTemplateRows = '48px auto minmax(0,1fr)';
              const updatePotToolbar = () => {
                editPotsBtn.style.display = canEditPots && !potEdit ? '' : 'none';
                savePotsBtn.style.display = canEditPots && potEdit ? '' : 'none';
                cancelPotsBtn.style.display = canEditPots && potEdit ? '' : 'none';
                showPotsBtn.disabled = potEdit;
                showPotsBtn.setAttribute('aria-pressed',potsVisible?'true':'false');
                showPotsBtn.style.opacity = potsVisible?'1':'.65';
              };
              function renderPotMarkers(){
                markersLayer.replaceChildren();
                if (!potsVisible && !potEdit) return;
                const positions = potEdit ? draftPositions : potPositions;
                for (const [index,key] of potKeys.entries()) {
                  const position = positions[key];
                  if (!position) continue;
                  const marker = doc.createElement('div');
                  marker.className = 'camera-pot-marker';
                  marker.dataset.pot = key;
                  marker.style.cssText = `position:absolute;left:${position.x*100}%;top:${position.y*100}%;`+
                    `transform:translate(-50%,-50%);display:flex;flex-direction:column;align-items:center;`+
                    `user-select:none;touch-action:none;pointer-events:auto;`+
                    `cursor:${potEdit?'grab':'default'};z-index:3;`;
                  const dot = doc.createElement('div');
                  dot.textContent = String(index+1);
                  dot.style.cssText = `width:34px;height:34px;box-sizing:border-box;border-radius:50%;`+
                    `display:grid;place-items:center;background:${colorsPot[index]};border:2px solid white;`+
                    `color:white;font:bold 16px Arial,sans-serif;box-shadow:0 1px 5px #000c;`;
                  marker.setAttribute('aria-label', `${currentLang==='de'?'Topf':'Pot'} ${index+1}`);
                  marker.tabIndex = potEdit ? 0 : 0;
                  marker.appendChild(dot);
                  const strainName = String((potStrains && potStrains[key]) || '').trim();
                  const tooltip = doc.createElement('div');
                  tooltip.className = 'camera-pot-tooltip';
                  tooltip.textContent = strainName || (currentLang==='de' ? 'Keine Sorte' : 'No strain');
                  tooltip.hidden = true;
                  tooltip.style.cssText = `margin-top:6px;padding:4px 7px;max-width:180px;`+
                    `border-radius:7px;background:rgba(8,15,30,.92);border:1px solid rgba(255,255,255,.18);`+
                    `color:#fff;font:600 12px Arial,sans-serif;line-height:1.25;`+
                    `box-shadow:0 1px 5px #000a;white-space:nowrap;pointer-events:none;`;
                  marker.title = strainName || (currentLang==='de' ? 'Keine Sorte zugeordnet' : 'No strain assigned');
                  marker.appendChild(tooltip);
                  const showTooltip = () => {
                    if (potEdit) return;
                    tooltip.hidden = false;
                  };
                  const hideTooltip = () => { tooltip.hidden = true; };
                  marker.addEventListener('mouseenter', showTooltip);
                  marker.addEventListener('mouseleave', hideTooltip);
                  marker.addEventListener('focus', showTooltip);
                  marker.addEventListener('blur', hideTooltip);
                  if (potEdit) {
                    marker.addEventListener('pointerdown', e => {
                      e.preventDefault();e.stopPropagation();
                      marker.setPointerCapture?.(e.pointerId);
                      marker.style.cursor = 'grabbing';
                    });
                    marker.addEventListener('pointermove', e => {
                      if (!marker.hasPointerCapture?.(e.pointerId)) return;
                      e.preventDefault();e.stopPropagation();
                      const rect = pictureLayer.getBoundingClientRect();
                      if (!rect.width || !rect.height) return;
                      draftPositions[key] = {
                        x: Math.round(clampPot((e.clientX-rect.left)/rect.width)*10000)/10000,
                        y: Math.round(clampPot((e.clientY-rect.top)/rect.height)*10000)/10000
                      };
                      marker.style.left = `${draftPositions[key].x*100}%`;
                      marker.style.top = `${draftPositions[key].y*100}%`;
                    });
                    marker.addEventListener('pointerup', e => {
                      e.stopPropagation();marker.releasePointerCapture?.(e.pointerId);
                      marker.style.cursor = 'grab';
                    });
                    marker.addEventListener('keydown', e => {
                      const steps = {ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]};
                      if (!steps[e.key]) return;
                      e.preventDefault();
                      const increment = e.shiftKey ? 0.05 : 0.01;
                      draftPositions[key] = {
                        x: Math.round(clampPot(draftPositions[key].x+steps[e.key][0]*increment)*10000)/10000,
                        y: Math.round(clampPot(draftPositions[key].y+steps[e.key][1]*increment)*10000)/10000
                      };
                      marker.style.left = `${draftPositions[key].x*100}%`;
                      marker.style.top = `${draftPositions[key].y*100}%`;
                    });
                  }
                  markersLayer.appendChild(marker);
                }
              }
              showPotsBtn.onclick = () => {
                if (potEdit) return;
                potsVisible = !potsVisible;
                updatePotToolbar();renderPotMarkers();
              };
              editPotsBtn.onclick = () => {
                if (!canEditPots) return;
                draftPositions = clonePositions(potPositions);
                potKeys.forEach((key,idx) => {
                  if (!draftPositions[key]) draftPositions[key]={x:(idx+1)/4,y:.65};
                });
                potEdit = true;potsVisible = true;
                potFeedback.textContent = currentLang==='de'?'Markierungen auf die Töpfe ziehen':'Drag the markers onto the pots';
                updatePotToolbar();renderPotMarkers();
              };
              cancelPotsBtn.onclick = () => {
                potEdit = false;draftPositions = clonePositions(potPositions);
                potFeedback.textContent = '';
                updatePotToolbar();renderPotMarkers();
              };
              savePotsBtn.onclick = async () => {
                if (!canEditPots || !potEdit) return;
                savePotsBtn.disabled = true;
                try {
                  const response = await fetch(`/tents/${popupTentId}/camera-positions`,{
                    method:'PUT',headers:{'Content-Type':'application/json'},
                    body:JSON.stringify(draftPositions),cache:'no-store'
                  });
                  if (!response.ok) throw new Error(`HTTP ${response.status}`);
                  const saved = await response.json();
                  potPositions = saved.positions;
                  potEdit = false;
                  potFeedback.textContent = currentLang==='de'?'Positionen gespeichert':'Positions saved';
                  renderPotMarkers();
                } catch {
                  potFeedback.textContent = currentLang==='de'?'Speichern fehlgeschlagen':'Save failed';
                } finally {savePotsBtn.disabled=false;updatePotToolbar();}
              };
              updatePotToolbar();
              fetch(`/tents/${popupTentId}/camera-positions`,{cache:'no-store'})
                .then(async response => {
                  if (!response.ok) throw new Error(`HTTP ${response.status}`);
                  const config = await response.json();
                  potPositions = config.positions || emptyPositions();
                  potStrains = config.pot_strains || {pot1:'', pot2:'', pot3:''};
                  if (!potEdit) renderPotMarkers();
                })
                .catch(() => {potFeedback.textContent = currentLang==='de'
                  ? 'Topfpositionen nicht verfügbar':'Pot positions unavailable';});

              doc.body.appendChild(header);
              doc.body.appendChild(potToolbar);
              doc.body.appendChild(stage);

              let zoom = 1;
              let panX = 0;
              let panY = 0;
              let dragStartX = 0;
              let dragStartY = 0;
              let dragging = false;
              let pinchStartDist = 0;
              let pinchStartZoom = 1;
              let hdrEnabled = false;
              let previewModeEpoch = 0;
              const modePreview = (url) => hdrEnabled ? `${url}&hdr=1` : url;
              let popupPreviewBase = fullscreenPreviewBaseReduced;
              let lastHdrPreviewRequest = 0;
              let hdrPreviewPending = false;
              const ZOOM_MIN = 1;
              const ZOOM_MAX = 6;
              const SMART_ZOOM_THRESHOLD = 1.8;
              let smartFreezeActive = false;
              let smartFreezeLoading = false;

              const clamp = (n, min, max) => Math.min(max, Math.max(min, n));
              const updateTransform = () => {
                if (zoom <= 1) {
                  panX = 0;
                  panY = 0;
                }
                const wantFreeze = zoom >= SMART_ZOOM_THRESHOLD;
                if (wantFreeze && !smartFreezeActive && !smartFreezeLoading) {
                  smartFreezeLoading = true;
                  const zoomBase = modePreview(fullscreenPreviewBaseZoomSource2k);
                  const src2k = `${zoomBase}&t=${Date.now()}`;
                  const epoch = previewModeEpoch;
                  const hi = new w.Image();
                  hi.onload = () => {
                    if (epoch !== previewModeEpoch || zoom < SMART_ZOOM_THRESHOLD) return;
                    try {
                      const c = doc.createElement('canvas');
                      c.width = 3840;
                      c.height = 2160;
                      const cx = c.getContext('2d');
                      cx.imageSmoothingEnabled = true;
                      cx.imageSmoothingQuality = 'high';
                      cx.drawImage(hi, 0, 0, c.width, c.height);
                      img.src = c.toDataURL('image/jpeg', 0.95);
                      smartFreezeActive = true;
                      popupPreviewBase = '';
                    } finally {
                      smartFreezeLoading = false;
                    }
                  };
                  hi.onerror = () => {
                    if (epoch === previewModeEpoch) {
                      smartFreezeLoading = false;
                      stamp.textContent = currentLang === 'de' ? 'Bild nicht verfügbar' : 'Image unavailable';
                    }
                  };
                  hi.src = src2k;
                } else if (!wantFreeze && smartFreezeActive) {
                  smartFreezeActive = false;
                  popupPreviewBase = modePreview(fullscreenPreviewBaseReduced);
                  tick();
                }

                pictureLayer.style.transform = `translate(${panX}px, ${panY}px) scale(${zoom})`;
                zoomBadge.textContent = `${Math.round(zoom * 100)}%`;
                pictureLayer.style.cursor = zoom > 1 ? (dragging ? 'grabbing' : 'grab') : 'default';
              };

              const selectMode = (enableHdr) => {
                if (hdrEnabled === enableHdr) return;
                hdrEnabled = enableHdr;
                previewModeEpoch++; // Ignore frames loaded under the previous mode.
                smartFreezeActive = false;
                smartFreezeLoading = false;
                hdrPreviewPending = false;
                lastHdrPreviewRequest = 0;
                popupPreviewBase = modePreview(fullscreenPreviewBaseReduced);
                updateModeButtons();
                if (zoom >= SMART_ZOOM_THRESHOLD) updateTransform();
                else tick();
              };
              originalModeButton.onclick = () => selectMode(false);
              hdrModeButton.onclick = () => selectMode(true);
              updateModeButtons();

              const zoomAt = (clientX, clientY, nextZoom) => {
                const rect = img.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const prevZoom = zoom;
                zoom = clamp(nextZoom, ZOOM_MIN, ZOOM_MAX);
                const ratio = zoom / prevZoom;
                const cx = clientX - (rect.left + rect.width / 2);
                const cy = clientY - (rect.top + rect.height / 2);
                panX = (panX - cx) * ratio + cx;
                panY = (panY - cy) * ratio + cy;
                updateTransform();
              };

              const dist = (t1, t2) => Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);

              stage.addEventListener('wheel', (e) => {
                if (potEdit) {e.preventDefault();return;}
                e.preventDefault();
                const step = e.deltaY < 0 ? 1.15 : 1 / 1.15;
                zoomAt(e.clientX, e.clientY, zoom * step);
              }, { passive: false });

              stage.addEventListener('dblclick', (e) => {
                if (potEdit) return;
                e.preventDefault();
                if (zoom > 1.01) {
                  zoom = 1;
                  panX = 0;
                  panY = 0;
                  updateTransform();
                } else {
                  zoomAt(e.clientX, e.clientY, 2);
                }
              });

              stage.addEventListener('pointerdown', (e) => {
                if (modeGroup.contains(e.target) || potToolbar.contains(e.target) || potEdit) return; // Camera overlay clicks must not pan.
                if (e.pointerType !== 'touch' && zoom <= 1) return;
                stage.setPointerCapture?.(e.pointerId);
                dragging = true;
                dragStartX = e.clientX - panX;
                dragStartY = e.clientY - panY;
                updateTransform();
              });

              stage.addEventListener('pointermove', (e) => {
                if (!dragging || zoom <= 1) return;
                panX = e.clientX - dragStartX;
                panY = e.clientY - dragStartY;
                updateTransform();
              });

              const stopDrag = (e) => {
                if (!dragging) return;
                dragging = false;
                stage.releasePointerCapture?.(e.pointerId);
                updateTransform();
              };
              stage.addEventListener('pointerup', stopDrag);
              stage.addEventListener('pointercancel', stopDrag);
              stage.addEventListener('pointerleave', stopDrag);

              stage.addEventListener('touchstart', (e) => {
                if (e.touches.length === 2) {
                  pinchStartDist = dist(e.touches[0], e.touches[1]);
                  pinchStartZoom = zoom;
                }
              }, { passive: true });

              stage.addEventListener('touchmove', (e) => {
                if (e.touches.length === 2) {
                  e.preventDefault();
                  const currentDist = dist(e.touches[0], e.touches[1]);
                  if (!pinchStartDist) return;
                  const centerX = (e.touches[0].clientX + e.touches[1].clientX) / 2;
                  const centerY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
                  zoomAt(centerX, centerY, pinchStartZoom * (currentDist / pinchStartDist));
                }
              }, { passive: false });

              stage.addEventListener('touchend', (e) => {
                if (e.touches.length < 2) {
                  pinchStartDist = 0;
                }
              });

              updateTransform();

              const refreshPopupLiveMetrics = async () => {
                try {
                  const res = await fetch(`/tents/${popupTentId}/latest`, { cache:'no-store' });
                  const latestJson = await res.json();
                  const payload = latestJson?.latest || {};
                  const tempC = firstNum(payload, ['sensors.cur.temperatureC', 'curTemperature']);
                  const vpdKpa = espControlVpd(payload);
                  const tempValue = convertTempFromC(tempC);
                  const tempUnitLabel = currentTempUnit === 'F' ? '°F' : '°C';
                  liveMetrics.textContent = `${tr('temperature')}: ${fmtNum(tempValue, 1)} ${tempUnitLabel} · ${tr('vpd')}: ${fmtNum(vpdKpa, 2)} kPa`;
                } catch {
                  liveMetrics.textContent = `${tr('temperature')}: - · ${tr('vpd')}: -`;
                }
              };
              refreshPopupLiveMetrics();
              const popupMetricsTimer = w.setInterval(refreshPopupLiveMetrics, 2500);

              let popupLastOkTs = 0;
              function tick(){
                if (!popupPreviewBase) return;
                // HDR tone mapping needs more CPU than a normal JPEG preview.
                // Keep original refresh at 2.5 s; throttle only HDR to 5 s.
                if (hdrEnabled) {
                  if (hdrPreviewPending || Date.now() - lastHdrPreviewRequest < 5000) return;
                  hdrPreviewPending = true;
                  lastHdrPreviewRequest = Date.now();
                }
                const sep = popupPreviewBase.includes('?') ? '&' : '?';
                const nextSrc = `${popupPreviewBase}${sep}t=${Date.now()}`;
                const epoch = previewModeEpoch;
                const pre = new w.Image();
                pre.onload = () => {
                  if (epoch !== previewModeEpoch || !popupPreviewBase) return;
                  hdrPreviewPending = false;
                  img.src = nextSrc;
                  popupLastOkTs = Date.now();
                  stamp.textContent = `${tr('streamUpdate')}: ${new Date(popupLastOkTs).toLocaleTimeString()}`;
                };
                pre.onerror = () => {
                  if (epoch === previewModeEpoch) {
                    hdrPreviewPending = false;
                    stamp.textContent = currentLang === 'de' ? 'Bild nicht verfügbar' : 'Image unavailable';
                  }
                  // Keep last good image, retry on next tick.
                };
                pre.src = nextSrc;
              }
              tick();
              const popupImageTimer = w.setInterval(tick, 2500);
              w.addEventListener('beforeunload', () => {
                w.clearInterval(popupMetricsTimer);
                w.clearInterval(popupImageTimer);
                asmrAudio.pause();
                asmrAudio.removeAttribute('src');
                asmrAudio.load();
              });
            };

            // Dashboard uses low-frame JPEG preview to save bandwidth/CPU.
            const refreshPreview = () => {
              if (!inlinePreviewBase) return;
              const stamp = `t=${Date.now()}`;
              const sep = inlinePreviewBase.includes('?') ? '&' : '?';
              const nextSrc = `${inlinePreviewBase}${sep}${stamp}`;
              const pre = new Image();
              pre.onload = () => {
                preview.src = nextSrc;
                lastPreviewOkTs = Date.now();
                updateStreamInfo();
              };
              pre.onerror = () => {
                // Keep last good image, retry on next cycle.
              };
              pre.src = nextSrc;
            };
            refreshPreview();
            previewTimer = setInterval(refreshPreview, 2500);
            preview.style.display = inlinePreviewBase ? 'block' : 'none';

            // Keep iframe disabled in dashboard; full stream only via "Open Player".
            frame.style.display = 'none';
            frame.removeAttribute('src');
          }

          function renderShellyDevices(d, directStates){
            const container = document.getElementById('shellyDevices');
            if (!container) return;

            const shellyUrl = (ip) => {
              const raw = String(ip || '').trim();
              if (!raw || raw === '-') return null;
              if (raw.startsWith('http://') || raw.startsWith('https://')) return raw;
              return `http://${raw}`;
            };

            const base = ['main', 'light', 'humidifier', 'heater', 'heatmat', 'fan', 'exhaust'];
            const dynamic = Object.keys(d || {})
              .map(k => {
                const m = /^settings[.]shelly[.]([^.]+)[.]ip$/.exec(k);
                return m ? m[1] : null;
              })
              .filter(Boolean);
            const candidates = Array.from(new Set([...base, ...dynamic]));
            const devices = candidates
              .map(k => normalizeShellyDeviceFromPayload(d, k, directStates))
              .filter(Boolean);

            if (!devices.length) {
              container.innerHTML = `<div class="small">${tr('noShelly')}</div>`;
              return;
            }

            const cards = devices.map(dev => {
              const state = !dev.online ? tr('offline').toUpperCase() : (dev.isOn ? tr('on') : tr('off'));
              const watt = finiteNumber(dev.watt) !== null ? Number(dev.watt).toFixed(1) + ' W' : '-';
              const kwh = finiteNumber(dev.wh) !== null ? (Number(dev.wh) / 1000).toFixed(3) + ' kWh' : '-';
              const eur = finiteNumber(dev.cost) !== null ? Number(dev.cost).toFixed(2) + ' €' : '-';
              const cardStateClass = !dev.online ? 'shelly-card-offline' : (dev.isOn ? 'shelly-card-on' : 'shelly-card-off');

              const canToggle = ['main', 'light', 'humidifier', 'heater', 'fan', 'exhaust'].includes(dev.key) && !dev.meteringOnly;
              const url = shellyUrl(dev.ip);
              const displayIp = dev.ip.replace(/^https?:[/][/]/i, '').replace(/[/]+$/, '');
              const schedule = dev.key==='light' && typeof lightScheduleCache!=='undefined' && lightScheduleCache.tentId===currentTentId ? lightScheduleCache.data : null;
              const directLine = schedule?.ok ? [schedule.on_time?'ON '+schedule.on_time:'',schedule.off_time?'OFF '+schedule.off_time:''].filter(Boolean).join(' | ') : null;
              const rawLine = String(directLine ?? dev.line ?? '').trim();
              const onMatch = /(?:^|[|])[ ]*ON[ ]*([^|]+)/i.exec(rawLine);
              const offMatch = /(?:^|[|])[ ]*OFF[ ]*([^|]+)/i.exec(rawLine);
              const scheduleText = (onMatch || offMatch)
                ? `${onMatch ? `${tr('scheduleOn')} ${onMatch[1].trim()}` : ''}${(onMatch && offMatch) ? ' | ' : ''}${offMatch ? `${tr('scheduleOff')} ${offMatch[1].trim()}` : ''}`
                : '';
              const scheduleRight = scheduleText
                ? `<span class="small shelly-schedule">${escHtml(scheduleText)}</span>`
                : '';
              const switchTs = shellyLastSwitches?.[dev.key] || null;
              const activityTs = shellyLastActivity?.[dev.key] || null;
              const directActivityTs = shellyLastActivityDirect?.[dev.key] || null;
              const switchMs = switchTs ? new Date(switchTs).getTime() : NaN;
              const activityMs = activityTs ? new Date(activityTs).getTime() : NaN;
              const directActivityMs = directActivityTs ? new Date(directActivityTs).getTime() : NaN;
              const bestDbTs = Number.isFinite(switchMs) && Number.isFinite(activityMs)
                ? (activityMs > switchMs ? activityTs : switchTs)
                : (Number.isFinite(activityMs) ? activityTs : switchTs);
              const bestTs = Number.isFinite(directActivityMs) ? directActivityTs : bestDbTs;
              const changeTs = (dev.key === 'main' && shellyMainDirectTs) ? shellyMainDirectTs : bestTs;
              return `
                <div class="card ${cardStateClass}" style="margin-bottom:0;">
                  <div class="card-head">
                    <div class="label">${shellyIcon(dev.key)} ${escHtml(shellyName(dev.key))}</div>
                    <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap; justify-content:flex-end;">
                      <span class="small">${escHtml(tr('lastChange'))} ${escHtml(formatShellyChangeTime(changeTs))}</span>
                      <span class="status-badge ${!dev.online ? 'status-offline' : (dev.isOn ? 'status-on' : 'status-off')}">${escHtml(state)}</span>
                    </div>
                  </div>
                  <div class="value" style="font-size:1.1rem; display:flex; align-items:baseline; justify-content:space-between; gap:8px;"><span>${watt}</span>${scheduleRight}</div>
                  <div class="small">${escHtml(tr('lblIp'))}: ${escHtml(displayIp)}</div>
                  <div class="small">${escHtml(tr('lblGen'))}: ${escHtml(dev.gen)}</div>
                  <div class="small">${escHtml(tr('lblEnergy'))}: ${escHtml(kwh)}</div>
                  <div class="small">${escHtml(tr('lblCost'))}: ${escHtml(eur)}</div>
                  <div class="shelly-actions">
                    ${canToggle ? `<button data-shelly-toggle="${escHtml(dev.key)}">${tr('toggle')}</button>` : '<span></span>'}
                    ${url ? `<button data-open-shelly="${escHtml(url)}">${tr('openShelly')}</button>` : '<span></span>'}
                  </div>
                </div>
              `;
            });

            container.innerHTML = cards.join('');
            container.querySelectorAll('button[data-shelly-toggle]').forEach(btn => {
              btn.addEventListener('click', async () => {
                const key = btn.getAttribute('data-shelly-toggle');
                await toggleShelly(String(key || ''));
              });
            });
            container.querySelectorAll('button[data-open-shelly]').forEach(btn => {
              btn.addEventListener('click', () => {
                const url = btn.getAttribute('data-open-shelly') || '';
                if (!url) return;
                window.open(url, '_blank', 'noopener,noreferrer');
              });
            });
          }

          let tempChart;
          let humChart;
          let vpdChart;
          let soilMoistureChart;
          let alphaChart;
          let extTempChart;
          let mainWChart;
          let lightWChart;
          let humidifierWChart;
          let heatmatWChart;
          let exhaustWChart;
          let heapChart;
          let previewTimer = null;
          let currentPreviewBase = '';
          let extTempSensorName = 'DS18B20';
          let targetTempCChart = NaN;
          let targetVpdChart = NaN;
          let lastGoodLatestPayload = null;
          let lastGoodCapturedAt = null;
          let shellyCardsRequest = 0;
          let lastShellyCardData = null;
          let heatmatHistoryConfigured = false;
          let exhaustHistoryConfigured = false;

          function shellyHistoryPower(point,key){
            const value=finiteNumber(point?.[key]);
            return value===null?null:Math.round(value);
          }

          // Keep actual timestamps and nulls. Chart.js connects measured endpoints
          // across gaps for power charts only; no Watt samples are synthesized.
          function shellyChartSeries(timestamps, values){
            const series = [];
            for (let i=0; i<timestamps.length; i++){
              const x = Date.parse(timestamps[i]);
              if (Number.isFinite(x)) series.push({x,y:finiteNumber(values[i])});
            }
            return series;
          }

          function buildSingleChart(canvasId, labels, datasetLabel, values, color, unitLabel, lineTension = 0.25, timestamps = null){
            const ctx = document.getElementById(canvasId);
            if (!ctx || typeof Chart === 'undefined') return null;

            const powerHistory = Array.isArray(timestamps);
            const series = powerHistory ? shellyChartSeries(timestamps, values) : values;
            const fullDate = powerHistory && series.length > 1 && series[series.length-1].x - series[0].x > 86400000;
            const timeLabel = value => new Date(value).toLocaleString([], fullDate
              ? { day:'2-digit', month:'2-digit', hour:'2-digit', minute:'2-digit' }
              : { hour:'2-digit', minute:'2-digit' });
            return new Chart(ctx, {
              type: 'line',
              data: {
                labels: powerHistory ? undefined : labels,
                datasets: [
                  { label: datasetLabel, data: series, spanGaps:powerHistory, borderColor: color, requireLatestValue:powerHistory, legendDecimals:powerHistory ? 0 : undefined, tension: lineTension, pointRadius: powerHistory && series.filter(p=>p.y!==null).length===1 ? 2 : 0, pointHoverRadius: 5, pointHitRadius: 18, yAxisID: 'y' },
                  { label: '', data: series, spanGaps:powerHistory, borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: lineTension, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' }
                ]
              },
              options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: 'nearest', intersect: false },
                scales: {
                  x: { ...(powerHistory ? {type:'linear'} : {}), ticks: { color:'#94a3b8', ...(powerHistory ? {callback:timeLabel} : {}) }, grid:{ color:'rgba(148,163,184,.15)' } },
                  y: {
                    position: 'left',
                    ticks:{ color: color, ...(powerHistory ? {precision:0} : {}) },
                    grid:{ color:'rgba(148,163,184,.15)' },
                    title: { display: true, text: unitLabel, color:'#cbd5e1' },
                    afterFit: (scale) => { scale.width = 56; }
                  },
                  yR: {
                    position: 'right',
                    ticks:{ color: color, ...(powerHistory ? {precision:0} : {}) },
                    grid:{ drawOnChartArea: false },
                    title: { display: true, text: unitLabel, color:'#cbd5e1' },
                    afterFit: (scale) => { scale.width = 56; }
                  }
                },
                plugins: {
                  legend: { labels: legendLabelsWithCurrent() },
                  ...(powerHistory ? {
                    tooltip: {filter:item => item.datasetIndex === 0 && finiteNumber(item.raw?.y)!==null,
                      callbacks:{title:items => items.length ? timeLabel(items[0].raw.x) : ''}}
                  } : {})
                }
              }
            });
          }

          function soilSensorColor(index){
            return ['#14b8a6', '#f97316', '#38bdf8'][index % 3];
          }

          function normaliseSoilSensors(raw){
            const items = Array.isArray(raw) ? raw : [];
            return items.slice(0, 3).map((item, index) => {
              const name = String(item?.sensor || item?.device || item?.id || `SoilSensor-${index + 1}`).trim() || `SoilSensor-${index + 1}`;
              const moistureRaw = item?.moisture_percent;
              const moisture = moistureRaw === null || moistureRaw === undefined || moistureRaw === '' ? null : Number(moistureRaw);
              const rawAdcRaw = item?.raw_adc;
              const rawAdc = rawAdcRaw === null || rawAdcRaw === undefined || rawAdcRaw === '' ? null : Number(rawAdcRaw);
              const parsedPotIndex = Number(item?.pot_index);
              const potIndex = Number.isInteger(parsedPotIndex) && parsedPotIndex >= 1 && parsedPotIndex <= 3 ? parsedPotIndex : index + 1;
              return {
                id: String(item?.id || name).trim() || name,
                name,
                potIndex,
                potLabel: tr(`pot${potIndex}`),
                moisture: Number.isFinite(moisture) ? moisture : null,
                rawAdc: Number.isFinite(rawAdc) ? rawAdc : null,
                calibrated: item?.calibrated,
                sensorPlausible: typeof item?.sensor_plausible === 'boolean' ? item.sensor_plausible : null,
                sensorStatus: String(item?.sensor_status || '').trim().toLowerCase(),
                lastMeasurementAt: item?.last_measurement_at || null,
                host: String(item?.host || '').trim(),
                signalPin: item?.signal_pin || null,
                firmwareVersion: item?.firmware_version || null
              };
            }).filter((item) => item.moisture !== null || item.rawAdc !== null);
          }

          function soilMeasurementTimeMs(value){
            const raw = String(value || '').trim();
            if (!raw) return NaN;
            // ESP8266 currently reports local timestamps as "YYYY-MM-DD HH:mm:ss".
            // Converting the separator to "T" makes the local-time parsing explicit in browsers.
            const normalized = /^\\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2}(?::\\d{2})?$/.test(raw)
              ? raw.replace(' ', 'T')
              : raw;
            const timestamp = new Date(normalized).getTime();
            return Number.isFinite(timestamp) ? timestamp : NaN;
          }

          function soilSensorIsStale(sensor, nowMs = Date.now()){
            const measurementMs = soilMeasurementTimeMs(sensor?.lastMeasurementAt);
            return Number.isFinite(measurementMs) && (nowMs - measurementMs) > (5 * 60 * 1000);
          }

          function renderSoilSensors(payload){
            const container = document.getElementById('soilSensorsCards');
            if (!container) return;
            const sensors = normaliseSoilSensors(payload?.['soil.sensors']);
            if (!sensors.length) {
              container.innerHTML = '';
              return;
            }
            container.innerHTML = sensors.map((sensor, index) => {
              const sensorStale = soilSensorIsStale(sensor);
              const sensorNotConnected = sensor.sensorStatus === 'not_connected' || sensor.sensorPlausible === false;
              const moisture = sensorStale
                ? 'bad'
                : (sensorNotConnected ? 'nak' : (Number.isFinite(sensor.moisture) ? `${sensor.moisture.toFixed(1)} %` : '- %'));
              const raw = Number.isFinite(sensor.rawAdc) ? `${tr('rawValue')}: ${Math.round(sensor.rawAdc)}` : `${tr('rawValue')}: -`;
              const potColorIndex = Math.max(0, Math.min(2, Number(sensor.potIndex || (index + 1)) - 1));
              const sensorUrl = sensor.host ? `http://${sensor.host}` : '';
              const openButton = sensorUrl
                ? `<button type="button" data-open-soil="${escHtml(sensorUrl)}"${isGuestMode ? ' disabled aria-disabled="true"' : ''}>${escHtml(tr('openDevice'))}</button>`
                : '';
              const measurementMs = soilMeasurementTimeMs(sensor.lastMeasurementAt);
              const updatedText = Number.isFinite(measurementMs)
                ? formatShellyChangeTime(measurementMs)
                : '-';
              return `<div class="card soil-card">
                <div class="card-head">
                  <div class="label"><span>🌱</span> <span>${escHtml(sensor.potLabel || tr('soilMoisture'))}</span></div>
                  <div class="small">${escHtml(tr('lastChange'))}: ${escHtml(updatedText)}</div>
                </div>
                <div class="soil-value" style="color:${soilSensorColor(potColorIndex)}">${escHtml(moisture)}</div>
                <div class="small soil-meta"><span>${escHtml(raw)}</span><span title="${escHtml(sensor.name)}">${escHtml(sensor.name)}</span></div>
                ${openButton ? `<div class="soil-actions">${openButton}</div>` : ''}
              </div>`;
            }).join('');
            container.querySelectorAll('button[data-open-soil]').forEach(btn => {
              btn.addEventListener('click', () => {
                if (isGuestMode || btn.disabled) return;
                const url = String(btn.getAttribute('data-open-soil') || '');
                if (!url.startsWith('http://')) return;
                window.open(url, '_blank', 'noopener,noreferrer');
              });
            });
          }

          function buildSoilMoistureChart(labels, soilSeries){
            const card = document.getElementById('soilMoistureHistoryCard');
            const ctx = document.getElementById('soilMoistureChart');
            const series = Array.isArray(soilSeries) ? soilSeries : [];
            if (card) card.style.display = series.length ? 'block' : 'none';
            if (!ctx || !series.length || typeof Chart === 'undefined') return null;

            return new Chart(ctx, {
              type: 'line',
              data: {
                labels,
                datasets: series.map((sensor, index) => ({
                  label: sensor.potLabel || sensor.name,
                  data: sensor.values,
                  borderColor: soilSensorColor(Math.max(0, Math.min(2, Number(sensor.potIndex || (index + 1)) - 1))),
                  tension: 0.2,
                  pointRadius: 0,
                  pointHoverRadius: 5,
                  pointHitRadius: 18,
                  yAxisID: 'y'
                })).concat([
                  { label: '', data: series[0]?.values || [], borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: 0.2, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' }
                ])
              },
              options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: 'nearest', intersect: false },
                scales: {
                  x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                  y: { position:'left', min:0, max:100, ticks:{ color:'#14b8a6' }, grid:{ color:'rgba(148,163,184,.15)' }, title: { display:true, text:'%', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } },
                  yR: { position:'right', min:0, max:100, ticks:{ color:'#14b8a6' }, grid:{ drawOnChartArea:false }, title: { display:true, text:'%', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } }
                },
                plugins: { legend: { labels: legendLabelsWithCurrent() } }
              }
            });
          }

          function extTempLabelBase(){
            const base = (extTempSensorName || 'DS18B20').toString().trim() || 'DS18B20';
            return `${base} ${tr('temperature')}`;
          }

          function targetLineColor(){
            return document.documentElement.getAttribute('data-theme') === 'light' ? '#64748b' : '#94a3b8';
          }

          function chartLegendColor(){
            return document.documentElement.getAttribute('data-theme') === 'light' ? '#0f172a' : '#e2e8f0';
          }

          function legendLabelsWithCurrent(){
            if (typeof Chart === 'undefined' || !Chart?.defaults?.plugins?.legend?.labels?.generateLabels) {
              return { color: chartLegendColor(), filter: (item) => !!item.text };
            }
            return {
              color: chartLegendColor(),
              filter: (item) => !!item.text,
              generateLabels: (chart) => {
                const base = Chart.defaults.plugins.legend.labels.generateLabels(chart) || [];
                return base.map((it) => {
                  const ds = chart?.data?.datasets?.[it.datasetIndex];
                  if (!ds || !Array.isArray(ds.data) || !it.text) return it;
                  const sampleValue = value => finiteNumber(value && typeof value==='object' ? value.y : value);
                  let last = null;
                  if(ds.requireLatestValue)last=sampleValue(ds.data[ds.data.length-1]);
                  else for (let i = ds.data.length - 1; i >= 0; i--) {
                    const n = sampleValue(ds.data[i]);
                    if (Number.isFinite(n)) { last = n; break; }
                  }
                  if(ds.requireLatestValue && last===null)it.text=`${it.text}: -`;
                  if (Number.isFinite(last)) {
                    const abs = Math.abs(last);
                    const decimals = Number.isInteger(ds.legendDecimals) ? ds.legendDecimals : (abs >= 100 ? 0 : (abs >= 10 ? 1 : 2));
                    it.text = `${it.text}: ${last.toFixed(decimals)}`;
                    if (typeof ds.legendAfter === 'string' && ds.legendAfter.trim()) {
                      it.text = `${it.text} ${ds.legendAfter.trim()}`;
                    }
                  }
                  return it;
                });
              }
            };
          }

          function legendLabelsWithCurrentKiB(){
            if (typeof Chart === 'undefined' || !Chart?.defaults?.plugins?.legend?.labels?.generateLabels) {
              return { color: chartLegendColor(), filter: (item) => !!item.text };
            }
            return {
              color: chartLegendColor(),
              filter: (item) => !!item.text,
              generateLabels: (chart) => {
                const base = Chart.defaults.plugins.legend.labels.generateLabels(chart) || [];
                return base.map((it) => {
                  const ds = chart?.data?.datasets?.[it.datasetIndex];
                  if (!ds || !Array.isArray(ds.data) || !it.text) return it;
                  let last = null;
                  for (let i = ds.data.length - 1; i >= 0; i--) {
                    const n = Number(ds.data[i]);
                    if (Number.isFinite(n)) { last = n; break; }
                  }
                  if (Number.isFinite(last)) {
                    const kib = last / 1024;
                    const abs = Math.abs(kib);
                    const decimals = abs >= 100 ? 0 : (abs >= 10 ? 1 : 2);
                    it.text = `${it.text}: ${kib.toFixed(decimals)} KiB`;
                  }
                  return it;
                });
              }
            };
          }

          function chartRangeSettings(storage = localStorage){
            const defaults = {temperature:5, humidity:10, vpd:0};
            const limits = {temperature:50, humidity:100, vpd:10};
            let saved;
            try { saved = JSON.parse(storage.getItem('gt_chart_ranges') || '{}'); } catch { return defaults; }
            if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return defaults;
            const result = {...defaults};
            for (const key of Object.keys(defaults)) {
              const value = saved[key];
              if (typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= limits[key]) result[key] = value;
            }
            return result;
          }

          // Suggestions widen quiet climate curves without clipping larger excursions.
          function climateChartRange(series, anchor, halfSpan, lower = null, upper = null){
            if (!Number.isFinite(halfSpan) || halfSpan <= 0) return {};
            const valid = series.flat().map(finiteNumber).filter(Number.isFinite);
            const target = finiteNumber(anchor);
            if (!valid.length && target === null) return {};
            const center = target !== null ? target : (Math.min(...valid) + Math.max(...valid)) / 2;
            let low = center - halfSpan;
            let high = center + halfSpan;
            if (lower !== null && low < lower) { high += lower - low; low = lower; }
            if (upper !== null && high > upper) { low -= high - upper; high = upper; }
            return {
              suggestedMin: lower === null ? low : Math.max(lower, low),
              suggestedMax: upper === null ? high : Math.min(upper, high)
            };
          }

          function syncRightAxisToLeft(chart){
            try {
              if (!chart?.scales?.y || !chart?.scales?.yR) return;
              const y = chart.scales.y;
              chart.options.scales.yR.min = y.min;
              chart.options.scales.yR.max = y.max;
              chart.update('none');
            } catch {}
          }

          function _legendLabelsWithCurrent_OLD(){

            if (typeof Chart === 'undefined' || !Chart?.defaults?.plugins?.legend?.labels?.generateLabels) {
              return { color: chartLegendColor(), filter: (item) => !!item.text };
            }
            return {
              color: chartLegendColor(),
              filter: (item) => !!item.text,
              generateLabels: (chart) => {
                const base = Chart.defaults.plugins.legend.labels.generateLabels(chart) || [];
                return base.map((it) => {
                  const ds = chart?.data?.datasets?.[it.datasetIndex];
                  if (!ds || !Array.isArray(ds.data) || !it.text) return it;
                  let last = null;
                  for (let i = ds.data.length - 1; i >= 0; i--) {
                    const n = Number(ds.data[i]);
                    if (Number.isFinite(n)) { last = n; break; }
                  }
                  if (Number.isFinite(last)) {
                    const abs = Math.abs(last);
                    const decimals = abs >= 100 ? 0 : (abs >= 10 ? 1 : 2);
                    it.text = `${it.text}: ${last.toFixed(decimals)}`;
                  }
                  return it;
                });
              }
            };
          }

          function buildCharts(labels, temp, hum, vpd, extTemp, mainW, lightW, humidifierW, heatmatW, exhaustW, alphaTemp, alphaHum, tempRawSeries, humRawSeries, heapFreeSeries, heapMinSeries, heapLargestSeries, heapSizeSeries, soilSeries = [], historyTimestamps = null){
            if (typeof Chart === 'undefined') {
              txt('status', currentLang === 'de' ? 'Charts konnten nicht geladen werden (Chart.js fehlt).' : 'Charts could not be loaded (Chart.js missing).');
              return;
            }

            const calcSeriesAverage = (series, decimals = 2) => {
              const valid = (Array.isArray(series) ? series : [])
                .map(finiteNumber)
                .filter((v) => Number.isFinite(v));
              if (!valid.length) return null;
              const avg = valid.reduce((sum, value) => sum + value, 0) / valid.length;
              return Number(avg.toFixed(decimals));
            };

            if (tempChart) tempChart.destroy();
            if (humChart) humChart.destroy();
            if (vpdChart) vpdChart.destroy();
            if (soilMoistureChart) soilMoistureChart.destroy();
            if (extTempChart) extTempChart.destroy();
            if (mainWChart) mainWChart.destroy();
            if (lightWChart) lightWChart.destroy();
            if (humidifierWChart) humidifierWChart.destroy();
            if (heatmatWChart) heatmatWChart.destroy();
            if (exhaustWChart) exhaustWChart.destroy();
            if (alphaChart) alphaChart.destroy();
            if (heapChart) heapChart.destroy();

            const tempUnitLabel = currentTempUnit === 'F' ? '°F' : '°C';
            const chartRanges = chartRangeSettings();

            const tempCtx = document.getElementById('tempChart');
            if (tempCtx) {
              const tempValid = (Array.isArray(temp) ? temp : [])
                .map(finiteNumber)
                .filter((value) => Number.isFinite(value));
              const tempMin = tempValid.length ? Math.min(...tempValid) : null;
              const tempMax = tempValid.length ? Math.max(...tempValid) : null;
              const tempMinMaxSuffix = (Number.isFinite(tempMin) && Number.isFinite(tempMax))
                ? ` (min ${tempMin.toFixed(1)} / max ${tempMax.toFixed(1)})`
                : '';
              const tTarget = Number.isFinite(targetTempCChart) ? convertTempFromC(targetTempCChart) : null;
              const tempTargetLine = labels.map(() => (Number.isFinite(tTarget) ? Number(tTarget.toFixed(1)) : null));
              const tempRange = climateChartRange([temp, tempRawSeries], tTarget, chartRanges.temperature * (currentTempUnit === 'F' ? 1.8 : 1));
              const tempAvg = calcSeriesAverage(temp, 1);
              const tempAvgLine = labels.map(() => (Number.isFinite(tempAvg) ? tempAvg : null));
              tempChart = new Chart(tempCtx, {
                type: 'line',
                data: {
                  labels,
                  datasets: [
                    { label: `${tr('temperature')} ${tempUnitLabel}`, data: temp, borderColor: '#22d3ee', tension: 0.25, pointRadius: 0, pointHoverRadius: 5, pointHitRadius: 18, yAxisID: 'y' },
                    { label: `${tr('rawValue')} ${tr('temperature')} ${tempUnitLabel}`, data: tempRawSeries, borderColor: '#67e8f9', borderDash: [6,4], tension: 0.2, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: '', data: temp, borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: 0.25, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' },
                    { label: `${tr('average')} ${tempUnitLabel}`, legendAfter: tempMinMaxSuffix, data: tempAvgLine, borderColor: '#ef4444', borderDash: [8,8], borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' },
                    { label: '', data: tempAvgLine, borderColor: '#ffffff', borderDash: [8,8], borderDashOffset: 8, borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' },
                    { label: `${tr('target')} ${tempUnitLabel}`, data: tempTargetLine, borderColor: targetLineColor(), borderDash: [6,4], tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' }
                  ]
                },
                options: {
                  responsive: true,
                  maintainAspectRatio: false,
                  interaction: { mode: 'nearest', intersect: false },
                  scales: {
                    x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                    y: { ...tempRange, position:'left', ticks:{ color:'#22d3ee' }, grid:{ color:'rgba(148,163,184,.15)' }, title: { display: true, text: tempUnitLabel, color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } },
                    yR: { ...tempRange, position:'right', ticks:{ color:'#22d3ee' }, grid:{ drawOnChartArea:false }, title: { display:true, text: tempUnitLabel, color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } }
                  },
                  plugins: { legend: { labels: legendLabelsWithCurrent() } }
                }
              });
              syncRightAxisToLeft(tempChart);
            }

            const humCtx = document.getElementById('humChart');
            if (humCtx) {
              const humValid = (Array.isArray(hum) ? hum : [])
                .map(finiteNumber)
                .filter((value) => Number.isFinite(value));
              const humMin = humValid.length ? Math.min(...humValid) : null;
              const humMax = humValid.length ? Math.max(...humValid) : null;
              const humMinMaxSuffix = (Number.isFinite(humMin) && Number.isFinite(humMax))
                ? ` (min ${humMin.toFixed(1)} / max ${humMax.toFixed(1)})`
                : '';
              const humAvg = calcSeriesAverage(hum, 1);
              const humAvgLine = labels.map(() => (Number.isFinite(humAvg) ? humAvg : null));
              const humRange = climateChartRange([hum, humRawSeries], null, chartRanges.humidity / 2, 0, 100);
              humChart = new Chart(humCtx, {
                type: 'line',
                data: {
                  labels,
                  datasets: [
                    { label: `${tr('humidity')} %`, data: hum, borderColor: '#a78bfa', tension: 0.25, pointRadius: 0, pointHoverRadius: 5, pointHitRadius: 18, yAxisID: 'y' },
                    { label: `${tr('rawValue')} ${tr('humidity')} %`, data: humRawSeries, borderColor: '#c4b5fd', borderDash: [6,4], tension: 0.2, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: '', data: hum, borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: 0.25, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' },
                    { label: `${tr('average')} %`, legendAfter: humMinMaxSuffix, legendDecimals: 1, requireLatestValue: true, data: humAvgLine, borderColor: '#ef4444', borderDash: [8,8], borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' },
                    { label: '', data: humAvgLine, borderColor: '#ffffff', borderDash: [8,8], borderDashOffset: 8, borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' }
                  ]
                },
                options: {
                  responsive: true,
                  maintainAspectRatio: false,
                  interaction: { mode: 'nearest', intersect: false },
                  scales: {
                    x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                    y: { ...humRange, position:'left', ticks:{ color:'#a78bfa' }, grid:{ color:'rgba(148,163,184,.15)' }, title: { display: true, text: '%', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } },
                    yR: { ...humRange, position:'right', ticks:{ color:'#a78bfa' }, grid:{ drawOnChartArea:false }, title: { display:true, text: '%', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } }
                  },
                  plugins: { legend: { labels: legendLabelsWithCurrent() } }
                }
              });
              syncRightAxisToLeft(humChart);
            }

            const vpdCtx = document.getElementById('vpdChart');
            if (vpdCtx) {
              const vpdValid = (Array.isArray(vpd) ? vpd : [])
                .map(finiteNumber)
                .filter((value) => Number.isFinite(value));
              const vpdMin = vpdValid.length ? Math.min(...vpdValid) : null;
              const vpdMax = vpdValid.length ? Math.max(...vpdValid) : null;
              const vpdMinMaxSuffix = (Number.isFinite(vpdMin) && Number.isFinite(vpdMax))
                ? ` (min ${vpdMin.toFixed(2)} / max ${vpdMax.toFixed(2)})`
                : '';
              const vpdTargetLine = labels.map(() => (Number.isFinite(targetVpdChart) ? Number(targetVpdChart.toFixed(2)) : null));
              const vpdRange = climateChartRange([vpd], Number.isFinite(targetVpdChart) ? targetVpdChart : null, chartRanges.vpd / 2, 0);
              const vpdAvg = calcSeriesAverage(vpd, 2);
              const vpdAvgLine = labels.map(() => (Number.isFinite(vpdAvg) ? vpdAvg : null));
              vpdChart = new Chart(vpdCtx, {
                type: 'line',
                data: {
                  labels,
                  datasets: [
                    { label: `${tr('vpd')} kPa`, data: vpd, requireLatestValue:true, spanGaps:false, borderColor: '#f59e0b', tension: 0.25, pointRadius: 0, pointHoverRadius: 5, pointHitRadius: 18, yAxisID: 'y' },
                    { label: '', data: vpd, borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: 0.25, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' },
                    { label: `${tr('average')} kPa`, legendAfter: vpdMinMaxSuffix, data: vpdAvgLine, borderColor: '#ef4444', borderDash: [8,8], borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' },
                    { label: '', data: vpdAvgLine, borderColor: '#ffffff', borderDash: [8,8], borderDashOffset: 8, borderWidth: 2, tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' },
                    { label: `${tr('target')} kPa`, data: vpdTargetLine, borderColor: targetLineColor(), borderDash: [6,4], tension: 0, pointRadius: 0, pointHoverRadius: 0, yAxisID: 'y' }
                  ]
                },
                options: {
                  responsive: true,
                  maintainAspectRatio: false,
                  interaction: { mode: 'nearest', intersect: false },
                  scales: {
                    x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                    y: { ...vpdRange, position:'left', ticks:{ color:'#f59e0b' }, grid:{ color:'rgba(148,163,184,.15)' }, title: { display: true, text: 'kPa', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } },
                    yR: { ...vpdRange, position:'right', ticks:{ color:'#f59e0b' }, grid:{ drawOnChartArea:false }, title: { display:true, text: 'kPa', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } }
                  },
                  plugins: { legend: { labels: legendLabelsWithCurrent() } }
                }
              });
              syncRightAxisToLeft(vpdChart);
            }

            soilMoistureChart = buildSoilMoistureChart(labels, soilSeries);

            const alphaCtx = document.getElementById('alphaChart');
            if (alphaCtx) {
              alphaChart = new Chart(alphaCtx, {
                type: 'line',
                data: {
                  labels,
                  datasets: [
                    { label: 'α Temp', data: alphaTemp, borderColor: '#84cc16', tension: 0, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: 'α Hum', data: alphaHum, borderColor: '#eab308', tension: 0, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'yR' }
                  ]
                },
                options: {
                  responsive: true,
                  maintainAspectRatio: false,
                  interaction: { mode: 'nearest', intersect: false },
                  scales: {
                    x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                    y: { position:'left', min:0, max:0.4, ticks:{ color:'#84cc16' }, grid:{ color:'rgba(148,163,184,.15)' }, title: { display: true, text: 'α Temp', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } },
                    yR: { position:'right', min:0, max:0.4, ticks:{ color:'#eab308' }, grid:{ drawOnChartArea:false }, title: { display: true, text: 'α Hum', color:'#cbd5e1' }, afterFit: (scale) => { scale.width = 56; } }
                  },
                  plugins: { legend: { labels: legendLabelsWithCurrent() } }
                }
              });
            }
            extTempChart = buildSingleChart('extTempChart', labels, `${extTempLabelBase()} ${tempUnitLabel}`, extTemp, '#10b981', tempUnitLabel);
            mainWChart = buildSingleChart('mainWChart', labels, `${tr('totalConsumption')} W`, mainW, '#ef4444', 'W', 0, historyTimestamps?.mainW);
            lightWChart = buildSingleChart('lightWChart', labels, `${tr('lightConsumption')} W`, lightW, '#eab308', 'W', 0, historyTimestamps?.lightW);
            humidifierWChart = buildSingleChart('humidifierWChart', labels, `${tr('humidifierConsumption')} W`, humidifierW, '#3b82f6', 'W', 0, historyTimestamps?.humidifierW);
            heatmatWChart = isHeatmatHistoryVisible()
              ? buildSingleChart('heatmatWChart', labels, `${tr('heatmatConsumption')} W`, heatmatW, '#f97316', 'W', 0, historyTimestamps?.heatmatW)
              : null;
            exhaustWChart = isExhaustHistoryVisible()
              ? buildSingleChart('exhaustWChart', labels, `${tr('exhaustConsumption')} W`, exhaustW, '#14b8a6', 'W', 0, historyTimestamps?.exhaustW)
              : null;

            const heapCtx = document.getElementById('heapChart');
            if (heapCtx) {
              const kibTick = (value) => {
                const n = Number(value);
                if (!Number.isFinite(n)) return '-';
                const kib = n / 1024;
                const abs = Math.abs(kib);
                const decimals = abs >= 100 ? 0 : (abs >= 10 ? 1 : 2);
                return `${kib.toFixed(decimals)} KiB`;
              };

              heapChart = new Chart(heapCtx, {
                type: 'line',
                data: {
                  labels,
                  datasets: [
                    { label: tr('heapFree'), data: heapFreeSeries, borderColor: '#38bdf8', tension: 0.15, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: tr('heapMin'), data: heapMinSeries, borderColor: '#f59e0b', tension: 0.15, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: tr('heapLargest'), data: heapLargestSeries, borderColor: '#a78bfa', tension: 0.15, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: tr('heapSize'), data: heapSizeSeries, borderColor: '#10b981', tension: 0.15, pointRadius: 0, pointHoverRadius: 4, pointHitRadius: 12, yAxisID: 'y' },
                    { label: '', data: heapFreeSeries, borderColor: 'rgba(0,0,0,0)', backgroundColor: 'rgba(0,0,0,0)', tension: 0.15, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, yAxisID: 'yR' }
                  ]
                },
                options: {
                  responsive: true,
                  maintainAspectRatio: false,
                  interaction: { mode: 'nearest', intersect: false },
                  scales: {
                    x: { ticks: { color:'#94a3b8' }, grid:{ color:'rgba(148,163,184,.15)' } },
                    y: {
                      position:'left',
                      ticks:{ color:'#cbd5e1', callback: kibTick },
                      grid:{ color:'rgba(148,163,184,.15)' },
                      title: { display:true, text:'KiB', color:'#cbd5e1' },
                      afterFit: (scale) => { scale.width = 64; }
                    },
                    yR: {
                      position:'right',
                      ticks:{ color:'#cbd5e1', callback: kibTick },
                      grid:{ drawOnChartArea:false },
                      title: { display:true, text:'KiB', color:'#cbd5e1' },
                      afterFit: (scale) => { scale.width = 64; }
                    }
                  },
                  plugins: { legend: { labels: legendLabelsWithCurrentKiB() } }
                }
              });
              syncRightAxisToLeft(heapChart);
            }
          }

          async function loadLatest(){
            const requestedTentId=currentTentId;
            const shellyRequest = ++shellyCardsRequest;
            const shouldRenderShelly = () => shellyRequest === shellyCardsRequest && requestedTentId === currentTentId;
            let j;
            try {
              const r = await fetch(`/tents/${requestedTentId}/latest`, { cache:'no-store' });
              if (!r.ok) throw new Error('latest unavailable');
              j = await r.json();
              window.GrowTentVpdTable?.update(requestedTentId,j.latest||{},j.captured_at);
            } catch(error) {
              window.GrowTentVpdTable?.invalidate(requestedTentId);
              if (shouldRenderShelly() && lastShellyCardData?.tentId === requestedTentId) {
                renderShellyDevices(lastShellyCardData.data, recentShellyStates(lastShellyCardData.data,lastShellyCardData.states,Date.now()+lastShellyCardData.clockOffset));
                applyGuestModeUi();
              }
              throw error;
            }
            let d = j.latest || {};
            if (!shellyMainDirectTs && j?.captured_at) shellyMainDirectTs = j.captured_at;

            if ((!d || Object.keys(d).length === 0) && lastGoodLatestPayload) {
              d = { ...lastGoodLatestPayload, 'sensors.cur.vpdKpa': null, 'backend.vpd.source':'unavailable' };
              if (!j?.captured_at && lastGoodCapturedAt) j.captured_at = lastGoodCapturedAt;
            }

            // The direct cache is authoritative for live Shelly cards.
            // Missing/failed reads must not reuse old ESP power or ON/OFF data.
            let directShellyStates = {};
            let clockOffset = lastShellyCardData?.tentId === requestedTentId ? lastShellyCardData.clockOffset : 0;
            let gotDirectShelly = false;
            try {
              const ctrl = new AbortController();
              const to = setTimeout(() => ctrl.abort(), 1200);
              const dr = await fetch(`/tents/${requestedTentId}/shelly/direct-all`, { cache:'no-store', signal: ctrl.signal });
              clearTimeout(to);
              const dj = await dr.json().catch(() => ({}));
              if (dr.ok && dj?.ok && dj?.states) {
                gotDirectShelly = true;
                directShellyStates = dj.states;
                const serverTime = Date.parse(dj.server_time);
                if (Number.isFinite(serverTime)) clockOffset = serverTime - Date.now();
                if (Object.prototype.hasOwnProperty.call(dj,'main_config')) {
                  applyMainShellyConfig(d,dj.main_config,dj.states.main);
                }
                const directCheckedAt = dj?.checked_at;
                Object.entries(dj.states).forEach(([k, st]) => {
                  applyDirectShellyReading(d,k,st);

                  // Direct-Shelly activity marker (independent from /latest history):
                  // remember the last poll timestamp where device was active.
                  const wattNum = Number(st?.Watt);
                  const isActive = (st?.isOn === true) || (Number.isFinite(wattNum) && wattNum > 0.5);
                  if (isActive) {
                    shellyLastActivityDirect[k] = st.checked_at || directCheckedAt;
                  }
                });
                if (dj?.states?.main) shellyMainDirectTs = dj.states.main.checked_at || directCheckedAt;
              }
            } catch {}

            if (!gotDirectShelly) {
              if (Object.prototype.hasOwnProperty.call(j,'main_config')) {
                applyMainShellyConfig(d,j.main_config,null);
              }
              if (lastShellyCardData?.tentId === requestedTentId) {
                directShellyStates = recentShellyStates(d,lastShellyCardData.states,Date.now()+clockOffset);
              }
            }

            // The main switch must stay usable even if ESP-dependent requests hang.
            if (shouldRenderShelly()) {
              lastShellyCardData = {tentId:requestedTentId,data:{...d},states:directShellyStates,clockOffset};
              renderShellyDevices(d, directShellyStates);
              applyGuestModeUi();
            }
            heatmatHistoryConfigured = isHeatmatDefined(d);
            setHeatmatHistoryVisible(heatmatHistoryConfigured);
            exhaustHistoryConfigured = isExhaustDefined(d);
            setExhaustHistoryVisible(exhaustHistoryConfigured);

            renderStream(j.rtsp_url, j.webrtc_url, j.player_url, j.preview_url);
            renderPotStrains(j.pot_strains || {});
            currentEspOnline = getTentOnlineState(j?.captured_at || currentTentMeta?.capturedAt || null);
            syncGrowProfileAction();
            syncHmacBadge();
            txt('status', '');
            if (j?.captured_at) {
              const ageMs = Date.now() - new Date(j.captured_at).getTime();
              // Keep this threshold aligned with the red online/offline dot logic (2 minutes).
              if (Number.isFinite(ageMs) && ageMs > (2 * 60 * 1000)) {
                txt('status', currentLang === 'de'
                  ? 'Zeige letzte bekannte Werte (seit >2 Min keine erfolgreichen Daten von /api/stats).' 
                  : 'Showing last known values (no successful /api/stats data for >2 min).');
              }
            }
            try {
              const sr = await fetch(`/tents/${currentTentId}/shelly/last-switches`, { cache:'no-store' });
              const sj = await sr.json();
              shellyLastSwitches = sj?.last_switches || {};
              shellyLastActivity = sj?.last_activity || {};
            } catch {
              shellyLastSwitches = {};
              shellyLastActivity = {};
            }

            const boxName = (d['settings.ui.boxName'] || '').toString().trim();
            if (currentTentMeta) {
              currentTentMeta = { ...currentTentMeta, navName: boxName || currentTentMeta.navName, capturedAt: j.captured_at || currentTentMeta.capturedAt };
              renderTentHeader();
            } else {
              txt('titleMain', boxName || tr('title'));
            }
            const tempCur = firstNum(d, ['sensors.cur.temperatureC', 'curTemperature']);
            const humCur  = firstNum(d, ['sensors.cur.humidityPct', 'curHumidity']);
            // Tile, popup and history share the ESP regulation channel only.
            const vpdRaw  = espControlVpd(d);
            const extTempRaw = firstNum(d, ['sensors.cur.extTempC']);
            const alphaTemp = firstNum(d, ['sensors.cur.effectiveAlfaTempC']);
            const alphaHum = firstNum(d, ['sensors.cur.effectiveAlfaHumPct']);
            const tempRaw = firstNum(d, ['sensors.cur.temperatureRawC', 'sensors.raw.temperatureC', 'sensors.cur.temperatureC', 'curTemperature']);
            const humRaw = firstNum(d, ['sensors.cur.humidityRawPct', 'sensors.raw.humidityPct', 'sensors.cur.humidityPct', 'curHumidity']);

            const tempNow = convertTempFromC(tempCur);
            const tempRawNow = convertTempFromC(tempRaw);
            const tempUnitLabel = currentTempUnit === 'F' ? '°F' : '°C';
            txt('temp', fmtNum(tempNow, 1) + ' ' + tempUnitLabel);
            txt('hum',  fmtNum(humCur, 1) + ' %');
            txt('vpd',  fmtNum(vpdRaw, 2) + ' kPa');
            if (Object.keys(d || {}).length > 0) {
              const hasCore = Number.isFinite(Number(tempCur)) || Number.isFinite(Number(humCur)) || Number.isFinite(vpdRaw);
              if (hasCore) {
                lastGoodLatestPayload = { ...d };
                lastGoodCapturedAt = j?.captured_at || lastGoodCapturedAt;
                // no local cache persistence in v0.170 mode
              }
            }
            txt('tempRaw', `${tr('rawValue')}: ${fmtNum(tempRawNow, 1)} ${tempUnitLabel}`);
            txt('humRaw', `${tr('rawValue')}: ${fmtNum(humRaw, 1)} %`);
            setAlphaLed('tempAlphaLed', alphaTemp);
            setAlphaLed('humAlphaLed', alphaHum);
            const extTempNow = convertTempFromC(extTempRaw);
            txt('extTemp', fmtNum(extTempNow, 1) + ' ' + tempUnitLabel);
            const latestTs = j.captured_at ? new Date(j.captured_at).getTime() : null;
            txt('tankLastChange', `${tr('lastChange')} ${formatShellyChangeTime(latestTs)}`);
            const extName = (d['sensors.cur.ds18b20Name'] || '').toString().trim();
            extTempSensorName = extName || 'DS18B20';
            txt('lblExtTemp', extTempSensorName);
            txt('lblExtTempHistory', `${extTempLabelBase()} ${currentLang === 'de' ? 'Verlauf' : 'History'}`);
            renderFloodStatus(d);
            renderSoilSensors(d);
            // main power tile removed

            const tgtTempC = firstNum(d, ['settings.grow.targetTemperature', 'settings.targetTemperature', 'target.targetTempC']);
            targetTempCChart = Number.isFinite(Number(tgtTempC)) ? Number(tgtTempC) : NaN;
            const tgtTemp = Number.isFinite(Number(tgtTempC)) ? convertTempFromC(Number(tgtTempC)) : null;
            txt('tempTarget', `${tr('target')}: ${fmtNum(tgtTemp, 1)} ${tempUnitLabel}`);

            const tgtVpd = firstNum(d, ['settings.grow.targetVPD', 'settings.targetVPD', 'target.targetVpdKpa']);
            cacheTargetValuesFromPayload(requestedTentId,j.latest||{});
            targetVpdChart = Number.isFinite(Number(tgtVpd)) ? Number(tgtVpd) : NaN;
            const leafOffset = firstNum(d, ['settings.grow.offsetLeafTemperature']);
            const leafOffsetTxt = Number.isFinite(Number(leafOffset)) ? `${Number(leafOffset).toFixed(2)}°C` : '-';

            const minMonRaw = d['settings.grow.minVPDMonitoring'];
            currentMinVpdMonitoring = (minMonRaw === true || minMonRaw === 1 || String(minMonRaw).toLowerCase() === 'true');
            currentMinVpdOffset = firstNum(d, ['settings.grow.minVPD']);
            currentMinVpdTarget = Number.isFinite(Number(tgtVpd)) ? Number(tgtVpd) : null;
            currentMinVpdHysteresis = firstNum(d, ['settings.grow.vpdHysteresis']);
            if (Number.isFinite(Number(currentMinVpdTarget)) && Number.isFinite(Number(currentMinVpdOffset))) {
              currentMinVpdEffective = Number(currentMinVpdTarget) - Number(currentMinVpdOffset);
            } else {
              currentMinVpdEffective = null;
            }

            const minVpdTxt = Number.isFinite(Number(currentMinVpdEffective))
              ? `${Number(currentMinVpdEffective).toFixed(2)} kPa`
              : ((currentExhPlan && Number.isFinite(Number(currentExhPlan.min_vpd_kpa)))
                ? `${Number(currentExhPlan.min_vpd_kpa).toFixed(2)} kPa`
                : '-');
            html('vpdTarget', `<span style="display:flex; justify-content:space-between; gap:8px;"><span style="display:flex; flex-direction:column; gap:2px;"><span>${tr('target')}: ${Number.isFinite(Number(tgtVpd)) ? Number(tgtVpd).toFixed(2) : '-'} kPa</span><span>${tr('minShort')}: ${minVpdTxt}</span></span><span>${tr('leafOffset')}: ${leafOffsetTxt}</span></span>`);
            // gauges disabled by request

            const phase = firstNum(d, ['settings.grow.currentPhase', 'settings.currentPhase', 'grow.currentPhase', 'curPhase']);
            txt('growPhaseValue', phaseLabel(phase));
            const phaseEl = document.getElementById('growPhaseValue');
            if (phaseEl) {
              phaseEl.classList.remove('phase-veg', 'phase-flower', 'phase-dry');
              const cls = phaseClass(phase);
              if (cls) phaseEl.classList.add(cls);
            }

            const growDay = firstNum(d, ['settings.grow.currentGrowDay']);
            const growWeek = firstNum(d, ['settings.grow.currentGrowWeek']);
            const phaseDay = firstNum(d, ['settings.grow.currentPhaseDay']);
            const phaseWeek = firstNum(d, ['settings.grow.currentPhaseWeek']);
            txt('growTotals', `${tr('growSince')}: ${formatGrowDayWeekDate(growDay, growWeek)}`);
            const phaseName = phaseLabel(phase);
            const phaseStatsText = `${phaseName !== '-' ? phaseName : 'Phase'}: ${formatGrowDayWeekDate(phaseDay, phaseWeek)}`;
            let lightCycle = lightCycleFromLine(d['settings.shelly.light.line']);
            if (hasTextValue(d['settings.shelly.light.ip'])) {
              const sched = await readLightScheduleOnDemand(false);
              lightCycle = sched?.ok && !sched.on_time && !sched.off_time ? null : (lightCycleFromSchedule(sched) || lightCycle);
              window.GrowTentVpdTable?.refresh();
            }
            html('growPhaseStats', `${escHtml(phaseStatsText)}<br><span class="small" style="font-weight:600;">${escHtml(tr('lightCycle'))}: ${escHtml(lightCycle || '-')}</span>`);

            const mainWh = firstNum(d, ['cur.shelly.main.Wh', 'shelly.main.wh']);
            txt('mainEnergyValue', Number.isFinite(Number(mainWh)) ? `${(Number(mainWh) / 1000).toFixed(3)} kWh` : '-');

            const mainCost = firstNum(d, ['cur.shelly.main.Cost', 'shelly.main.cost']);
            txt('mainCostValue', Number.isFinite(Number(mainCost)) ? `${Number(mainCost).toFixed(2)} €` : '-');

            const uptimeEl = document.getElementById('uptimeBadge');
            const uptimeS = firstNum(d, ['sys.uptimeS']);
            if (uptimeEl) {
              if (Number.isFinite(Number(uptimeS))) {
                uptimeEl.style.display = 'inline-block';
                uptimeEl.textContent = `${tr('uptime')}: ${formatUptimeSingleUnit(uptimeS)}`;
              } else {
                uptimeEl.style.display = 'none';
                uptimeEl.textContent = `${tr('uptime')}: -`;
              }
            }

            const rawCount = Number(d['settings.active_relay_count']);
            const c = Number.isFinite(rawCount) ? rawCount : 8;
            const irrigationLayout = (c === 6 || c === 8);
            const pumpRelayIndices = c === 8 ? [6, 7, 8] : (c === 6 ? [1, 2, 3] : []);
            const normalRelayIndices = c === 8
              ? [1, 2, 3, 4, 5]
              : (c === 6 ? [4, 5, 6] : Array.from({length: Math.min(Math.max(c, 0), 5)}, (_, i) => i + 1));
            const tankCurrentCard = document.getElementById('tankCurrentCard');
            if (tankCurrentCard) tankCurrentCard.style.display = (c === 8) ? 'block' : 'none';
            const rel = document.getElementById('relays');
            const relExtra = document.getElementById('relaysExtra');
            const relaysExtraCard = document.getElementById('relaysExtraCard');
            const lblRelaysExtra = document.getElementById('lblRelaysExtra');
            const irrigationCardActions = document.getElementById('irrigationCardActions');
            const tankCurrentActions = document.getElementById('tankCurrentActions');
            const irrigationCard = document.getElementById('irrigationCard');
            rel.innerHTML = '';
            if (relExtra) relExtra.innerHTML = '';
            if (relaysExtraCard) relaysExtraCard.style.display = pumpRelayIndices.length ? 'block' : 'none';
            if (lblRelaysExtra && pumpRelayIndices.length) {
              lblRelaysExtra.textContent = `${tr('relaysExtra')} ${pumpRelayIndices[0]}-${pumpRelayIndices[pumpRelayIndices.length - 1]}`;
            }
            if (irrigationCardActions) irrigationCardActions.innerHTML = '';
            if (tankCurrentActions) tankCurrentActions.innerHTML = '';

            if (irrigationCard) irrigationCard.style.display = irrigationLayout ? 'block' : 'none';
            const minVpdInfoBtn = document.getElementById('openMinVpdInfoBtn');
            if (minVpdInfoBtn) {
              minVpdInfoBtn.style.display = (c === 8) ? 'inline-block' : 'none';
              const activeStyle = 'linear-gradient(180deg, rgba(34,197,94,.35), rgba(22,163,74,.28))';
              const inactiveStyle = 'linear-gradient(180deg, rgba(239,68,68,.35), rgba(220,38,38,.28))';
              minVpdInfoBtn.style.background = (currentMinVpdMonitoring === true) ? activeStyle : inactiveStyle;
            }
            if (irrigationLayout) {
              const runsLeft = firstNum(d, ['irrigation.runsLeft']);
              const timeLeft = d['irrigation.timeLeft'];
              const amount = firstNum(d, ['irrigation.amount']);
              const timePerTask = firstNum(d, ['irrigation.timePerTask']);
              const betweenTasks = firstNum(d, ['irrigation.betweenTasks']);
              const amountTotal = firstNum(d, ['irrigation.amountTotal']);
              const tankLevelCm = firstNum(d, ['irrigation.tankLevelCm']);
              const tankLevelPercent = firstNum(d, ['irrigation.tankLevelPercent']);

              txt('irRunsLeft', `${tr('irRunsLeft')}: ${Number.isFinite(runsLeft) ? Number(runsLeft) : '-'}`);
              const irActiveBadge = document.getElementById('irActiveBadge');
              if (irActiveBadge) irActiveBadge.style.display = (Number.isFinite(runsLeft) && Number(runsLeft) > 0) ? 'inline' : 'none';
              const leftSec = parseDurationToSeconds(timeLeft);
              const finished = (Number.isFinite(leftSec) && leftSec <= 0) || (Number.isFinite(runsLeft) && Number(runsLeft) <= 0);
              const endLabel = finished ? '00:00' : calcEndTimeLabel(timeLeft);
              txt('irTimeLine', `${tr('irTimeLeft')}: ${timeLeft || '-'} · ${tr('irEndAt')}: ${endLabel}`);
              txt('irAmount', `${tr('irAmount')}: ${Number.isFinite(amount) ? Number(amount).toFixed(1) : '-'} ml`);
              txt('irTimePerTask', `${tr('irTimePerTask')}: ${Number.isFinite(timePerTask) ? Number(timePerTask) : '-'} s`);
              txt('irBetweenTasks', `${tr('irBetweenTasks')}: ${Number.isFinite(betweenTasks) ? Number(betweenTasks) : '-'} min`);
              txt('irAmountTotal', `${tr('irAmountTotal')}: ${Number.isFinite(amountTotal) ? Number(amountTotal).toFixed(1) : '-'} ml`);
              txt('tankPercent', `${Number.isFinite(tankLevelPercent) ? Number(tankLevelPercent).toFixed(1) : '-'} %`);
              txt('tankLevelSub', `${tr('tankDistance')}: ${Number.isFinite(tankLevelCm) ? Number(tankLevelCm).toFixed(1) : '-'} cm`);
            } else {
              txt('tankPercent', '- %');
              txt('tankLevelSub', `${tr('tankDistance')}: - cm`);
              const irActiveBadge = document.getElementById('irActiveBadge');
              if (irActiveBadge) irActiveBadge.style.display = 'none';
            }

            // Normal relays depend on the controller layout. On the 6-channel S3 board,
            // relays 1..3 are irrigation pumps and relays 4..6 are normal relays.
            for (const relayIdx of normalRelayIndices) {
              const i = relayIdx - 1;
              const rawState = d[`relays[${i}].state`];
              const st = (rawState === true || rawState === 1 || rawState === '1' || String(rawState).toLowerCase() === 'true');
              const name = d[`relays[${i}].name`] || `${tr('relay')} ${relayIdx}`;
              const btn = document.createElement('button');
              btn.className = 'relay ' + (st ? 'on' : 'off');
              btn.textContent = `${name}: ${st ? tr('on') : tr('off')}`;
              btn.addEventListener('click', async () => {
                await toggleRelay(relayIdx);
              });
              rel.appendChild(btn);
            }

            // Irrigation pumps are relays 6..8 on legacy 8-relay boards and relays 1..3
            // on ESP32-S3-Relay-6Ch boards. The controller pump-enable flags always use
            // pump numbers 1..3, independent of the physical relay number.
            if (pumpRelayIndices.length && relExtra) {
              for (const relayIdx of pumpRelayIndices) {
                const i = relayIdx - 1;
                const rawState = d[`relays[${i}].state`];
                const st = (rawState === true || rawState === 1 || rawState === '1' || String(rawState).toLowerCase() === 'true');
                const name = d[`relays[${i}].name`] || `${tr('relay')} ${relayIdx}`;
                const pumpEnabled = isIrrigationPumpEnabled(d, relayIdx);
                const btn = document.createElement('button');
                btn.className = 'relay ' + (pumpEnabled ? (st ? 'on' : 'off') : 'pump-disabled');
                btn.disabled = !pumpEnabled;
                btn.setAttribute('aria-disabled', pumpEnabled ? 'false' : 'true');
                btn.textContent = pumpEnabled
                  ? `${name}: ${st ? tr('on') : tr('off')}`
                  : `${name}: ${tr('disabled')}`;
                if (pumpEnabled) {
                  btn.addEventListener('click', async () => {
                    await triggerPump10s(relayIdx);
                  });
                }
                relExtra.appendChild(btn);
              }
            }

            // Irrigation actions are available for both supported irrigation layouts.
            if (irrigationLayout) {
              const startBtn = document.createElement('button');
              startBtn.textContent = tr('startWatering');
              startBtn.addEventListener('click', async () => {
                await startWatering();
              });
              if (irrigationCardActions) irrigationCardActions.appendChild(startBtn);

              const planBtn = document.createElement('button');
              planBtn.id = 'openIrPlanBtn';
              planBtn.textContent = tr('irrigationPlan');
              planBtn.addEventListener('click', async () => {
                await openDashboardIrPlanModal();
              });
              if (irrigationCardActions) irrigationCardActions.appendChild(planBtn);

              if (c === 8) {
                const pingBtn = document.createElement('button');
                pingBtn.textContent = tr('pingTank');
                pingBtn.addEventListener('click', async () => {
                  await pingTank();
                });
                if (tankCurrentActions) tankCurrentActions.appendChild(pingBtn);
              }
            }

            await refreshPlanButtonStates();
            if (c === 6 || c === 8) {
              txt('irNextRun', `${tr('irNextRun')}: ${irrigationNextLabel(currentIrForecastState)} · ${tr('lastShort')}: ${formatLastRunDate(currentIrLastRunDate)}`);
            } else {
              txt('irNextRun', `${tr('irNextRun')}: -`);
            }
            if (shouldRenderShelly()) {
              renderShellyDevices(d, recentShellyStates(d,directShellyStates,Date.now()+clockOffset));
              applyGuestModeUi();
            }
          }

          async function loadHistory(){ 
            const minutes = Number(localStorage.getItem('gt_range_minutes') || '60');

            const fetchHistory = async (m) => {
              const r = await fetch(`/tents/${currentTentId}/history?minutes=${m}`, { cache:'no-store' });
              if (!r.ok) throw new Error(`history ${r.status}`);
              return r.json();
            };

            let usedMinutes = minutes;
            let j = await fetchHistory(usedMinutes);
            let points = j.points || [];
            let powerPoints = j.power_points || {};
            const hasPowerHistory = () => Object.values(powerPoints).some(series => series.length);

            // Robust fallback: if no points in selected window, use the widest window.
            if (!points.length && !hasPowerHistory() && usedMinutes < 10080) {
              usedMinutes = 10080;
              j = await fetchHistory(usedMinutes);
              points = j.points || [];
              powerPoints = j.power_points || {};
            }

            const nowLocal = new Date();
            const startLocal = new Date(nowLocal);
            startLocal.setHours(0, 0, 0, 0);
            const minutesSinceMidnight = Math.max(5, Math.ceil((nowLocal - startLocal) / 60000) + 1);

            // For "today" consumption, always use data since 00:00 local time,
            // independent from the currently selected chart range.
            let pointsToday = points;
            let powerToday = powerPoints.mainW || points;
            if (usedMinutes < minutesSinceMidnight) {
              try {
                const jToday = await fetchHistory(minutesSinceMidnight);
                pointsToday = jToday.points || [];
                powerToday = jToday.power_points?.mainW || pointsToday;
              } catch {
                pointsToday = points;
              }
            }

            const isSameLocalDay = (isoTs) => {
              const d = new Date(isoTs);
              return d.getFullYear() === nowLocal.getFullYear()
                && d.getMonth() === nowLocal.getMonth()
                && d.getDate() === nowLocal.getDate();
            };
            const todayPoints = pointsToday
              .filter(p => p && p.t && isSameLocalDay(p.t));
            const todayWh = powerToday
              .filter(p => p && p.t && isSameLocalDay(p.t))
              .map(p => finiteNumber(p.mainWh))
              .filter(v => v !== null);
            const todayCost = todayPoints
              .map(p => finiteNumber(p.mainCost))
              .filter(v => v !== null);
            if (todayWh.length >= 2) {
              const startWh = todayWh[0];
              const endWh = todayWh[todayWh.length - 1];
              const deltaWh = endWh - startWh;
              let costPart = '- €';
              if (todayCost.length >= 2) {
                const deltaCost = todayCost[todayCost.length - 1] - todayCost[0];
                costPart = Number.isFinite(deltaCost) && deltaCost >= 0 ? `${deltaCost.toFixed(2)} €` : '- €';
              }
              const energyPart = Number.isFinite(deltaWh) && deltaWh >= 0 ? `${(deltaWh / 1000).toFixed(3)} kWh` : '- kWh';
              txt('mainKwhTodayValue', `${energyPart} / ${costPart}`);
            } else {
              txt('mainKwhTodayValue', '- kWh / - €');
            }

            const tempChangeTs = getLastMetricChangeTimestamp(points, 'temp');
            const humChangeTs = getLastMetricChangeTimestamp(points, 'hum');
            const vpdChangeTs = getLastMetricChangeTimestamp(points, 'vpd');
            const extTempChangeTs = getLastMetricChangeTimestamp(points, 'extTemp');
            txt('tempLastChange', `${tr('lastChange')} ${formatShellyChangeTime(tempChangeTs)}`);
            txt('humLastChange', `${tr('lastChange')} ${formatShellyChangeTime(humChangeTs)}`);
            txt('vpdLastChange', `${tr('lastChange')} ${formatShellyChangeTime(vpdChangeTs)}`);
            txt('extTempLastChange', `${tr('lastChange')} ${formatShellyChangeTime(extTempChangeTs)}`);

            if (!points.length && !hasPowerHistory()) {
              txt('status', currentLang === 'de' ? 'Keine Verlaufsdaten verfügbar.' : 'No history data available.');
              setHistoryOverlays('');
              buildCharts([], [], [], [], [], [], [], [], [], [], [], [], [], [], [], [], []);
              return;
            }
            const historyWarmup = points.length < 30;
            if (historyWarmup) {
              window.__statusKnown = true;
              txt('status', '');
              const remaining = Math.max(0, 30 - points.length);
              const warmupMsg = currentLang === 'de'
                ? `${tr('historyBuilding')} (${remaining} Messpunkt${remaining === 1 ? '' : 'e'} verbleibend)`
                : `${tr('historyBuilding')} (${remaining} data point${remaining === 1 ? '' : 's'} remaining)`;
              setHistoryOverlays(warmupMsg);
            } else {
              setHistoryOverlays('');
              window.__statusKnown = true;
              const navCapturedAt = currentTentMeta?.capturedAt || null;
              const tentLooksOffline = !getTentOnlineState(navCapturedAt);
              if (tentLooksOffline) {
                txt('status', currentLang === 'de' ? 'Zelt offline oder /api/stats aktuell nicht erreichbar.' : 'Tent offline or /api/stats currently unreachable.');
              } else {
                txt('status', usedMinutes !== minutes ? (currentLang === 'de' ? 'Keine aktuellen Daten im gewählten Zeitraum, zeige letzte verfügbare Daten.' : 'No recent data in selected range, showing last available data.') : '');
              }
            }

            const labels = points.map(p => {
              const d = new Date(p.t);
              return usedMinutes > 1440
                ? d.toLocaleDateString([], { day:'2-digit', month:'2-digit' }) + ' ' + d.toLocaleTimeString([], { hour:'2-digit', minute:'2-digit' })
                : d.toLocaleTimeString([], { hour:'2-digit', minute:'2-digit' });
            });
            const temp = points.map(p => {
              const c = finiteNumber(p.temp);
              if (!Number.isFinite(c)) return null;
              const converted = convertTempFromC(c);
              return Number.isFinite(converted) ? Number(converted.toFixed(1)) : null;
            });
            const hum  = points.map(p => {
              const h = finiteNumber(p.hum);
              return Number.isFinite(h) ? Number(h.toFixed(1)) : null;
            });
            const tempRawSeries = points.map(p => {
              const c = finiteNumber(p.temperature_raw);
              if (!Number.isFinite(c)) return null;
              const converted = convertTempFromC(c);
              return Number.isFinite(converted) ? Number(converted.toFixed(1)) : null;
            });
            const humRawSeries = points.map(p => {
              const h = finiteNumber(p.humidity_raw);
              return Number.isFinite(h) ? Number(h.toFixed(1)) : null;
            });
            const vpd = points.map(vpdHistoryValue);
            const soilOrder = [];
            const soilByPoint = points.map((p) => {
              const mapped = {};
              normaliseSoilSensors(p?.soilSensors).forEach((sensor) => {
                const existing = soilOrder.find((item) => item.id === sensor.id);
                if (!existing && soilOrder.length < 3) {
                  soilOrder.push({ id: sensor.id, name: sensor.name, potIndex: sensor.potIndex });
                } else if (existing) {
                  existing.name = sensor.name;
                  existing.potIndex = sensor.potIndex;
                }
                mapped[sensor.id] = sensor.moisture;
              });
              return mapped;
            });
            const soilSeries = soilOrder.map((sensor) => ({
              id: sensor.id,
              name: sensor.name,
              potIndex: sensor.potIndex,
              potLabel: tr(`pot${Math.max(1, Math.min(3, Number(sensor.potIndex || 1)))}`),
              values: soilByPoint.map((mapped) => {
                const rawValue = mapped[sensor.id];
                if (rawValue === null || rawValue === undefined || rawValue === '') return null;
                const n = Number(rawValue);
                return Number.isFinite(n) ? Number(n.toFixed(1)) : null;
              })
            }));
            const extTemp = points.map(p => {
              const c = Number(p.extTemp);
              if (!Number.isFinite(c)) return null;
              const converted = convertTempFromC(c);
              return Number.isFinite(converted) ? Number(converted.toFixed(1)) : null;
            });
            // Each direct power series has its own measurement timestamps.
            // Older API responses and pre-upgrade records remain supported.
            const rowsForPower = key => powerPoints[key] || points;
            const powerTimestamps = {};
            for (const key of ['mainW','lightW','humidifierW','heatmatW','exhaustW']) {
              const rows = rowsForPower(key);
              powerTimestamps[key] = rows.map(p => p.t);
              if (rows.some(p => shellyHistoryPower(p,key) !== null)) {
                const overlay = document.getElementById('historyOverlay'+key[0].toUpperCase()+key.slice(1));
                if (overlay) { overlay.textContent = ''; overlay.style.display = 'none'; }
              }
            }
            const mainW = rowsForPower('mainW').map(p => shellyHistoryPower(p,'mainW'));
            const lightW = rowsForPower('lightW').map(p => shellyHistoryPower(p,'lightW'));
            const humidifierW = rowsForPower('humidifierW').map(p => shellyHistoryPower(p,'humidifierW'));
            const heatmatW = rowsForPower('heatmatW').map(p => shellyHistoryPower(p,'heatmatW'));
            const heatmatHasHistoryValues = heatmatW.some((value) => finiteNumber(value)!==null);
            setHeatmatHistoryVisible(heatmatHistoryConfigured || heatmatHasHistoryValues);
            const exhaustW = rowsForPower('exhaustW').map(p => shellyHistoryPower(p,'exhaustW'));
            const exhaustHasHistoryValues = exhaustW.some((value) => finiteNumber(value)!==null);
            setExhaustHistoryVisible(exhaustHistoryConfigured || exhaustHasHistoryValues);
            const alphaTemp = points.map(p => {
              const a = Number(p.effectiveAlfaTempC);
              return Number.isFinite(a) ? Number(a.toFixed(3)) : null;
            });
            const alphaHum = points.map(p => {
              const a = Number(p.effectiveAlfaHumPct);
              return Number.isFinite(a) ? Number(a.toFixed(3)) : null;
            });
            const heapFreeSeries = points.map(p => {
              const n = Number(p.sysFreeHeap);
              return Number.isFinite(n) ? Math.round(n) : null;
            });
            const heapMinSeries = points.map(p => {
              const n = Number(p.sysMinFreeHeap);
              return Number.isFinite(n) ? Math.round(n) : null;
            });
            const heapLargestSeries = points.map(p => {
              const n = Number(p.sysLargestFreeHeapBlock);
              return Number.isFinite(n) ? Math.round(n) : null;
            });
            const heapSizeSeries = points.map(p => {
              const n = Number(p.sysHeapSize);
              return Number.isFinite(n) ? Math.round(n) : null;
            });
            buildCharts(labels, temp, hum, vpd, extTemp, mainW, lightW, humidifierW, heatmatW, exhaustW, alphaTemp, alphaHum, tempRawSeries, humRawSeries, heapFreeSeries, heapMinSeries, heapLargestSeries, heapSizeSeries, soilSeries, powerTimestamps);
          }

          async function loadTentNav(){
            const nav = document.getElementById('tentNav');
            if (!nav) return;

            try {
              const res = await fetch('/tents', { cache: 'no-store' });
              const tents = await res.json();
              if (!Array.isArray(tents) || tents.length === 0) {
                nav.innerHTML = `<div class="small">${tr('tents')}: -</div>`;
                return;
              }

              const hasCurrent = tents.some(t => Number(t.id) === Number(currentTentId));
              if (!hasCurrent) currentTentId = Number(tents[0].id);
              localStorage.setItem('gt_tent_id', String(currentTentId));

              // Enrich nav labels with box name and last successful capture from /latest payload.
              const enriched = await Promise.all(tents.map(async (t) => {
                try {
                  const lr = await fetch(`/tents/${t.id}/latest`, { cache: 'no-store' });
                  if (!lr.ok) return { ...t, navName: t.name, capturedAt: null };
                  const lj = await lr.json();
                  const boxName = (lj?.latest?.['settings.ui.boxName'] || '').toString().trim();
                  return { ...t, navName: boxName || t.name, capturedAt: lj?.captured_at || null };
                } catch {
                  return { ...t, navName: t.name, capturedAt: null };
                }
              }));

              const nextNavHtml = enriched.map(t => {
                const active = Number(t.id) === Number(currentTentId);
                const online = getTentOnlineState(t.capturedAt);
                const statusLabel = online ? tr('online') : tr('offline');
                const statusClass = online ? 'online' : 'offline';
                return `<a class="navlink ${active ? 'active' : ''}" href="/app?page=dashboard&tent=${t.id}">${escHtml(t.navName)} <span class="status-pill ${statusClass}" title="${escHtml(statusLabel)}" aria-label="${escHtml(statusLabel)}"><span class="status-dot"></span></span></a>`;
              }).join('');
              if (nav.innerHTML !== nextNavHtml) nav.innerHTML = nextNavHtml;

              const active = enriched.find(t => Number(t.id) === Number(currentTentId));
              if (active) {
                currentTentMeta = active;
                currentEspOnline = getTentOnlineState(active.capturedAt);
                renderTentHeader();
                syncGrowProfileAction();
                syncHmacBadge();
              }
            } catch (e) {
              // ignore nav errors in UI and keep previous state
            }
          }

          let vpdAutoBadgeRequest = 0;
          async function loadVpdAutoBadge(){
            const badge = document.getElementById('vpdAutoBadge');
            if(!badge) return;
            const requestedTentId = Number(currentTentId);
            const requestId = ++vpdAutoBadgeRequest;
            badge.hidden = true;
            badge.removeAttribute('data-state');
            badge.removeAttribute('title');
            badge.removeAttribute('aria-label');
            if(!Number.isInteger(requestedTentId) || requestedTentId <= 0) return;
            try {
              const response = await fetch(`/tents/${requestedTentId}/vpd-auto/status`,{cache:'no-store'});
              if(!response.ok) return;
              const state = await response.json();
              if(requestId !== vpdAutoBadgeRequest || requestedTentId !== Number(currentTentId)) return;
              if(state.tentId !== requestedTentId || state.enabled !== true) return;
              const failed = state.lastSyncFailed === true;
              badge.dataset.state = failed ? 'failed' : 'active';
              badge.title = currentLang === 'de'
                ? (failed ? 'Letzter VPD-Abgleich fehlgeschlagen' : 'VPD-Automatik aktiv')
                : (failed ? 'Last VPD sync failed' : 'VPD automation enabled');
              badge.setAttribute('aria-label',badge.title);
              badge.hidden = false;
            } catch {
              // If the status cannot be verified, do not show a misleading badge.
            }
          }

          async function refresh(){
            try {
              await loadTentNav();
              await loadVpdAutoBadge();
              await loadLatest();
              await loadHistory();
            } catch(e){
              txt('status', `${tr('loadFailed')}: ` + (e?.message || e));
            }
          }

          const langEl = document.getElementById('langSelect');
          if (langEl) {
            langEl.value = currentLang;
            langEl.addEventListener('change', async (ev) => {
              currentLang = ev.target.value === 'de' ? 'de' : 'en';
              localStorage.setItem('gt_lang', currentLang);
              applyI18n();
              await refresh();
            });
          }

          const unitEl = document.getElementById('tempUnitSelect');
          if (unitEl) {
            unitEl.value = (currentTempUnit === 'F') ? 'F' : 'C';
            unitEl.addEventListener('change', async (ev) => {
              currentTempUnit = ev.target.value === 'F' ? 'F' : 'C';
              localStorage.setItem('gt_temp_unit', currentTempUnit);
              await refresh();
            });
          }

          const rangeLiveEl = document.getElementById('rangeSelectLive');
          const rangeHintLiveEl = document.getElementById('rangeHintLive');
          const setRangeHint = (msg = '') => {
            if (!rangeHintLiveEl) return;
            rangeHintLiveEl.textContent = msg;
            if (msg) rangeHintLiveEl.classList.add('range-hint-error');
            else rangeHintLiveEl.classList.remove('range-hint-error');
          };
          if (rangeLiveEl) {
            // Always start dashboard history on 24h at page load.
            let activeRange = '60';
            localStorage.setItem('gt_range_minutes', activeRange);
            rangeLiveEl.value = activeRange;
            rangeLiveEl.addEventListener('change', async (ev) => {
              const nextRange = ['60','720','1440','2880'].includes(ev.target.value) ? ev.target.value : '1440';
              try {
                const r = await fetch(`/tents/${currentTentId}/history?minutes=${encodeURIComponent(nextRange)}&filter_spikes=1`, { cache:'no-store' });
                const j = await r.json().catch(() => ({}));
                const pts = Array.isArray(j?.points) ? j.points : [];
                if (!pts.length) {
                  setRangeHint(currentLang === 'de'
                    ? 'Keine Daten im gewählten Zeitraum verfügbar.'
                    : 'No data available in selected range.');
                  rangeLiveEl.value = activeRange;
                  return;
                }
              } catch {
                setRangeHint(currentLang === 'de'
                  ? 'Zeitraumwechsel fehlgeschlagen.'
                  : 'Range switch failed.');
                rangeLiveEl.value = activeRange;
                return;
              }
              setRangeHint('');
              activeRange = nextRange;
              localStorage.setItem('gt_range_minutes', nextRange);
              await loadHistory();
            });
          }

          const viewModeBtnEl = document.getElementById('viewModeBtn');
          if (viewModeBtnEl) {
            viewModeBtnEl.addEventListener('click', async () => {
              if (!isGuestMode) return;
              viewMode = (viewMode === 'mobile') ? 'desktop' : 'mobile';
              localStorage.setItem('gt_view_mode', viewMode);
              try {
                await fetch('/ui/preferences', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ view_mode: viewMode })
                });
              } catch {}
              applyViewMode();
            });
          }

          const growProfileBtnEl = document.getElementById('openGrowProfileBtn');
          if (growProfileBtnEl) {
            growProfileBtnEl.addEventListener('click', openGrowProfilePage);
          }
          document.getElementById('editTemperatureTargetBtn')?.addEventListener('click',()=>openGrowProfileEditor('temperature'));
          document.getElementById('editVpdTargetBtn')?.addEventListener('click',()=>openGrowProfileEditor('vpd'));
          // Diagnostic export: attachment download, no extra ESP polling.
          document.getElementById('heapExportBtn')?.addEventListener('click', () => {
            if (isGuestMode || currentUserRole !== 'admin' || !currentTentId) return;
            window.location.href = `/tents/${encodeURIComponent(String(currentTentId))}/heap/export.csv`;
          });

          window.GrowTentVpdTable?.mount({getContext:()=>({tent:currentTentId,language:currentLang,unit:currentTempUnit,lightSchedule:lightScheduleCache.tentId===currentTentId?lightScheduleCache.data:null})});

          // Compact analysis export; only reads existing backend history.
          let analysisExportTent = null;
          function analysisExportLabels(){
            const de=currentLang==='de';
            document.getElementById('analysisExportTitle').textContent=de?'Analyseexport (ZIP)':'Analysis export (ZIP)';
            document.getElementById('analysisExportRangeLabel').textContent=de?'Zeitraum':'Period';
            document.getElementById('analysisExportHint').textContent=de?
              'Für die KI-Auswertung: JSON + aktuelles Kamerabild als Original und als HDR-Tonwertvariante (falls erreichbar). Ohne Kamera: JSON und Hinweismeldung.':
              'For AI analysis: JSON + current camera image, original and HDR-style tone-mapped (if available). Without camera: JSON and a note.';
            document.getElementById('analysisExportCancel').textContent=de?'Abbrechen':'Cancel';
            document.getElementById('analysisExportDownload').textContent=de?'Herunterladen':'Download';
          }
          function openAnalysisExport(){
            if(!currentTentId)return;
            analysisExportTent=currentTentId;
            document.getElementById('analysisExportRange').value='24h';
            document.getElementById('analysisExportStatus').textContent='';
            analysisExportLabels();
            document.getElementById('analysisExportDialog').showModal();
          }
          async function downloadAnalysisExport(event){
            event.preventDefault();
            const button=document.getElementById('analysisExportDownload');
            if(button.disabled || !analysisExportTent)return;
            const tent=analysisExportTent,range=document.getElementById('analysisExportRange').value;
            button.disabled=true;
            document.getElementById('analysisExportStatus').textContent=currentLang==='de'?'Datei wird erstellt …':'Creating file …';
            try {
              const response=await fetch(`/api/export/analysis.zip?tent_id=${encodeURIComponent(tent)}&range=${encodeURIComponent(range)}`,{cache:'no-store'});
              if(response.status===413){
                document.getElementById('analysisExportStatus').textContent=currentLang==='de'?'Datei zu groß. Bitte einen kürzeren Zeitraum auswählen.':'File too large. Please select a shorter period.';
                return;
              }
              if(!response.ok)throw new Error(`HTTP ${response.status}`);
              const blob=await response.blob(),url=URL.createObjectURL(blob),anchor=document.createElement('a');
              const filename=(response.headers.get('Content-Disposition')||'').match(/filename="([a-zA-Z0-9_.-]+)"/);
              anchor.href=url;anchor.download=filename?filename[1]:`growtent-${tent}_${range}.zip`;
              document.body.appendChild(anchor);anchor.click();anchor.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
              document.getElementById('analysisExportDialog').close();
            } catch {
              document.getElementById('analysisExportStatus').textContent=currentLang==='de'?'Export fehlgeschlagen. Bitte erneut versuchen.':'Export failed. Please try again.';
            } finally {button.disabled=false;}
          }
          document.getElementById('exportCsvBtn')?.addEventListener('click',openAnalysisExport);
          document.getElementById('analysisExportRange')?.addEventListener('change',analysisExportLabels);
          document.getElementById('analysisExportCancel')?.addEventListener('click',()=>document.getElementById('analysisExportDialog').close());
          document.getElementById('analysisExportForm')?.addEventListener('submit',downloadAnalysisExport);

          function applyGuestModeUi(){
            document.body.classList.remove('role-pending', 'role-guest', 'role-admin');
            if (isGuestMode) {
              document.body.classList.add('role-guest');
            } else {
              document.body.classList.add('role-admin');
            }
            document.querySelectorAll('button').forEach(btn => {
              const id = btn.id || '';
              const keep = (id === 'viewModeBtn' || id === 'mobileNavToggle' || id === 'openVpdTableBtn' || id === 'closeVpdTableBtn' || id === 'closeStrainPopover' || btn.classList.contains('pot-strain-link'));
              btn.disabled = isGuestMode && !keep;
            });
            syncGrowProfileAction();
            syncHmacBadge();
          }

          const mobileNavBtnEl = document.getElementById('mobileNavToggle');
          if (mobileNavBtnEl) {
            mobileNavBtnEl.addEventListener('click', () => {
              mobileNavExpanded = !mobileNavExpanded;
              syncMobileNavUi();
            });
          }
          window.addEventListener('resize', () => {
            if (!window.matchMedia('(max-width: 1024px)').matches && viewMode !== 'mobile') {
              mobileNavExpanded = false;
            }
            syncMobileNavUi();
          });

          (async () => {
            try {
              const r = await fetch('/auth/whoami', { cache:'no-store' });
              const j = await r.json().catch(() => ({}));
              currentUserRole = String(j?.role || 'none');
              isGuestMode = (currentUserRole === 'guest');
              if (isGuestMode) {
                try {
                  const pr = await fetch('/ui/preferences', { cache:'no-store' });
                  const pj = await pr.json().catch(() => ({}));
                  const vm = (pj?.view_mode === 'mobile' || pj?.view_mode === 'desktop') ? pj.view_mode : null;
                  if (vm) {
                    viewMode = vm;
                    localStorage.setItem('gt_view_mode', vm);
                  }
                } catch {}
              } else {
                viewMode = 'auto';
                localStorage.removeItem('gt_view_mode');
              }
            } catch {
              currentUserRole = 'none';
              isGuestMode = false;
            }
            applyGuestModeUi();
            applyThemeFromStorage();
            applyI18n();
            await refresh();
            setInterval(async () => { await refresh(); applyGuestModeUi(); }, 30000);
          })();
        </script>
      </body>
    </html>
    """.replace("__TEMPERATURE_TARGET_ACTION__", temperature_target_action).replace("__VPD_TARGET_ACTION__", vpd_target_action).replace("__GROW_PROFILE_ACTION__", grow_profile_action).replace("__GROW_PROFILE_MODAL__", grow_profile_modal).replace("__HEAP_EXPORT_ACTION__", heap_export_action).replace("__FAVICON_LINKS__", FAVICON_LINKS)
