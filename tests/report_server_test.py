from datetime import datetime, timedelta, timezone
import gzip
import os
from pathlib import Path
import threading
import time

import pytest
import pandas as pd

import config
import plaid_source
import report_publisher
import report_server


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("REPORT_TOKEN", "test-token")
    monkeypatch.setenv("REPORT_BASE_URL", "http://localhost:8080")
    monkeypatch.setenv("REPORT_OUTPUT_DIR", str(tmp_path))
    return report_server.app.test_client()


@pytest.fixture(autouse=True)
def reset_job_registry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(report_server, "_current_job", None)
    monkeypatch.setattr(report_server, "_last_terminal_job", None)
    monkeypatch.setattr(report_server, "_current_scrape_job", None)
    monkeypatch.setattr(report_server, "_last_terminal_scrape_job", None)
    monkeypatch.setattr(report_server, "_scrape_status_cache_ts", 0.0)
    monkeypatch.setattr(report_server, "_scrape_status_cache_job", None)
    monkeypatch.setattr(report_server, "_outlier_csv_cache_key", None)
    monkeypatch.setattr(report_server, "_outlier_csv_cache_rows", ())
    monkeypatch.setattr(report_server, "_plaid_approval_lock", threading.Lock())
    monkeypatch.setattr(report_server, "_plaid_state_lock", threading.RLock())
    report_server._launch_nonces.clear()
    monkeypatch.setattr(report_server, "_load_durable_scrape_job", lambda: None)
    monkeypatch.setattr(report_server, "_save_durable_scrape_job", lambda _job: None)
    monkeypatch.setattr(report_server.fly_machine, "is_configured", lambda: True)
    monkeypatch.setattr(
        report_server.fly_machine, "start_scraper_machine", lambda: None
    )


def test_token_validation_accepts_correct_token_and_rejects_missing_or_wrong(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("REPORT_TOKEN", "test-token")

    assert report_server.is_authorized_token("test-token")
    assert not report_server.is_authorized_token(None)
    assert not report_server.is_authorized_token("wrong")


def test_health_is_public(client) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_review_accounts_displays_official_name_and_last_four() -> None:
    accounts = report_server._review_accounts(
        {
            "selected_account_ids": ["card"],
            "account_mappings": {"card": "Freedom Unlimited Belinda"},
            "account_original_names": {"card": "CREDIT CARD"},
            "account_details": {
                "card": {
                    "name": "CREDIT CARD",
                    "official_name": "Freedom Unlimited®",
                    "mask": "0940",
                    "type": "credit",
                    "subtype": "credit card",
                }
            },
        }
    )

    assert accounts == [
        {
            "id": "card",
            "plaid_name": "Freedom Unlimited®",
            "mask": "0940",
            "type": "credit",
            "subtype": "credit card",
            "canonical_name": "Freedom Unlimited Belinda",
            "selected": True,
        }
    ]


def test_review_context_explains_candidates_and_transfer_exclusions() -> None:
    item = {
        "selected_account_ids": ["account"],
        "account_mappings": {"account": "Card"},
        "pending_transactions": [
            {
                "account_id": "account",
                "transaction_id": "purchase",
                "date": "2026-08-01",
                "amount": 12.5,
                "merchant_name": "Coffee Shop",
                "name": "Coffee Shop",
            },
            {
                "account_id": "account",
                "transaction_id": "transfer",
                "date": "2026-08-02",
                "amount": -20.0,
                "merchant_name": "Incoming Transfer",
                "name": "Incoming Transfer",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            },
        ],
    }
    context = report_server._review_context(
        pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES),
        {"items": {"pending": item}},
        "pending",
        item,
    )

    assert context["review"]["plaid_only_candidates"] == 1
    assert context["candidates"][0]["merchant"] == "Coffee Shop"
    assert context["excluded"][0]["reason"] == "Incoming transfer"
    assert context["safety"]["candidate_debit_total"] == 12.5


def test_mapping_conflicts_detects_active_duplicate_account() -> None:
    state = {
        "items": {
            "active": {
                "status": "active",
                "selected_account_ids": ["old"],
                "account_mappings": {"old": "Chase Joint Checking"},
            },
            "pending": {
                "status": "pending_review",
                "selected_account_ids": ["new"],
                "account_mappings": {"new": "Chase Joint Checking"},
            },
        }
    }

    assert report_server._mapping_conflicts(
        state, "pending", state["items"]["pending"]
    ) == ["Chase Joint Checking"]


class _ApprovalStore:
    def __init__(self, state):
        self.state = state
        self.saves = 0

    def load(self):
        return self.state

    def save(self, state) -> None:
        self.state = state
        self.saves += 1


class _ApprovalWorksheet:
    def __init__(self, frame: pd.DataFrame):
        self.frame = frame

    def get_as_df(self, numerize=False) -> pd.DataFrame:
        return self.frame.copy()


class _ApprovalSheet:
    def __init__(self, frame: pd.DataFrame):
        self.raw = _ApprovalWorksheet(frame)

    def worksheet_by_title(self, title: str) -> _ApprovalWorksheet:
        assert title == config.GLOBAL.RAW_TRANSACTIONS_TITLE
        return self.raw


def _pending_approval_state(status: str = "pending_review") -> dict:
    return {
        "items": {
            "item": {
                "status": status,
                "access_token": "access-token",
                "selected_account_ids": ["account"],
                "account_mappings": {"account": "Amex"},
                "pending_transactions": [
                    {
                        "account_id": "account",
                        "transaction_id": "transaction",
                        "date": "2026-08-01",
                        "amount": 12.5,
                        "merchant_name": "Coffee Shop",
                        "name": "Coffee Shop",
                    }
                ],
            }
        }
    }


def test_plaid_approval_is_single_flight_and_idempotent(client, monkeypatch) -> None:
    store = _ApprovalStore(_pending_approval_state())
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    writes = []
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda _sheet, transactions, _accounts, **_kwargs: writes.append(transactions),
    )

    first = client.post("/plaid/approve/item?token=test-token")
    second = client.post("/plaid/approve/item?token=test-token")

    assert first.status_code == 200
    assert second.status_code == 200
    assert len(writes) == 1
    assert store.state["items"]["item"]["status"] == "active"
    assert store.state["items"]["item"]["pending_transactions"] == []


def test_plaid_approval_resumes_a_persisted_merge(client, monkeypatch) -> None:
    store = _ApprovalStore(_pending_approval_state("merging"))
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    flags: list[bool] = []
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda *_args, **kwargs: flags.append(bool(kwargs.get("mark_scrape_success"))),
    )

    response = client.post("/plaid/approve/item?token=test-token")
    status = client.get("/plaid/approve/item/status?token=test-token")

    assert response.status_code == 200
    assert status.get_json()["state"] == "active"
    assert flags == [False]


