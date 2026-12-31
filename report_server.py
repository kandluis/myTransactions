"""Flask service for generating and serving token-protected spend reports."""

from __future__ import annotations

import csv
import gc
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock, RLock, Thread
from typing import Any, Optional
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import pandas as pd
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_from_directory,
    session,
)

import config
import fly_machine
import plaid_source
import remote
import report_publisher
import scraper  # noqa: F401 - retained for test monkeypatching compatibility

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Make module INFO logs visible under Gunicorn and local runs."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        )
        root_logger.addHandler(handler)

    logging.getLogger("gunicorn.error").setLevel(logging.INFO)
    logging.getLogger("gunicorn.access").setLevel(logging.INFO)


_configure_logging()


def _resolve_session_secret() -> str:
    configured = os.getenv("FLASK_SESSION_SECRET", "").strip()
    if configured:
        return configured
    logger.warning(
        "FLASK_SESSION_SECRET is not set; using an ephemeral per-process secret"
    )
    return secrets.token_hex(32)


def _should_use_secure_cookies(*, request_is_secure: bool = False) -> bool:
    if request_is_secure or os.getenv("FLY_APP_NAME"):
        return True
    base_url = os.getenv("REPORT_BASE_URL", "").strip().lower()
    if base_url.startswith("https://"):
        return True
    if base_url.startswith(("http://localhost", "http://127.0.0.1")):
        return False
    if app.testing or app.debug:
        return False
    return True


app = Flask(__name__)
app.secret_key = _resolve_session_secret()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = _should_use_secure_cookies()

_job_state_lock = Lock()
_plaid_approval_lock = Lock()
_plaid_state_lock = RLock()
_launch_nonce_lock = Lock()
_outlier_csv_cache_lock = Lock()

_SCRAPE_FRESHNESS_WINDOW = timedelta(
    seconds=int(os.getenv("SCRAPE_FRESHNESS_SECONDS", "900"))
)
_SCRAPE_JOB_STALE_AFTER = timedelta(
    seconds=int(os.getenv("SCRAPE_JOB_STALE_SECONDS", "900"))
)
_SCRAPE_WORKER_START_GRACE = timedelta(
    seconds=int(os.getenv("SCRAPE_WORKER_START_GRACE_SECONDS", "30"))
)
_SCRAPE_STATUS_CACHE_TTL_SECONDS = 2.0
_LAUNCH_NONCE_TTL_SECONDS = 60.0
_MERGING_STALE_AFTER = timedelta(minutes=5)
_GENERATE_STATUS_FILENAME = ".generate_job_status.json"
_ALIVE_MACHINE_STATES: frozenset[str] = frozenset({"starting", "started", "stopping"})
_STATIC_LAUNCH_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/plaid/connect",
        "/plaid/connections",
        "/plaid/review",
        "/reports/spend_profile.html",
        "/reports/outliers.csv",
    }
)
_DYNAMIC_LAUNCH_PATH_RE = re.compile(r"^/plaid/(review|reauth)/[A-Za-z0-9._-]+$")


@dataclass
class GenerateJob:
    job_id: str
    state: str
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    report_url: str = ""
    outlier_url: str = ""
    error: str = ""
    source: str = "sheets"

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["active"] = self.state in {"queued", "running"}
        return payload


@dataclass
class ScrapeJob:
    job_id: str
    state: str
    created_at: str
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    last_successful_at: str = ""
    skip_reason: str = ""
    error: str = ""
    error_code: str = ""
    source: str = "plaid"
    freshness_window_seconds: int = int(_SCRAPE_FRESHNESS_WINDOW.total_seconds())

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["active"] = self.state in {"queued", "running"}
        return payload


_current_job: Optional[GenerateJob] = None
_last_terminal_job: Optional[GenerateJob] = None
_current_scrape_job: Optional[ScrapeJob] = None
_last_terminal_scrape_job: Optional[ScrapeJob] = None
_scrape_status_cache_ts: float = 0.0
_scrape_status_cache_job: Optional[ScrapeJob] = None
_launch_nonces: dict[str, tuple[str, float]] = {}
_outlier_csv_cache_key: Optional[tuple[str, int, int]] = None
_outlier_csv_cache_rows: tuple[dict[str, str], ...] = ()

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<rect width="32" height="32" rx="7" fill="#1d5b49"/>'
    '<path d="M8 21.5V10.5h3.2l4.8 6.4 4.8-6.4H24v11h-2.8v-6.7l-4.5 5.9h-1.4'
    'l-4.5-5.9v6.7H8z" fill="#fffefb"/>'
    "</svg>"
)
_FAVICON_DATA_URI = f"data:image/svg+xml,{quote(_FAVICON_SVG, safe='')}"
_FAVICON_TAG = f'<link rel="icon" type="image/svg+xml" href="{_FAVICON_DATA_URI}">'


def _format_currency(amount: object) -> str:
    try:
        value = float(str(amount))
    except (TypeError, ValueError):
        return "$0.00"
    if value < 0:
        return f"-${abs(value):,.2f}"
    return f"${value:,.2f}"


def _format_human_time(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    month = dt.strftime("%b")
    hour = dt.hour % 12 or 12
    ampm = "AM" if dt.hour < 12 else "PM"
    return f"{month} {dt.day}, {dt.year} {hour}:{dt.minute:02d} {ampm} UTC"


app.jinja_env.filters["currency"] = _format_currency
app.jinja_env.filters["human_time"] = _format_human_time


@app.before_request
def _configure_request_cookie_security() -> None:
    is_https = (
        request.is_secure
        or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    )
    app.config["SESSION_COOKIE_SECURE"] = _should_use_secure_cookies(
        request_is_secure=is_https
    )


@app.after_request
def _apply_security_headers(response: Response) -> Response:
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers["Cache-Control"] = "no-store"
    return response


def _report_token() -> str:
    return os.getenv("REPORT_TOKEN", "")


def _configured_base_url() -> str:
    return os.getenv("REPORT_BASE_URL", "")


def _report_dir() -> Path:
    return Path(
        os.getenv("REPORT_OUTPUT_DIR", str(report_publisher.DEFAULT_REPORT_DIR))
    )


def _request_token() -> Optional[str]:
    header_token = request.headers.get("X-Report-Token")
    return request.args.get("token") or header_token


def is_authorized_token(token: Optional[str]) -> bool:
    """Return whether token matches REPORT_TOKEN."""
    expected = _report_token()
    if not expected or token is None:
        return False
    return hmac.compare_digest(token, expected)


def _ensure_csrf_token() -> str:
    token = str(session.get("csrf_token") or "")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


def _is_authenticated(*, allow_link_session: bool = False) -> bool:
    if is_authorized_token(_request_token()):
        return True
    if session.get("auth_verified"):
        return True
    return bool(allow_link_session and session.get("plaid_link_authorized"))


def _validate_csrf_if_cookie_auth() -> bool:
    """Require CSRF token on state-changing POSTs when cookie-authenticated."""
    if is_authorized_token(_request_token()):
        return True
    expected = str(session.get("csrf_token") or "")
    if not expected:
        return False
    supplied = request.headers.get("X-CSRF-Token")
    if not supplied:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            supplied = str(body.get("csrf_token") or "")
    if not supplied:
        supplied = str(request.form.get("csrf_token") or "")
    return bool(supplied and hmac.compare_digest(supplied, expected))


def _is_html_request() -> bool:
    accept = request.headers.get("Accept", "")
    return "text/html" in accept


def _clean_url_without_token() -> str:
    remaining = [
        (key, value) for key, value in request.args.items(multi=True) if key != "token"
    ]
    query = urlencode(remaining)
    return f"{request.path}?{query}" if query else request.path


def _maybe_establish_browser_session() -> Optional[Response]:
    """Promote valid ?token= GETs into a secure cookie and redirect browsers."""
    query_token = request.args.get("token")
    if query_token and is_authorized_token(query_token):
        session["auth_verified"] = True
        _ensure_csrf_token()
        if _is_html_request():
            target = _clean_url_without_token()
            return redirect(target, code=302)  # type: ignore[return-value]
    elif session.get("auth_verified") or session.get("plaid_link_authorized"):
        _ensure_csrf_token()
    return None


def _sanitize_next_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "/"
    parsed = urlsplit(raw.strip())
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return "/"
    if parsed.path.startswith("//"):
        return "/"
    path = parsed.path
    if path not in _STATIC_LAUNCH_PATHS and not _DYNAMIC_LAUNCH_PATH_RE.match(path):
        return "/"
    safe_query = [
        (key, value)
        for key, value in _parse_query_pairs(parsed.query)
        if key != "token"
    ]
    return urlunsplit(("", "", path, urlencode(safe_query), ""))


def _parse_query_pairs(query: str) -> list[tuple[str, str]]:
    if not query:
        return []
    pairs: list[tuple[str, str]] = []
    for part in query.split("&"):
        if "=" in part:
            key, value = part.split("=", 1)
            pairs.append((key, value))
    return pairs


def _prune_launch_nonces(now: float) -> None:
    expired = [key for key, (_, exp) in _launch_nonces.items() if exp <= now]
    for key in expired:
        _launch_nonces.pop(key, None)


def _forbidden(message: str = "forbidden") -> tuple[Response, int]:
    return jsonify({"error": message}), 403


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_job_id() -> str:
    return uuid4().hex


def _generate_status_path() -> Path:
    return _report_dir() / _GENERATE_STATUS_FILENAME


def _save_persisted_generate_job(job: GenerateJob) -> None:
    path = _generate_status_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(asdict(job), handle)
            os.replace(tmp_name, path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
    except OSError as exc:
        logger.warning("Could not persist generate job status: %s", exc)


def _generate_job_from_dict(value: object) -> Optional[GenerateJob]:
    if not isinstance(value, dict):
        return None
    if not {"job_id", "state", "created_at"}.issubset(value):
        return None
    return GenerateJob(
        job_id=str(value["job_id"]),
        state=str(value["state"]),
        created_at=str(value["created_at"]),
        started_at=str(value.get("started_at") or "") or None,
        finished_at=str(value.get("finished_at") or "") or None,
        report_url=str(value.get("report_url") or ""),
        outlier_url=str(value.get("outlier_url") or ""),
        error=str(value.get("error") or ""),
        source=str(value.get("source") or "sheets"),
    )


def _load_persisted_generate_job() -> Optional[GenerateJob]:
    path = _generate_status_path()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    job = _generate_job_from_dict(raw)
    if job is not None and job.state in {"queued", "running"}:
        job.state = "failed"
        job.finished_at = _utc_now()
        job.error = (
            "Report generation was interrupted by a server restart. Please retry."
        )
        _save_persisted_generate_job(job)
    return job


def _set_current_job(job: GenerateJob) -> None:
    global _current_job
    _current_job = job
    _save_persisted_generate_job(job)


def _set_current_scrape_job(job: ScrapeJob) -> None:
    global _current_scrape_job
    _current_scrape_job = job


def _mark_terminal(job: GenerateJob) -> None:
    global _current_job, _last_terminal_job
    with _job_state_lock:
        job.finished_at = _utc_now()
        _current_job = None
        _last_terminal_job = job
        _save_persisted_generate_job(job)


def _invalidate_scrape_status_cache() -> None:
    global _scrape_status_cache_ts, _scrape_status_cache_job
    with _job_state_lock:
        _scrape_status_cache_ts = 0.0
        _scrape_status_cache_job = None


def _mark_scrape_terminal(job: ScrapeJob) -> None:
    global _current_scrape_job, _last_terminal_scrape_job
    with _job_state_lock:
        job.finished_at = _utc_now()
        _current_scrape_job = None
        _last_terminal_scrape_job = job
    _invalidate_scrape_status_cache()


def _get_current_job(job_id: str) -> Optional[GenerateJob]:
    with _job_state_lock:
        if _current_job is not None and _current_job.job_id == job_id:
            return _current_job
        return None


def _get_job_snapshot() -> Optional[GenerateJob]:
    with _job_state_lock:
        if _current_job is not None:
            return _current_job
        if _last_terminal_job is not None:
            return _last_terminal_job
    return _load_persisted_generate_job()


def _get_scrape_job_snapshot() -> Optional[ScrapeJob]:
    with _job_state_lock:
        return _current_scrape_job or _last_terminal_scrape_job


def _scrape_job_from_state(value: object) -> Optional[ScrapeJob]:
    """Deserialize the non-secret, Sheet-backed manual-scrape job metadata."""
    if not isinstance(value, dict):
        return None
    required = {"job_id", "state", "created_at"}
    if not required.issubset(value):
        return None
    return ScrapeJob(
        job_id=str(value["job_id"]),
        state=str(value["state"]),
        created_at=str(value["created_at"]),
        started_at=str(value.get("started_at") or "") or None,
        finished_at=str(value.get("finished_at") or "") or None,
        last_successful_at=str(value.get("last_successful_at") or ""),
        error=str(value.get("error") or ""),
        error_code=str(value.get("error_code") or ""),
        skip_reason=str(value.get("skip_reason") or ""),
        source=str(value.get("source") or "plaid"),
    )


def _load_durable_scrape_job() -> Optional[ScrapeJob]:
    global _scrape_status_cache_ts, _scrape_status_cache_job
    now = time.monotonic()
    with _job_state_lock:
        if (
            _scrape_status_cache_ts > 0
            and now - _scrape_status_cache_ts < _SCRAPE_STATUS_CACHE_TTL_SECONDS
        ):
            return _scrape_status_cache_job
    state = plaid_source.SheetStateStore(_open_plaid_sheet()).load()
    job = _scrape_job_from_state(state.get("scrape_job"))
    with _job_state_lock:
        _scrape_status_cache_ts = time.monotonic()
        _scrape_status_cache_job = job
    return job


def _save_durable_scrape_job(job: ScrapeJob) -> None:
    global _scrape_status_cache_ts, _scrape_status_cache_job
    with _plaid_state_lock:
        sheet = _open_plaid_sheet()
        store = plaid_source.SheetStateStore(sheet)
        state = store.load()
        state["scrape_job"] = asdict(job)
        store.save(state)
    with _job_state_lock:
        _scrape_status_cache_ts = time.monotonic()
        _scrape_status_cache_job = job


def _terminalize_stale_scrape_job(job: ScrapeJob) -> None:
    """Make an interrupted worker visible and allow a later retry."""
    if job.state not in {"queued", "running"}:
        return
    started_or_created = job.started_at or job.created_at
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(started_or_created)
    except (TypeError, ValueError):
        age = _SCRAPE_JOB_STALE_AFTER
    worker_stopped = False
    if age > _SCRAPE_WORKER_START_GRACE:
        try:
            machine_state = fly_machine.scraper_machine_state()
            worker_stopped = machine_state not in _ALIVE_MACHINE_STATES
        except fly_machine.FlyMachineError as exc:
            logger.warning(
                "Could not verify scraper machine state for job_id=%s: %s",
                job.job_id,
                exc,
            )
    if age <= _SCRAPE_JOB_STALE_AFTER and not worker_stopped:
        return
    job.state = "failed"
    job.finished_at = _utc_now()
    job.error_code = "worker_interrupted"
    job.error = "The scraper worker stopped before it finished. Safe retry allowed."
    _save_durable_scrape_job(job)


def _load_last_scrape_at_from_sheet(sheet: Any) -> Optional[datetime]:
    try:
        settings_ws = sheet.worksheet_by_title(title=config.GLOBAL.SETTINGS_SHEET_TITLE)
        return remote.read_last_scrape_at(settings_ws)
    except Exception as exc:  # pragma: no cover - best effort freshness hint
        logger.info("Could not read last scrape timestamp: %s", exc)
        return None


def _load_last_scrape_at() -> Optional[datetime]:
    try:
        sheet = report_publisher.open_configured_spreadsheet()
    except Exception as exc:  # pragma: no cover - best effort freshness hint
        logger.info("Could not read last scrape timestamp: %s", exc)
        return None
    return _load_last_scrape_at_from_sheet(sheet)


def _scrape_is_fresh(last_scrape_at: Optional[datetime]) -> bool:
    if last_scrape_at is None:
        return False
    return datetime.now(timezone.utc) - last_scrape_at <= _SCRAPE_FRESHNESS_WINDOW


def _scrape_age_seconds(last_scrape_at: Optional[datetime]) -> Optional[int]:
    if last_scrape_at is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - last_scrape_at).total_seconds()))


