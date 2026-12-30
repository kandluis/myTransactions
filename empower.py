import json
import logging
import os
import re
import shlex
import subprocess
import sys
from datetime import date, datetime
from typing import Any, Mapping, Self, cast
from urllib.parse import urljoin

import requests
from dateutil.relativedelta import relativedelta
from requests.utils import cookiejar_from_dict, dict_from_cookiejar

from empower_types import (
    AccountsData,
    Response,
    TransactionData,
)

logger = logging.getLogger(__name__)

DEFAULT_HTTP_TIMEOUT_SECONDS = 45
SMS_COMMAND_TIMEOUT_SECONDS = 30


class PersonalCapitalSessionExpiredException(RuntimeError):
    pass


class PersonalCapitalCloudflareChallengeException(RuntimeError):
    """Raised when Cloudflare challenges an Empower API request."""


def _summarize_sp_header_errors(sp_header: Mapping[str, Any]) -> str:
    """Return a concise, token-free summary of Empower spHeader errors."""
    errors = sp_header.get("errors", [])
    if not isinstance(errors, list) or not errors:
        return "unknown error"
    parts = []
    for err in errors[:3]:
        if isinstance(err, dict):
            code = err.get("code", "unknown")
            message = str(err.get("message", "")).strip()
            parts.append(f"code={code}" + (f" ({message[:120]})" if message else ""))
    return "; ".join(parts) or "unknown error"