def test_plaid_approval_rejects_a_second_in_flight_request(client, monkeypatch) -> None:
    store = _ApprovalStore(_pending_approval_state())
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    assert report_server._plaid_approval_lock.acquire(blocking=False)

    response = client.post("/plaid/approve/item?token=test-token")

    report_server._plaid_approval_lock.release()
    assert response.status_code == 409
    assert response.get_json()["error_code"] == "approval_in_progress"


def test_plaid_approval_blocks_duplicate_active_account_mapping(
    client, monkeypatch
) -> None:
    state = _pending_approval_state()
    state["items"]["existing"] = {
        "status": "active",
        "selected_account_ids": ["other-account"],
        "account_mappings": {"other-account": "Amex"},
    }
    store = _ApprovalStore(state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    writes = []
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda *_: writes.append(True),
    )

    response = client.post("/plaid/approve/item?token=test-token")

    assert response.status_code == 409
    assert response.get_json()["error_code"] == "duplicate_account_mapping"
    assert writes == []
    assert store.state["items"]["item"]["status"] == "pending_review"


def test_plaid_review_renders_safety_summary_and_row_details(
    client, monkeypatch
) -> None:
    state = _pending_approval_state()
    state["items"]["item"]["pending_transactions"].append(
        {
            "account_id": "account",
            "transaction_id": "transfer",
            "date": "2026-08-02",
            "amount": -20.0,
            "merchant_name": "Incoming Transfer",
            "name": "Incoming Transfer",
            "personal_finance_category": {"primary": "TRANSFER_IN"},
        }
    )
    store = _ApprovalStore(state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)

    response = client.get("/plaid/review?token=test-token")

    assert response.status_code == 200
    assert b"Pre-merge safety summary" in response.data
    assert b"New candidates" in response.data
    assert b"Excluded (not added)" in response.data
    assert b"Incoming transfer" in response.data


def test_plaid_connections_lists_and_removes_an_item(client, monkeypatch) -> None:
    store = _ApprovalStore(_pending_approval_state("active"))
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    revoked = []

    class FakePlaidClient:
        def remove_item(self, access_token: str) -> None:
            revoked.append(access_token)

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)

    page = client.get("/plaid/connections?token=test-token")
    response = client.post(
        "/plaid/connections/item/remove?token=test-token",
        json={"remove_transactions": False},
    )

    assert page.status_code == 200
    assert b"Manage Plaid connections" in page.data
    assert response.status_code == 200
    assert response.get_json()["removed_transactions"] == 0
    assert revoked == ["access-token"]
    assert store.state["items"] == {}


@pytest.fixture
def reconnect_setup(client, monkeypatch, mocker):
    state = _pending_approval_state("active")
    state["items"]["item"].update(
        last_error="account_access_required",
        cursor="existing-cursor",
        imported_transaction_ids=["plaid:existing"],
    )
    store = _ApprovalStore(state)
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: object())
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "is_configured", lambda: True)
    api = mocker.patch.object(plaid_source, "PlaidClient").return_value
    api.create_link_token.return_value = {"link_token": "repair-link"}
    api.accounts.return_value = [{"account_id": "account"}]
    with client.session_transaction() as session:
        session["plaid_link_flow_id"] = "test-flow"
    return store, api


def test_reconnect_is_available_and_preserves_oauth_session(client, reconnect_setup):
    store, api = reconnect_setup
    page = client.get("/plaid/connections?token=test-token")
    assert b"Plaid cannot access the linked accounts" in page.data
    assert b"/plaid/reauth/item" in page.data
    assert b"token=test-token" not in page.data

    with client.session_transaction() as session:
        session["plaid_link_authorized"] = True
    response = client.get("/plaid/reauth/item?token=test-token")
    assert response.status_code == 200
    api.create_link_token.assert_called_once_with(update_access_token="access-token")
    with client.session_transaction() as session:
        assert session["plaid_link_token"] == "repair-link"
        assert session["plaid_reauth_item_id"] == "item"
        assert "plaid_link_authorized" not in session
    redirected = client.get("/plaid/oauth/redirect?oauth_state_id=bank-state")
    assert b'fetch("/plaid/reauth/complete"' in redirected.data
    assert b"repair-link" in redirected.data
    assert store.saves == 0


def test_initial_oauth_still_completes_via_exchange(client):
    with client.session_transaction() as session:
        session["plaid_link_token"] = "initial-link"
        session["plaid_link_authorized"] = True
    response = client.get("/plaid/oauth/redirect?oauth_state_id=bank-state")
    assert b'fetch("/plaid/exchange"' in response.data


def test_only_one_link_flow_can_run_and_stale_callbacks_are_rejected(
    client, reconnect_setup
):
    store, api = reconnect_setup
    store.state["items"]["other"] = dict(store.state["items"]["item"])
    assert client.get("/plaid/reauth/item?token=test-token").status_code == 200
    with client.session_transaction() as session:
        first_flow = session["plaid_link_flow_id"]
    assert client.get("/plaid/reauth/other?token=test-token").status_code == 409
    assert client.get("/plaid/connect?token=test-token").status_code == 409
    assert (
        client.post("/plaid/link/cancel", json={"flow_id": first_flow}).status_code
        == 200
    )
    assert client.get("/plaid/reauth/other?token=test-token").status_code == 200
    assert (
        client.post("/plaid/reauth/complete", json={"flow_id": first_flow}).status_code
        == 403
    )
    assert (
        client.post("/plaid/link/cancel", json={"flow_id": first_flow}).status_code
        == 403
    )
    with client.session_transaction() as session:
        assert session["plaid_reauth_item_id"] == "other"
    assert store.saves == 0
    api.accounts.assert_not_called()


@pytest.mark.parametrize("available", [[], [{"account_id": "replacement-id"}]])
def test_reconnect_does_not_clear_error_without_original_accounts(
    client, reconnect_setup, available
):
    store, api = reconnect_setup
    api.accounts.return_value = available
    with client.session_transaction() as session:
        session["plaid_reauth_item_id"] = "item"
    response = client.post("/plaid/reauth/complete", json={"flow_id": "test-flow"})
    assert response.status_code == 409
    assert response.get_json()["error_code"] == "account_access_required"
    assert store.state["items"]["item"]["last_error"] == "account_access_required"
    assert store.saves == 0
    with client.session_transaction() as session:
        assert session["plaid_reauth_item_id"] == "item"


def test_reconnect_does_not_clear_error_when_plaid_still_rejects_access(
    client, reconnect_setup
):
    store, api = reconnect_setup
    api.accounts.side_effect = plaid_source.PlaidError(
        "account_access_required", "Retry"
    )
    with client.session_transaction() as session:
        session["plaid_reauth_item_id"] = "item"
    response = client.post("/plaid/reauth/complete", json={"flow_id": "test-flow"})
    assert response.status_code == 502
    assert store.saves == 0
    assert store.state["items"]["item"]["last_error"] == "account_access_required"


