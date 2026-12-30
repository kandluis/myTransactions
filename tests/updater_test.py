from pathlib import Path
import runpy
import sys
from unittest.mock import MagicMock

import pandas as pd
import pytest
from _pytest.monkeypatch import MonkeyPatch
from google.oauth2 import service_account

import updater
import utils


def test_updater_dry_run_isolated(
    test_env: MonkeyPatch,
    test_creds: service_account.Credentials,
    mockSheet: MagicMock,
    mocker,
    tmp_path: Path,
) -> None:
    test_env.chdir(tmp_path)
    sheets_client = mocker.MagicMock()
    sheets_client.open.return_value = mockSheet
    mocker.patch.object(updater.pygsheets, "authorize", return_value=sheets_client)

    updater.main(["--dry_run"])

    output_csv = tmp_path / "transactions_updated.csv"
    assert output_csv.exists()
    df = pd.read_csv(output_csv)
    assert not df.empty


def test_updater_write_works_without_empower_creds_and_preserves_freshness(
    test_env: MonkeyPatch,
    test_creds: service_account.Credentials,
    mockSheet: MagicMock,
    mocker,
    tmp_path: Path,
) -> None:
    test_env.chdir(tmp_path)
    test_env.delenv("ACCOUNT_USERNAME", raising=False)
    test_env.delenv("PASSWORD", raising=False)
    sheets_client = mocker.MagicMock()
    sheets_client.open.return_value = mockSheet
    mocker.patch.object(updater.pygsheets, "authorize", return_value=sheets_client)
    lock_spy = mocker.spy(updater.scraper, "acquire_scrape_lock")
    spy_update = mocker.spy(updater.remote, "UpdateGoogleSheet")

    updater.main([])

    lock_spy.assert_called_once()
    spy_update.assert_called_once()
    assert spy_update.call_args.kwargs["mark_scrape_success"] is False
    assert spy_update.call_args.kwargs["previous_transaction_count"] is not None


def test_updater_enforces_max_drop_rows(
    test_env: MonkeyPatch,
    test_creds: service_account.Credentials,
    mocker,
    tmp_path: Path,
) -> None:
    test_env.chdir(tmp_path)
    rows = [
        {
            "Date": "2026-06-01",
            "Merchant": "Transfer",
            "Amount": -10.0,
            "Category": "Transfer",
            "Account": "Card",
            "ID": f"id-{i}",
            "Description": "Transfer",
        }
        for i in range(10)
    ]
    ws = mocker.MagicMock()
    ws.get_as_df.return_value = pd.DataFrame(rows)
    sheet = mocker.MagicMock()
    sheet.worksheet_by_title.return_value = ws
    sheets_client = mocker.MagicMock()
    sheets_client.open.return_value = sheet
    mocker.patch.object(updater.pygsheets, "authorize", return_value=sheets_client)

    with pytest.raises(utils.ScraperError, match="Refusing to overwrite"):
        updater.main(["--max-drop-rows", "5"])


def test_main_entrypoint(
    test_env: MonkeyPatch,
    test_creds: service_account.Credentials,
    mockSheet: MagicMock,
    mocker,
    tmp_path: Path,
) -> None:
    test_env.chdir(tmp_path)
    test_env.setattr(sys, "argv", ["updater.py", "--dry_run"])
    sheets_client = mocker.MagicMock()
    sheets_client.open.return_value = mockSheet
    mocker.patch.object(updater.pygsheets, "authorize", return_value=sheets_client)

    runpy.run_module("updater", run_name="__main__")

    assert (tmp_path / "transactions_updated.csv").exists()