class PersonalCapital:
    _ROOT_URL: str = "https://pc-api.empower-retirement.com"
    _USER_AGENT: str = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/98.0.4758.102 Safari/537.36"
    )

    _csrf: str | None
    _email: str | None  # Only set on successful login.
    session: requests.Session

    def __init__(self) -> None:
        self._csrf = None
        self._email = None
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": PersonalCapital._USER_AGENT})

    def save_session(self, path: str) -> None:
        """Saves the current session to a restricted JSON file (0600)."""
        payload = {
            "cookies": dict_from_cookiejar(self.session.cookies),
            "csrf": self._csrf,
            "email": self._email,
        }
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f)
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        logger.info("Session saved to %s", path)

    def load_session(self, path: str) -> bool:
        """Loads a JSON session from a file. Returns True if successful."""
        if not os.path.exists(path):
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict) or not isinstance(data.get("cookies"), dict):
                raise ValueError("Invalid session JSON shape")
            self.session.cookies = cookiejar_from_dict(data["cookies"])
            self._csrf = data.get("csrf")
            self._email = data.get("email")
            logger.info("Session loaded from %s", path)
            return True
        except Exception as e:
            logger.error("Failed to load session from %s: %s", path, e)
            return False

    def _api_request(
        self,
        method: str,
        path: str,
        data: Mapping[str, str] | None = None,
        check_success: bool = True,
    ) -> Response:
        request_data: dict[str, Any] = dict(data or {})
        request_data.update({"csrf": self._csrf, "apiClient": "WEB"})
        response = self.session.request(
            method=method,
            url=urljoin(PersonalCapital._ROOT_URL + "/", path.lstrip("/")),
            data=request_data,
            timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
        )
        resp_txt = response.text

        self._raise_for_cloudflare_challenge(response, path)

        is_json_resp = re.match(
            "text/json|application/json", response.headers.get("content-type", "")
        )

        if response.status_code != requests.codes.ok or not is_json_resp:
            body_preview = " ".join(resp_txt.split())[:500]
            logger.error(
                "Empower API request failed: path=%s status=%s content_type=%s "
                "body_preview=%r",
                path,
                response.status_code,
                response.headers.get("content-type", ""),
                body_preview,
            )
            raise RuntimeError(
                f"Empower API request for {path} failed with HTTP "
                f"{response.status_code}."
            )

        json_res: Response = json.loads(resp_txt)

        if check_success and not json_res["spHeader"].get("success", False):
            sp_header = json_res["spHeader"]
            errors = sp_header.get("errors", [])
            resp_code = errors[0].get("code") if errors else None
            summary = _summarize_sp_header_errors(sp_header)
            if resp_code == 201:
                self._csrf = None
                raise PersonalCapitalSessionExpiredException(
                    f"Login session expired: {summary}"
                )
            raise RuntimeError(f"API request failed: {summary}")

        return json_res

    @staticmethod
    def _raise_for_cloudflare_challenge(response: requests.Response, path: str) -> None:
        if response.headers.get("cf-mitigated", "").lower() != "challenge":
            return

        ray_id = response.headers.get("cf-ray", "unknown")
        logger.warning(
            "Empower API request was challenged by Cloudflare: path=%s "
            "status=%s ray=%s",
            path,
            response.status_code,
            ray_id,
        )
        raise PersonalCapitalCloudflareChallengeException(
            "Empower is presenting a Cloudflare browser challenge, so automated "
            f"API access is unavailable (HTTP {response.status_code}, "
            f"Ray {ray_id}). Retry the session diagnostic later; do not repeatedly "
            "retry the scrape."
        )

    def is_logged_in(self) -> bool:
        """Returns true if logged in."""
        if self._email is None:
            return False

        try:
            self.get_account_data()
            return True
        except PersonalCapitalSessionExpiredException:
            return False

    def get_transaction_data(
        self,
        start_date: date | None,
        end_date: date | None = None,
    ) -> TransactionData:
        effective_end = (
            end_date
            if end_date is not None
            else (datetime.now() + relativedelta(months=1))
        )
        resp = self._api_request(
            "post",
            path="/api/transaction/getUserTransactions",
            data={
                "startDate": start_date.strftime("%Y-%m-%d") if start_date else "",
                "endDate": effective_end.strftime("%Y-%m-%d"),
            },
        )
        return cast(TransactionData, resp["spData"])

    def get_account_data(self) -> AccountsData:
        resp = self._api_request("post", "/api/newaccount/getAccounts2")
        return cast(AccountsData, resp["spData"])

    def _read_sms_code(self) -> str:
        """Obtain the 2FA SMS code from env, safe command, or interactive TTY."""
        sms_code = os.getenv("SMS_CODE")
        if not sms_code:
            sms_command = os.getenv("SMS_COMMAND")
            if sms_command:
                try:
                    cmd_args = shlex.split(sms_command)
                    if cmd_args:
                        sms_code = (
                            subprocess.check_output(
                                cmd_args,
                                shell=False,
                                timeout=SMS_COMMAND_TIMEOUT_SECONDS,
                            )
                            .decode()
                            .strip()
                        )
                except (
                    subprocess.CalledProcessError,
                    subprocess.TimeoutExpired,
                    OSError,
                    ValueError,
                ) as e:
                    logger.error("SMS_COMMAND failed: %s", e)

        if not sms_code:
            if not sys.stdin or not sys.stdin.isatty():
                raise RuntimeError(
                    "SMS authentication required, but no non-interactive SMS code "
                    "source is configured. Set SMS_CODE or SMS_COMMAND, or refresh "
                    "the saved session."
                )
            sms_code = input("Enter SMS code: ")
        return sms_code

    def _perform_sms_challenge(self, bind_device: bool) -> None:
        challenge_endpoint = "/api/credential/challengeSmsFreemium"
        challenge_data = {
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "bindDevice": str(bind_device).lower(),
        }
        self._api_request("post", challenge_endpoint, challenge_data)

        sms_code = self._read_sms_code()

        auth_sms_endpoint = "/api/credential/authenticateSmsFreemium"
        auth_sms_data = {
            "code": sms_code,
            "challengeReason": "DEVICE_AUTH",
            "challengeMethod": "OP",
            "bindDevice": str(bind_device).lower(),
        }
        self._api_request("post", auth_sms_endpoint, auth_sms_data)

    def login(
        self,
        email: str,
        password: str,
    ) -> Self:
        """
        Login using API calls.

        Args:
            email: The email (username) to use for logging in.
            password: The password for the account. Unencrypted.

        Returns:
            Instance of class after logging in.
        """
        # Step 1: Initial Authentication
        auth_url = (
            "https://pc-api.empower-retirement.com/api/auth/multiauth/noauth/"
            "authenticate"
        )
        auth_payload = {
            "deviceFingerPrint": "f48762cc9379ddfb9bcd07c8d3cce772",
            "userAgent": PersonalCapital._USER_AGENT,
            "language": "en-US",
            "hasLiedLanguages": False,
            "hasLiedResolution": False,
            "hasLiedOs": False,
            "hasLiedBrowser": False,
            "userName": email,
            "password": password,
            "flowName": "mfa",
            "accu": "MYERIRA",
        }
        response = self.session.post(
            auth_url,
            json=auth_payload,
            timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
        )
        self._raise_for_cloudflare_challenge(
            response, "/api/auth/multiauth/noauth/authenticate"
        )
        response.raise_for_status()
        auth_response = response.json()

        if not auth_response.get("success"):
            status = auth_response.get("status") or auth_response.get("error", "failed")
            raise RuntimeError(f"Initial authentication failed: {status}")

        id_token = auth_response.get("idToken")
        if not id_token:
            raise RuntimeError("Could not get idToken from auth response")

        # Step 2: Token Authentication
        token_auth_endpoint = "/api/credential/authenticateToken"
        resp = self._api_request(
            "post",
            token_auth_endpoint,
            data={"idToken": id_token},
            check_success=False,
        )

        sp_header = resp.get("spHeader", {})
        if sp_header.get("success") is True:
            self._email = email
            self._csrf = sp_header.get("csrf")
            return self

        errors = sp_header.get("errors", [])
        auth_required = any(
            e.get("code") == 200
            and "Authorization required" in str(e.get("message", ""))
            for e in errors
        )

        if not auth_required:
            summary = _summarize_sp_header_errors(sp_header)
            raise RuntimeError(
                f"Token authentication failed for an unexpected reason: {summary}"
            )

        self._csrf = sp_header.get("csrf")
        if not self._csrf:
            raise RuntimeError("Could not get CSRF token from token auth response")

        self._perform_sms_challenge(bind_device=True)
        self._email = email

        return self