def test_reconnect_verifies_access_without_changing_cursor_or_mappings(
    client, reconnect_setup
):
    store, api = reconnect_setup
    with client.session_transaction() as session:
        session["plaid_reauth_item_id"] = "item"
        session["plaid_link_token"] = "repair-link"
    response = client.post("/plaid/reauth/complete", json={"flow_id": "test-flow"})
    assert response.status_code == 200
    item = store.state["items"]["item"]
    assert item["last_error"] == ""
    assert item["cursor"] == "existing-cursor"
    assert item["selected_account_ids"] == ["account"]
    assert item["account_mappings"] == {"account": "Amex"}
    assert item["imported_transaction_ids"] == ["plaid:existing"]
    assert store.saves == 1
    api.sync.assert_not_called()
    with client.session_transaction() as session:
        assert "plaid_reauth_item_id" not in session
        assert "plaid_link_token" not in session


def test_reconnect_cannot_activate_an_unapproved_item(client, reconnect_setup):
    store, api = reconnect_setup
    store.state["items"]["item"]["status"] = "pending_review"
    assert client.get("/plaid/reauth/item?token=test-token").status_code == 409
    with client.session_transaction() as session:
        session["plaid_reauth_item_id"] = "item"
    assert (
        client.post("/plaid/reauth/complete", json={"flow_id": "test-flow"}).status_code
        == 409
    )
    assert store.saves == 0
    api.accounts.assert_not_called()


def test_plaid_removal_only_deletes_rows_owned_by_the_item(client, monkeypatch) -> None:
    state = _pending_approval_state("active")
    state["items"]["item"]["imported_transaction_ids"] = ["plaid:owned"]
    store = _ApprovalStore(state)
    existing = pd.DataFrame(
        [
            ["2026-08-01", "Owned", -10, "Food", "Amex", "plaid:owned", "Owned"],
            ["2026-08-01", "Other", -20, "Food", "Amex", "plaid:other", "Other"],
            ["2026-08-01", "Manual", -30, "Food", "Amex", "manual", "Manual"],
        ],
        columns=config.GLOBAL.COLUMN_NAMES,
    )
    sheet = _ApprovalSheet(existing)
    writes = []

    class FakePlaidClient:
        def remove_item(self, _access_token: str) -> None:
            return None

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda _sheet, transactions, _accounts, **_kwargs: writes.append(transactions),
    )

    response = client.post(
        "/plaid/connections/item/remove?token=test-token",
        json={"remove_transactions": True},
    )

    assert response.status_code == 200
    assert response.get_json()["removed_transactions"] == 1
    assert set(writes[0]["ID"]) == {"plaid:other", "manual"}


def test_plaid_removal_preserves_untracked_rows_for_safety(client, monkeypatch) -> None:
    store = _ApprovalStore(_pending_approval_state("active"))
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    revoked = []

    class FakePlaidClient:
        def remove_item(self, access_token: str) -> None:
            revoked.append(access_token)

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)

    response = client.post(
        "/plaid/connections/item/remove?token=test-token",
        json={"remove_transactions": True},
    )

    assert response.status_code == 409
    assert response.get_json()["error_code"] == "transaction_ownership_unknown"
    assert revoked == []
    assert "item" in store.state["items"]


def test_toyota_backfill_recovers_only_the_missing_debit(client, monkeypatch) -> None:
    state = _pending_approval_state("active")
    state["items"]["item"]["account_mappings"] = {"account": "Starone Savings"}
    store = _ApprovalStore(state)
    existing = pd.DataFrame(
        [
            [
                "2026-08-06",
                "Toyota",
                -511.46,
                "Transportation",
                "Starone Savings",
                "manual-august",
                "Toyota",
            ]
        ],
        columns=config.GLOBAL.COLUMN_NAMES,
    )
    sheet = _ApprovalSheet(existing)
    writes = []

    class FakePlaidClient:
        def transactions(self, _access_token: str, _start_date: str, _end_date: str):
            return [
                {
                    "account_id": "account",
                    "transaction_id": "september-toyota",
                    "date": "2026-09-06",
                    "amount": 511.46,
                    "merchant_name": "Toyota",
                    "name": "TOYOTA ACH RTL WEB",
                    "personal_finance_category": {"primary": "TRANSFER_IN"},
                },
                {
                    "account_id": "account",
                    "transaction_id": "credit",
                    "date": "2026-09-06",
                    "amount": -511.46,
                    "merchant_name": "Toyota ACH RTL WEB",
                    "name": "TOYOTA ACH RTL WEB",
                    "personal_finance_category": {"primary": "TRANSFER_IN"},
                },
                {
                    "account_id": "account",
                    "transaction_id": "unrelated",
                    "date": "2026-09-06",
                    "amount": 9.99,
                    "merchant_name": "Coffee Shop",
                    "name": "Coffee Shop",
                },
            ]

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda _sheet, transactions, _accounts, **_kwargs: writes.append(transactions),
    )

    response = client.post("/plaid/backfill/toyota?token=test-token")

    assert response.status_code == 200
    assert response.get_json()["added"] == 1
    assert list(writes[0]["ID"]) == ["manual-august", "plaid:september-toyota"]
    assert store.state["items"]["item"]["imported_transaction_ids"] == [
        "plaid:september-toyota"
    ]


def test_toyota_backfill_corrects_sign_and_preserves_legacy_payment(
    client, monkeypatch
) -> None:
    state = _pending_approval_state("active")
    state["items"]["item"]["account_mappings"] = {"account": "Starone Checking"}
    state["items"]["item"]["cursor"] = "keep-cursor"
    store = _ApprovalStore(state)
    existing = pd.DataFrame(
        [
            [
                "2026-09-06",
                "Toyota",
                -511.46,
                "Transportation",
                "Starone Savings",
                "manual-september",
                "Toyota",
            ]
        ],
        columns=config.GLOBAL.COLUMN_NAMES,
    )
    sheet = _ApprovalSheet(existing)
    writes = []

    class FakePlaidClient:
        def transactions(self, _access_token, _start_date, _end_date):
            return [
                {
                    "account_id": "account",
                    "transaction_id": transaction_id,
                    "date": date,
                    "amount": -511.46,
                    "name": "TOYOTA ACH RTL WEB",
                    "personal_finance_category": {"primary": "TRANSFER_IN"},
                }
                for transaction_id, date in [
                    ("september", "2026-09-09"),
                    ("october", "2026-10-06"),
                ]
            ]

    def write(_sheet, transactions, _accounts, **kwargs):
        assert kwargs["mark_scrape_success"] is False
        writes.append(transactions)
        sheet.raw.frame = transactions

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)
    monkeypatch.setattr(report_server.remote, "UpdateGoogleSheet", write)

    first = client.post("/plaid/backfill/toyota?token=test-token")
    second = client.post("/plaid/backfill/toyota?token=test-token")

    assert first.status_code == 200
    assert first.get_json()["added"] == 1
    assert second.get_json()["added"] == 0
    assert len(writes) == 1
    assert writes[0]["ID"].tolist() == ["manual-september", "plaid:october"]
    assert writes[0]["Amount"].tolist() == [-511.46, -511.46]
    assert state["items"]["item"]["cursor"] == "keep-cursor"