def _run_generate_job(job_id: str) -> None:
    job = _get_current_job(job_id)
    if job is None:
        return

    try:
        with _job_state_lock:
            job.state = "running"
            job.started_at = _utc_now()
            _save_persisted_generate_job(job)
        result = report_publisher.publish_spend_report(
            source="sheets",
            output_dir=_report_dir(),
            base_url=_configured_base_url(),
            token=_report_token(),
            update_sheet=True,
            job_id=job.job_id,
        )
        with _job_state_lock:
            if _current_job is not None and _current_job.job_id == job_id:
                _current_job.report_url = result.report_url
                _current_job.outlier_url = result.outlier_url
                _current_job.error = result.error
                _current_job.state = (
                    "succeeded" if result.status == "success" else "failed"
                )
    except Exception as exc:  # pragma: no cover - defensive guard
        with _job_state_lock:
            if _current_job is not None and _current_job.job_id == job_id:
                _current_job.state = "failed"
                _current_job.error = str(exc)
    finally:
        _mark_terminal(job)
        gc.collect()


def _status_payload() -> dict[str, object]:
    job = _get_job_snapshot()
    if job is None:
        return {"state": "idle", "active": False}
    return job.to_dict()


def _job_timestamp(job: ScrapeJob) -> str:
    return job.finished_at or job.started_at or job.created_at


def _select_latest_scrape_job(
    durable: Optional[ScrapeJob], in_memory: Optional[ScrapeJob]
) -> Optional[ScrapeJob]:
    if durable is not None and durable.state in {"queued", "running"}:
        return durable
    if in_memory is not None and in_memory.state == "skipped":
        if durable is None or _job_timestamp(in_memory) >= _job_timestamp(durable):
            return in_memory
    return durable or in_memory


def _scrape_status_payload() -> dict[str, object]:
    try:
        durable = _load_durable_scrape_job()
        if durable is not None:
            _terminalize_stale_scrape_job(durable)
    except plaid_source.PlaidError:
        durable = None
    chosen = _select_latest_scrape_job(durable, _get_scrape_job_snapshot())
    if chosen is None:
        return {"state": "idle", "active": False}
    return chosen.to_dict()


@app.get("/health")
def health() -> Response:
    return jsonify({"status": "ok"})


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(_FAVICON_SVG, mimetype="image/svg+xml")


@app.post("/auth/launch")
def auth_launch() -> Response | tuple[Response, int]:
    """Exchange header token for a short-lived single-use browser launch URL."""
    header_token = request.headers.get("X-Report-Token")
    if not is_authorized_token(header_token):
        return _forbidden()
    body = request.get_json(silent=True) or {}
    raw_next = body.get("next", "/") if isinstance(body, dict) else "/"
    next_path = _sanitize_next_path(raw_next)
    nonce = secrets.token_urlsafe(32)
    now = time.monotonic()
    with _launch_nonce_lock:
        _prune_launch_nonces(now)
        _launch_nonces[nonce] = (next_path, now + _LAUNCH_NONCE_TTL_SECONDS)
    base_url = (_configured_base_url() or request.url_root).rstrip("/")
    path = f"/auth/exchange?launch={nonce}"
    return jsonify(
        {
            "url": f"{base_url}{path}",
            "path": path,
            "next": next_path,
            "expires_in": int(_LAUNCH_NONCE_TTL_SECONDS),
        }
    )


@app.get("/auth/exchange")
def auth_exchange() -> Response | tuple[Response, int]:
    """Consume a single-use launch nonce, set a secure cookie, and redirect."""
    nonce = request.args.get("launch", "").strip()
    now = time.monotonic()
    entry: Optional[tuple[str, float]] = None
    with _launch_nonce_lock:
        _prune_launch_nonces(now)
        entry = _launch_nonces.pop(nonce, None) if nonce else None
    if entry is None or entry[1] <= now:
        if _is_html_request():
            return (
                Response(
                    _render_notice_page(
                        "Launch link expired",
                        "This one-time launch link is invalid or has expired. "
                        "Return to Google Sheets and try again.",
                    ),
                    status=403,
                ),
                403,
            )
        return _forbidden("invalid or expired launch link")
    session["auth_verified"] = True
    _ensure_csrf_token()
    return redirect(entry[0], code=302)  # type: ignore[return-value]


def _accepts_gzip() -> bool:
    raw = request.headers.get("Accept-Encoding", "")
    for part in raw.split(","):
        encoding, _, params = part.strip().lower().partition(";")
        if encoding.strip() != "gzip":
            continue
        if not params:
            return True
        q_match = re.search(r"q\s*=\s*([0-9.]+)", params)
        if q_match is None or float(q_match.group(1)) > 0:
            return True
    return False


def _should_serve_gzip_report(report_dir: Path, filename: str) -> bool:
    if filename != report_publisher.SPEND_REPORT_FILENAME or not _accepts_gzip():
        return False
    gz_path = report_dir / report_publisher.SPEND_REPORT_GZ_FILENAME
    if not gz_path.exists():
        return False
    html_path = report_dir / filename
    if html_path.exists() and gz_path.stat().st_mtime_ns < html_path.stat().st_mtime_ns:
        return False
    return True


@app.get("/reports/<path:filename>")
def serve_report(filename: str) -> Response | tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None and filename == report_publisher.SPEND_REPORT_FILENAME:
        return redirected
    if filename not in {
        report_publisher.SPEND_REPORT_FILENAME,
        report_publisher.OUTLIER_REPORT_FILENAME,
    }:
        return jsonify({"error": "not found"}), 404
    report_dir = _report_dir()
    if _should_serve_gzip_report(report_dir, filename):
        response = send_from_directory(
            report_dir,
            report_publisher.SPEND_REPORT_GZ_FILENAME,
            mimetype="text/html",
        )
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Cache-Control"] = "no-store"
        response.vary.add("Accept-Encoding")
        return response
    response = send_from_directory(report_dir, filename)
    response.headers["Cache-Control"] = "no-store"
    if filename == report_publisher.SPEND_REPORT_FILENAME:
        response.vary.add("Accept-Encoding")
    return response


@app.post("/generate")
def generate() -> tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")

    with _job_state_lock:
        if _current_job is not None and _current_job.state in {
            "queued",
            "running",
        }:
            payload = _current_job.to_dict()
            payload["error"] = "generation already running"
            return jsonify(payload), 409

        job = GenerateJob(
            job_id=_new_job_id(),
            state="queued",
            created_at=_utc_now(),
            source="sheets",
        )
        _set_current_job(job)
        worker = Thread(target=_run_generate_job, args=(job.job_id,), daemon=True)
        worker.start()
        payload = job.to_dict()
        payload["status_url"] = "/generate/status"
        return jsonify(payload), 202


@app.get("/generate/status")
def generate_status() -> Response | tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    return jsonify(_status_payload())


def _dispatch_scrape_job(
    last_scrape_at: Optional[datetime],
) -> tuple[Response, int]:
    source = "plaid" if plaid_source.is_configured() else "empower"
    if _scrape_is_fresh(last_scrape_at):
        job = ScrapeJob(
            job_id=_new_job_id(),
            state="skipped",
            created_at=_utc_now(),
            finished_at=_utc_now(),
            last_successful_at=last_scrape_at.isoformat() if last_scrape_at else "",
            skip_reason="last successful scrape is still within the freshness window",
            source=source,
        )
        _mark_scrape_terminal(job)
        payload = job.to_dict()
        payload["age_seconds"] = _scrape_age_seconds(last_scrape_at)
        return jsonify(payload), 200

    job = ScrapeJob(
        job_id=_new_job_id(),
        state="queued",
        created_at=_utc_now(),
        last_successful_at=last_scrape_at.isoformat() if last_scrape_at else "",
        source=source,
    )
    _save_durable_scrape_job(job)
    try:
        fly_machine.start_scraper_machine()
    except fly_machine.FlyMachineError as exc:
        logger.exception("Could not start scraper machine job_id=%s", job.job_id)
        job.state = "failed"
        job.finished_at = _utc_now()
        job.error_code = "scrape_worker_unavailable"
        job.error = str(exc)
        _save_durable_scrape_job(job)
        return jsonify(job.to_dict()), 503
    payload = job.to_dict()
    payload["status_url"] = "/scrape/status"
    payload["age_seconds"] = _scrape_age_seconds(last_scrape_at)
    return jsonify(payload), 202


@app.post("/scrape")
def scrape() -> tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")

    with _plaid_state_lock:
        _invalidate_scrape_status_cache()
        try:
            durable_job = _load_durable_scrape_job()
            if durable_job is not None:
                _terminalize_stale_scrape_job(durable_job)
        except plaid_source.PlaidError as exc:
            logger.exception("Could not load scrape job state")
            return jsonify({"error": str(exc), "error_code": exc.code}), 503
        if durable_job is not None and durable_job.state in {"queued", "running"}:
            payload = durable_job.to_dict()
            payload["error"] = "scrape already running"
            return jsonify(payload), 409

        if not fly_machine.is_configured():
            return (
                jsonify(
                    {
                        "error": "The on-demand scraper worker is not configured",
                        "error_code": "scrape_worker_unavailable",
                    }
                ),
                503,
            )

        return _dispatch_scrape_job(_load_last_scrape_at())


@app.get("/scrape/status")
def scrape_status() -> Response | tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    return jsonify(_scrape_status_payload())


def _open_plaid_sheet():
    return report_publisher.open_configured_spreadsheet()


def _require_plaid_configured() -> Optional[tuple[Response, int]]:
    if not plaid_source.is_configured():
        return (
            jsonify({"error": "Plaid is not configured", "error_code": "sync_failed"}),
            503,
        )
    return None


def _plaid_account_details(account: dict[str, Any]) -> dict[str, str]:
    """Return the non-secret account fields needed to identify a Link account."""
    name = str(account.get("name") or "Unknown Account")
    official_name = str(account.get("official_name") or "")
    return {
        "name": name,
        "official_name": official_name,
        "mask": str(account.get("mask") or ""),
        "type": str(account.get("type") or ""),
        "subtype": str(account.get("subtype") or ""),
    }


def _review_accounts(item: dict[str, Any]) -> list[dict[str, object]]:
    """Build display-safe account rows for a staged Plaid review."""
    original_names = item.get("account_original_names", {})
    details_by_id = item.get("account_details", {})
    selected = set(item.get("selected_account_ids", []))
    accounts: list[dict[str, object]] = []
    for account_id, canonical_name in item.get("account_mappings", {}).items():
        details = details_by_id.get(account_id, {})
        official_name = str(details.get("official_name") or "")
        plaid_name = str(
            official_name
            or details.get("name")
            or original_names.get(account_id)
            or canonical_name
        )
        accounts.append(
            {
                "id": account_id,
                "plaid_name": plaid_name,
                "mask": str(details.get("mask") or ""),
                "type": str(details.get("type") or ""),
                "subtype": str(details.get("subtype") or ""),
                "canonical_name": canonical_name,
                "selected": account_id in selected,
            }
        )
    return accounts


def _selected_account_names(item: dict[str, Any]) -> set[str]:
    mappings = item.get("account_mappings", {})
    return {
        str(mappings[account_id])
        for account_id in item.get("selected_account_ids", [])
        if account_id in mappings and str(mappings[account_id]).strip()
    }


def _is_merging_stalled(item: dict[str, Any]) -> bool:
    if item.get("status") != "merging":
        return False
    if _plaid_approval_lock.locked():
        return False
    started = str(item.get("approval_started_at") or "")
    if not started:
        return True
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(started)
    except ValueError:
        return True
    return age >= _MERGING_STALE_AFTER


def _connection_display(
    status: str, last_error: str, stalled_merge: bool
) -> tuple[str, str, str]:
    if last_error:
        if last_error == "account_access_required":
            msg = (
                "Plaid cannot access the linked accounts. "
                "Reconnect and select the original accounts."
            )
        else:
            msg = "Bank sync could not connect. Reconnect to restore access."
        return "error", "Needs reconnect", msg
    if status == "active":
        return "ok", "Connected", ""
    if status == "pending_review":
        return "warn", "Pending review", ""
    if status == "merging":
        label = "Merge interrupted" if stalled_merge else "Merging"
        return "warn", label, ""
    return "muted", status.replace("_", " ").capitalize(), ""


def _connection_rows(state: dict[str, Any]) -> list[dict[str, object]]:
    """Return display-safe summaries of stored Plaid Items."""
    rows = []
    for item_id, item in state.get("items", {}).items():
        status = str(item.get("status", "unknown"))
        names = sorted(_selected_account_names(item))
        stalled_merge = _is_merging_stalled(item)
        can_remove = status != "merging" or not _plaid_approval_lock.locked()
        last_error = str(item.get("last_error") or "")
        status_kind, status_label, error_message = _connection_display(
            status, last_error, stalled_merge
        )
        rows.append(
            {
                "id": item_id,
                "institution_name": str(item.get("institution_name") or ""),
                "status": status,
                "status_kind": status_kind,
                "status_label": status_label,
                "error_message": error_message,
                "accounts": names,
                "created_at": str(item.get("created_at", "")),
                "last_sync_at": str(item.get("last_sync_at", "")),
                "can_remove": can_remove,
                "stalled_merge": stalled_merge,
                "can_delete_rows": bool(item.get("imported_transaction_ids")),
                "last_error": last_error,
                "can_reconnect": status == "active",
                "can_review": status in {"pending_review", "merging"},
            }
        )
    return rows


def _quota_summary(state: dict[str, Any]) -> dict[str, int]:
    used = len(state.get("items", {}))
    standard_limit = max(0, plaid_source.MAX_ITEMS - plaid_source.RESERVED_ITEMS)
    return {
        "used": used,
        "standard_limit": standard_limit,
        "reserved": plaid_source.RESERVED_ITEMS,
        "max_items": plaid_source.MAX_ITEMS,
        "remaining": max(0, standard_limit - used),
    }


def _mapping_conflicts(
    state: dict[str, Any], item_id: str, item: dict[str, Any]
) -> list[str]:
    """Return selected canonical names that another active Item already owns."""
    selected = _selected_account_names(item)
    active_names: set[str] = set()
    for stored_id, stored_item in state.get("items", {}).items():
        if stored_id != item_id and stored_item.get("status") == "active":
            active_names.update(_selected_account_names(stored_item))
    return sorted(selected & active_names)


def _transaction_rows(
    frame: Any, indexes: set[Any]
) -> tuple[list[dict[str, object]], int]:
    """Serialize up to 12 review rows plus total count without transaction IDs."""
    if not indexes:
        return [], 0
    rows = frame.loc[list(indexes)].copy().sort_values("Date", ascending=False)
    total = int(len(rows))
    serialized = [
        {
            "date": str(row["Date"]),
            "merchant": str(row["Merchant"]),
            "amount": float(row["Amount"]),
            "category": str(row["Category"]),
            "account": str(row["Account"]),
        }
        for _, row in rows.head(12).iterrows()
    ]
    return serialized, total


