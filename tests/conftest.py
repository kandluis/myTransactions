import json
import os
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock

import pandas as pd
import pytest
from _pytest.monkeypatch import MonkeyPatch
from google.oauth2 import service_account

import auth
import empower

_FIXTURES_DIR = Path(__file__).resolve().parent

_ENV_VARS = [
    "MFA_TOKEN",
]

_PRODUCTION_ENV_PREFIXES = (
    "PLAID_",
    "FLY_",
    "REPORT_",
)

_PRODUCTION_ENV_KEYS = (
    "FLASK_SESSION_SECRET",
    "SESSION_FILE_PATH",
    "SPREADSHEET_ID",
    "SCRAPER_MACHINE_ID",
    "SCRAPE_LOCK_FILE",
    "SCRAPE_FRESHNESS_SECONDS",
    "SCRAPE_JOB_STALE_SECONDS",
    "SCRAPE_WORKER_START_GRACE_SECONDS",
    "SMS_CODE",
    "SMS_COMMAND",
    "MFA_TOKEN",
)

_REQUIRED_ENV_KEYS: dict[str, str] = {
    "ACCOUNT_USERNAME": "TEST_USERNAME",
    "PASSWORD": "TEST_PASSWORD",
    # This needs to be valid JSON.
    "GOOGLE_SHEETS_CREDENTIALS": """{
      "key" : "value",
      "key2" : "value2"
    }""",
}


@pytest.fixture(autouse=True)
def isolate_production_env(monkeypatch: MonkeyPatch) -> None:
    """Clear local .env / production env vars so tests never leak live config."""
    for key in list(os.environ):
        if key in _PRODUCTION_ENV_KEYS or key.startswith(_PRODUCTION_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def test_creds(monkeypatch: MonkeyPatch, mocker) -> service_account.Credentials:
    google_creds = service_account.Credentials(
        "signer", "service_account_email", "token_uri"
    )
    monkeypatch.setattr(
        auth.service_account.Credentials,
        "from_service_account_info",
        lambda *args, **kwargs: google_creds,
    )
    mocker.patch.object(
        empower.PersonalCapital, "_api_request", return_value=mocker.MagicMock()
    )
    return google_creds


@pytest.fixture()
def test_env(monkeypatch: MonkeyPatch) -> Iterator[MonkeyPatch]:
    """Mocks out a default environment and yields the monkeypatch."""
    for key, value in _REQUIRED_ENV_KEYS.items():
        monkeypatch.setenv(key, value)

    for envName in _ENV_VARS:
        monkeypatch.delenv(envName, raising=False)

    yield monkeypatch


@pytest.fixture()
def mockApi(mocker) -> MagicMock:
    with (_FIXTURES_DIR / "txns.json").open("r", encoding="utf-8") as f:
        txn_response = json.load(f)

    _MOCK_ACCOUNTS = {
        "accounts": [
            {
                "name": "Amazon Store Card",
                "balance": 0.0,
                "closedDate": "",
                "accountType": "Credit",
            },
            {
                "name": "Amazon Store",
                "balance": 40723.74,
                "closedDate": "",
                "accountType": "Credit",
            },
            {
                "name": "Investment_101",
                "balance": 17950.9,
                "closedDate": "",
                "accountType": "Stock",
            },
            {
                "name": "Roth IRA",
                "balance": 32873.9,
                "closedDate": "",
                "accountType": "Roth",
            },
            {
                "name": "LendingClub",
                "balance": 957.39,
                "closedDate": "",
                "accountType": "Loan",
            },
            # Will be dropped because it's not active.
            {
                "name": "Closed Stock Account",
                "balance": 100.0,
                "closedDate": "2022-10-01",
                "accountType": "Stock",
            },
            {
                "name": "Brokerage Account",
                "balance": 0.0,
                "closedDate": "",
                "accountType": "Stock",
            },
            {
                "name": "Brokerage Account - Luis",
                "balance": 0.0,
                "closedDate": "",
                "accountType": "Stock",
            },
            {
                "name": "Traditional IRA",
                "balance": 0.0,
                "closedDate": "",
                "accountType": "IRA",
            },
        ]
    }

    mockApi = mocker.MagicMock()
    mockApi.get_transaction_data.return_value = txn_response
    mockApi.get_account_data.return_value = _MOCK_ACCOUNTS

    return mockApi


@pytest.fixture()
def mockSheet(mocker) -> MagicMock:
    old_txns = pd.read_csv(_FIXTURES_DIR / "old_txns.csv")
    mockWs = mocker.MagicMock()
    mockWs.get_as_df.return_value = old_txns
    mockSheet = mocker.MagicMock()
    mockSheet.worksheet_by_title.return_value = mockWs
    return mockSheet