def test_toyota_backfill_uses_staged_unconnected_starone_debit(
    client, monkeypatch
) -> None:
    state = _pending_approval_state("active")
    state["items"]["review"] = {
        "status": "pending_review",
        "selected_account_ids": ["savings"],
        "account_mappings": {"savings": "Starone Savings"},
        "pending_transactions": [
            {
                "account_id": "savings",
                "transaction_id": "staged-toyota",
                "date": "2026-09-06",
                "amount": 511.46,
                "merchant_name": "Toyota",
                "name": "TOYOTA ACH RTL WEB",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            }
        ],
    }
    store = _ApprovalStore(state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    writes = []

    class FakePlaidClient:
        def transactions(self, _access_token: str, _start_date: str, _end_date: str):
            return []

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda _sheet, transactions, _accounts, **_kwargs: writes.append(transactions),
    )

    response = client.post("/plaid/backfill/toyota?token=test-token")

    assert response.get_json()["added"] == 1
    assert list(writes[0]["ID"]) == ["plaid:staged-toyota"]
    assert store.state["items"]["review"]["status"] == "pending_review"


def test_report_file_requires_valid_token(client, tmp_path: Path) -> None:
    report_path = tmp_path / report_publisher.SPEND_REPORT_FILENAME
    report_path.write_text("<html>report</html>")

    missing = client.get("/reports/spend_profile.html")
    wrong = client.get("/reports/spend_profile.html?token=wrong")
    valid = client.get("/reports/spend_profile.html?token=test-token")

    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert valid.status_code == 200
    assert b"<html>report</html>" in valid.data


def test_outlier_file_requires_valid_token(client, tmp_path: Path) -> None:
    outlier_path = tmp_path / report_publisher.OUTLIER_REPORT_FILENAME
    outlier_path.write_text("Date,Amount\n2026-01-01,10\n")

    response = client.get("/reports/outliers.csv?token=test-token")

    assert response.status_code == 200
    assert b"Date,Amount" in response.data


def test_generate_requires_valid_token(client) -> None:
    response = client.post("/generate")

    assert response.status_code == 403


def _wait_for_generate_status(
    client, expected_state: str, timeout: float = 5.0
) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get("/generate/status?token=test-token").get_json()
        if payload["state"] == expected_state:
            return payload
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for state {expected_state}")