def _excluded_review_rows(item: dict[str, Any]) -> tuple[list[dict[str, object]], int]:
    """Explain selected staged rows removed by source or configured filters."""
    selected = set(item.get("selected_account_ids", []))
    rows = []
    for transaction in item.get("pending_transactions", []):
        if selected and transaction.get("account_id") not in selected:
            continue
        if not plaid_source.transaction_frame([transaction], item).empty:
            continue
        primary = str(
            (transaction.get("personal_finance_category") or {}).get("primary", "")
        )
        rows.append(
            {
                "date": str(transaction.get("date", "")),
                "merchant": str(
                    transaction.get("merchant_name") or transaction.get("name") or ""
                ),
                "amount": -float(transaction.get("amount", 0)),
                "category": primary.replace("_", " ").title() or "Uncategorized",
                "account": str(
                    item.get("account_mappings", {}).get(
                        transaction.get("account_id"), "Unknown Account"
                    )
                ),
                "reason": (
                    "Incoming transfer"
                    if primary.upper() == "TRANSFER_IN"
                    else "Configured payment, transfer, or account exclusion"
                ),
            }
        )
    ordered = sorted(rows, key=lambda row: str(row["date"]), reverse=True)
    return ordered[:12], len(ordered)


def _review_context(
    existing: Any, state: dict[str, Any], item_id: str, item: dict[str, Any]
) -> dict[str, Any]:
    """Build count, row-level, and safety evidence for a pending initial merge."""
    additions = plaid_source.transaction_frame(
        item.get("pending_transactions", []), item
    )
    details = plaid_source.reconciliation_details(existing, additions)
    candidate_indexes = details["candidate_indexes"]
    candidate_rows, candidates_total = _transaction_rows(additions, candidate_indexes)
    overlap_rows, overlaps_total = _transaction_rows(
        additions, details["matched_indexes"]
    )
    excluded_rows, excluded_total = _excluded_review_rows(item)
    candidate_amounts = additions.loc[list(candidate_indexes), "Amount"]
    debit_total = -float(candidate_amounts[candidate_amounts < 0].sum())
    credit_total = float(candidate_amounts[candidate_amounts > 0].sum())
    conflicts = _mapping_conflicts(state, item_id, item)
    return {
        "review": details["summary"],
        "candidates": candidate_rows,
        "candidates_total": candidates_total,
        "overlaps": overlap_rows,
        "overlaps_total": overlaps_total,
        "excluded": excluded_rows,
        "excluded_total": excluded_total,
        "safety": {
            "candidate_debit_total": debit_total,
            "candidate_credit_total": credit_total,
            "candidate_debit_count": int((candidate_amounts < 0).sum()),
            "candidate_credit_count": int((candidate_amounts > 0).sum()),
            "duplicate_mappings": conflicts,
            "approval_blocked": bool(conflicts),
        },
    }


def _parse_positive_int(raw: Optional[str], *, default: int, maximum: int) -> int:
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, min(value, maximum))


def _read_outlier_csv_rows() -> tuple[bool, list[dict[str, str]]]:
    global _outlier_csv_cache_key, _outlier_csv_cache_rows
    outlier_path = _report_dir() / report_publisher.OUTLIER_REPORT_FILENAME
    try:
        stat = outlier_path.stat()
    except OSError:
        return False, []
    key = (str(outlier_path), stat.st_mtime_ns, stat.st_size)
    with _outlier_csv_cache_lock:
        if _outlier_csv_cache_key == key:
            return True, list(_outlier_csv_cache_rows)
    try:
        with outlier_path.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except OSError as exc:
        logger.warning("Could not read outlier CSV: %s", exc)
        return False, []
    rows.sort(
        key=lambda row: (
            str(row.get("Date") or ""),
            abs(_safe_float(row.get("Amount"))),
        ),
        reverse=True,
    )
    with _outlier_csv_cache_lock:
        _outlier_csv_cache_key = key
        _outlier_csv_cache_rows = tuple(rows)
    return True, rows


def _matches_row_filter(row: dict[str, str], *, category: str, query: str) -> bool:
    if category and row.get("Category", "").strip().lower() != category:
        return False
    if query:
        haystack = " ".join(
            str(row.get(col, ""))
            for col in ("Date", "Merchant", "Category", "Account", "Description")
        ).lower()
        if query not in haystack:
            return False
    return True


def _safe_float(value: object) -> float:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return 0.0


@app.get("/api/outliers")
def api_outliers() -> Response | tuple[Response, int]:
    """Return filterable outlier transactions from the published CSV."""
    if not _is_authenticated():
        return _forbidden()
    available, rows = _read_outlier_csv_rows()
    category = request.args.get("category", "").strip().lower()
    query = request.args.get("q", "").strip().lower()
    limit = _parse_positive_int(request.args.get("limit"), default=100, maximum=500)
    filtered = [
        row for row in rows if _matches_row_filter(row, category=category, query=query)
    ]
    return jsonify(
        {
            "available": available,
            "total": len(filtered),
            "rows": filtered[:limit],
        }
    )


@app.get("/api/merchants")
def api_merchants() -> Response | tuple[Response, int]:
    """Aggregate merchant spend summaries from the published outlier CSV."""
    if not _is_authenticated():
        return _forbidden()
    available, rows = _read_outlier_csv_rows()
    category = request.args.get("category", "").strip().lower()
    query = request.args.get("q", "").strip().lower()
    limit = _parse_positive_int(request.args.get("limit"), default=50, maximum=200)

    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not _matches_row_filter(row, category=category, query=query):
            continue
        merchant = str(row.get("Merchant") or "Unknown").strip() or "Unknown"
        amount = _safe_float(row.get("Amount", 0))
        entry = buckets.setdefault(
            merchant,
            {
                "merchant": merchant,
                "count": 0,
                "total_amount": 0.0,
                "categories": set(),
                "latest_date": "",
            },
        )
        entry["count"] += 1
        entry["total_amount"] = round(entry["total_amount"] + amount, 2)
        cat = str(row.get("Category") or "").strip()
        if cat:
            entry["categories"].add(cat)
        date_str = str(row.get("Date") or "")
        if date_str > entry["latest_date"]:
            entry["latest_date"] = date_str

    ordered = sorted(
        buckets.values(),
        key=lambda item: abs(float(item["total_amount"])),
        reverse=True,
    )
    merchants = [
        {
            "merchant": item["merchant"],
            "count": item["count"],
            "total_amount": item["total_amount"],
            "categories": sorted(item["categories"]),
            "latest_date": item["latest_date"],
        }
        for item in ordered[:limit]
    ]
    return jsonify(
        {
            "available": available,
            "total": len(ordered),
            "merchants": merchants,
        }
    )


def _file_metadata(filename: str) -> dict[str, object]:
    path = _report_dir() / filename
    if not path.exists():
        return {"exists": False, "updated_at": "", "size_bytes": 0}
    stat = path.stat()
    updated = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
    return {
        "exists": True,
        "updated_at": updated,
        "size_bytes": stat.st_size,
    }


def _load_dashboard_sheet_data() -> (
    tuple[dict[str, Any], Optional[str], Optional[datetime], bool]
):
    """Open Google Sheets at most once per GET / and populate scrape cache."""
    global _scrape_status_cache_ts, _scrape_status_cache_job
    try:
        sheet = _open_plaid_sheet()
    except Exception as exc:
        logger.info("Dashboard could not open Sheets: %s", exc)
        return {"items": {}}, str(exc), None, False

    state: dict[str, Any] = {"items": {}}
    state_error: Optional[str] = None
    state_loaded = False
    try:
        state = plaid_source.SheetStateStore(sheet).load()
        durable_job = _scrape_job_from_state(state.get("scrape_job"))
        with _job_state_lock:
            _scrape_status_cache_ts = time.monotonic()
            _scrape_status_cache_job = durable_job
        state_loaded = True
    except Exception as exc:
        logger.info("Dashboard could not load Plaid state: %s", exc)
        state_error = str(exc)

    if hasattr(sheet, "worksheet_by_title"):
        last_scrape = _load_last_scrape_at_from_sheet(sheet)
    else:
        last_scrape = _load_last_scrape_at()
    return state, state_error, last_scrape, state_loaded


def _dashboard_scrape_status(state_loaded: bool) -> dict[str, object]:
    if state_loaded:
        return _scrape_status_payload()
    chosen = _select_latest_scrape_job(None, _get_scrape_job_snapshot())
    if chosen is None:
        return {"state": "idle", "active": False}
    return chosen.to_dict()


@app.get("/")
def dashboard_hub() -> Response | tuple[Response, int]:
    """Unified web dashboard combining reports, jobs, Plaid health, and drill-down."""
    if not _is_authenticated():
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None:
        return redirected
    csrf_token = _ensure_csrf_token()
    state, state_error, last_scrape, state_loaded = _load_dashboard_sheet_data()
    return Response(
        _render_page(
            _DASHBOARD_HUB_TEMPLATE,
            nav_html=_render_nav("dashboard"),
            csrf_token=csrf_token,
            report_meta=_file_metadata(report_publisher.SPEND_REPORT_FILENAME),
            outlier_meta=_file_metadata(report_publisher.OUTLIER_REPORT_FILENAME),
            generate_status=_status_payload(),
            scrape_status=_dashboard_scrape_status(state_loaded),
            last_scrape_at=last_scrape.isoformat() if last_scrape else "",
            scrape_age_seconds=_scrape_age_seconds(last_scrape),
            scrape_is_fresh=_scrape_is_fresh(last_scrape),
            connections=_connection_rows(state),
            quota=_quota_summary(state),
            state_error=state_error,
        )
    )


@app.get("/plaid/connections")
def plaid_connections() -> Response | tuple[Response, int]:
    """Show active and staged Items with explicit management controls."""
    if not _is_authenticated():
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None:
        return redirected
    csrf_token = _ensure_csrf_token()
    state = plaid_source.SheetStateStore(_open_plaid_sheet()).load()
    return Response(
        _render_page(
            _PLAID_CONNECTIONS_TEMPLATE,
            nav_html=_render_nav("connections"),
            csrf_token=csrf_token,
            connections=_connection_rows(state),
            quota=_quota_summary(state),
            link_in_progress=bool(session.get("plaid_link_in_progress")),
            flow_id=session.get("plaid_link_flow_id", ""),
        )
    )


@app.post("/plaid/connections/<item_id>/remove")
def plaid_remove_connection(item_id: str) -> Response | tuple[Response, int]:
    """Revoke one Item and optionally remove only its imported Plaid rows."""
    if not _is_authenticated():
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")
    payload = request.get_json(silent=True) or {}
    remove_transactions = payload.get("remove_transactions", False)
    if not isinstance(remove_transactions, bool):
        return jsonify({"error": "remove_transactions must be a boolean"}), 400

    with _plaid_state_lock:
        sheet = _open_plaid_sheet()
        store = plaid_source.SheetStateStore(sheet)
        state = store.load()
        item = state.get("items", {}).get(item_id)
        if not item:
            return jsonify({"error": "Plaid Item not found"}), 404
        if item.get("status") == "merging" and _plaid_approval_lock.locked():
            return jsonify({"error": "An initial merge is in progress"}), 409
        imported_ids = {
            str(transaction_id)
            for transaction_id in item.get("imported_transaction_ids", [])
            if str(transaction_id).startswith("plaid:")
        }
        if remove_transactions and not imported_ids:
            return (
                jsonify(
                    {
                        "error": (
                            "This connection predates item-level import tracking; "
                            "its Sheet rows are retained for safety."
                        ),
                        "error_code": "transaction_ownership_unknown",
                    }
                ),
                409,
            )

        try:
            plaid_source.PlaidClient().remove_item(str(item.get("access_token", "")))
        except plaid_source.PlaidError as exc:
            return jsonify({"error": str(exc), "error_code": exc.code}), 502

        removed_rows = 0
        if remove_transactions:
            existing = (
                sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
                .get_as_df(numerize=False)
                .reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
            )
            imported_for_item = existing["ID"].astype(str).isin(imported_ids)
            removed_rows = int(imported_for_item.sum())
            remote.UpdateGoogleSheet(
                sheet,
                existing.loc[~imported_for_item],
                None,
                mark_scrape_success=False,
            )

        fresh_state = store.load()
        fresh_state.get("items", {}).pop(item_id, None)
        store.save(fresh_state)
        _invalidate_scrape_status_cache()
    return jsonify(
        {
            "message": "Plaid connection removed and Item slot freed.",
            "removed_transactions": removed_rows,
        }
    )


def _fetch_toyota_candidates(
    active: list[tuple[str, dict[str, Any]]],
) -> tuple[list[Any], dict[str, str]]:
    client = plaid_source.PlaidClient()
    candidates: list[Any] = []
    candidate_owners: dict[str, str] = {}
    end_date = datetime.now(timezone.utc).date()
    start_date = end_date - timedelta(days=90)
    for item_id, item in active:
        transactions = client.transactions(
            str(item["access_token"]),
            start_date.isoformat(),
            end_date.isoformat(),
        )
        raw_toyota = [
            transaction
            for transaction in transactions
            if plaid_source._is_toyota_payment_debit(transaction, item)
        ]
        frame = plaid_source.transaction_frame(raw_toyota, item)
        if not frame.empty:
            candidates.append(frame)
            candidate_owners.update(
                {str(transaction_id): item_id for transaction_id in frame["ID"]}
            )
    return candidates, candidate_owners


@app.post("/plaid/backfill/toyota")
def plaid_backfill_toyota() -> Response | tuple[Response, int]:
    """Recover missed Toyota debits without rewinding any live sync cursor."""
    if not _is_authenticated():
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")

    sheet = _open_plaid_sheet()
    store = plaid_source.SheetStateStore(sheet)
    state = store.load()
    active = [
        (item_id, item)
        for item_id, item in state.get("items", {}).items()
        if item.get("status") == "active"
    ]
    if not active:
        return jsonify({"error": "No active Plaid connection"}), 409

    existing = (
        sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
        .get_as_df(numerize=False)
        .reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
    )
    try:
        candidates, candidate_owners = _fetch_toyota_candidates(active)
    except plaid_source.PlaidError as exc:
        return jsonify({"error": str(exc), "error_code": exc.code}), 502

    candidates.extend(_staged_toyota_frames(state))
    additions = (
        pd.concat(candidates, ignore_index=True)
        if candidates
        else pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES)
    )
    additions = _deduplicate_toyota_history(existing, additions)
    merged = plaid_source.merge_transactions(existing, additions, set(), set())
    existing_ids = set(existing["ID"].astype(str))
    added_ids = set(merged["ID"].astype(str)) - existing_ids
    recovered = additions[additions["ID"].astype(str).isin(added_ids)]
    if recovered.empty:
        return jsonify({"message": "No missing Toyota payments found.", "added": 0})

    with _plaid_state_lock:
        remote.UpdateGoogleSheet(sheet, merged, None, mark_scrape_success=False)
        fresh_state = store.load()
        for item_id, _ in active:
            owned_ids = {
                transaction_id
                for transaction_id in recovered["ID"].astype(str)
                if candidate_owners.get(transaction_id) == item_id
            }
            stored_item = fresh_state.get("items", {}).get(item_id)
            if owned_ids and stored_item is not None:
                prior = {
                    str(value)
                    for value in stored_item.get("imported_transaction_ids", [])
                }
                stored_item["imported_transaction_ids"] = sorted(prior | owned_ids)
                fresh_state["items"][item_id] = stored_item
        store.save(fresh_state)
        _invalidate_scrape_status_cache()
    return jsonify(
        {
            "message": "Recovered missed Toyota payment(s).",
            "added": int(len(recovered)),
            "transactions": recovered[
                ["Date", "Merchant", "Amount", "Category", "Account"]
            ].to_dict("records"),
        }
    )


