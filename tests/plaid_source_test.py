import pandas as pd
import pytest

import plaid_source


@pytest.mark.parametrize(
    "plaid_code,expected_code",
    [
        ("INSTITUTION_DOWN", "sync_failed"),
        ("ITEM_LOGIN_REQUIRED", "reauthentication_required"),
        ("NO_ACCOUNTS", "account_access_required"),
    ],
)
def test_api_failure_logs_diagnostics_without_request_secrets(
    mocker, monkeypatch, caplog, plaid_code, expected_code
):
    monkeypatch.setenv("PLAID_CLIENT_ID", "private-client")
    monkeypatch.setenv("PLAID_SECRET", "private-secret")
    response = mocker.Mock(ok=False, status_code=400)
    response.json.return_value = {
        "error_code": plaid_code,
        "error_type": "ITEM_ERROR",
        "request_id": "request-123",
        "error_message": "Failed private-secret private-access private-cursor\nretry",
        "unrelated_sensitive_field": "private-body",
    }
    mocker.patch.object(plaid_source.requests.Session, "post", return_value=response)

    with pytest.raises(plaid_source.PlaidError) as exc:
        plaid_source.PlaidClient()._post(
            "/transactions/sync",
            {"access_token": "private-access", "cursor": "private-cursor"},
        )

    assert exc.value.code == expected_code
    assert exc.value.request_id == "request-123"
    assert "endpoint=/transactions/sync" in caplog.text
    assert "http_status=400" in caplog.text
    assert plaid_code in caplog.text
    assert "request-123" in caplog.text
    assert "\\nretry" in caplog.text
    assert "private-" not in caplog.text


@pytest.mark.parametrize("invalid_json", [False, True])
def test_invalid_response_logs_endpoint_and_status(mocker, caplog, invalid_json):
    response = mocker.Mock(ok=True, status_code=502)
    if invalid_json:
        response.json.side_effect = plaid_source.requests.exceptions.JSONDecodeError(
            "invalid", "sensitive-body", 0
        )
    else:
        response.json.return_value = ["sensitive-body"]
    mocker.patch.object(plaid_source.requests.Session, "post", return_value=response)

    with pytest.raises(plaid_source.PlaidError, match="invalid response"):
        plaid_source.PlaidClient()._post("/accounts/get", {})

    assert "endpoint=/accounts/get" in caplog.text
    assert "http_status=502" in caplog.text
    assert "sensitive-body" not in caplog.text


def test_transport_failure_logs_exception_class_without_request_details(mocker, caplog):
    mocker.patch.object(plaid_source.time, "sleep")
    mocker.patch.object(
        plaid_source.requests.Session,
        "post",
        side_effect=plaid_source.requests.Timeout("connect timed out private-access"),
    )
    with pytest.raises(plaid_source.PlaidError, match="request failed"):
        plaid_source.PlaidClient()._post(
            "/accounts/get", {"access_token": "private-access"}
        )
    assert "exception=Timeout" in caplog.text
    assert "connect timed out" in caplog.text
    assert "private-access" not in caplog.text


def test_successful_plaid_request_is_quiet(mocker, caplog):
    response = mocker.Mock(ok=True)
    response.json.return_value = {"accounts": []}
    mocker.patch.object(plaid_source.requests.Session, "post", return_value=response)
    with caplog.at_level("INFO", logger="plaid_source"):
        assert plaid_source.PlaidClient().accounts("private-access") == []
    assert not caplog.records


@pytest.mark.parametrize("update_mode", [False, True])
def test_link_update_restores_account_selection_without_reinitializing_products(
    mocker, update_mode
):
    client = plaid_source.PlaidClient()
    post = mocker.patch.object(client, "_post", return_value={"link_token": "link"})
    client.create_link_token(
        update_access_token="existing-token" if update_mode else None
    )
    body = post.call_args.args[1]
    if update_mode:
        assert body["access_token"] == "existing-token"
        assert body["update"] == {"account_selection_enabled": True}
        assert "products" not in body
        assert "transactions" not in body
    else:
        assert body["products"] == ["transactions"]
        assert body["transactions"] == {"days_requested": 90}
        assert "access_token" not in body
        assert "update" not in body