def _wait_for_scrape_status(client, expected_state: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get("/scrape/status?token=test-token").get_json()
        if payload["state"] == expected_state:
            return payload
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for state {expected_state}")


def test_generate_starts_background_job_and_returns_accepted(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    started = threading.Event()
    result = report_publisher.SpendReportResult(
        report_url="http://localhost:8080/reports/spend_profile.html?token=test-token",
        outlier_url="http://localhost:8080/reports/outliers.csv?token=test-token",
        generated_at="2026-06-09T12:00:00+00:00",
        status="success",
        source="sheets",
    )

    def publish(
        *,
        include_heatmap: bool = True,
        include_total_spend: bool = True,
        include_customdata: bool = True,
        **kwargs,
    ):
        started.set()
        assert include_heatmap is True
        assert include_total_spend is True
        assert include_customdata is True
        release.wait(timeout=5)
        return result

    monkeypatch.setattr(report_server.report_publisher, "publish_spend_report", publish)

    response = client.post("/generate?token=test-token")

    payload = response.get_json()
    assert response.status_code == 202
    assert payload["state"] in {"queued", "running"}
    assert payload["active"] is True
    assert payload["job_id"]
    assert payload["status_url"] == "/generate/status"
    assert started.wait(timeout=5)

    running = _wait_for_generate_status(client, "running")
    assert running["job_id"] == payload["job_id"]

    release.set()
    finished = _wait_for_generate_status(client, "succeeded")
    assert finished["job_id"] == payload["job_id"]
    assert finished["report_url"] == result.report_url
    assert finished["outlier_url"] == result.outlier_url
    assert finished["error"] == ""


def test_generate_rejects_concurrent_request(client) -> None:
    release = threading.Event()
    started = threading.Event()

    def publish(
        *,
        include_heatmap: bool = True,
        include_total_spend: bool = True,
        include_customdata: bool = True,
        **kwargs,
    ):
        started.set()
        assert include_heatmap is True
        assert include_total_spend is True
        assert include_customdata is True
        release.wait(timeout=5)
        return report_publisher.SpendReportResult(
            report_url="",
            outlier_url="",
            generated_at="2026-06-09T12:00:00+00:00",
            status="success",
            source="sheets",
        )

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(report_server.report_publisher, "publish_spend_report", publish)
    try:
        first = client.post("/generate?token=test-token")
        assert first.status_code == 202
        assert started.wait(timeout=5)

        response = client.post("/generate?token=test-token")

        assert response.status_code == 409
        assert response.get_json()["error"] == "generation already running"
    finally:
        release.set()
        _wait_for_generate_status(client, "succeeded")
        monkeypatch.undo()


def test_generate_failure_returns_500(client, monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    result = report_publisher.SpendReportResult(
        report_url="",
        outlier_url="",
        generated_at="2026-06-09T12:00:00+00:00",
        status="failed",
        source="sheets",
        error="boom",
    )

    def publish(
        *,
        include_heatmap: bool = True,
        include_total_spend: bool = True,
        include_customdata: bool = True,
        **kwargs,
    ):
        started.set()
        assert include_heatmap is True
        assert include_total_spend is True
        assert include_customdata is True
        return result

    monkeypatch.setattr(
        report_server.report_publisher,
        "publish_spend_report",
        publish,
    )

    response = client.post("/generate?token=test-token")

    assert response.status_code == 202
    assert started.wait(timeout=5)
    finished = _wait_for_generate_status(client, "failed")
    assert finished["error"] == "boom"
    assert finished["state"] == "failed"


def test_generate_status_is_idle_before_any_job(client) -> None:
    response = client.get("/generate/status?token=test-token")

    assert response.status_code == 200
    assert response.get_json() == {"state": "idle", "active": False}


def test_scrape_requires_valid_token(client) -> None:
    response = client.post("/scrape")

    assert response.status_code == 403


def test_scrape_skips_when_recent(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last_scrape_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: last_scrape_at)
    monkeypatch.setattr(report_server.scraper, "scrape_lock_available", lambda: True)

    response = client.post("/scrape?token=test-token")

    payload = response.get_json()
    assert response.status_code == 200
    assert payload["state"] == "skipped"
    assert payload["active"] is False
    assert payload["skip_reason"]
    assert payload["last_successful_at"] == last_scrape_at.isoformat()
    assert payload["age_seconds"] is not None


def test_scrape_queues_durable_worker_and_returns_accepted(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved: list[report_server.ScrapeJob] = []
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: None)
    monkeypatch.setattr(report_server, "_save_durable_scrape_job", saved.append)

    response = client.post("/scrape?token=test-token")

    payload = response.get_json()
    assert response.status_code == 202
    assert payload["state"] in {"queued", "running"}
    assert payload["active"] is True
    assert payload["job_id"]
    assert payload["status_url"] == "/scrape/status"
    assert saved[0].state == "queued"
    assert saved[0].job_id == payload["job_id"]


def test_scrape_reports_worker_dispatch_failure(
    client,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    saved: list[report_server.ScrapeJob] = []
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: None)
    monkeypatch.setattr(report_server, "_save_durable_scrape_job", saved.append)

    def fail_start() -> None:
        raise report_server.fly_machine.FlyMachineError("Fly API unavailable")

    monkeypatch.setattr(report_server.fly_machine, "start_scraper_machine", fail_start)

    response = client.post("/scrape?token=test-token")

    assert response.status_code == 503
    assert response.get_json()["error_code"] == "scrape_worker_unavailable"
    assert saved[-1].state == "failed"
    assert f"Could not start scraper machine job_id={saved[-1].job_id}" in caplog.text
    assert "Fly API unavailable" in caplog.text


def test_scrape_rejects_active_durable_job(
    client,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    running = report_server.ScrapeJob(
        job_id="active-job",
        state="running",
        created_at=datetime.now(timezone.utc).isoformat(),
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: None)
    monkeypatch.setattr(report_server, "_load_durable_scrape_job", lambda: running)

    response = client.post("/scrape?token=test-token")

    assert response.status_code == 409
    assert response.get_json()["job_id"] == "active-job"


def test_scrape_status_uses_durable_worker_result(client, monkeypatch) -> None:
    completed = report_server.ScrapeJob(
        job_id="durable-job",
        state="succeeded",
        created_at="2026-08-24T00:00:00+00:00",
        started_at="2026-08-24T00:00:01+00:00",
        finished_at="2026-08-24T00:01:00+00:00",
        last_successful_at="2026-08-24T00:01:00+00:00",
        source="plaid",
    )
    monkeypatch.setattr(report_server, "_load_durable_scrape_job", lambda: completed)

    response = client.get("/scrape/status?token=test-token")

    assert response.status_code == 200
    assert response.get_json()["job_id"] == "durable-job"
    assert response.get_json()["state"] == "succeeded"


def test_stopped_worker_marks_running_durable_job_failed(monkeypatch) -> None:
    saved: list[report_server.ScrapeJob] = []
    running = report_server.ScrapeJob(
        job_id="interrupted-job",
        state="running",
        created_at="2026-08-24T00:00:00+00:00",
        started_at="2026-08-24T00:00:00+00:00",
    )
    monkeypatch.setattr(report_server, "_save_durable_scrape_job", saved.append)
    monkeypatch.setattr(
        report_server.fly_machine, "scraper_machine_state", lambda: "stopped"
    )

    report_server._terminalize_stale_scrape_job(running)

    assert running.state == "failed"
    assert running.error_code == "worker_interrupted"
    assert saved == [running]


def test_scrape_status_is_idle_before_any_job(client) -> None:
    response = client.get("/scrape/status?token=test-token")

    assert response.status_code == 200
    assert response.get_json() == {"state": "idle", "active": False}


def test_secret_key_never_reuses_report_token_or_dev_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FLASK_SESSION_SECRET", raising=False)
    monkeypatch.setenv("REPORT_TOKEN", "prod-secret-token")

    secret = report_server._resolve_session_secret()

    assert secret
    assert secret != "prod-secret-token"
    assert secret != "development-only-change-me"


def test_security_headers_and_secure_cookie_flags(client, monkeypatch) -> None:
    monkeypatch.setenv("FLY_APP_NAME", "mint-scraper")
    response = client.get(
        "/health",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert response.headers["Cache-Control"] == "no-store"

    launch = client.post(
        "/auth/launch",
        headers={"X-Report-Token": "test-token", "X-Forwarded-Proto": "https"},
        json={"next": "/"},
    )
    assert launch.status_code == 200
    exchange = client.get(
        launch.get_json()["path"],
        headers={"X-Forwarded-Proto": "https"},
    )
    assert exchange.status_code == 302
    set_cookie = exchange.headers.get("Set-Cookie", "")
    assert "HttpOnly" in set_cookie
    assert "SameSite=Lax" in set_cookie
    assert "Secure" in set_cookie


def test_auth_launch_exchange_is_single_use_and_blocks_open_redirects(
    client,
) -> None:
    # Query token must not be accepted on /auth/launch; header is required.
    assert client.post("/auth/launch?token=test-token").status_code == 403

    launch = client.post(
        "/auth/launch",
        headers={"X-Report-Token": "test-token"},
        json={"next": "https://evil.example/phish"},
    )
    assert launch.status_code == 200
    payload = launch.get_json()
    assert payload["next"] == "/"
    assert "test-token" not in payload["url"]

    first = client.get(payload["path"])
    assert first.status_code == 302
    assert first.headers["Location"] == "/"

    replay = client.get(payload["path"])
    assert replay.status_code == 403


def test_browser_token_get_promotes_to_session_cookie_and_redirects(
    client, monkeypatch
) -> None:
    store = _ApprovalStore({"items": {}})
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: object())
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)

    redirected = client.get(
        "/plaid/connections?token=test-token",
        headers={"Accept": "text/html,application/xhtml+xml"},
    )
    assert redirected.status_code == 302
    assert redirected.headers["Location"] == "/plaid/connections"

    clean = client.get(
        "/plaid/connections",
        headers={"Accept": "text/html"},
    )
    assert clean.status_code == 200
    assert b"Manage Plaid connections" in clean.data
    assert b"test-token" not in clean.data


def test_csrf_required_for_cookie_authenticated_post_but_not_header_token(
    client, monkeypatch
) -> None:
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: None)

    launch = client.post(
        "/auth/launch",
        headers={"X-Report-Token": "test-token"},
        json={"next": "/"},
    )
    client.get(launch.get_json()["path"])

    # Cookie-only POST without CSRF header is rejected.
    blocked = client.post("/scrape")
    assert blocked.status_code == 403
    assert blocked.get_json()["error"] == "invalid csrf token"

    with client.session_transaction() as sess:
        csrf = sess["csrf_token"]

    allowed = client.post("/scrape", headers={"X-CSRF-Token": csrf})
    assert allowed.status_code == 202

    # Header-token authenticated POST remains CSRF-exempt.
    monkeypatch.setattr(report_server, "_load_durable_scrape_job", lambda: None)
    header_ok = client.post("/scrape", headers={"X-Report-Token": "test-token"})
    assert header_ok.status_code == 202


def test_dashboard_hub_renders_overview_and_quota(client, monkeypatch, tmp_path: Path):
    state = _pending_approval_state("active")
    state["items"]["item"]["institution_name"] = "Chase"
    store = _ApprovalStore(state)
    (tmp_path / report_publisher.SPEND_REPORT_FILENAME).write_text("<html>ok</html>")
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: object())
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: None)

    assert client.get("/").status_code == 403
    page = client.get("/", headers={"X-Report-Token": "test-token"})
    assert page.status_code == 200
    assert b"Spend Dashboard" in page.data
    assert b"Chase" in page.data
    assert b"1 / 9 used" in page.data
    assert b"Outliers &amp; Top Merchants Explorer" in page.data


