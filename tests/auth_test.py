import auth
import pytest
import utils
from _pytest.monkeypatch import MonkeyPatch

from google.oauth2 import service_account


def test_get_credentials_invalid(test_env: MonkeyPatch) -> None:
    # Delete any of keys raises an error.
    for key in ("ACCOUNT_USERNAME", "PASSWORD", "GOOGLE_SHEETS_CREDENTIALS"):
        with test_env.context() as m, pytest.raises(utils.ScraperError):
            m.delenv(key)
            auth.GetCredentials()


def test_credentials_success(
    test_env: MonkeyPatch, test_creds: service_account.Credentials
) -> None:
    assert auth.GetCredentials() == auth.Credentials(
        username="TEST_USERNAME",
        password="TEST_PASSWORD",
        sheets=test_creds,
    )


def test_get_google_credentials_invalid_json_raises_scraper_error(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("GOOGLE_SHEETS_CREDENTIALS", "{not-valid-json-secret")
    with pytest.raises(utils.ScraperError, match="Invalid GOOGLE_SHEETS_CREDENTIALS"):
        auth.GetGoogleCredentials()


def test_get_google_credentials_uses_sheets_only_scope_with_spreadsheet_id(
    monkeypatch: MonkeyPatch, mocker
) -> None:
    monkeypatch.setenv("GOOGLE_SHEETS_CREDENTIALS", '{"type": "service_account"}')
    monkeypatch.setenv("SPREADSHEET_ID", "sheet-abc-123")
    factory = mocker.patch.object(
        auth.service_account.Credentials, "from_service_account_info"
    )

    auth.GetGoogleCredentials()

    assert factory.call_args.kwargs["scopes"] == (
        "https://www.googleapis.com/auth/spreadsheets",
    )


def test_open_spreadsheet_uses_id_when_configured(
    monkeypatch: MonkeyPatch, mocker
) -> None:
    client = mocker.MagicMock()
    monkeypatch.setenv("SPREADSHEET_ID", "sheet-xyz-999")
    auth.open_spreadsheet(client)
    client.open_by_key.assert_called_once_with("sheet-xyz-999")
    client.open.assert_not_called()

    monkeypatch.delenv("SPREADSHEET_ID", raising=False)
    client.reset_mock()
    auth.open_spreadsheet(client, title="Custom Sheet")
    client.open.assert_called_once_with("Custom Sheet")
    client.open_by_key.assert_not_called()