class FakeWorksheet:
    def __init__(self, rows=0, cols=0):
        self.values = {}
        self.hidden = False
        self.rows = rows
        self.cols = cols
        self.last_update_kwargs = {}
        self.last_get_kwargs = {}

    def get_value(self, cell):
        return self.values.get(cell, "")

    def update_values(self, cell, values, **kwargs):
        self.last_update_kwargs = kwargs
        start_row = int(cell[1:])
        for offset, value in enumerate(values):
            self.values[f"A{start_row + offset}"] = value[0]

    def get_values(self, start, end, include_tailing_empty=False, **kwargs):
        self.last_get_kwargs = kwargs
        start_row = int(start[1:])
        end_row = int(end[1:])
        return [
            [self.values.get(f"A{row}", "")] for row in range(start_row, end_row + 1)
        ]


class FakeSheet:
    def __init__(self):
        self.ws = FakeWorksheet()
        self.exists = False
        self.created_dimensions = None

    def worksheet_by_title(self, title):
        if not self.exists:
            raise KeyError(title)
        return self.ws

    def add_worksheet(self, title, rows, cols):
        self.exists = True
        self.created_dimensions = (rows, cols)
        self.ws.rows = rows
        self.ws.cols = cols
        return self.ws


def test_state_is_encrypted_and_round_trips(monkeypatch):
    monkeypatch.setenv("PLAID_STATE_KEY", "a test state key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)

    store.save({"version": 1, "items": {"item": {"access_token": "secret"}}})

    assert "secret" not in sheet.ws.values[plaid_source.STATE_CELL]
    assert store.load()["items"]["item"]["access_token"] == "secret"
    assert sheet.ws.hidden is True


def test_large_state_is_split_across_encrypted_cells(monkeypatch):
    import os

    monkeypatch.setenv("PLAID_STATE_KEY", "a test state key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)
    # Incompressible payload so compressed ciphertext still spans multiple chunks.
    payload = os.urandom(plaid_source.STATE_MAX_CHUNK_SIZE).hex()

    store.save({"version": 1, "items": {"item": {"pending": payload}}})

    assert sheet.created_dimensions == (plaid_source.STATE_WORKSHEET_ROWS, 2)
    assert sheet.ws.last_update_kwargs == {"extend": True, "parse": False}
    assert sheet.ws.values["A3"]
    assert store.load()["items"]["item"]["pending"] == payload


def test_smaller_state_clears_stale_encrypted_chunks(monkeypatch):
    import os

    monkeypatch.setenv("PLAID_STATE_KEY", "a test state key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)
    large_payload = os.urandom(plaid_source.STATE_MAX_CHUNK_SIZE).hex()

    store.save({"version": 1, "items": {"item": {"pending": large_payload}}})
    assert sheet.ws.values["A3"]
    store.save({"version": 1, "items": {"item": {"status": "active"}}})

    assert sheet.ws.values["A3"] == ""
    assert store.load()["items"]["item"]["status"] == "active"


def test_state_rejects_wrong_key(monkeypatch):
    monkeypatch.setenv("PLAID_STATE_KEY", "first key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)
    store.save({"version": 1, "items": {}})
    monkeypatch.setenv("PLAID_STATE_KEY", "second key")

    with pytest.raises(plaid_source.PlaidError, match="cannot be decrypted"):
        store.load()


def test_transaction_sign_mapping_and_overlap_deduplication():
    item = {"selected_account_ids": ["acct"], "account_mappings": {"acct": "Smartly"}}
    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "one",
                "date": "2026-08-01",
                "amount": 12.50,
                "merchant_name": "Coffee Shop",
                "name": "Coffee Shop",
            }
        ],
        item,
    )
    assert incoming.iloc[0]["Amount"] == -12.50
    existing = incoming.copy()
    existing.loc[0, "ID"] = "legacy-id"
    merged = plaid_source.merge_transactions(existing, incoming, set(), set())
    assert len(merged) == 1


def test_normal_merge_keeps_distinct_same_day_plaid_purchases():
    existing = pd.DataFrame(
        columns=[
            "Date",
            "Merchant",
            "Amount",
            "Category",
            "Account",
            "ID",
            "Description",
        ]
    )
    additions = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "Coffee Shop",
                "Amount": -12.50,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:first",
                "Description": "Coffee Shop",
            },
            {
                "Date": "2026-08-01",
                "Merchant": "Coffee Shop",
                "Amount": -12.50,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:second",
                "Description": "Coffee Shop",
            },
        ]
    )

    merged = plaid_source.merge_transactions(existing, additions, set(), set())

    assert merged["ID"].tolist() == ["plaid:first", "plaid:second"]