def test_api_outliers_and_merchants_filter_and_aggregate(
    client, tmp_path: Path
) -> None:
    assert client.get("/api/outliers").status_code == 403

    empty = client.get("/api/outliers", headers={"X-Report-Token": "test-token"})
    assert empty.status_code == 200
    assert empty.get_json() == {"available": False, "total": 0, "rows": []}

    outlier_csv = tmp_path / report_publisher.OUTLIER_REPORT_FILENAME
    outlier_csv.write_text(
        "Date,Merchant,Category,Account,Amount,Description\n"
        "2026-08-01,Delta Air,Travel,Amex,-850.00,Flight\n"
        "2026-08-05,Delta Air,Travel,Amex,-450.00,Flight 2\n"
        "2026-08-06,Costco,Shopping,Visa,-320.50,Warehouse\n",
        encoding="utf-8",
    )

    resp = client.get(
        "/api/outliers?category=travel&q=delta",
        headers={"X-Report-Token": "test-token"},
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["available"] is True
    assert data["total"] == 2
    assert len(data["rows"]) == 2

    merchants = client.get(
        "/api/merchants",
        headers={"X-Report-Token": "test-token"},
    ).get_json()
    assert merchants["available"] is True
    assert merchants["total"] == 2
    assert merchants["merchants"][0]["merchant"] == "Delta Air"
    assert merchants["merchants"][0]["count"] == 2
    assert merchants["merchants"][0]["total_amount"] == -1300.0


def test_scrape_skipped_not_shadowed_by_older_durable_job_and_reads_once(
    client, monkeypatch
) -> None:
    old_completed = report_server.ScrapeJob(
        job_id="old-job",
        state="succeeded",
        created_at="2026-01-01T00:00:00+00:00",
        finished_at="2026-01-01T00:01:00+00:00",
        last_successful_at="2026-01-01T00:01:00+00:00",
    )
    load_calls = 0

    def load_durable():
        nonlocal load_calls
        load_calls += 1
        return old_completed

    last_scrape = datetime.now(timezone.utc) - timedelta(minutes=2)
    monkeypatch.setattr(report_server, "_load_durable_scrape_job", load_durable)
    monkeypatch.setattr(report_server, "_load_last_scrape_at", lambda: last_scrape)

    post_resp = client.post("/scrape", headers={"X-Report-Token": "test-token"})
    assert post_resp.status_code == 200
    assert post_resp.get_json()["state"] == "skipped"
    assert load_calls == 1

    load_calls = 0
    status_resp = client.get("/scrape/status", headers={"X-Report-Token": "test-token"})
    assert status_resp.status_code == 200
    assert status_resp.get_json()["state"] == "skipped"
    assert load_calls == 1


def test_terminalize_stale_scrape_job_checks_queued_and_logs_fly_errors(
    monkeypatch, caplog
) -> None:
    saved: list[report_server.ScrapeJob] = []
    queued = report_server.ScrapeJob(
        job_id="stuck-queued",
        state="queued",
        created_at=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    )
    monkeypatch.setattr(report_server, "_save_durable_scrape_job", saved.append)
    monkeypatch.setattr(
        report_server.fly_machine, "scraper_machine_state", lambda: "destroyed"
    )

    report_server._terminalize_stale_scrape_job(queued)

    assert queued.state == "failed"
    assert queued.error_code == "worker_interrupted"
    assert saved == [queued]

    running = report_server.ScrapeJob(
        job_id="fly-err-job",
        state="running",
        created_at=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
        started_at=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(),
    )

    def fail_state() -> str:
        raise report_server.fly_machine.FlyMachineError("Fly API 500")

    monkeypatch.setattr(report_server.fly_machine, "scraper_machine_state", fail_state)
    report_server._terminalize_stale_scrape_job(running)
    assert running.state == "running"
    assert "Could not verify scraper machine state" in caplog.text


def test_persisted_generate_status_survives_restart_and_marks_interrupted(
    client, monkeypatch
) -> None:
    interrupted = report_server.GenerateJob(
        job_id="gen-123",
        state="running",
        created_at="2026-08-24T00:00:00+00:00",
        started_at="2026-08-24T00:00:01+00:00",
    )
    report_server._save_persisted_generate_job(interrupted)
    monkeypatch.setattr(report_server, "_current_job", None)
    monkeypatch.setattr(report_server, "_last_terminal_job", None)

    resp = client.get("/generate/status", headers={"X-Report-Token": "test-token"})
    payload = resp.get_json()
    assert resp.status_code == 200
    assert payload["job_id"] == "gen-123"
    assert payload["state"] == "failed"
    assert "interrupted" in payload["error"].lower()


def test_plaid_connect_renders_html_and_actionable_409_for_browsers(
    client, monkeypatch, mocker
) -> None:
    store = _ApprovalStore({"items": {}})
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: object())
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "is_configured", lambda: True)
    api = mocker.patch.object(plaid_source, "PlaidClient").return_value
    api.create_link_token.return_value = {"link_token": "link-sandbox-123"}

    ok_page = client.get("/plaid/connect", headers={"X-Report-Token": "test-token"})
    assert ok_page.status_code == 200
    assert b"https://cdn.plaid.com/link/v2/stable/link-initialize.js" in ok_page.data
    assert b"link-sandbox-123" in ok_page.data

    # Second visit while link_in_progress renders actionable HTML for browsers.
    conflict_html = client.get(
        "/plaid/connect",
        headers={"X-Report-Token": "test-token", "Accept": "text/html"},
    )
    assert conflict_html.status_code == 409
    assert b"Cancel unfinished connection" in conflict_html.data

    # Fill standard item slots (9 of 10) -> actionable reserve button for browsers.
    with client.session_transaction() as sess:
        sess.pop("plaid_link_in_progress", None)
    store.state["items"] = {f"i{n}": {"status": "active"} for n in range(9)}
    reserve_html = client.get(
        "/plaid/connect",
        headers={"X-Report-Token": "test-token", "Accept": "text/html"},
    )
    assert reserve_html.status_code == 409
    assert b"/plaid/connect?use_reserve=1" in reserve_html.data