def _deduplicate_toyota_history(
    existing: pd.DataFrame, additions: pd.DataFrame
) -> pd.DataFrame:
    """Respect historical Toyota rows with the legacy StarOne account label."""
    history = existing.copy()
    candidates = additions.copy()
    for frame in (history, candidates):
        frame["Account"] = frame["Account"].replace(
            {"Starone Savings": "Starone Checking"}
        )
    matches = plaid_source.tolerant_overlap_matches(history, candidates)
    return additions.drop(index=[new_index for _, new_index in matches])


def _staged_toyota_frames(state: dict[str, Any]) -> list[pd.DataFrame]:
    """Return only Toyota debits staged by an intentionally unconnected Item."""
    frames: list[pd.DataFrame] = []
    for item in state.get("items", {}).values():
        if item.get("status") != "pending_review":
            continue
        staged_toyota = [
            transaction
            for transaction in item.get("pending_transactions", [])
            if plaid_source._is_toyota_payment_debit(transaction, item)
        ]
        frame = plaid_source.transaction_frame(staged_toyota, item)
        if not frame.empty:
            frames.append(frame)
    return frames


def _clear_plaid_link_session(*, keep_reauth_item: bool = False) -> None:
    keys = [
        "plaid_link_in_progress",
        "plaid_link_token",
        "plaid_link_flow_id",
        "plaid_link_authorized",
    ]
    if not keep_reauth_item:
        keys.append("plaid_reauth_item_id")
    for key in keys:
        session.pop(key, None)


def _connect_conflict_response(
    *,
    error: str,
    error_code: str = "",
    use_reserve_required: bool = False,
    count: Optional[int] = None,
    link_in_progress: bool = False,
) -> tuple[Response, int]:
    if _is_html_request():
        html = _render_page(
            _PLAID_CONNECT_CONFLICT_TEMPLATE,
            nav_html=_render_nav("connect"),
            error=error,
            use_reserve_required=use_reserve_required,
            link_in_progress=link_in_progress,
            flow_id=session.get("plaid_link_flow_id", ""),
        )
        return Response(html, status=409), 409
    body: dict[str, object] = {"error": error}
    if error_code:
        body["error_code"] = error_code
    if count is not None:
        body["items"] = count
        body["use_reserve_required"] = use_reserve_required
    return jsonify(body), 409


@app.get("/plaid/connect")
def plaid_connect() -> Response | tuple[Response, int]:
    """Create a one-time Link session outside the Apps Script iframe."""
    if not _is_authenticated():
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None:
        return redirected
    if session.get("plaid_link_in_progress"):
        return _connect_conflict_response(
            error="Finish or cancel the open Plaid connection first.",
            link_in_progress=True,
        )
    unavailable = _require_plaid_configured()
    if unavailable:
        return unavailable
    reserve = request.args.get("use_reserve") == "1"
    store = plaid_source.SheetStateStore(_open_plaid_sheet())
    state = store.load()
    count = len(state.get("items", {}))
    standard_limit = plaid_source.MAX_ITEMS - plaid_source.RESERVED_ITEMS
    if count >= plaid_source.MAX_ITEMS or (count >= standard_limit and not reserve):
        return _connect_conflict_response(
            error="Plaid Item limit reached",
            error_code="item_limit_reached",
            count=count,
            use_reserve_required=count == standard_limit,
        )
    try:
        link = plaid_source.PlaidClient().create_link_token()
    except plaid_source.PlaidError as exc:
        return jsonify({"error": str(exc), "error_code": exc.code}), 400
    session["plaid_link_authorized"] = True
    session["plaid_link_in_progress"] = True
    session["plaid_link_flow_id"] = uuid4().hex
    session.pop("plaid_reauth_item_id", None)
    session["plaid_link_token"] = link["link_token"]
    _ensure_csrf_token()
    return Response(
        _render_page(
            _PLAID_CONNECT_TEMPLATE,
            nav_html=_render_nav("connect"),
            token=link["link_token"],
            redirect_uri="",
            flow_id=session["plaid_link_flow_id"],
            quota=_quota_summary(state),
        )
    )


def _stage_plaid_item(
    sheet: Any,
    store: Any,
    *,
    result: dict[str, Any],
    txns: list[dict[str, Any]],
    linked_accounts: list[dict[str, Any]],
    cursor: str,
    institution_name: str,
) -> tuple[str, dict[str, Any]]:
    item_id = str(result["item_id"])
    item: dict[str, Any] = {
        "access_token": result["access_token"],
        "cursor": cursor,
        "status": "pending_review",
        "institution_name": institution_name,
        "selected_account_ids": [
            str(account["account_id"]) for account in linked_accounts
        ],
        "account_mappings": {
            str(account["account_id"]): str(
                account.get("name") or account.get("official_name") or "Unknown Account"
            )
            for account in linked_accounts
        },
        "account_original_names": {
            str(account["account_id"]): str(
                account.get("name") or account.get("official_name") or "Unknown Account"
            )
            for account in linked_accounts
        },
        "account_details": {
            str(account["account_id"]): _plaid_account_details(account)
            for account in linked_accounts
        },
        "pending_transactions": txns,
        "created_at": _utc_now(),
        "last_sync_at": "",
        "last_error": "",
    }
    existing = sheet.worksheet_by_title(
        title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
    ).get_as_df(numerize=False)
    review = plaid_source.reconcile(
        existing.reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value=""),
        plaid_source.transaction_frame(txns, item),
    )
    item["reconciliation"] = review
    with _plaid_state_lock:
        fresh_state = store.load()
        fresh_state.setdefault("items", {})[item_id] = item
        store.save(fresh_state)
        _invalidate_scrape_status_cache()
    return item_id, review


@app.post("/plaid/exchange")
def plaid_exchange() -> Response | tuple[Response, int]:
    if not session.get("plaid_link_authorized") or not _matches_plaid_link_flow():
        return _forbidden()
    body = request.get_json(silent=True) or {}
    public_token = str(body.get("public_token", ""))
    institution_name = str(body.get("institution_name", "")).strip()
    if not public_token:
        return jsonify({"error": "missing Link result"}), 400

    with _plaid_state_lock:
        sheet = _open_plaid_sheet()
        store = plaid_source.SheetStateStore(sheet)
        state = store.load()
        if len(state.get("items", {})) >= plaid_source.MAX_ITEMS:
            _clear_plaid_link_session()
            return (
                jsonify(
                    {
                        "error": "Plaid Item limit reached",
                        "error_code": "item_limit_reached",
                    }
                ),
                409,
            )

    client = plaid_source.PlaidClient()
    try:
        result = client.exchange_public_token(public_token)
        added, modified, _removed, cursor = client.sync(str(result["access_token"]))
        linked_accounts = client.accounts(str(result["access_token"]))
        item_id, review = _stage_plaid_item(
            sheet,
            store,
            result=result,
            txns=added + modified,
            linked_accounts=linked_accounts,
            cursor=cursor,
            institution_name=institution_name,
        )
    except plaid_source.PlaidError as exc:
        logger.warning("Plaid exchange failed error_code=%s", exc.code)
        session.pop("plaid_link_in_progress", None)
        session.pop("plaid_link_flow_id", None)
        session.pop("plaid_link_token", None)
        return jsonify({"error": str(exc), "error_code": exc.code}), 502
    except Exception:
        logger.exception("Unexpected failure during Plaid exchange")
        session.pop("plaid_link_in_progress", None)
        session.pop("plaid_link_flow_id", None)
        session.pop("plaid_link_token", None)
        return (
            jsonify(
                {
                    "error": "Could not stage Plaid connection. Please retry.",
                    "error_code": "sync_failed",
                }
            ),
            502,
        )

    session["plaid_pending_item_id"] = item_id
    session.pop("plaid_link_in_progress", None)
    session.pop("plaid_link_flow_id", None)
    session.pop("plaid_link_token", None)
    return jsonify(
        {
            "item_id": item_id,
            "review": review,
            "review_url": f"/plaid/review/{item_id}",
            "message": "Initial reconciliation stored; approve after reviewing it.",
        }
    )


def _resolve_review_item(
    state: dict[str, Any], requested_item_id: Optional[str]
) -> Optional[tuple[str, dict[str, Any]]]:
    items = state.get("items", {})
    allowed_statuses = {"pending_review", "merging"}
    if requested_item_id:
        candidate = items.get(requested_item_id)
        if candidate and candidate.get("status") in allowed_statuses:
            return requested_item_id, candidate
        return None
    session_id = str(session.get("plaid_pending_item_id", ""))
    candidate = items.get(session_id)
    if candidate and candidate.get("status") in allowed_statuses:
        return session_id, candidate
    pending = [
        (stored_id, stored_item)
        for stored_id, stored_item in items.items()
        if stored_item.get("status") in allowed_statuses
    ]
    if len(pending) == 1:
        return pending[0]
    return None


@app.get("/plaid/review")
@app.get("/plaid/review/<item_id>")
def plaid_review(item_id: Optional[str] = None) -> Response | tuple[Response, int]:
    """Show the staged reconciliation before allowing an initial merge."""
    if not _is_authenticated(allow_link_session=True):
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None:
        return redirected
    csrf_token = _ensure_csrf_token()
    sheet = _open_plaid_sheet()
    state = plaid_source.SheetStateStore(sheet).load()
    resolved = _resolve_review_item(state, item_id)
    if resolved is None:
        return jsonify({"error": "No unambiguous pending Plaid review"}), 404
    resolved_id, item = resolved
    raw_transactions = (
        sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
        .get_as_df(numerize=False)
        .reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
    )
    context = _review_context(raw_transactions, state, resolved_id, item)
    raw_accounts = raw_transactions.get("Account", [])
    known_accounts = sorted(
        {str(account).strip() for account in raw_accounts if str(account).strip()}
    )
    return Response(
        _render_page(
            _PLAID_REVIEW_TEMPLATE,
            nav_html=_render_nav("connections"),
            csrf_token=csrf_token,
            item_id=resolved_id,
            item_status=str(item.get("status", "pending_review")),
            institution_name=str(item.get("institution_name") or ""),
            review=context["review"],
            accounts=_review_accounts(item),
            known_accounts=known_accounts,
            candidates=context["candidates"],
            candidates_total=context["candidates_total"],
            overlaps=context["overlaps"],
            overlaps_total=context["overlaps_total"],
            excluded=context["excluded"],
            excluded_total=context["excluded_total"],
            safety=context["safety"],
        )
    )


@app.post("/plaid/selection/<item_id>")
def plaid_selection(item_id: str) -> Response | tuple[Response, int]:
    if not _is_authenticated(allow_link_session=True):
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")
    body = request.get_json(silent=True) or {}
    requested = body.get("account_ids", [])
    mappings = body.get("account_mappings", {})
    if not isinstance(requested, list):
        return jsonify({"error": "account_ids must be a list"}), 400
    if not isinstance(mappings, dict):
        return jsonify({"error": "account_mappings must be an object"}), 400
    with _plaid_state_lock:
        sheet = _open_plaid_sheet()
        store = plaid_source.SheetStateStore(sheet)
        state = store.load()
        item = state.get("items", {}).get(item_id)
        if not item or item.get("status") != "pending_review":
            return jsonify({"error": "No pending initial reconciliation"}), 404
        available = set(item.get("account_mappings", {}))
        selected = [
            str(account_id) for account_id in requested if str(account_id) in available
        ]
        if not selected:
            return jsonify({"error": "Select at least one linked account"}), 400
        item["account_mappings"] = {
            account_id: str(mappings.get(account_id, current_name)).strip()
            or current_name
            for account_id, current_name in item.get("account_mappings", {}).items()
        }
        item["selected_account_ids"] = selected
        existing = (
            sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
            .get_as_df(numerize=False)
            .reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
        )
        item["reconciliation"] = plaid_source.reconcile(
            existing,
            plaid_source.transaction_frame(item.get("pending_transactions", []), item),
        )
        state["items"][item_id] = item
        store.save(state)
        _invalidate_scrape_status_cache()
    return jsonify({"message": "Selected accounts and reconciliation updated."})


@app.get("/plaid/reauth/<item_id>")
def plaid_reauth(item_id: str) -> Response | tuple[Response, int]:
    if not _is_authenticated():
        return _forbidden()
    redirected = _maybe_establish_browser_session()
    if redirected is not None:
        return redirected
    if session.get("plaid_link_in_progress"):
        return _connect_conflict_response(
            error="Finish or cancel the open Plaid connection first.",
            link_in_progress=True,
        )
    unavailable = _require_plaid_configured()
    if unavailable:
        return unavailable
    state = plaid_source.SheetStateStore(_open_plaid_sheet()).load()
    item = state.get("items", {}).get(item_id)
    if not item:
        return jsonify({"error": "Plaid Item not found"}), 404
    if item.get("status") != "active":
        return jsonify({"error": "Review and approve this connection first."}), 409
    try:
        link = plaid_source.PlaidClient().create_link_token(
            update_access_token=str(item["access_token"])
        )
    except plaid_source.PlaidError as exc:
        return jsonify({"error": str(exc), "error_code": exc.code}), 502
    session["plaid_reauth_item_id"] = item_id
    session["plaid_link_in_progress"] = True
    session["plaid_link_flow_id"] = uuid4().hex
    session["plaid_link_token"] = link["link_token"]
    session.pop("plaid_link_authorized", None)
    _ensure_csrf_token()
    return Response(
        _render_page(
            _PLAID_REAUTH_TEMPLATE,
            nav_html=_render_nav("connections"),
            token=link["link_token"],
            flow_id=session["plaid_link_flow_id"],
        )
    )


@app.post("/plaid/reauth/complete")
def plaid_reauth_complete() -> Response | tuple[Response, int]:
    item_id = session.get("plaid_reauth_item_id", "")
    if not item_id or not _matches_plaid_link_flow():
        return _forbidden()
    store = plaid_source.SheetStateStore(_open_plaid_sheet())
    state = store.load()
    item = state.get("items", {}).get(item_id)
    if not item:
        return jsonify({"error": "Plaid Item not found"}), 404
    if item.get("status") != "active":
        return jsonify({"error": "Review and approve this connection first."}), 409
    try:
        accounts = plaid_source.PlaidClient().accounts(str(item["access_token"]))
    except plaid_source.PlaidError as exc:
        _clear_plaid_link_session(keep_reauth_item=True)
        return jsonify({"error": str(exc), "error_code": exc.code}), 502
    available = {str(account["account_id"]) for account in accounts}
    selected = set(item.get("selected_account_ids", []))
    if not available or not selected or not selected.issubset(available):
        _clear_plaid_link_session(keep_reauth_item=True)
        return (
            jsonify(
                {
                    "error": "The original linked accounts are not available yet. "
                    "Return to Manage Plaid connections and reconnect, selecting the "
                    "original accounts. If their identifiers changed, review "
                    "the account mapping before resuming sync.",
                    "error_code": "account_access_required",
                }
            ),
            409,
        )
    with _plaid_state_lock:
        fresh_state = store.load()
        stored_item = fresh_state.get("items", {}).get(item_id)
        if not stored_item:
            return jsonify({"error": "Plaid Item not found"}), 404
        stored_item["status"] = "active"
        stored_item["last_error"] = ""
        fresh_state["items"][item_id] = stored_item
        store.save(fresh_state)
        _invalidate_scrape_status_cache()
    _clear_plaid_link_session()
    return jsonify({"message": "Plaid account access restored. Run the scraper again."})