def test_normal_merge_deduplicates_retried_plaid_ids():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "Coffee Shop",
                "Amount": -12.50,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:existing",
                "Description": "Coffee Shop",
            }
        ]
    )
    additions = pd.DataFrame(
        [
            {
                "Date": "2026-08-02",
                "Merchant": "Coffee Shop",
                "Amount": -12.50,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:existing",
                "Description": "Updated retry",
            },
            {
                "Date": "2026-08-03",
                "Merchant": "Book Store",
                "Amount": -20.00,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:retry",
                "Description": "Book Store",
            },
            {
                "Date": "2026-08-03",
                "Merchant": "Book Store",
                "Amount": -20.00,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:retry",
                "Description": "Book Store retry",
            },
        ]
    )

    merged = plaid_source.merge_transactions(existing, additions, set(), set())

    assert merged["ID"].tolist() == ["plaid:existing", "plaid:retry"]
    assert merged.loc[1, "Description"] == "Book Store retry"


def test_plaid_transaction_frame_filters_amex_autopay_payment():
    item = {"selected_account_ids": ["acct"], "account_mappings": {"acct": "Amex"}}

    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "payment",
                "date": "2026-08-03",
                "amount": 1012.93,
                "merchant_name": "Autopay Payment Thank You",
                "name": "Autopay Payment Thank You",
            }
        ],
        item,
    )

    assert incoming.empty


def test_plaid_transaction_frame_filters_payment_thank_you_variant():
    item = {"selected_account_ids": ["acct"], "account_mappings": {"acct": "Smartly"}}

    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "payment",
                "date": "2026-08-10",
                "amount": -2873.77,
                "merchant_name": "Payment Thank You",
                "name": "Payment Thank You",
                "personal_finance_category": {"primary": "Transferin"},
            }
        ],
        item,
    )

    assert incoming.empty


def test_plaid_transaction_frame_filters_chase_payment_and_realtime_credits():
    item = {
        "selected_account_ids": ["acct"],
        "account_mappings": {"acct": "Chase Ihg Luis"},
    }
    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "payment",
                "date": "2026-08-03",
                "amount": -17.19,
                "merchant_name": "Automatic Payment Thank You",
                "name": "Automatic Payment Thank You",
                "personal_finance_category": {"primary": "Transferin"},
            },
            {
                "account_id": "acct",
                "transaction_id": "credit",
                "date": "2026-07-06",
                "amount": -800,
                "merchant_name": "Real Time Payment Credit Recd From Bank",
                "name": "Real Time Payment Credit Recd From Bank",
                "personal_finance_category": {"primary": "Transferin"},
            },
            {
                "account_id": "acct",
                "transaction_id": "refund",
                "date": "2026-06-02",
                "amount": -14.11,
                "merchant_name": "Amazon",
                "name": "Amazon Refund",
                "personal_finance_category": {"primary": "Shopping"},
            },
        ],
        item,
    )
    assert incoming["ID"].tolist() == ["plaid:refund"]


def test_plaid_transaction_frame_filters_citi_autopay_and_mobile_deposits():
    item = {
        "selected_account_ids": ["acct"],
        "account_mappings": {"acct": "Starone Savings"},
    }
    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "card-payment",
                "date": "2026-06-02",
                "amount": -52.26,
                "merchant_name": "Citi Autopay Payment 260601",
                "name": "Citi Autopay Payment 260601",
                "personal_finance_category": {"primary": "Loanpayments"},
            },
            {
                "account_id": "acct",
                "transaction_id": "deposit",
                "date": "2026-06-13",
                "amount": -6884.88,
                "merchant_name": "Sbi Mobile Deposit Star One Cu",
                "name": "Sbi 0613 1712 922166 Mobile Deposit Star One Cu",
                # This intentionally uses Plaid's erroneous category from the
                # live import: filtering must not depend on the category.
                "personal_finance_category": {"primary": "Transportation"},
            },
            {
                "account_id": "acct",
                "transaction_id": "citi-card-payment",
                "date": "2026-07-02",
                "amount": -4.09,
                "merchant_name": "Autopay Rautopay Autopmt",
                "name": "Autopay 000000000070680Rautopay Autopmt",
                "personal_finance_category": {"primary": "Loanpayments"},
            },
            {
                "account_id": "acct",
                "transaction_id": "refund",
                "date": "2026-06-14",
                "amount": -14.11,
                "merchant_name": "Amazon",
                "name": "Amazon Refund",
                "personal_finance_category": {"primary": "Shopping"},
            },
        ],
        item,
    )

    assert incoming["ID"].tolist() == ["plaid:refund"]


