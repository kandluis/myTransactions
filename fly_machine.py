"""Minimal Fly Machines API client for starting the one-shot scraper worker."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.5)
_TRANSIENT_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_STOPPING_RETRY_STATUS_CODES: frozenset[int] = frozenset({412})
_MAX_LOG_BODY_CHARS = 300


class FlyMachineError(RuntimeError):
    """An actionable failure while dispatching work to the scraper Machine."""


def is_configured() -> bool:
    """Return whether this service can dispatch a run to the scraper Machine."""
    return bool(os.getenv("FLY_API_TOKEN") and os.getenv("SCRAPER_MACHINE_ID"))


def _machine_config() -> tuple[str, str, str, str]:
    token = os.getenv("FLY_API_TOKEN", "")
    machine_id = os.getenv("SCRAPER_MACHINE_ID", "")
    app_name = os.getenv("FLY_APP_NAME", "mint-scraper")
    api_host = os.getenv("FLY_API_HOSTNAME", "https://api.machines.dev").rstrip("/")
    if not token or not machine_id:
        raise FlyMachineError("The on-demand scraper worker is not configured")
    return token, machine_id, app_name, api_host


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _sanitize_text(raw: object, token: str) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.replace(token, "[redacted]") if token else raw
    return " ".join(cleaned.split())[:_MAX_LOG_BODY_CHARS]


def _is_retryable_status(status_code: int, *, allow_stopping_retry: bool) -> bool:
    if status_code in _TRANSIENT_STATUS_CODES:
        return True
    return allow_stopping_retry and status_code in _STOPPING_RETRY_STATUS_CODES


def _send_request(
    method: str,
    url: str,
    *,
    token: str,
    timeout: int,
    allow_stopping_retry: bool = False,
) -> requests.Response:
    headers = _auth_headers(token)
    caller = requests.post if method == "POST" else requests.get
    max_attempts = len(_RETRY_DELAYS) + 1
    for attempt in range(max_attempts):
        try:
            response = caller(url, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            logger.warning(
                "Fly Machines %s failed (attempt %d/%d): %s",
                method,
                attempt + 1,
                max_attempts,
                _sanitize_text(str(exc), token),
            )
            if attempt >= len(_RETRY_DELAYS):
                raise
            time.sleep(_RETRY_DELAYS[attempt])
            continue

        if _is_retryable_status(
            response.status_code, allow_stopping_retry=allow_stopping_retry
        ):
            logger.warning(
                "Fly Machines %s transient status=%s (attempt %d/%d) body=%r",
                method,
                response.status_code,
                attempt + 1,
                max_attempts,
                _sanitize_text(getattr(response, "text", ""), token),
            )
            if attempt < len(_RETRY_DELAYS):
                time.sleep(_RETRY_DELAYS[attempt])
                continue
        return response
    raise RuntimeError("Unreachable retry state")


def _extract_process_group(machine: dict[str, Any]) -> str:
    config_meta = (machine.get("config") or {}).get("metadata") or {}
    top_meta = machine.get("metadata") or {}
    return str(
        config_meta.get("fly_process_group") or top_meta.get("fly_process_group") or ""
    )


def _discover_scraper_machine_id(
    api_host: str, app_name: str, token: str
) -> Optional[str]:
    """Fallback lookup for the scraper Machine by fly_process_group metadata."""
    url = f"{api_host}/v1/apps/{app_name}/machines"
    try:
        response = _send_request("GET", url, token=token, timeout=10)
    except requests.RequestException:
        return None
    if not response.ok:
        logger.warning(
            "Fly machine discovery failed status=%s body=%r",
            response.status_code,
            _sanitize_text(getattr(response, "text", ""), token),
        )
        return None
    try:
        machines = response.json()
    except ValueError:
        return None
    if not isinstance(machines, list):
        return None
    for machine in machines:
        if not isinstance(machine, dict):
            continue
        if (
            _extract_process_group(machine) == "scraper"
            and machine.get("state") != "destroyed"
            and machine.get("id")
        ):
            return str(machine["id"])
    return None


def _resolve_on_not_found(
    method: str,
    suffix: str,
    *,
    api_host: str,
    app_name: str,
    machine_id: str,
    token: str,
    timeout: int,
    allow_stopping_retry: bool,
) -> Optional[requests.Response]:
    logger.warning(
        "Configured SCRAPER_MACHINE_ID=%s returned 404; attempting discovery",
        machine_id,
    )
    discovered = _discover_scraper_machine_id(api_host, app_name, token)
    if not discovered or discovered == machine_id:
        return None
    logger.info("Discovered scraper machine id=%s", discovered)
    url = f"{api_host}/v1/apps/{app_name}/machines/{discovered}{suffix}"
    return _send_request(
        method,
        url,
        token=token,
        timeout=timeout,
        allow_stopping_retry=allow_stopping_retry,
    )


def start_scraper_machine() -> None:
    """Start the stopped one-shot scraper Machine through Fly's Machines API."""
    token, machine_id, app_name, api_host = _machine_config()
    url = f"{api_host}/v1/apps/{app_name}/machines/{machine_id}/start"

    try:
        response = _send_request(
            "POST", url, token=token, timeout=20, allow_stopping_retry=True
        )
        if response.status_code == 404:
            fallback = _resolve_on_not_found(
                "POST",
                "/start",
                api_host=api_host,
                app_name=app_name,
                machine_id=machine_id,
                token=token,
                timeout=20,
                allow_stopping_retry=True,
            )
            if fallback is not None:
                response = fallback
    except requests.RequestException as exc:
        raise FlyMachineError("Could not start the on-demand scraper worker") from exc

    # A concurrent scheduled/manual start means the one-shot worker is already
    # booting or running and will consume the queued Sheet-backed job.
    if response.status_code in {200, 201, 202, 409}:
        return
    logger.warning(
        "Fly could not start scraper machine status=%s machine_id=%s body=%r",
        response.status_code,
        machine_id,
        _sanitize_text(getattr(response, "text", ""), token),
    )
    raise FlyMachineError(
        f"Fly could not start the on-demand scraper worker "
        f"(HTTP {response.status_code})"
    )


def scraper_machine_state() -> str:
    """Return the current state of the configured one-shot scraper Machine."""
    token, machine_id, app_name, api_host = _machine_config()
    url = f"{api_host}/v1/apps/{app_name}/machines/{machine_id}"

    try:
        response = _send_request("GET", url, token=token, timeout=10)
        if response.status_code == 404:
            fallback = _resolve_on_not_found(
                "GET",
                "",
                api_host=api_host,
                app_name=app_name,
                machine_id=machine_id,
                token=token,
                timeout=10,
                allow_stopping_retry=False,
            )
            if fallback is not None:
                response = fallback
    except requests.RequestException as exc:
        raise FlyMachineError("Could not check the on-demand scraper worker") from exc

    if not response.ok:
        logger.warning(
            "Fly machine status check failed status=%s machine_id=%s body=%r",
            response.status_code,
            machine_id,
            _sanitize_text(getattr(response, "text", ""), token),
        )
        raise FlyMachineError(
            f"Could not check the on-demand scraper worker "
            f"(HTTP {response.status_code})"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        logger.warning(
            "Fly machine status returned invalid JSON status=%s body=%r",
            response.status_code,
            _sanitize_text(getattr(response, "text", ""), token),
        )
        raise FlyMachineError("Could not check the on-demand scraper worker") from exc
    return str(payload.get("state", "unknown"))