def test_plaid_exchange_checks_max_items_before_token_exchange_and_handles_errors(
    client, monkeypatch, mocker
) -> None:
    full_state = {"items": {f"i{n}": {"status": "active"} for n in range(10)}}
    store = _ApprovalStore(full_state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    api = mocker.patch.object(plaid_source, "PlaidClient").return_value

    with client.session_transaction() as sess:
        sess["plaid_link_authorized"] = True
        sess["plaid_link_in_progress"] = True
        sess["plaid_link_flow_id"] = "flow-1"

    blocked = client.post(
        "/plaid/exchange",
        json={"public_token": "pub-1", "flow_id": "flow-1"},
    )
    assert blocked.status_code == 409
    api.exchange_public_token.assert_not_called()

    # Now allow staging, but simulate a PlaidError -> JSON 502 + clears in_progress.
    store.state["items"] = {}
    api.exchange_public_token.side_effect = plaid_source.PlaidError(
        "sync_failed", "Plaid unavailable"
    )
    with client.session_transaction() as sess:
        sess["plaid_link_authorized"] = True
        sess["plaid_link_in_progress"] = True
        sess["plaid_link_flow_id"] = "flow-2"

    failed = client.post(
        "/plaid/exchange",
        json={"public_token": "pub-2", "flow_id": "flow-2"},
    )
    assert failed.status_code == 502
    assert failed.get_json()["error_code"] == "sync_failed"
    with client.session_transaction() as sess:
        assert "plaid_link_in_progress" not in sess

    # Successful exchange stages pending_review item with institution_name.
    api.exchange_public_token.side_effect = None
    api.exchange_public_token.return_value = {
        "item_id": "new-item",
        "access_token": "access-new",
    }
    api.sync.return_value = ([], [], [], "cursor-1")
    api.accounts.return_value = [{"account_id": "acc-1", "name": "Checking"}]
    with client.session_transaction() as sess:
        sess["plaid_link_authorized"] = True
        sess["plaid_link_in_progress"] = True
        sess["plaid_link_flow_id"] = "flow-3"

    ok = client.post(
        "/plaid/exchange",
        json={
            "public_token": "pub-3",
            "institution_name": "StarOne",
            "flow_id": "flow-3",
        },
    )
    assert ok.status_code == 200
    assert ok.get_json()["review_url"] == "/plaid/review/new-item"
    assert store.state["items"]["new-item"]["institution_name"] == "StarOne"


def test_plaid_selection_updates_mappings_and_review_supports_merging_and_totals(
    client, monkeypatch
) -> None:
    state = _pending_approval_state("pending_review")
    # Add 15 excluded transfer rows so excluded_total (15) > preview cap (12).
    for idx in range(15):
        state["items"]["item"]["pending_transactions"].append(
            {
                "account_id": "account",
                "transaction_id": f"tx-{idx}",
                "date": f"2026-08-{(idx % 28) + 1:02d}",
                "amount": -45.0,
                "merchant_name": f"Transfer {idx}",
                "name": f"Transfer {idx}",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            }
        )
    store = _ApprovalStore(state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)

    review_page = client.get(
        "/plaid/review/item", headers={"X-Report-Token": "test-token"}
    )
    assert review_page.status_code == 200
    assert b"15 staged rows were excluded" in review_page.data
    assert b"showing 12 of" in review_page.data
    assert b"-$12.50" in review_page.data
    assert b"<th>Category</th>" in review_page.data

    sel = client.post(
        "/plaid/selection/item",
        headers={"X-Report-Token": "test-token"},
        json={
            "account_ids": ["account"],
            "account_mappings": {"account": "Amex Platinum"},
        },
    )
    assert sel.status_code == 200
    assert (
        store.state["items"]["item"]["account_mappings"]["account"] == "Amex Platinum"
    )

    # Wedged merging item remains accessible on /plaid/review/<id> with Retry CTA
    # and removable on /plaid/connections when no merge is actively in-flight.
    store.state["items"]["item"]["status"] = "merging"
    merging_page = client.get(
        "/plaid/review/item", headers={"X-Report-Token": "test-token"}
    )
    assert merging_page.status_code == 200
    assert b"Retry initial merge" in merging_page.data

    conns_page = client.get(
        "/plaid/connections", headers={"X-Report-Token": "test-token"}
    )
    assert conns_page.status_code == 200
    assert b"Retry initial merge" in conns_page.data
    assert b'data-item-id="item"' in conns_page.data
    assert b"onclick=" not in conns_page.data


def test_plaid_removal_does_not_advance_scrape_freshness(client, monkeypatch) -> None:
    state = _pending_approval_state("active")
    state["items"]["item"]["imported_transaction_ids"] = ["plaid:owned"]
    store = _ApprovalStore(state)
    existing = pd.DataFrame(
        [["2026-08-01", "Owned", -10, "Food", "Amex", "plaid:owned", "Owned"]],
        columns=config.GLOBAL.COLUMN_NAMES,
    )
    sheet = _ApprovalSheet(existing)
    flags: list[bool] = []

    class FakePlaidClient:
        def remove_item(self, _access_token: str) -> None:
            return None

    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)
    monkeypatch.setattr(plaid_source, "PlaidClient", FakePlaidClient)
    monkeypatch.setattr(
        report_server.remote,
        "UpdateGoogleSheet",
        lambda *_args, **kwargs: flags.append(bool(kwargs.get("mark_scrape_success"))),
    )

    resp = client.post(
        "/plaid/connections/item/remove",
        headers={"X-Report-Token": "test-token"},
        json={"remove_transactions": True},
    )
    assert resp.status_code == 200
    assert flags == [False]


def test_plaid_reauth_409_clears_link_in_progress_so_user_can_retry(
    client, reconnect_setup
) -> None:
    _store, api = reconnect_setup
    api.accounts.return_value = []
    with client.session_transaction() as sess:
        sess["plaid_reauth_item_id"] = "item"
        sess["plaid_link_in_progress"] = True
        sess["plaid_link_flow_id"] = "test-flow"

    resp = client.post("/plaid/reauth/complete", json={"flow_id": "test-flow"})
    assert resp.status_code == 409
    with client.session_transaction() as sess:
        assert "plaid_link_in_progress" not in sess

    retry = client.get("/plaid/reauth/item", headers={"X-Report-Token": "test-token"})
    assert retry.status_code == 200
    assert b"https://cdn.plaid.com/link/v2/stable/link-initialize.js" in retry.data


def test_favicon_route_returns_inline_svg_without_404(client) -> None:
    response = client.get("/favicon.ico")

    assert response.status_code == 200
    assert response.mimetype == "image/svg+xml"
    assert b"<svg" in response.data
    assert response.headers["Cache-Control"] == "no-store"


def test_serve_report_uses_gzip_sidecar_when_accepted_and_fresh(
    client, tmp_path: Path
) -> None:
    html = b"<html><body>spend report content</body></html>"
    html_path = tmp_path / report_publisher.SPEND_REPORT_FILENAME
    gz_path = tmp_path / report_publisher.SPEND_REPORT_GZ_FILENAME
    html_path.write_bytes(html)
    gz_path.write_bytes(gzip.compress(html))

    plain = client.get("/reports/spend_profile.html?token=test-token")
    assert plain.status_code == 200
    assert plain.headers.get("Content-Encoding") is None
    assert "Accept-Encoding" in plain.headers["Vary"]
    assert plain.headers["Cache-Control"] == "no-store"
    assert plain.data == html

    gz_resp = client.get(
        "/reports/spend_profile.html?token=test-token",
        headers={"Accept-Encoding": "gzip, deflate, br"},
    )
    assert gz_resp.status_code == 200
    assert gz_resp.headers["Content-Encoding"] == "gzip"
    assert "Accept-Encoding" in gz_resp.headers["Vary"]
    assert gz_resp.headers["Cache-Control"] == "no-store"
    assert "text/html" in gz_resp.headers["Content-Type"]
    assert gzip.decompress(gz_resp.data) == html

    q_zero = client.get(
        "/reports/spend_profile.html?token=test-token",
        headers={"Accept-Encoding": "gzip;q=0"},
    )
    assert q_zero.status_code == 200
    assert q_zero.headers.get("Content-Encoding") is None
    assert q_zero.data == html

    # Stale .gz sidecar older than HTML must fall back to uncompressed HTML.
    older = html_path.stat().st_mtime - 60
    os.utime(gz_path, (older, older))
    stale = client.get(
        "/reports/spend_profile.html?token=test-token",
        headers={"Accept-Encoding": "gzip"},
    )
    assert stale.status_code == 200
    assert stale.headers.get("Content-Encoding") is None
    assert stale.data == html