def test_plaid_transaction_frame_filters_transferin_activity():
    item = {
        "selected_account_ids": ["acct"],
        "account_mappings": {"acct": "Starone Checking"},
    }
    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "transfer",
                "date": "2026-08-10",
                "amount": -2800,
                "merchant_name": "Depositoverdraft",
                "name": "Depositoverdraft",
                "personal_finance_category": {"primary": "Transferin"},
            },
            {
                "account_id": "acct",
                "transaction_id": "plaid-transfer-in",
                "date": "2026-08-11",
                "amount": -13.90,
                "merchant_name": "Online Mobile Recurring",
                "name": "ONLINE/MOBILE RECURRING",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            },
        ],
        item,
    )
    assert incoming.empty


def test_plaid_transaction_frame_keeps_outbound_toyota_payment_as_transfer():
    item = {
        "selected_account_ids": ["acct"],
        "account_mappings": {"acct": "Starone Savings"},
    }
    incoming = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "toyota-payment",
                "date": "2026-09-09",
                "amount": 511.46,
                "merchant_name": "Toyota",
                "name": "TOYOTA ACH RTL WEB",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            },
            {
                "account_id": "acct",
                "transaction_id": "toyota-credit",
                "date": "2026-09-09",
                "amount": -511.46,
                "merchant_name": "Toyota ACH RTL WEB",
                "name": "TOYOTA ACH RTL WEB",
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            },
        ],
        item,
    )

    assert incoming["ID"].tolist() == ["plaid:toyota-payment"]
    assert incoming.iloc[0]["Amount"] == -511.46


@pytest.mark.parametrize(
    "account,amount,name,expected",
    [
        ("Starone Checking", -511.46, "TOYOTA ACH RTL WEB", True),
        ("Starone Savings", -511.46, "TOYOTA ACH RTL WEB", False),
        ("Other Checking", -511.46, "TOYOTA ACH RTL WEB", False),
        ("Starone Checking", -25, "TOYOTA ACH RTL WEB", False),
        ("Starone Checking", -511.46, "TOYOTA REFUND", False),
    ],
)
def test_confirmed_toyota_sign_correction(account, amount, name, expected):
    item = {"account_mappings": {"acct": account}}
    frame = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "october-toyota",
                "date": "2026-10-06",
                "name": name,
                "amount": amount,
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            }
        ],
        item,
    )

    assert (not frame.empty) == expected
    if expected:
        assert frame.iloc[0]["Amount"] == -511.46
        assert frame.iloc[0]["Category"] == "Transportation"


def test_modified_and_removed_ids_replace_only_plaid_rows():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "A",
                "Amount": -1,
                "Category": "X",
                "Account": "One",
                "ID": "plaid:old",
                "Description": "A",
            },
            {
                "Date": "2026-08-02",
                "Merchant": "B",
                "Amount": -2,
                "Category": "X",
                "Account": "One",
                "ID": "legacy",
                "Description": "B",
            },
        ]
    )
    merged = plaid_source.merge_transactions(
        existing, pd.DataFrame(columns=existing.columns), {"plaid:old"}, set()
    )
    assert merged["ID"].tolist() == ["legacy"]


def test_reconciliation_reports_overlap_and_new_candidates():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "A",
                "Amount": -1,
                "Category": "X",
                "Account": "One",
                "ID": "old",
                "Description": "A",
            }
        ]
    )
    candidate = pd.concat(
        [existing, existing.assign(Date="2026-08-02")], ignore_index=True
    )
    result = plaid_source.reconcile(existing, candidate)
    # One historical row may only suppress one incoming row; a nearby second
    # same-value purchase remains a candidate rather than being silently lost.
    assert result["matched_overlap"] == 1
    assert result["plaid_only_candidates"] == 1


