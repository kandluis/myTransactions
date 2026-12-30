import json
import os
from typing import Any, Dict, NamedTuple, Optional

from google.oauth2 import service_account

import config
import utils


class Credentials(NamedTuple):
    """Holds credential information needed to successfully run the scraper.

    Properties:
      username: The username associated with the PC account.
      password: The password for the PC account.
      sheets: The credentials for the service account for Google Sheets.
    """

    username: str
    password: str
    sheets: service_account.Credentials


def _spreadsheet_id() -> str:
    """Return optional SPREADSHEET_ID configured for least-privilege Sheets access."""
    return os.getenv("SPREADSHEET_ID", "").strip()


def _google_scopes() -> tuple[str, ...]:
    """Use sheets-only scope when SPREADSHEET_ID is set, else include Drive."""
    if _spreadsheet_id():
        return ("https://www.googleapis.com/auth/spreadsheets",)
    return (
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    )


def _getGoogleCredentials() -> service_account.Credentials:
    """Loads the Google Service Account credentials to access Google Sheets."""
    credentials_string = os.getenv("GOOGLE_SHEETS_CREDENTIALS")
    if not credentials_string:
        raise utils.ScraperError("Missing GOOGLE_SHEETS_CREDENTIALS environment var.")
    try:
        service_info: Dict[str, Any] = json.loads(credentials_string)
    except json.JSONDecodeError as exc:
        raise utils.ScraperError(
            "Invalid GOOGLE_SHEETS_CREDENTIALS JSON payload."
        ) from exc
    if not isinstance(service_info, dict):
        raise utils.ScraperError(
            "GOOGLE_SHEETS_CREDENTIALS must decode to a JSON object."
        )
    return service_account.Credentials.from_service_account_info(
        service_info, scopes=_google_scopes()
    )


def open_spreadsheet(client: Any, title: Optional[str] = None) -> Any:
    """Open the configured Google Sheet by SPREADSHEET_ID when set, else by title."""
    spreadsheet_id = _spreadsheet_id()
    if spreadsheet_id:
        return client.open_by_key(spreadsheet_id)
    return client.open(title or config.GLOBAL.WORKSHEET_TITLE)


def GetCredentials() -> Credentials:
    """Retrieves the credentials for logging into Empower and Google Sheets."""
    username = os.getenv("ACCOUNT_USERNAME")
    if not username:
        raise utils.ScraperError(
            "Unable to find username from var %s!" % "ACCOUNT_USERNAME"
        )
    password = os.getenv("PASSWORD")
    if not password:
        raise utils.ScraperError("Unable to find password from var %s!" % "PASSWORD")
    sheets_creds = _getGoogleCredentials()
    return Credentials(
        username=username,
        password=password,
        sheets=sheets_creds,
    )


def GetGoogleCredentials() -> service_account.Credentials:
    """Return Sheets credentials without requiring legacy Empower secrets."""
    return _getGoogleCredentials()