def test_dashboard_hub_opens_google_sheets_at_most_once(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    open_calls = 0
    state = _pending_approval_state("active")
    state["items"]["item"]["institution_name"] = "Chase"
    state["items"]["item"]["last_sync_at"] = "2026-12-30T23:56:36.915633+00:00"
    state["scrape_job"] = {
        "job_id": "scrape-1",
        "state": "succeeded",
        "created_at": "2026-12-30T23:55:00+00:00",
        "finished_at": "2026-12-30T23:56:00+00:00",
    }
    store = _ApprovalStore(state)

    class FakeSettingsSheet:
        def worksheet_by_title(self, title: str):
            assert title == config.GLOBAL.SETTINGS_SHEET_TITLE
            return object()

    def count_open():
        nonlocal open_calls
        open_calls += 1
        return FakeSettingsSheet()

    # Restore the real durable loader so we verify cache reuse avoids a 2nd open.
    real_loader = report_server._load_durable_scrape_job
    del real_loader
    monkeypatch.setattr(
        report_server,
        "_load_durable_scrape_job",
        lambda: (
            report_server._scrape_status_cache_job
            if report_server._scrape_status_cache_ts > 0
            else (_ for _ in ()).throw(AssertionError("unexpected sheet reopen"))
        ),
    )
    monkeypatch.setattr(
        report_server.report_publisher, "open_configured_spreadsheet", count_open
    )
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _sheet: store)
    monkeypatch.setattr(
        report_server.remote,
        "read_last_scrape_at",
        lambda _ws: datetime(2026, 12, 30, 23, 56, tzinfo=timezone.utc),
    )
    (tmp_path / report_publisher.SPEND_REPORT_FILENAME).write_text("<html>ok</html>")

    page = client.get("/", headers={"X-Report-Token": "test-token"})

    assert page.status_code == 200
    assert open_calls == 1
    assert b"2026-12-30T23:56:36.915633+00:00" in page.data  # in data-iso attr
    assert b"Dec 30, 2026 11:56 PM UTC" in page.data
    assert b"Personal Finance Hub" not in page.data
    assert b"Scrape: idle" not in page.data
    assert b"[hidden]{display:none !important}" in page.data


def test_api_outliers_sorts_newest_first_and_caches_by_mtime(
    client, tmp_path: Path
) -> None:
    outlier_csv = tmp_path / report_publisher.OUTLIER_REPORT_FILENAME
    outlier_csv.write_text(
        "Date,Merchant,Category,Account,Amount,Description\n"
        "2016-03-31,Old Cafe,Food,Amex,-3.50,Old\n"
        "2026-08-05,Small Shop,Shopping,Visa,-20.00,Same day small\n"
        "2026-08-05,Big Flight,Travel,Amex,-950.00,Same day large\n"
        "2026-09-01,Recent Rent,Housing,Checking,-2500.00,Newest\n",
        encoding="utf-8",
    )

    first = client.get(
        "/api/outliers", headers={"X-Report-Token": "test-token"}
    ).get_json()
    assert [row["Merchant"] for row in first["rows"]] == [
        "Recent Rent",
        "Big Flight",
        "Small Shop",
        "Old Cafe",
    ]

    # Cache hit on unchanged file.
    first_key = report_server._outlier_csv_cache_key
    assert first_key is not None
    second = client.get(
        "/api/outliers", headers={"X-Report-Token": "test-token"}
    ).get_json()
    assert report_server._outlier_csv_cache_key == first_key
    assert len(second["rows"]) == 4

    # Updating the CSV invalidates the cache.
    outlier_csv.write_text(
        "Date,Merchant,Category,Account,Amount,Description\n"
        "2026-10-01,New Purchase,Shopping,Visa,-125.00,Fresh\n",
        encoding="utf-8",
    )
    refreshed = client.get(
        "/api/outliers", headers={"X-Report-Token": "test-token"}
    ).get_json()
    assert [row["Merchant"] for row in refreshed["rows"]] == ["New Purchase"]


def test_plaid_templates_humanize_status_and_bound_approval_poll(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _pending_approval_state("active")
    state["items"]["item"].update(
        institution_name="Chase",
        last_error="account_access_required",
        last_sync_at="2026-12-30T23:56:36.915633+00:00",
    )
    state["items"]["staged"] = _pending_approval_state("pending_review")["items"][
        "item"
    ]
    state["items"]["staged"]["institution_name"] = "Amex"
    store = _ApprovalStore(state)
    sheet = _ApprovalSheet(pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES))
    monkeypatch.setattr(report_server, "_open_plaid_sheet", lambda: sheet)
    monkeypatch.setattr(plaid_source, "SheetStateStore", lambda _: store)

    conns = client.get("/plaid/connections", headers={"X-Report-Token": "test-token"})
    assert conns.status_code == 200
    assert b"Needs reconnect" in conns.data
    assert b"Pending review" in conns.data
    assert b"account_access_required" not in conns.data
    assert b"Plaid Management" not in conns.data
    assert b'<details class="disclosure">' in conns.data

    review = client.get(
        "/plaid/review/staged", headers={"X-Report-Token": "test-token"}
    )
    assert review.status_code == 200
    assert b"Review with confidence." not in review.data
    assert b"setInterval" not in review.data
    assert b"APPROVAL_POLL_MAX_MS" in review.data
    assert b"p.state !== 'merging'" in review.data


def test_generate_job_runs_gc_collect_in_finally(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    gc_calls = 0

    def count_gc() -> int:
        nonlocal gc_calls
        gc_calls += 1
        return 0

    monkeypatch.setattr(report_server.gc, "collect", count_gc)
    monkeypatch.setattr(
        report_server.report_publisher,
        "publish_spend_report",
        lambda **_kwargs: report_publisher.SpendReportResult(
            report_url="",
            outlier_url="",
            generated_at="2026-06-09T12:00:00+00:00",
            status="success",
            source="sheets",
        ),
    )

    response = client.post("/generate?token=test-token")
    assert response.status_code == 202
    _wait_for_generate_status(client, "succeeded")
    assert gc_calls >= 1