def test_reconciliation_details_identifies_candidate_and_overlap_rows():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "Coffee Shop",
                "Amount": -5.0,
                "Category": "Food",
                "Account": "Card",
                "ID": "legacy-coffee",
                "Description": "Coffee Shop",
            }
        ]
    )
    incoming = pd.DataFrame(
        [
            {
                "Date": "2026-08-01",
                "Merchant": "Coffee Shop",
                "Amount": -5.0,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid-coffee",
                "Description": "Coffee Shop",
            },
            {
                "Date": "2026-08-02",
                "Merchant": "Book Store",
                "Amount": -10.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid-book",
                "Description": "Book Store",
            },
        ]
    )

    details = plaid_source.reconciliation_details(existing, incoming)

    assert details["matched_indexes"] == {0}
    assert details["candidate_indexes"] == {1}
    assert details["summary"]["matched_overlap"] == 1


def test_initial_merge_deduplicates_small_posting_date_shift_once():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-06-20",
                "Merchant": "Coffee Shop",
                "Amount": -12.34,
                "Category": "X",
                "Account": "Smartly",
                "ID": "legacy",
                "Description": "Coffee Shop",
            }
        ]
    )
    incoming = existing.assign(Date="2026-06-21", ID="plaid:one")
    merged = plaid_source.merge_transactions(
        existing, incoming, set(), set(), initial_import=True
    )
    assert merged["ID"].tolist() == ["legacy"]


def test_initial_merge_keeps_same_amount_purchase_outside_date_window():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "Coffee Shop",
                "Amount": -12.34,
                "Category": "X",
                "Account": "Smartly",
                "ID": "legacy",
                "Description": "Coffee Shop",
            }
        ]
    )
    incoming = existing.assign(Date="2026-06-06", ID="plaid:one")
    merged = plaid_source.merge_transactions(
        existing, incoming, set(), set(), initial_import=True
    )
    assert merged["ID"].tolist() == ["legacy", "plaid:one"]


def test_initial_merge_uses_historical_account_alias_and_merchant_variant():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-06-22",
                "Merchant": "Apple",
                "Amount": -1194.81,
                "Category": "Shopping",
                "Account": "Gold Card Luis",
                "ID": "legacy",
                "Description": "Apple",
            }
        ]
    )
    incoming = existing.assign(
        Date="2026-06-23",
        Merchant="Apple Online Store",
        Account="American Express Gold Card",
        ID="plaid:apple",
    )
    merged = plaid_source.merge_transactions(
        existing, incoming, set(), set(), initial_import=True
    )
    assert merged["ID"].tolist() == ["legacy"]