def _matches_plaid_link_flow() -> bool:
    flow_id = session.get("plaid_link_flow_id")
    body = request.get_json(silent=True)
    return bool(flow_id and isinstance(body, dict) and body.get("flow_id") == flow_id)


@app.post("/plaid/link/cancel")
def plaid_link_cancel() -> Response | tuple[Response, int]:
    if not _matches_plaid_link_flow():
        return _forbidden()
    _clear_plaid_link_session()
    return jsonify({"message": "Plaid connection flow cancelled."})


def _validate_approval_state(
    state: dict[str, Any], item_id: str
) -> tuple[Optional[dict[str, Any]], Optional[tuple[Response, int]]]:
    item = state.get("items", {}).get(item_id)
    if not item:
        return None, (jsonify({"error": "Plaid Item not found"}), 404)
    if item.get("status") == "active":
        return None, (
            jsonify({"message": "Initial Plaid merge already completed."}),
            200,
        )
    if item.get("status") not in {"pending_review", "merging"}:
        return None, (jsonify({"error": "No pending initial reconciliation"}), 404)
    conflicts = _mapping_conflicts(state, item_id, item)
    if conflicts:
        return None, (
            jsonify(
                {
                    "error": (
                        "Deselect account names already connected by another Item."
                    ),
                    "error_code": "duplicate_account_mapping",
                    "accounts": conflicts,
                }
            ),
            409,
        )
    return item, None


@app.post("/plaid/approve/<item_id>")
def plaid_approve(item_id: str) -> Response | tuple[Response, int]:
    if not _is_authenticated(allow_link_session=True):
        return _forbidden()
    if not _validate_csrf_if_cookie_auth():
        return _forbidden("invalid csrf token")
    if not _plaid_approval_lock.acquire(blocking=False):
        return (
            jsonify(
                {
                    "error": "An initial merge is already in progress.",
                    "error_code": "approval_in_progress",
                }
            ),
            409,
        )
    try:
        sheet = _open_plaid_sheet()
        store = plaid_source.SheetStateStore(sheet)
        with _plaid_state_lock:
            state = store.load()
            item, early_response = _validate_approval_state(state, item_id)
            if early_response is not None or item is None:
                return early_response or (
                    jsonify({"error": "Plaid Item not found"}),
                    404,
                )
            item["status"] = "merging"
            item["approval_started_at"] = _utc_now()
            item["last_error"] = ""
            state["items"][item_id] = item
            store.save(state)
            _invalidate_scrape_status_cache()

        existing = (
            sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
            .get_as_df(numerize=False)
            .reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
        )
        additions = plaid_source.transaction_frame(
            item.get("pending_transactions", []), item
        )
        merged = plaid_source.merge_transactions(
            existing, additions, set(), set(), initial_import=True
        )
        remote.UpdateGoogleSheet(sheet, merged, None, mark_scrape_success=False)

        with _plaid_state_lock:
            fresh_state = store.load()
            fresh_item = fresh_state.get("items", {}).get(item_id, item)
            fresh_item["status"] = "active"
            fresh_item["approved_at"] = _utc_now()
            fresh_item["pending_transactions"] = []
            fresh_item["imported_transaction_ids"] = sorted(
                set(additions["ID"].astype(str)) & set(merged["ID"].astype(str))
            )
            fresh_state.setdefault("items", {})[item_id] = fresh_item
            store.save(fresh_state)
            _invalidate_scrape_status_cache()

        session.pop("plaid_link_authorized", None)
        session.pop("plaid_link_token", None)
        session.pop("plaid_pending_item_id", None)
        return jsonify(
            {
                "message": (
                    "Initial Plaid transactions merged and daily cursor sync enabled."
                )
            }
        )
    except Exception:
        logger.exception("Plaid initial merge failed")
        return (
            jsonify(
                {
                    "error": "Initial merge needs a safe retry.",
                    "error_code": "sync_failed",
                }
            ),
            502,
        )
    finally:
        _plaid_approval_lock.release()


@app.get("/plaid/approve/<item_id>/status")
def plaid_approve_status(item_id: str) -> Response | tuple[Response, int]:
    if not _is_authenticated(allow_link_session=True):
        return _forbidden()
    state = plaid_source.SheetStateStore(_open_plaid_sheet()).load()
    item = state.get("items", {}).get(item_id)
    if not item:
        return jsonify({"error": "Plaid Item not found"}), 404
    return jsonify(
        {
            "state": item.get("status", ""),
            "pending_transactions": len(item.get("pending_transactions", [])),
            "last_error": item.get("last_error", ""),
        }
    )


@app.get("/plaid/oauth/redirect")
def plaid_oauth_redirect() -> Response:
    """Resume Plaid OAuth bank authentication in the same browser session."""
    token = session.get("plaid_link_token")
    if not token:
        return Response(
            _render_notice_page(
                "Plaid session expired",
                "Plaid Link session expired; return to Sheets or Connections "
                "and start again.",
            ),
            status=400,
        )
    is_reauth = bool(session.get("plaid_reauth_item_id"))
    return Response(
        _render_page(
            _PLAID_OAUTH_REDIRECT_TEMPLATE,
            nav_html=_render_nav("connections"),
            token=token,
            flow_id=session.get("plaid_link_flow_id", ""),
            completion_path=(
                "/plaid/reauth/complete" if is_reauth else "/plaid/exchange"
            ),
            is_reauth=is_reauth,
        )
    )


def _render_page(template: str, **context: Any) -> str:
    return render_template_string(
        template,
        shared_css=_SHARED_CSS,
        shared_js=_SHARED_JS,
        favicon_tag=_FAVICON_TAG,
        **context,
    )


def _render_nav(active: str) -> str:
    links = [
        ("dashboard", "/", "Dashboard"),
        ("report", "/reports/spend_profile.html", "Spend Report"),
        ("connections", "/plaid/connections", "Plaid Connections"),
        ("connect", "/plaid/connect", "Connect Bank"),
    ]
    items = []
    for key, href, label in links:
        cls = "nav-link active" if key == active else "nav-link"
        items.append(f'<a class="{cls}" href="{href}">{label}</a>')
    return (
        '<header class="topbar"><div class="topbar-inner">'
        '<a class="brand" href="/">My Transactions</a>'
        f'<nav class="nav" aria-label="Primary">{"".join(items)}</nav>'
        "</div></header>"
    )


def _render_notice_page(title: str, message: str) -> str:
    return _render_page(
        """<!doctype html><html lang="en"><head>
<meta charset="utf-8"><title>{{ title }}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
</head><body>
{{ nav_html|safe }}
<main><section class="card"><h1>{{ title }}</h1>
<p class="lede">{{ message }}</p>
<div class="actions"><a class="btn primary" href="/">Back to Dashboard</a>
<a class="btn secondary" href="/plaid/connections">Plaid Connections</a></div>
</section></main></body></html>""",
        title=title,
        message=message,
        nav_html=_render_nav(""),
    )


_SHARED_CSS = """
:root{color-scheme:light;--bg:#f6f4ef;--surface:#fffefb;
--surface-subtle:#f1eee7;--ink:#1c1917;--ink-soft:#44403c;--muted:#6e685f;
--line:#e4dfd5;--line-strong:#cec7ba;--accent:#1d5b49;--accent-hover:#154638;
--accent-soft:#e9f2ee;--danger:#a63a2b;--danger-soft:#faece9;--warn:#8a5a18;
--warn-soft:#fbf4e4;--good:#1d5b49;--good-soft:#e9f2ee;--radius-sm:6px;
--radius:10px;--font-sans:-apple-system,BlinkMacSystemFont,"SF Pro Text",
"Segoe UI",system-ui,sans-serif;--font-serif:"Iowan Old Style",
"Palatino Linotype",Georgia,ui-serif,serif}
[hidden]{display:none !important}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font-family:var(--font-sans);font-size:14px;line-height:1.55;overflow-x:clip;
-webkit-font-smoothing:antialiased}
:is(a,button,input,select,summary):focus-visible{outline:2px solid var(--accent);
outline-offset:2px}
.topbar{background:rgba(255,254,251,.92);backdrop-filter:blur(8px);
-webkit-backdrop-filter:blur(8px);border-bottom:1px solid var(--line);
position:sticky;top:0;z-index:20}
.topbar-inner{max-width:1120px;margin:0 auto;padding:12px 24px;display:flex;
align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap}
.brand{font-family:var(--font-serif);font-weight:600;font-size:17px;
color:var(--ink);text-decoration:none;letter-spacing:-.01em}
.nav{display:flex;gap:4px;flex-wrap:wrap;align-items:center}
.nav-link{text-decoration:none;color:var(--muted);font-size:13.5px;
font-weight:500;padding:6px 10px;border-radius:var(--radius-sm);
transition:background .15s,color .15s}
.nav-link:hover{background:var(--surface-subtle);color:var(--ink)}
.nav-link.active{background:var(--accent-soft);color:var(--accent);
font-weight:600}
main{max-width:1120px;margin:0 auto;padding:28px 24px 72px;min-width:0}
h1{font-family:var(--font-serif);font-size:28px;font-weight:600;
letter-spacing:-.02em;line-height:1.2;margin:0 0 6px;color:var(--ink)}
h2{font-size:16px;font-weight:600;letter-spacing:-.01em;margin:0 0 8px;
color:var(--ink)}
h3{font-size:14px;font-weight:600;margin:18px 0 8px;color:var(--ink-soft)}
.lede{color:var(--muted);font-size:14.5px;margin:0 0 18px;max-width:68ch}
.muted{color:var(--muted)}.danger{color:var(--danger)}.ok{color:var(--good)}
.tabular{font-variant-numeric:tabular-nums}
.page-header{display:flex;justify-content:space-between;align-items:flex-end;
gap:16px;flex-wrap:wrap;margin-bottom:20px}
.page-header-main{min-width:0;flex:1 1 280px}
.page-meta{color:var(--muted);font-size:13.5px;margin:4px 0 0;
font-variant-numeric:tabular-nums}
.card{background:var(--surface);border:1px solid var(--line);
border-radius:var(--radius);padding:20px 22px;margin:16px 0;
box-shadow:0 1px 2px rgba(28,25,23,.04);min-width:0}
.grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.grid-2>*{min-width:0}
.ledger-strip{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));
background:var(--surface);border:1px solid var(--line);
border-radius:var(--radius);margin:16px 0;
box-shadow:0 1px 2px rgba(28,25,23,.04);overflow:hidden}
.ledger-cell{padding:16px 18px;min-width:0}
.ledger-cell+.ledger-cell{border-left:1px solid var(--line)}
.ledger-cell b{display:block;font-size:24px;font-weight:600;
letter-spacing:-.02em;font-variant-numeric:tabular-nums;color:var(--ink);
line-height:1.2}
.ledger-cell span{display:block;font-size:12.5px;color:var(--muted);
margin-top:4px}
.status-badge{display:inline-flex;align-items:center;gap:6px;font-size:13px;
font-weight:500;color:var(--ink-soft);white-space:nowrap}
.status-dot{width:7px;height:7px;border-radius:50%;flex:0 0 auto;
background:var(--muted)}
.status-badge.ok{color:var(--good)}
.status-badge.ok .status-dot{background:var(--good)}
.status-badge.warn{color:var(--warn)}
.status-badge.warn .status-dot{background:var(--warn)}
.status-badge.error{color:var(--danger)}
.status-badge.error .status-dot{background:var(--danger)}
.list-rows{margin-top:12px;border-top:1px solid var(--line)}
.list-row{display:flex;justify-content:space-between;align-items:flex-start;
gap:16px;padding:14px 0;border-bottom:1px solid var(--line);min-width:0}
.list-row:last-child{border-bottom:0;padding-bottom:2px}
.list-row-main{min-width:0;flex:1 1 auto}
.list-row-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.list-row-actions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
flex-shrink:0}
.notice{background:var(--warn-soft);border:1px solid #e7d1a7;
border-radius:var(--radius-sm);padding:11px 14px;color:var(--warn);
margin:12px 0;font-size:13.5px}
.banner{background:var(--surface-subtle);border:1px solid var(--line);
border-radius:var(--radius-sm);padding:10px 14px;margin:12px 0 0;
font-size:13.5px;color:var(--ink-soft)}
.banner.ok{background:var(--good-soft);border-color:#bfd9ce;color:var(--good)}
.banner.err{background:var(--danger-soft);border-color:#e4b5ad;
color:var(--danger)}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;
margin-top:14px}
button,.btn{display:inline-flex;align-items:center;justify-content:center;
gap:6px;border:1px solid transparent;border-radius:var(--radius-sm);
padding:8px 14px;font:inherit;font-size:13.5px;font-weight:600;
cursor:pointer;text-decoration:none;white-space:nowrap;
transition:background .15s,border-color .15s,color .15s}
.btn.primary,button.primary{background:var(--accent);color:#fffefb;
border-color:var(--accent)}
.btn.primary:hover,button.primary:hover{background:var(--accent-hover);
border-color:var(--accent-hover)}
.btn.secondary,button.secondary{background:var(--surface);color:var(--ink);
border-color:var(--line-strong)}
.btn.secondary:hover,button.secondary:hover{background:var(--surface-subtle)}
.btn.danger-btn,button.danger-btn{background:var(--surface);
color:var(--danger);border-color:#d9a79f}
.btn.danger-btn:hover,button.danger-btn:hover{background:var(--danger-soft);
border-color:var(--danger)}
.link-quiet{color:var(--muted);font-size:13px;font-weight:500;
text-decoration:none;padding:4px 2px}
.link-quiet:hover{color:var(--accent);text-decoration:underline}
button:disabled,.btn.disabled{opacity:.45;cursor:not-allowed;
pointer-events:none}
.disclosure{margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}
.disclosure summary{cursor:pointer;font-size:13px;font-weight:500;
color:var(--muted);list-style:none;display:inline-flex;align-items:center;
gap:6px;user-select:none}
.disclosure summary::-webkit-details-marker{display:none}
.disclosure summary::before{content:"\25B8";font-size:11px;
transition:transform .15s}
.disclosure[open] summary::before{transform:rotate(90deg)}
.disclosure summary:hover{color:var(--ink)}
.disclosure-body{margin-top:10px;padding:12px 14px;
background:var(--surface-subtle);border-radius:var(--radius-sm)}
.table-wrap{overflow-x:auto;max-width:100%;-webkit-overflow-scrolling:touch}
table{width:100%;border-collapse:collapse;font-size:13.5px;margin-top:8px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);
vertical-align:top}
th{font-size:11.5px;font-weight:600;text-transform:uppercase;
letter-spacing:.04em;color:var(--muted);
border-bottom-color:var(--line-strong)}
tbody tr:hover{background:var(--surface-subtle)}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;
white-space:nowrap}
.filters{display:flex;gap:10px;flex-wrap:wrap;margin:10px 0}
.filters input,.filters select{border:1px solid var(--line-strong);
border-radius:var(--radius-sm);padding:8px 11px;font:inherit;font-size:13.5px;
color:var(--ink);background:var(--surface);min-width:0}
.filters input[type=search]{flex:1 1 240px}
.account{display:grid;grid-template-columns:26px minmax(0,1fr) minmax(0,1fr);
gap:14px;align-items:center;border-top:1px solid var(--line);padding:15px 0}
.account:first-of-type{border-top:0}
.account input[type=checkbox]{width:17px;height:17px;accent-color:var(--accent)}
.plaid-name{font-weight:600}
.subtle{font-size:13px;color:var(--muted);margin-top:2px;
overflow-wrap:anywhere}
.field label{display:block;font-size:12px;font-weight:600;color:var(--muted);
margin-bottom:5px}
.field select,.field input{width:100%;border:1px solid var(--line-strong);
border-radius:var(--radius-sm);padding:8px 10px;font:inherit;font-size:13.5px;
color:var(--ink);background:var(--surface)}
.option{display:flex;align-items:flex-start;gap:8px;font-size:13.5px;
margin:6px 0 10px}
.option input{margin-top:3px;accent-color:var(--accent)}
.accounts{margin:8px 0 0;padding-left:18px;color:var(--ink-soft);
font-size:13.5px;overflow-wrap:anywhere}
.row-between{display:flex;justify-content:space-between;align-items:center;
flex-wrap:wrap;gap:10px;min-width:0}
.meta-inline{display:flex;align-items:center;gap:12px;flex-wrap:wrap;
font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}
@media(max-width:720px){
.topbar-inner{padding:10px 14px;gap:8px}
main{padding:20px 14px 56px}.card{padding:16px}
.grid-2{grid-template-columns:1fr}
.ledger-strip{grid-template-columns:repeat(2,minmax(0,1fr))}
.ledger-cell+.ledger-cell{border-left:0;border-top:1px solid var(--line)}
.ledger-cell:nth-child(even){border-left:1px solid var(--line)}
.ledger-cell:nth-child(2){border-top:0}
.list-row{flex-direction:column;gap:10px}
.list-row-actions{width:100%}
.account{grid-template-columns:24px minmax(0,1fr)}.field{grid-column:2}
.actions{flex-direction:column;align-items:stretch}
.actions button,.actions .btn{width:100%}
.filters{flex-direction:column}
.filters input,.filters select{width:100%;flex:1 1 auto}}
"""