def test_state_store_reads_legacy_uncompressed_fernet_blob(monkeypatch):
    import json

    monkeypatch.setenv("PLAID_STATE_KEY", "legacy key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)
    legacy_payload = {"version": 1, "items": {"old": {"access_token": "tok"}}}
    encrypted_legacy = (
        plaid_source._fernet().encrypt(json.dumps(legacy_payload).encode()).decode()
    )
    ws = store._worksheet()
    ws.values[plaid_source.STATE_CELL] = encrypted_legacy

    loaded = store.load()
    assert loaded["items"]["old"]["access_token"] == "tok"
    assert sheet.ws.last_get_kwargs["value_render"] == (
        plaid_source.pygsheets.ValueRenderOption.UNFORMATTED_VALUE
    )


def test_state_store_update_reloads_merges_and_bumps_revision(monkeypatch):
    monkeypatch.setenv("PLAID_STATE_KEY", "rev key")
    sheet = FakeSheet()
    store = plaid_source.SheetStateStore(sheet)
    store.save({"version": 1, "items": {"a": {"cursor": "1"}}})
    assert store.load()["revision"] == 1

    returned = store.update(lambda st: st["items"].setdefault("b", {"cursor": "2"}))
    assert returned == {"cursor": "2"}
    latest = store.load()
    assert latest["revision"] == 2
    assert set(latest["items"]) == {"a", "b"}


def test_bound_imported_transaction_ids_caps_size():
    prior = [f"plaid:{i:04d}" for i in range(10)]
    bounded = plaid_source.bound_imported_transaction_ids(
        prior, ["plaid:0010", "plaid:0011"], ["plaid:0000"], limit=5
    )
    assert len(bounded) == 5
    assert bounded[-2:] == ["plaid:0010", "plaid:0011"]
    assert "plaid:0000" not in bounded


def test_plaid_client_retries_transient_429_and_product_not_ready(mocker):
    sleep = mocker.patch.object(plaid_source.time, "sleep")
    r_429 = mocker.Mock(ok=False, status_code=429)
    r_429.json.return_value = {
        "error_code": "RATE_LIMIT_EXCEEDED",
        "error_message": "slow down",
    }
    r_pnr = mocker.Mock(ok=False, status_code=400)
    r_pnr.json.return_value = {
        "error_code": "PRODUCT_NOT_READY",
        "error_message": "not ready",
    }
    r_ok = mocker.Mock(ok=True, status_code=200)
    r_ok.json.return_value = {"accounts": [{"account_id": "a1"}]}
    post = mocker.patch.object(
        plaid_source.requests.Session, "post", side_effect=[r_429, r_pnr, r_ok]
    )

    accounts = plaid_source.PlaidClient().accounts("tok")

    assert accounts == [{"account_id": "a1"}]
    assert post.call_count == 3
    assert sleep.call_count == 2


def test_plaid_sync_restarts_from_initial_cursor_on_mutation_during_pagination(mocker):
    client = plaid_source.PlaidClient()
    mutation_err = plaid_source.PlaidError(
        "sync_failed",
        "mutated",
        plaid_error_code="TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
    )
    post = mocker.patch.object(
        client,
        "_post",
        side_effect=[
            {
                "added": [{"transaction_id": "partial"}],
                "modified": [],
                "removed": [],
                "next_cursor": "mid-cursor",
                "has_more": True,
            },
            mutation_err,
            {
                "added": [{"transaction_id": "fresh"}],
                "modified": [],
                "removed": [],
                "next_cursor": "final-cursor",
                "has_more": False,
            },
        ],
    )

    added, modified, removed, cursor = client.sync("tok", "initial-cursor")

    assert [t["transaction_id"] for t in added] == ["fresh"]
    assert cursor == "final-cursor"
    assert post.call_args_list[0].args[1]["cursor"] == "initial-cursor"
    assert post.call_args_list[2].args[1]["cursor"] == "initial-cursor"


def test_plaid_sync_guards_stalled_or_empty_cursor(mocker):
    client = plaid_source.PlaidClient()
    mocker.patch.object(
        client,
        "_post",
        return_value={
            "added": [],
            "modified": [],
            "removed": [],
            "next_cursor": "same-cursor",
            "has_more": True,
        },
    )
    with pytest.raises(plaid_source.PlaidError, match="stalled"):
        client.sync("tok", "same-cursor")

    mocker.patch.object(
        client,
        "_post",
        return_value={
            "added": [],
            "modified": [],
            "removed": [],
            "next_cursor": "",
            "has_more": False,
        },
    )
    with pytest.raises(plaid_source.PlaidError, match="empty next_cursor"):
        client.sync("tok", "existing-cursor")


def test_plaid_transactions_breaks_on_empty_page_without_infinite_loop(mocker):
    client = plaid_source.PlaidClient()
    post = mocker.patch.object(
        client,
        "_post",
        return_value={"transactions": [], "total_transactions": 50},
    )
    result = client.transactions("tok", "2026-01-01", "2026-02-01")
    assert result == []
    assert post.call_count == 1


def test_unmapped_transaction_uses_unknown_account_not_merchant_name():
    txn = {
        "account_id": "unmapped-acc",
        "transaction_id": "tx-1",
        "date": "2026-06-01",
        "amount": 12.0,
        "merchant_name": "Starbucks",
        "name": "STARBUCKS STORE 999",
        "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
    }
    df = plaid_source.transaction_frame([txn], {"account_mappings": {}})
    assert df.iloc[0]["Account"] == "Unknown Account"
    summary = plaid_source.reconcile(
        pd.DataFrame(columns=plaid_source.config.GLOBAL.COLUMN_NAMES), df
    )
    assert summary["account_mapping_gaps"] == 1


def test_toyota_sign_correction_is_case_insensitive():
    item = {"account_mappings": {"acct": "StarOne Checking"}}
    frame = plaid_source.transaction_frame(
        [
            {
                "account_id": "acct",
                "transaction_id": "toyota-case",
                "date": "2026-10-06",
                "name": "TOYOTA ACH RTL WEB",
                "amount": -511.46,
                "personal_finance_category": {"primary": "TRANSFER_IN"},
            }
        ],
        item,
    )
    assert len(frame) == 1
    assert frame.iloc[0]["Amount"] == -511.46
    assert frame.iloc[0]["Category"] == "Transportation"


def test_plaid_detailed_categories_and_exclude_pending(monkeypatch):
    item = {"account_mappings": {"acct": "Card"}}
    txns = [
        {
            "account_id": "acct",
            "transaction_id": "groc",
            "date": "2026-06-01",
            "amount": 50.0,
            "merchant_name": "Local Market",
            "name": "Local Market",
            "personal_finance_category": {
                "primary": "FOOD_AND_DRINK",
                "detailed": "FOOD_AND_DRINK_GROCERIES",
            },
        },
        {
            "account_id": "acct",
            "transaction_id": "coffee",
            "date": "2026-06-01",
            "amount": 6.0,
            "merchant_name": "Roastery",
            "name": "Roastery",
            "personal_finance_category": {
                "primary": "FOOD_AND_DRINK",
                "detailed": "FOOD_AND_DRINK_COFFEE",
            },
        },
        {
            "account_id": "acct",
            "transaction_id": "rent",
            "date": "2026-06-01",
            "amount": 3000.0,
            "merchant_name": "Landlord",
            "name": "Landlord",
            "personal_finance_category": {
                "primary": "RENT_AND_UTILITIES",
                "detailed": "RENT_AND_UTILITIES_RENT",
            },
        },
        {
            "account_id": "acct",
            "transaction_id": "xfer-out",
            "date": "2026-06-01",
            "amount": 1000.0,
            "merchant_name": "Brokerage Transfer",
            "name": "Brokerage Transfer",
            "personal_finance_category": {
                "primary": "TRANSFER_OUT",
                "detailed": "TRANSFER_OUT_ACCOUNT_TRANSFER",
            },
        },
        {
            "account_id": "acct",
            "transaction_id": "pend",
            "date": "2026-06-02",
            "amount": 15.0,
            "pending": True,
            "merchant_name": "Diner",
            "name": "Diner",
            "personal_finance_category": {"primary": "FOOD_AND_DRINK"},
        },
    ]

    monkeypatch.delenv("PLAID_EXCLUDE_PENDING", raising=False)
    df_default = plaid_source.transaction_frame(txns, item)
    assert df_default["ID"].tolist() == ["plaid:groc", "plaid:coffee", "plaid:pend"]
    assert df_default["Category"].tolist() == [
        "Groceries",
        "Food/Dining Coffee/Cafes",
        "Food/Dining Restaurants",
    ]

    monkeypatch.setenv("PLAID_EXCLUDE_PENDING", "true")
    df_no_pending = plaid_source.transaction_frame(txns, item)
    assert df_no_pending["ID"].tolist() == ["plaid:groc", "plaid:coffee"]


def test_merge_transactions_strips_same_sync_removed_and_keeps_modified():
    existing = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "Pending Cafe",
                "Amount": -5.0,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:old_pending",
                "Description": "Pending Cafe",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Legacy Blank",
                "Amount": "",
                "Category": "Shopping",
                "Account": "Card",
                "ID": "legacy-blank",
                "Description": "Legacy Blank",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Formatted Currency",
                "Amount": "-$1,234.56",
                "Category": "Shopping",
                "Account": "Card",
                "ID": "legacy-formatted",
                "Description": "Formatted Currency",
            },
        ]
    )
    additions = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "Ghost Pending",
                "Amount": -10.0,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:ghost",
                "Description": "Ghost Pending",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Posted Cafe",
                "Amount": -6.0,
                "Category": "Food",
                "Account": "Card",
                "ID": "plaid:posted",
                "Description": "Posted Cafe",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Old Name",
                "Amount": -20.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:mod_me",
                "Description": "Old Name",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Updated Name",
                "Amount": -25.0,
                "Category": "Groceries",
                "Account": "Card",
                "ID": "plaid:mod_me",
                "Description": "Updated Name",
            },
        ]
    )
    merged = plaid_source.merge_transactions(
        existing,
        additions,
        {"plaid:mod_me"},
        {"plaid:ghost"},
        superseded_pending_ids={"plaid:old_pending"},
    )
    assert "plaid:ghost" not in merged["ID"].tolist()
    assert "plaid:old_pending" not in merged["ID"].tolist()
    mod_row = merged[merged["ID"] == "plaid:mod_me"].iloc[0]
    assert mod_row["Merchant"] == "Updated Name"
    assert mod_row["Category"] == "Groceries"