_SHARED_JS = """
function formatLocal(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const diffSec = Math.round((Date.now() - d.getTime()) / 1000);
  const absStr = d.toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit'
  });
  if (diffSec >= 0 && diffSec < 60) return absStr + ' (just now)';
  if (diffSec >= 60 && diffSec < 3600) {
    return absStr + ' (' + Math.floor(diffSec / 60) + 'm ago)';
  }
  if (diffSec >= 3600 && diffSec < 86400) {
    return absStr + ' (' + Math.floor(diffSec / 3600) + 'h ago)';
  }
  return absStr;
}
function hydrateLocalTimes() {
  for (const el of document.querySelectorAll('.local-time')) {
    if (el.dataset.iso) el.textContent = formatLocal(el.dataset.iso);
  }
}
async function parseJsonSafe(response) {
  const text = await response.text();
  if (!text) return {};
  try { return JSON.parse(text); } catch (err) { return null; }
}
async function safeFetchJson(url, options, onStatus) {
  const delays = [1500, 3000];
  for (let attempt = 0; attempt <= delays.length; attempt += 1) {
    try {
      const response = await fetch(url, options || {});
      const transient =
        response.status === 502 ||
        response.status === 503 ||
        response.status === 504;
      const data = await parseJsonSafe(response);
      if (transient && data === null && attempt < delays.length) {
        if (onStatus) {
          onStatus(attempt === 0
            ? 'Waking server\u2026'
            : 'Still waking server, retrying\u2026');
        }
        await new Promise(resolve => setTimeout(resolve, delays[attempt]));
        continue;
      }
      return {
        ok: response.ok && data !== null,
        status: response.status,
        data: data || {},
        parseError: data === null
      };
    } catch (err) {
      if (attempt < delays.length) {
        if (onStatus) {
          onStatus(attempt === 0
            ? 'Waking server\u2026'
            : 'Still waking server, retrying\u2026');
        }
        await new Promise(resolve => setTimeout(resolve, delays[attempt]));
        continue;
      }
      return { ok: false, status: 0, data: {}, networkError: true };
    }
  }
  return { ok: false, status: 0, data: {}, networkError: true };
}
"""


_DASHBOARD_HUB_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Spend Dashboard — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="csrf-token" content="{{ csrf_token }}">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
</head>
<body>
{{ nav_html|safe }}
<main>
  <div class="page-header">
    <div class="page-header-main">
      <h1>Spend Dashboard</h1>
      <p class="page-meta">
        {% if report_meta.exists %}
          Report updated
          <span class="local-time" data-iso="{{ report_meta.updated_at }}">
            {{ report_meta.updated_at|human_time }}</span>
        {% else %}
          No spend report generated yet
        {% endif %}
        &middot;
        {% if last_scrape_at %}
          Last bank sync
          <span class="local-time" data-iso="{{ last_scrape_at }}">
            {{ last_scrape_at|human_time }}</span>
          {% if scrape_is_fresh %}
            &middot; <span class="ok">Up to date</span>
          {% endif %}
        {% else %}
          No bank sync recorded yet
        {% endif %}
      </p>
    </div>
    <div>
      {% if report_meta.exists %}
        <a class="btn primary" href="/reports/spend_profile.html">
          Open Spend Report</a>
      {% else %}
        <a class="btn primary disabled" aria-disabled="true"
          href="/reports/spend_profile.html">Open Spend Report</a>
      {% endif %}
    </div>
  </div>

  <section class="card">
    <div class="row-between">
      <h2 style="margin:0">Sync &amp; Reports</h2>
      {% if outlier_meta.exists %}
        <a class="link-quiet" href="/reports/outliers.csv">
          Download Outliers CSV</a>
      {% endif %}
    </div>
    <div class="actions">
      <button class="{{ 'primary' if not report_meta.exists else 'secondary' }}"
        id="btn-sync-report">Sync &amp; Refresh Report</button>
      <button class="secondary" id="btn-run-scrape">Sync banks</button>
      <button class="secondary" id="btn-run-generate">Rebuild report</button>
      <button class="secondary" id="btn-stop-poll" hidden>
        Stop Polling</button>
    </div>
    {% set show_banner = scrape_status.active or generate_status.active
      or scrape_status.state == 'failed'
      or generate_status.state == 'failed' %}
    <div id="job-banner" class="banner muted" aria-live="polite"
      {% if not show_banner %}hidden{% endif %}></div>
  </section>

  <section class="card">
    <div class="row-between">
      <h2 style="margin:0">Connected Banks</h2>
      <div class="meta-inline">
        <span>{{ quota.used }} / {{ quota.standard_limit }} used &middot;
          {{ quota.reserved }} reserved</span>
        <a class="link-quiet" href="/plaid/connections">Manage</a>
        <a class="link-quiet" href="/plaid/connect">Connect bank</a>
      </div>
    </div>
    {% if state_error %}
      <div class="notice">
        Could not load bank connections from Google Sheets right now.
      </div>
    {% endif %}
    {% if not connections %}
      <p class="muted" style="margin:12px 0 0">No bank connections yet.</p>
      <div class="actions">
        <a class="btn secondary" href="/plaid/connect">Connect a bank</a>
      </div>
    {% else %}
      <div class="list-rows">
        {% for conn in connections %}
          <div class="list-row">
            <div class="list-row-main">
              <div class="list-row-title">
                <strong>
                  {{ conn.institution_name or 'Connected Institution' }}
                </strong>
                <span class="status-badge {{ conn.status_kind }}">
                  <span class="status-dot"></span>{{ conn.status_label }}
                </span>
              </div>
              <div class="subtle">
                {{ conn.accounts|join(', ') or 'No accounts selected' }}
              </div>
              {% if conn.last_sync_at %}
                <div class="subtle">Last sync
                  <span class="local-time" data-iso="{{ conn.last_sync_at }}">
                    {{ conn.last_sync_at|human_time }}</span>
                </div>
              {% endif %}
              {% if conn.error_message %}
                <div class="danger" style="font-size:13px;margin-top:4px">
                  {{ conn.error_message }}
                </div>
              {% endif %}
            </div>
            <div class="list-row-actions">
              {% if conn.can_review %}
                <a class="btn secondary" href="/plaid/review/{{ conn.id }}">
                  {{ 'Retry merge' if conn.status == 'merging'
                     else 'Review import' }}
                </a>
              {% endif %}
              {% if conn.can_reconnect %}
                {% if conn.last_error %}
                  <a class="btn secondary" href="/plaid/reauth/{{ conn.id }}">
                    Reconnect</a>
                {% else %}
                  <a class="link-quiet" href="/plaid/reauth/{{ conn.id }}">
                    Reconnect</a>
                {% endif %}
              {% endif %}
            </div>
          </div>
        {% endfor %}
      </div>
    {% endif %}
  </section>

  <section class="card">
    <h2>Outliers &amp; Top Merchants Explorer</h2>
    <div class="filters">
      <input id="explorer-search" type="search"
        placeholder="Search merchant, category, or date…">
      <select id="explorer-view" aria-label="Explorer view">
        <option value="outliers">Outlier Transactions</option>
        <option value="merchants">Top Merchants</option>
      </select>
    </div>
    <div id="explorer-meta" class="subtle">Loading…</div>
    <div class="table-wrap">
      <table id="explorer-table"><thead></thead><tbody></tbody></table>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
hydrateLocalTimes();

const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const banner = document.getElementById('job-banner');
const stopBtn = document.getElementById('btn-stop-poll');
const jobBtnIds = ['btn-sync-report', 'btn-run-scrape', 'btn-run-generate'];
const jobButtons = jobBtnIds.map(id => document.getElementById(id));
const initialScrape = {{ scrape_status|tojson }};
const initialGenerate = {{ generate_status|tojson }};
let pollTimer = null;
let pollGen = 0;
let chainReport = false;

function setBanner(text, cls) {
  banner.hidden = false;
  banner.textContent = text;
  banner.className = 'banner ' + (cls || 'muted');
}
function setBusy(busy) {
  jobButtons.forEach(b => b.disabled = busy);
  stopBtn.hidden = !busy;
}
function stopPolling() {
  pollGen += 1;
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  setBusy(false);
}
function humanProgress(jobType, state) {
  if (jobType === 'scrape') {
    return state === 'running'
      ? 'Checking bank accounts…'
      : 'Waking sync worker…';
  }
  return state === 'running'
    ? 'Building spend report…'
    : 'Starting report build…';
}
stopBtn.addEventListener('click', () => {
  chainReport = false;
  stopPolling();
  setBanner('Stopped tracking. Background work may still finish.', 'muted');
});

async function startJob(jobType) {
  stopPolling();
  setBusy(true);
  const myGen = pollGen;
  setBanner(humanProgress(jobType, 'queued'), 'muted');
  const res = await safeFetchJson(
    '/' + jobType,
    { method: 'POST', headers: {'X-CSRF-Token': csrfToken} },
    msg => { if (myGen === pollGen) setBanner(msg, 'muted'); }
  );
  if (myGen !== pollGen) return;
  const p = res.data;
  if (res.status === 409 && (p.state === 'queued' || p.state === 'running')) {
    setBanner(humanProgress(jobType, p.state), 'muted');
    pollJob(jobType, myGen);
    return;
  }
  if (!res.ok) {
    chainReport = false;
    stopPolling();
    const fallback = res.networkError
      ? 'Could not reach server. Please retry.'
      : 'Could not start job (HTTP ' + res.status + ').';
    setBanner(p.error || fallback, 'err');
    return;
  }
  if (['skipped', 'succeeded', 'failed'].includes(p.state)) {
    handleTerminal(jobType, p);
    return;
  }
  setBanner(humanProgress(jobType, p.state), 'muted');
  pollJob(jobType, myGen);
}

function handleTerminal(jobType, p) {
  stopPolling();
  if (p.state === 'succeeded' || p.state === 'skipped') {
    if (jobType === 'scrape' && chainReport) {
      chainReport = false;
      const prefix = p.state === 'skipped'
        ? 'Banks already up to date. '
        : 'Banks synced. ';
      setBanner(prefix + 'Building spend report…', 'ok');
      startJob('generate');
      return;
    }
    const when = formatLocal(p.last_successful_at || p.finished_at);
    const label = jobType === 'scrape'
      ? (p.state === 'skipped' ? 'Banks already up to date' : 'Banks synced')
      : 'Report updated';
    setBanner(label + (when ? ' · ' + when : ''), 'ok');
    if (jobType === 'generate') loadExplorer();
    return;
  }
  chainReport = false;
  const label = jobType === 'scrape' ? 'Bank sync failed' : 'Report failed';
  setBanner(label + (p.error ? ': ' + p.error : '.'), 'err');
}

function pollJob(jobType, gen) {
  const deadline = Date.now() + 12 * 60 * 1000;
  let errors = 0;
  async function tick() {
    if (gen !== pollGen) return;
    if (Date.now() > deadline) {
      chainReport = false;
      stopPolling();
      setBanner('Stopped tracking after 12 minutes. Refresh to check.', 'muted');
      return;
    }
    try {
      const r = await fetch('/' + jobType + '/status');
      const p = await parseJsonSafe(r);
      if (gen !== pollGen) return;
      if (r.status === 502 || r.status === 503 || r.status === 504 || !p) {
        throw new Error('waking');
      }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      errors = 0;
      if (p.state === 'queued' || p.state === 'running') {
        setBanner(humanProgress(jobType, p.state), 'muted');
        pollTimer = setTimeout(tick, 3000);
        return;
      }
      handleTerminal(jobType, p);
    } catch (err) {
      errors += 1;
      if (errors > 4) {
        chainReport = false;
        stopPolling();
        setBanner('Lost contact with server. Refresh to check status.', 'err');
        return;
      }
      if (err.message === 'waking') {
        setBanner('Still waking server, retrying…', 'muted');
      }
      pollTimer = setTimeout(tick, 3000 * errors);
    }
  }
  pollTimer = setTimeout(tick, 3000);
}

if (initialScrape && initialScrape.active) {
  setBusy(true);
  setBanner(humanProgress('scrape', initialScrape.state), 'muted');
  pollJob('scrape', pollGen);
} else if (initialGenerate && initialGenerate.active) {
  setBusy(true);
  setBanner(humanProgress('generate', initialGenerate.state), 'muted');
  pollJob('generate', pollGen);
} else if (initialScrape && initialScrape.state === 'failed') {
  setBanner(
    'Last bank sync failed'
      + (initialScrape.error ? ': ' + initialScrape.error : '.'),
    'err'
  );
} else if (initialGenerate && initialGenerate.state === 'failed') {
  setBanner(
    'Last report build failed'
      + (initialGenerate.error ? ': ' + initialGenerate.error : '.'),
    'err'
  );
}

document.getElementById('btn-sync-report').addEventListener('click', () => {
  chainReport = true;
  startJob('scrape');
});
document.getElementById('btn-run-scrape').addEventListener('click', () => {
  chainReport = false;
  startJob('scrape');
});
document.getElementById('btn-run-generate').addEventListener('click', () => {
  chainReport = false;
  startJob('generate');
});

function formatAmt(val) {
  const n = Number(val || 0);
  const abs = Math.abs(n).toLocaleString(undefined, {
    minimumFractionDigits: 2, maximumFractionDigits: 2
  });
  return (n < 0 ? '-$' : '$') + abs;
}

let explorerGen = 0;
let searchDebounce = null;
async function loadExplorer() {
  explorerGen += 1;
  const myGen = explorerGen;
  const view = document.getElementById('explorer-view').value;
  const q = document.getElementById('explorer-search').value.trim();
  const meta = document.getElementById('explorer-meta');
  const table = document.getElementById('explorer-table');
  const thead = table.querySelector('thead');
  const tbody = table.querySelector('tbody');
  const params = new URLSearchParams();
  if (q) params.set('q', q);
  params.set('limit', '25');
  const res = await safeFetchJson(
    '/api/' + view + '?' + params.toString(),
    {},
    msg => { if (myGen === explorerGen) meta.textContent = msg; }
  );
  if (myGen !== explorerGen) return;
  if (!res.ok) {
    meta.textContent = 'Could not load explorer data.';
    return;
  }
  const data = res.data;
  thead.textContent = '';
  tbody.textContent = '';
  if (!data.available) {
    meta.textContent = 'No outlier report yet — run Rebuild report above.';
    return;
  }
  const items = view === 'outliers' ? (data.rows || []) : (data.merchants || []);
  meta.textContent = items.length
    ? 'Showing ' + items.length + ' of ' + data.total
    : 'No matching transactions.';
  const cols = view === 'outliers'
    ? ['Date', 'Merchant', 'Category', 'Account', 'Amount']
    : ['Merchant', 'Categories', 'Count', 'Latest', 'Total'];
  const numCols = view === 'outliers' ? new Set([4]) : new Set([2, 4]);
  const hr = document.createElement('tr');
  cols.forEach((c, idx) => {
    const th = document.createElement('th');
    th.textContent = c;
    if (numCols.has(idx)) th.className = 'num';
    hr.appendChild(th);
  });
  thead.appendChild(hr);
  items.forEach(item => {
    const tr = document.createElement('tr');
    const vals = view === 'outliers'
      ? [
          item.Date || '',
          item.Merchant || '',
          item.Category || '',
          item.Account || '',
          formatAmt(item.Amount)
        ]
      : [
          item.merchant,
          (item.categories || []).join(', '),
          String(item.count),
          item.latest_date || '',
          formatAmt(item.total_amount)
        ];
    vals.forEach((v, idx) => {
      const td = document.createElement('td');
      td.textContent = v;
      if (numCols.has(idx)) td.className = 'num';
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
}

document.getElementById('explorer-view').addEventListener('change', loadExplorer);
document.getElementById('explorer-search').addEventListener('input', () => {
  if (searchDebounce) clearTimeout(searchDebounce);
  searchDebounce = setTimeout(loadExplorer, 250);
});
loadExplorer();
</script>
</body>
</html>
"""


_PLAID_CONNECTIONS_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Plaid Connections — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="csrf-token" content="{{ csrf_token }}">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
</head>
<body>
{{ nav_html|safe }}
<main>
  <div class="page-header">
    <div class="page-header-main">
      <h1>Manage Plaid connections</h1>
      <p class="page-meta">
        {{ quota.used }} / {{ quota.standard_limit }} used &middot;
        {{ quota.reserved }} reserved
      </p>
    </div>
    <div>
      <a class="btn primary" href="/plaid/connect">Connect new bank</a>
    </div>
  </div>
  <p class="lede">Disconnecting revokes Plaid access and frees a connection
  slot. Existing Sheet transactions remain unless you choose to remove
  imported Plaid rows.</p>

  <div id="result" class="banner muted" aria-live="polite" hidden></div>

  {% if link_in_progress %}
    <section class="card">
      <h2>Unfinished connection</h2>
      <p class="muted">A connection flow is already open. Finish it, or cancel
      it before starting another.</p>
      <div class="actions">
        <button class="danger-btn" id="btn-cancel-link">
          Cancel unfinished connection</button>
      </div>
    </section>
  {% endif %}

  {% if not connections %}
    <section class="card">
      <p class="muted" style="margin:0">No Plaid connections stored.</p>
      <div class="actions">
        <a class="btn primary" href="/plaid/connect">
          Connect your first bank</a>
      </div>
    </section>
  {% endif %}

  {% for connection in connections %}
    <section class="card">
      <div class="row-between">
        <div class="list-row-title">
          <strong>
            {{ connection.institution_name or 'Connected Institution' }}
          </strong>
          <span class="status-badge {{ connection.status_kind }}">
            <span class="status-dot"></span>{{ connection.status_label }}
          </span>
        </div>
        {% if connection.last_sync_at %}
          <span class="subtle">Last sync
            <span class="local-time" data-iso="{{ connection.last_sync_at }}">
              {{ connection.last_sync_at|human_time }}</span>
          </span>
        {% endif %}
      </div>
      {% if connection.accounts %}
        <ul class="accounts">
          {% for account in connection.accounts %}<li>{{ account }}</li>
          {% endfor %}
        </ul>
      {% endif %}
      {% if connection.error_message %}
        <p class="danger" style="margin:10px 0 0">{{ connection.error_message }}
        </p>
      {% endif %}
      {% if connection.status == 'merging' %}
        <div class="notice">This connection stopped during initial merge. You
        can safely retry the merge from the review page, or remove it if
        stalled.</div>
      {% endif %}
      <div class="actions">
        {% if connection.can_review %}
          <a class="btn primary" href="/plaid/review/{{ connection.id }}">
            {{ 'Retry initial merge' if connection.status == 'merging'
               else 'Review staged import' }}
          </a>
        {% endif %}
        {% if connection.can_reconnect %}
          <a class="btn secondary" href="/plaid/reauth/{{ connection.id }}">
            Reconnect account access</a>
        {% endif %}
      </div>
      {% if connection.can_remove %}
        <details class="disclosure">
          <summary>Disconnect this bank…</summary>
          <div class="disclosure-body">
            <label class="option" for="delete-{{ connection.id }}">
              <input type="checkbox" id="delete-{{ connection.id }}"
                {% if not connection.can_delete_rows %}disabled{% endif %}>
              <span>Also remove imported Plaid rows for these accounts
                (legacy and manual rows stay).</span>
            </label>
            {% if not connection.can_delete_rows %}
              <p class="subtle">This connection predates item-level import
              tracking, so its existing Sheet rows will be retained for
              safety.</p>
            {% endif %}
            <div class="actions" style="margin-top:10px">
              <button class="danger-btn js-remove-connection"
                data-item-id="{{ connection.id }}">
                Disconnect and free Item slot
              </button>
            </div>
          </div>
        </details>
      {% else %}
        <p class="danger" style="margin:12px 0 0">This connection is actively
        merging right now and cannot be removed yet.</p>
      {% endif %}
    </section>
  {% endfor %}

  <section class="card">
    <details class="disclosure" style="margin-top:0;padding-top:0;border-top:0">
      <summary>Maintenance: Repair a missed Toyota payment</summary>
      <div class="disclosure-body">
        <p class="muted" style="margin:0 0 10px">Checks the 90-day Plaid window
        for the known StarOne Toyota ACH debit and adds only a missing matching
        payment. Existing rows remain unchanged.</p>
        <button class="secondary" id="btn-backfill-toyota">
          Backfill missed Toyota payment</button>
      </div>
    </details>
  </section>
</main>
<script>
{{ shared_js|safe }}
hydrateLocalTimes();

const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const flowId = {{ flow_id|tojson }};
const resultEl = document.getElementById('result');

function showResult(msg, cls) {
  resultEl.hidden = false;
  resultEl.textContent = msg;
  resultEl.className = 'banner ' + (cls || 'muted');
  resultEl.scrollIntoView({behavior: 'smooth', block: 'nearest'});
}

const cancelBtn = document.getElementById('btn-cancel-link');
if (cancelBtn) {
  cancelBtn.addEventListener('click', async () => {
    cancelBtn.disabled = true;
    const res = await safeFetchJson(
      '/plaid/link/cancel',
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': csrfToken
        },
        body: JSON.stringify({flow_id: flowId})
      },
      msg => showResult(msg, 'muted')
    );
    if (res.ok) { location.reload(); return; }
    showResult(res.data.error || 'Could not cancel connection.', 'err');
    cancelBtn.disabled = false;
  });
}

for (const btn of document.querySelectorAll('.js-remove-connection')) {
  btn.addEventListener('click', async () => {
    const id = btn.dataset.itemId;
    const checkbox = document.getElementById('delete-' + id);
    const removeRows = Boolean(checkbox && checkbox.checked);
    const detail = removeRows
      ? ' Imported Plaid rows for these accounts will also be removed.'
      : ' Existing Sheet rows will remain.';
    if (!confirm('Disconnect this Plaid connection?' + detail)) return;
    btn.disabled = true;
    showResult('Disconnecting Plaid connection…', 'muted');
    const path = '/plaid/connections/' + encodeURIComponent(id) + '/remove';
    const res = await safeFetchJson(
      path + window.location.search,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': csrfToken
        },
        body: JSON.stringify({remove_transactions: removeRows})
      },
      msg => showResult(msg, 'muted')
    );
    const msg = res.data.message || res.data.error
      || (res.networkError
        ? 'Network error while disconnecting.'
        : 'Could not disconnect.');
    showResult(msg, res.ok ? 'ok' : 'err');
    if (res.ok) { location.reload(); return; }
    btn.disabled = false;
  });
}

const backfillBtn = document.getElementById('btn-backfill-toyota');
if (backfillBtn) {
  backfillBtn.addEventListener('click', async () => {
    backfillBtn.disabled = true;
    showResult('Checking 90-day Plaid window for Toyota payment…', 'muted');
    const url = '/plaid/backfill/toyota' + window.location.search;
    const res = await safeFetchJson(
      url,
      { method: 'POST', headers: {'X-CSRF-Token': csrfToken} },
      msg => showResult(msg, 'muted')
    );
    const msg = res.data.message || res.data.error
      || (res.networkError
        ? 'Network error during backfill.'
        : 'Could not backfill.');
    showResult(msg, res.ok ? 'ok' : 'err');
    backfillBtn.disabled = false;
  });
}
</script>
</body>
</html>
"""


_PLAID_CONNECT_CONFLICT_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Action Required — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
</head>
<body>
{{ nav_html|safe }}
<main>
  <section class="card">
    <h1>Action required before connecting</h1>
    <p class="lede">{{ error }}</p>
    <div id="status" class="banner muted" aria-live="polite" hidden></div>
    <div class="actions">
      {% if link_in_progress %}
        <button class="danger-btn" id="btn-cancel">
          Cancel unfinished connection</button>
      {% endif %}
      {% if use_reserve_required %}
        <a class="btn primary" href="/plaid/connect?use_reserve=1">
          Use reserved Item slot</a>
      {% endif %}
      <a class="btn secondary" href="/plaid/connections">
        Manage Plaid connections</a>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
const cancelBtn = document.getElementById('btn-cancel');
if (cancelBtn) {
  cancelBtn.addEventListener('click', async () => {
    cancelBtn.disabled = true;
    const s = document.getElementById('status');
    const res = await safeFetchJson(
      '/plaid/link/cancel',
      {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({flow_id: {{ flow_id|tojson }}})
      },
      msg => { s.hidden = false; s.textContent = msg; }
    );
    if (res.ok) { location.href = '/plaid/connect'; return; }
    s.hidden = false;
    s.className = 'banner err';
    s.textContent = res.data.error || 'Could not cancel open flow.';
    cancelBtn.disabled = false;
  });
}
</script>
</body>
</html>
"""


_PLAID_CONNECT_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Connect Bank — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
</head>
<body>
{{ nav_html|safe }}
<main>
  <section class="card">
    <h1>Connect a financial institution</h1>
    <p class="lede">Using {{ quota.used }} of {{ quota.standard_limit }}
    standard slots ({{ quota.reserved }} reserved). Initial imports are staged
    for review before writing to Google Sheets.</p>
    <div id="status" class="banner muted" aria-live="polite" hidden></div>
    <div class="actions" id="actions">
      <button class="primary" id="connect">Connect Plaid account</button>
      <a class="btn secondary" href="/plaid/connections">Manage connections</a>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
const statusEl = document.getElementById('status');
const connectBtn = document.getElementById('connect');
const actionsEl = document.getElementById('actions');

function setStatus(msg, cls) {
  statusEl.hidden = false;
  statusEl.className = 'banner ' + (cls || 'muted');
  statusEl.textContent = msg;
}

async function exchange(public_token, metadata) {
  connectBtn.disabled = true;
  setStatus('Saving connection and preparing review…', 'muted');
  const inst = (metadata && metadata.institution && metadata.institution.name)
    || '';
  const res = await safeFetchJson(
    '/plaid/exchange',
    {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        public_token,
        institution_name: inst,
        flow_id: {{ flow_id|tojson }}
      })
    },
    msg => setStatus(msg, 'muted')
  );
  setStatus(
    res.ok
      ? 'Connected. Review accounts and staged transactions before approving.'
      : (res.data.error || 'Could not connect.'),
    res.ok ? 'ok' : 'err'
  );
  if (res.ok) {
    const review = document.createElement('a');
    review.className = 'btn primary';
    review.href = (res.data.review_url || '/plaid/review')
      + window.location.search;
    review.textContent = 'Review staged import';
    actionsEl.insertBefore(review, actionsEl.firstChild);
  } else {
    connectBtn.disabled = false;
  }
}

const handler = Plaid.create({
  token: {{ token|tojson }},
  receivedRedirectUri: {{ redirect_uri|tojson }},
  onSuccess: exchange,
  onExit: async err => {
    await safeFetchJson('/plaid/link/cancel', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({flow_id: {{ flow_id|tojson }}})
    });
    setStatus(err ? 'Link was not completed.' : 'Link cancelled.', 'muted');
  }
});
connectBtn.addEventListener('click', () => handler.open());
</script>
</body>
</html>
"""


_PLAID_REVIEW_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Review Import — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="csrf-token" content="{{ csrf_token }}">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
</head>
<body>
{{ nav_html|safe }}
<main>
  <div class="page-header">
    <div class="page-header-main">
      <h1>Review import{% if institution_name %} from {{ institution_name }}
        {% endif %}</h1>
      <p class="lede" style="margin-bottom:0">This 90-day import is staged only.
      Saving account choices recalculates the preview; approving is the only
      action that writes rows to Google Sheets.</p>
    </div>
  </div>

  {% if item_status == 'merging' %}
    <div class="notice">
      An earlier merge did not finish. Because merging is idempotent, you can
      safely click <strong>Retry initial merge</strong> below to complete it.
    </div>
  {% endif %}

  <section class="ledger-strip" aria-label="Import summary">
    <div class="ledger-cell">
      <b>{{ review.matched_overlap }}</b><span>Already in Sheet</span>
    </div>
    <div class="ledger-cell">
      <b>{{ review.plaid_only_candidates }}</b><span>New candidates</span>
    </div>
    <div class="ledger-cell">
      <b>{{ review.ambiguous_matches }}</b><span>Ambiguous matches</span>
    </div>
    <div class="ledger-cell">
      <b>{{ review.account_mapping_gaps }}</b><span>Mapping gaps</span>
    </div>
  </section>

  <section class="card">
    <h2>Pre-merge safety summary</h2>
    <p class="lede">
      {{ safety.candidate_debit_count }} debit
      {{ 'purchase' if safety.candidate_debit_count == 1 else 'purchases' }},
      totaling
      <span class="tabular">{{ safety.candidate_debit_total|currency }}</span>,
      {{ 'is' if safety.candidate_debit_count == 1 else 'are' }} ready to add.
      {{ safety.candidate_credit_count }}
      {{ 'credit or refund' if safety.candidate_credit_count == 1
         else 'credits and refunds' }}, totaling
      <span class="tabular">{{ safety.candidate_credit_total|currency }}</span>,
      {{ 'remains' if safety.candidate_credit_count == 1 else 'remain' }} after
      filtering.
    </p>
    {% if excluded_total %}
      {% set excl_verb = 'staged row was' if excluded_total == 1
         else 'staged rows were' %}
      <p class="notice">{{ excluded_total }} {{ excl_verb }} excluded by
      spending rules and will not be written.</p>
    {% endif %}
    {% if safety.duplicate_mappings %}
      <p class="notice">Approval is blocked: these account names are already
      connected by another active Plaid connection:
      {{ safety.duplicate_mappings|join(", ") }}. Deselect the duplicate
      account before approving.</p>
    {% endif %}
  </section>

  <section class="card">
    <h2>Review transactions</h2>
    {% if candidates %}
      <h3>New candidates (showing {{ candidates|length }} of
      {{ candidates_total }})</h3>
      <div class="table-wrap"><table>
        <thead><tr>
          <th>Date</th><th>Merchant</th><th>Category</th><th>Account</th>
          <th class="num">Amount</th>
        </tr></thead>
        <tbody>
          {% for row in candidates %}
            <tr>
              <td class="tabular">{{ row.date }}</td>
              <td>{{ row.merchant }}</td>
              <td>{{ row.category }}</td>
              <td>{{ row.account }}</td>
              <td class="num">{{ row.amount|currency }}</td>
            </tr>
          {% endfor %}
        </tbody>
      </table></div>
    {% endif %}
    {% if overlaps %}
      <h3>Matched overlaps — not added (showing {{ overlaps|length }} of
      {{ overlaps_total }})</h3>
      <div class="table-wrap"><table>
        <thead><tr>
          <th>Date</th><th>Merchant</th><th>Category</th><th>Account</th>
          <th class="num">Amount</th>
        </tr></thead>
        <tbody>
          {% for row in overlaps %}
            <tr>
              <td class="tabular">{{ row.date }}</td>
              <td>{{ row.merchant }}</td>
              <td>{{ row.category }}</td>
              <td>{{ row.account }}</td>
              <td class="num">{{ row.amount|currency }}</td>
            </tr>
          {% endfor %}
        </tbody>
      </table></div>
    {% endif %}
    {% if excluded %}
      <h3>Excluded (not added) — showing {{ excluded|length }} of
      {{ excluded_total }}</h3>
      <div class="table-wrap"><table>
        <thead><tr>
          <th>Date</th><th>Merchant</th><th>Category</th><th>Reason</th>
          <th class="num">Amount</th>
        </tr></thead>
        <tbody>
          {% for row in excluded %}
            <tr>
              <td class="tabular">{{ row.date }}</td>
              <td>{{ row.merchant }}</td>
              <td>{{ row.category }}</td>
              <td>{{ row.reason }}</td>
              <td class="num">{{ row.amount|currency }}</td>
            </tr>
          {% endfor %}
        </tbody>
      </table></div>
    {% endif %}
    {% if not candidates and not overlaps and not excluded %}
      <p class="muted">No selected transactions in the initial window.</p>
    {% endif %}
  </section>

  <section class="card">
    <h2>Choose accounts and Sheet names</h2>
    <p class="lede">Pick an existing Sheet account label, or enter a new
    one.</p>
    {% for account in accounts %}
      <div class="account">
        <input type="checkbox" id="acct-{{ account.id }}"
          class="account-toggle" value="{{ account.id }}"
          {% if account.selected %}checked{% endif %}
          {% if item_status == 'merging' %}disabled{% endif %}>
        <div>
          <label class="plaid-name" for="acct-{{ account.id }}">
            {{ account.plaid_name }}
          </label>
          <div class="subtle">
            {% if account.mask %}Ending in {{ account.mask }} &middot;
            {% endif %}
            {{ account.type|title }}
            {% if account.subtype %} &middot; {{ account.subtype|title }}
            {% endif %}
          </div>
        </div>
        <div class="field">
          <label for="map-{{ account.id }}">Use in Sheet as</label>
          <select id="map-{{ account.id }}" class="mapping-picker"
            data-account="{{ account.id }}"
            {% if item_status == 'merging' %}disabled{% endif %}>
            {% for name in known_accounts %}
              <option value="{{ name }}"
                {% if name == account.canonical_name %}selected{% endif %}>
                {{ name }}
              </option>
            {% endfor %}
            <option value="__custom__"
              {% if account.canonical_name not in known_accounts %}selected
              {% endif %}>Use a new name…</option>
          </select>
          <input class="mapping custom-name" data-account="{{ account.id }}"
            aria-label="Custom account name for {{ account.plaid_name }}"
            {% if item_status == 'merging' %}disabled{% endif %}
            {% if account.canonical_name not in known_accounts %}
              value="{{ account.canonical_name }}"
              placeholder="New Sheet account name"
            {% else %}
              value="" hidden placeholder="New Sheet account name"
            {% endif %}>
        </div>
      </div>
    {% endfor %}
    {% if item_status != 'merging' %}
      <div class="actions">
        <button class="secondary" id="selection">Save account choices</button>
        <span id="dirty-hint" class="muted" hidden>
          Unsaved account changes — save before approving.
        </span>
      </div>
    {% endif %}
  </section>

  <section class="card">
    <h2>Approve merge</h2>
    <div class="notice">Approve only after confirming the selected accounts and
    candidate count. This appends only non-overlapping Plaid
    transactions.</div>
    <div id="result" class="banner muted" aria-live="polite" hidden></div>
    <div class="actions">
      <button class="primary" id="approve"
        {% if safety.approval_blocked %}disabled{% endif %}>
        {{ 'Retry initial merge' if item_status == 'merging'
           else 'Approve initial merge' }}
      </button>
      <a class="btn secondary" href="/plaid/connections">Back to Connections</a>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
const csrfToken = document.querySelector('meta[name="csrf-token"]').content;
const approvalBlocked = {{ safety.approval_blocked|tojson }};
const resultEl = document.getElementById('result');
const dirtyHint = document.getElementById('dirty-hint');
const approveBtn = document.getElementById('approve');
const saveBtn = document.getElementById('selection');
const APPROVAL_POLL_MAX_MS = 10 * 60 * 1000;
const APPROVAL_POLL_MAX_ERRORS = 5;
let isDirty = false;
let approvalPollTimer = null;
let approvalPollGen = 0;

function setResult(msg, cls) {
  resultEl.hidden = false;
  resultEl.textContent = msg;
  resultEl.className = 'banner ' + (cls || 'muted');
}

function markDirty() {
  isDirty = true;
  if (dirtyHint) dirtyHint.hidden = false;
  approveBtn.disabled = true;
}

function selected() {
  return [...document.querySelectorAll('.account-toggle:checked')]
    .map(x => x.value);
}

function mappings() {
  const values = {};
  for (const picker of document.querySelectorAll('.mapping-picker')) {
    const custom = picker.parentElement.querySelector('.custom-name');
    const chosen = picker.value === '__custom__' ? custom.value : picker.value;
    values[picker.dataset.account] = chosen;
  }
  return values;
}

for (const box of document.querySelectorAll('.account-toggle')) {
  box.addEventListener('change', markDirty);
}
for (const picker of document.querySelectorAll('.mapping-picker')) {
  picker.addEventListener('change', () => {
    const custom = picker.parentElement.querySelector('.custom-name');
    custom.hidden = picker.value !== '__custom__';
    if (!custom.hidden) custom.focus();
    markDirty();
  });
}
for (const input of document.querySelectorAll('.custom-name')) {
  input.addEventListener('input', markDirty);
}

if (saveBtn) {
  saveBtn.addEventListener('click', async () => {
    saveBtn.disabled = true;
    setResult('Saving account choices and recalculating…', 'muted');
    const url = '/plaid/selection/{{ item_id }}' + window.location.search;
    const res = await safeFetchJson(
      url,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': csrfToken
        },
        body: JSON.stringify({
          account_ids: selected(),
          account_mappings: mappings()
        })
      },
      msg => setResult(msg, 'muted')
    );
    const msg = res.data.message || res.data.error
      || (res.networkError
        ? 'Network error while saving choices.'
        : 'Could not save.');
    setResult(msg, res.ok ? 'ok' : 'err');
    if (res.ok) { location.reload(); return; }
    saveBtn.disabled = false;
  });
}

function stopApprovalPoll() {
  approvalPollGen += 1;
  if (approvalPollTimer) {
    clearTimeout(approvalPollTimer);
    approvalPollTimer = null;
  }
}

const approvalStatusUrl = '/plaid/approve/{{ item_id }}/status';
function startApprovalPoll() {
  stopApprovalPoll();
  const myGen = approvalPollGen;
  const deadline = Date.now() + APPROVAL_POLL_MAX_MS;
  let errors = 0;

  async function tick() {
    if (myGen !== approvalPollGen) return;
    if (Date.now() > deadline) {
      stopApprovalPoll();
      approveBtn.disabled = false;
      setResult(
        'Stopped checking merge status after 10 minutes. Refresh to verify.',
        'muted'
      );
      return;
    }
    try {
      const r = await fetch(approvalStatusUrl + window.location.search);
      if (r.status === 403 || r.status === 404) {
        stopApprovalPoll();
        return;
      }
      const p = await parseJsonSafe(r);
      if (myGen !== approvalPollGen) return;
      if (r.status === 502 || r.status === 503 || r.status === 504 || !p) {
        throw new Error('waking');
      }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      errors = 0;
      if (p.state === 'active') {
        stopApprovalPoll();
        approveBtn.disabled = true;
        setResult(
          'Merged successfully. You may return to Connections or Dashboard.',
          'ok'
        );
        return;
      }
      if (p.state !== 'merging') {
        stopApprovalPoll();
        approveBtn.disabled = false;
        setResult(
          'Merge did not finish. You can safely retry below.',
          'err'
        );
        return;
      }
      approvalPollTimer = setTimeout(tick, 5000);
    } catch (err) {
      errors += 1;
      if (errors >= APPROVAL_POLL_MAX_ERRORS) {
        stopApprovalPoll();
        approveBtn.disabled = false;
        setResult(
          'Lost contact checking merge status. Refresh before retrying.',
          'err'
        );
        return;
      }
      if (err.message === 'waking') {
        setResult('Still waking server, checking merge status…', 'muted');
      }
      approvalPollTimer = setTimeout(tick, 5000 * errors);
    }
  }
  approvalPollTimer = setTimeout(tick, 5000);
}

approveBtn.addEventListener('click', async () => {
  if (isDirty || approvalBlocked) return;
  approveBtn.disabled = true;
  setResult('Merging safely into Google Sheets…', 'muted');
  startApprovalPoll();
  try {
    const url = '/plaid/approve/{{ item_id }}' + window.location.search;
    const r = await fetch(url, {
      method: 'POST',
      headers: {'X-CSRF-Token': csrfToken}
    });
    const p = await parseJsonSafe(r);
    if (p === null) {
      setResult(
        'Connection interrupted. Checking merge status…',
        'muted'
      );
      return;
    }
    stopApprovalPoll();
    const msg = p.message || p.error || 'Could not approve.';
    setResult(msg, r.ok ? 'ok' : 'err');
    if (!r.ok) approveBtn.disabled = false;
  } catch (err) {
    setResult(
      'Connection interrupted. Do not retry yet; checking merge status…',
      'muted'
    );
  }
});
</script>
</body>
</html>
"""


_PLAID_REAUTH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Reconnect Bank — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
</head>
<body>
{{ nav_html|safe }}
<main>
  <section class="card">
    <h1>Reconnect bank access</h1>
    <p class="lede">Sign in through Plaid to restore access to your existing
    accounts without changing your history.</p>
    <div id="status" class="banner muted" aria-live="polite">
      Launching Plaid Link…
    </div>
    <div class="actions">
      <a class="btn secondary" href="/plaid/connections">
        Back to Manage Plaid connections</a>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
const statusEl = document.getElementById('status');
Plaid.create({
  token: {{ token|tojson }},
  onSuccess: async () => {
    statusEl.textContent = 'Verifying restored account access…';
    const res = await safeFetchJson(
      '/plaid/reauth/complete',
      {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({flow_id: {{ flow_id|tojson }}})
      },
      msg => { statusEl.textContent = msg; }
    );
    statusEl.className = 'banner ' + (res.ok ? 'ok' : 'err');
    statusEl.textContent =
      res.data.message || res.data.error || 'Could not reconnect.';
  },
  onExit: async () => {
    await safeFetchJson('/plaid/link/cancel', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({flow_id: {{ flow_id|tojson }}})
    });
    statusEl.className = 'banner muted';
    statusEl.textContent = 'Return to Manage Plaid connections to reconnect.';
  }
}).open();
</script>
</body>
</html>
"""


_PLAID_OAUTH_REDIRECT_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Resuming Authentication — My Transactions</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
{{ favicon_tag|safe }}
<style>{{ shared_css|safe }}</style>
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
</head>
<body>
{{ nav_html|safe }}
<main>
  <section class="card">
    <h1>Resuming bank authentication…</h1>
    <div id="status" class="banner muted" aria-live="polite">
      Completing bank sign-in…
    </div>
    <div class="actions" id="actions">
      <a class="btn secondary" href="/plaid/connections">
        Manage Plaid connections</a>
    </div>
  </section>
</main>
<script>
{{ shared_js|safe }}
const statusEl = document.getElementById('status');
const actionsEl = document.getElementById('actions');
const isReauth = {{ is_reauth|tojson }};

async function exchange(public_token, metadata) {
  statusEl.textContent = isReauth
    ? 'Verifying restored access…'
    : 'Staging initial import…';
  const inst = (metadata && metadata.institution && metadata.institution.name)
    || '';
  const body = JSON.stringify({
    public_token,
    institution_name: inst,
    flow_id: {{ flow_id|tojson }}
  });
  let response = null;
  let result = null;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      response = await fetch({{ completion_path|tojson }}, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body
      });
      result = await parseJsonSafe(response);
      const transient =
        response.status === 502 ||
        response.status === 503 ||
        response.status === 504;
      if (transient && result === null && attempt < 2) {
        statusEl.textContent = attempt === 0
          ? 'Waking server…'
          : 'Still waking server, retrying…';
        await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
        continue;
      }
      break;
    } catch (err) {
      if (attempt < 2) {
        statusEl.textContent = 'Waking server…';
        await new Promise(resolve => setTimeout(resolve, 1500 * (attempt + 1)));
        continue;
      }
      statusEl.className = 'banner err';
      statusEl.textContent = 'Network error while completing connection.';
      return;
    }
  }
  const ok = Boolean(response && response.ok && result !== null);
  const payload = result || {};
  statusEl.className = 'banner ' + (ok ? 'ok' : 'err');
  statusEl.textContent =
    payload.message || payload.error || 'Could not complete connection.';
  if (ok) {
    const nextLink = document.createElement('a');
    nextLink.className = 'btn primary';
    nextLink.href = isReauth
      ? '/plaid/connections'
      : (payload.review_url || '/plaid/review');
    nextLink.textContent = isReauth
      ? 'Return to Plaid Connections'
      : 'Review staged import';
    actionsEl.insertBefore(nextLink, actionsEl.firstChild);
  }
}

Plaid.create({
  token: {{ token|tojson }},
  receivedRedirectUri: window.location.href,
  onSuccess: exchange,
  onExit: async () => {
    await safeFetchJson('/plaid/link/cancel', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({flow_id: {{ flow_id|tojson }}})
    });
    statusEl.className = 'banner muted';
    statusEl.textContent = 'Return to Manage Plaid connections to reconnect.';
  }
}).open();
</script>
</body>
</html>
"""
