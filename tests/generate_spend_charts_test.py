import json
import os
import re
from pathlib import Path

import pandas as pd
import pytest

from _pytest.monkeypatch import MonkeyPatch

from scripts import generate_spend_charts


@pytest.fixture()
def category_config(monkeypatch: MonkeyPatch) -> MonkeyPatch:
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "MERCHANT_TO_CATEGORY_MAP",
        {"Coffee": "Food/Dining Coffee"},
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "EXACT_MERCHANT_TO_CATEGORY_MAP",
        {},
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "CATEGORY_MAP",
        {"Old Category": "Mapped Category"},
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "MERCHANT_NORMALIZATION",
        [],
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "IGNORED_CATEGORIES",
        [],
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "IGNORED_MERCHANTS",
        [],
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "IGNORED_TXNS",
        [],
    )
    monkeypatch.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "SKIPPED_ACCOUNTS",
        [],
    )
    return monkeypatch


def _sample_txns() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "Coffee Shop",
                "Amount": -10.0,
                "Category": "Uncategorized",
                "Account": "Checking",
                "ID": "1",
                "Description": "Coffee Shop",
            },
            {
                "Date": "2026-01-03",
                "Merchant": "Market",
                "Amount": -20.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "2",
                "Description": "Market",
            },
            {
                "Date": "2026-01-03",
                "Merchant": "Refunded Store",
                "Amount": 5.0,
                "Category": "Shopping",
                "Account": "Checking",
                "ID": "3",
                "Description": "Refunded Store",
            },
        ]
    )


def _outlier_txns() -> pd.DataFrame:
    txns = _sample_txns()
    return pd.concat(
        [
            txns,
            pd.DataFrame(
                [
                    {
                        "Date": "2026-01-04",
                        "Merchant": "Furniture Store",
                        "Amount": -1500.0,
                        "Category": "Shopping",
                        "Account": "Checking",
                        "ID": "4",
                        "Description": "Furniture Store",
                    }
                ]
            ),
        ],
        ignore_index=True,
    )


def _auto_cap_txns() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "Grocery One",
                "Amount": -10.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "auto-1",
                "Description": "Grocery One",
            },
            {
                "Date": "2026-01-02",
                "Merchant": "Grocery Two",
                "Amount": -12.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "auto-2",
                "Description": "Grocery Two",
            },
            {
                "Date": "2026-01-03",
                "Merchant": "Grocery Three",
                "Amount": -11.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "auto-3",
                "Description": "Grocery Three",
            },
            {
                "Date": "2026-01-04",
                "Merchant": "Bad Grocery",
                "Amount": -5000.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "auto-4",
                "Description": "Bad Grocery",
            },
        ]
    )


def test_prepare_spend_data_fills_dates_and_rolls_by_calendar_day(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(), window=2, skip_cleanup=True
    )

    coffee = spend[spend["Category"] == "Food/Dining Coffee"].reset_index(drop=True)
    assert list(coffee["Date"].dt.strftime("%Y-%m-%d")) == [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
    ]
    assert list(coffee[generate_spend_charts.SPEND_COLUMN]) == [10.0, 0.0, 0.0]
    assert list(coffee[generate_spend_charts.ROLLING_SPEND_COLUMN]) == [
        10.0,
        5.0,
        0.0,
    ]


def test_prepare_spend_data_uses_net_and_gross_amounts_with_category_rules(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(), window=31, skip_cleanup=True
    )

    day_three = spend[spend["Date"] == pd.Timestamp("2026-01-03")]
    net_totals = dict(zip(day_three["Category"], day_three["Spend"]))
    gross_totals = dict(
        zip(day_three["Category"], day_three[generate_spend_charts.GROSS_SPEND_COLUMN])
    )
    refund_totals = dict(
        zip(day_three["Category"], day_three[generate_spend_charts.REFUND_COLUMN])
    )
    assert net_totals["Food/Dining Coffee"] == 0.0
    assert net_totals["Groceries"] == 20.0
    assert net_totals["Shopping"] == -5.0
    assert gross_totals["Shopping"] == 0.0
    assert refund_totals["Shopping"] == 5.0


def test_prepare_spend_data_filters_dates_and_categories(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(),
        start_date="2026-01-02",
        end_date="2026-01-03",
        exclude_categories=["Shopping"],
        skip_cleanup=True,
    )

    assert set(spend["Date"].dt.strftime("%Y-%m-%d")) == {
        "2026-01-03",
    }
    assert set(spend["Category"]) == {"Groceries"}


def test_prepare_spend_data_groups_tail_categories_into_other(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(), top_n_categories=1, skip_cleanup=True
    )

    assert set(spend["Category"]) == {"Groceries", "Other"}
    other = spend[
        (spend["Date"] == pd.Timestamp("2026-01-01")) & (spend["Category"] == "Other")
    ]
    assert other.iloc[0][generate_spend_charts.SPEND_COLUMN] == 10.0


def test_prepare_spend_data_cleanup_excludes_ignored_categories(
    category_config: MonkeyPatch,
) -> None:
    category_config.setattr(
        generate_spend_charts.remote.config.GLOBAL,
        "IGNORED_CATEGORIES",
        ["Groceries"],
    )

    spend = generate_spend_charts.prepare_spend_data(_sample_txns())

    assert "Groceries" not in set(spend["Category"])


def test_prepare_spend_data_caps_display_only(category_config: MonkeyPatch) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )

    shopping_mask = (spend["Date"] == pd.Timestamp("2026-01-04")) & (
        spend["Category"] == "Shopping"
    )
    shopping = spend[shopping_mask].iloc[0]
    assert shopping[generate_spend_charts.SPEND_COLUMN] == 1500.0
    assert shopping[generate_spend_charts.DISPLAY_SPEND_COLUMN] == 100.0
    assert shopping[generate_spend_charts.CAPPED_COLUMN]


def test_prepare_spend_data_auto_caps_extreme_values(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _auto_cap_txns(),
        top_n_categories=None,
        skip_cleanup=True,
    )

    capped = spend[spend[generate_spend_charts.CAPPED_COLUMN]].iloc[0]
    assert capped["Date"] == pd.Timestamp("2026-01-04")
    assert capped[generate_spend_charts.SPEND_COLUMN] == 5000.0
    assert capped[generate_spend_charts.DISPLAY_SPEND_COLUMN] < 5000.0
    assert spend.attrs[generate_spend_charts.CAP_ATTR] is not None


def test_prepare_total_spend_data_rolls_display_and_raw(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        window=2,
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )

    total = generate_spend_charts.prepare_total_spend_data(spend, window=2)
    final_day = total[total["Date"] == pd.Timestamp("2026-01-04")].iloc[0]
    assert final_day[generate_spend_charts.ROLLING_SPEND_COLUMN] == 57.5
    assert final_day[generate_spend_charts.RAW_ROLLING_SPEND_COLUMN] == 757.5
    assert final_day[generate_spend_charts.GROSS_ROLLING_SPEND_COLUMN] == 60.0
    assert final_day[generate_spend_charts.RAW_GROSS_ROLLING_SPEND_COLUMN] == 760.0


def test_prepare_category_share_data_clamps_negative_rolling_and_sums_to_100(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(),
        window=2,
        top_n_categories=None,
        skip_cleanup=True,
    )

    share = generate_spend_charts.prepare_category_share_data(spend)
    day_three = share[share["Date"] == pd.Timestamp("2026-01-03")]

    assert day_three[generate_spend_charts.SHARE_PERCENT_COLUMN].sum() == 100.0
    groceries = day_three[day_three["Category"] == "Groceries"].iloc[0]
    shopping = day_three[day_three["Category"] == "Shopping"].iloc[0]
    assert groceries[generate_spend_charts.SHARE_PERCENT_COLUMN] == 100.0
    assert shopping[generate_spend_charts.SHARE_PERCENT_COLUMN] == 0.0
    assert groceries[generate_spend_charts.ROLLING_SPEND_COLUMN] == 10.0
    assert groceries[generate_spend_charts.RAW_ROLLING_SPEND_COLUMN] == 10.0


def test_prepare_category_share_data_gaps_zero_total_days(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _sample_txns(),
        window=1,
        top_n_categories=None,
        skip_cleanup=True,
    )

    share = generate_spend_charts.prepare_category_share_data(spend)
    zero_day = share[share["Date"] == pd.Timestamp("2026-01-02")]

    assert zero_day[generate_spend_charts.SHARE_PERCENT_COLUMN].isna().all()


def test_prepare_monthly_heatmap_data_uses_raw_spend(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )

    monthly = generate_spend_charts.prepare_monthly_heatmap_data(spend)
    shopping_mask = (monthly["Month"] == pd.Timestamp("2026-01-01")) & (
        monthly["Category"] == "Shopping"
    )
    shopping = monthly[shopping_mask].iloc[0]
    assert shopping[generate_spend_charts.SPEND_COLUMN] == 1495.0


def test_build_outlier_report_includes_capped_day_transactions(
    category_config: MonkeyPatch,
) -> None:
    txns = generate_spend_charts._prepare_transactions(
        _outlier_txns(), skip_cleanup=True
    )
    spend = generate_spend_charts.prepare_spend_data(
        txns,
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )

    report = generate_spend_charts.build_outlier_report(
        txns, spend, cap_daily_spend=100.0
    )

    assert set(report["ID"]) == {"4"}
    assert report.iloc[0][generate_spend_charts.DAILY_CATEGORY_SPEND_COLUMN] == 1500.0


def test_main_writes_html_from_csv(
    tmp_path: Path, category_config: MonkeyPatch
) -> None:
    input_path = tmp_path / "transactions.csv"
    output_path = tmp_path / "spend.html"
    outlier_path = tmp_path / "outliers.csv"
    _outlier_txns().to_csv(input_path, index=False)

    generate_spend_charts.main(
        [
            "--input",
            os.fspath(input_path),
            "--output",
            os.fspath(output_path),
            "--cap-daily-spend",
            "100",
            "--outlier-report",
            os.fspath(outlier_path),
            "--skip-cleanup",
        ]
    )

    assert output_path.exists()
    assert outlier_path.exists()
    assert "plotly" in output_path.read_text().lower()
    assert "Rolling category share of spend" in output_path.read_text()
    assert "Furniture Store" in outlier_path.read_text()


def test_write_spend_chart_logs_and_writes_html(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )
    output_path = tmp_path / "spend.html"

    with caplog.at_level("INFO"):
        generate_spend_charts.write_spend_chart(
            spend,
            output_path,
            window=2,
            job_id="job-1",
        )

    messages = "\n".join(record.message for record in caplog.records)
    assert "[report job job-1]" in messages
    assert "Starting chart build" in messages
    assert "Prepared total spend series" in messages
    assert "Prepared share series" in messages
    assert "Prepared monthly heatmap" in messages
    assert "Added" in messages
    assert "Wrote chart HTML" in messages
    assert "Finished chart build" in messages
    assert output_path.exists()
    assert output_path.stat().st_size > 0


def test_apply_category_rules_false_preserves_other_and_retains_outliers(
    category_config: MonkeyPatch,
) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "Market",
                "Amount": -500.0,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "1",
                "Description": "Market",
            },
            {
                "Date": "2026-01-02",
                "Merchant": "Coffee Shop",
                "Amount": -200.0,
                "Category": "Uncategorized",
                "Account": "Checking",
                "ID": "2",
                "Description": "Coffee Shop",
            },
        ]
    )
    prepared = generate_spend_charts._prepare_transactions(txns, skip_cleanup=True)
    grouped = generate_spend_charts._apply_top_n_category_grouping(prepared, 1)
    assert set(grouped["Category"]) == {"Groceries", "Other"}

    spend = generate_spend_charts.prepare_spend_data(
        grouped,
        top_n_categories=None,
        skip_cleanup=True,
        apply_category_rules=False,
        cap_daily_spend=100.0,
    )
    assert set(spend["Category"]) == {"Groceries", "Other"}
    outliers = generate_spend_charts.build_outlier_report(
        grouped, spend, cap_daily_spend=100.0
    )
    assert set(outliers["ID"]) == {"1", "2"}


def test_write_spend_chart_supports_dynamic_heatmap_row_without_crash(
    tmp_path: Path, category_config: MonkeyPatch
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )
    output_path = tmp_path / "compact_heatmap.html"
    generate_spend_charts.write_spend_chart(
        spend,
        output_path,
        window=2,
        include_total_spend=False,
        include_category_share=False,
        include_heatmap=True,
    )
    html_text = output_path.read_text()
    assert "Monthly category spend" in html_text
    assert 'name="viewport"' in html_text


def test_write_spend_chart_embeds_kpis_accounts_and_xss_safe_explorer(
    tmp_path: Path, category_config: MonkeyPatch
) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "<script>alert(1)</script>Gym",
                "Amount": -50.0,
                "Category": "Other",
                "Account": "Checking",
                "ID": "r1",
                "Description": "Gym",
            },
            {
                "Date": "2026-02-01",
                "Merchant": "<script>alert(1)</script>Gym",
                "Amount": -50.0,
                "Category": "Other",
                "Account": "Checking",
                "ID": "r2",
                "Description": "Gym",
            },
            {
                "Date": "2026-03-03",
                "Merchant": "<script>alert(1)</script>Gym",
                "Amount": -60.0,
                "Category": "Other",
                "Account": "Checking",
                "ID": "r3",
                "Description": "Gym",
            },
        ]
    )
    prepared = generate_spend_charts._prepare_transactions(txns, skip_cleanup=True)
    spend = generate_spend_charts.prepare_spend_data(
        prepared,
        window=7,
        top_n_categories=None,
        skip_cleanup=True,
        apply_category_rules=False,
        cap_daily_spend=55.0,
    )
    outliers = generate_spend_charts.build_outlier_report(
        prepared, spend, cap_daily_spend=55.0
    )
    accounts = pd.DataFrame(
        [
            {"Name": "Checking", "Type": "Cash", "Balance": 5000.0},
            {"Name": "Brokerage", "Type": "Stock", "Balance": 15000.0},
            {"Name": "Card", "Type": "Credit", "Balance": 1200.0},
        ]
    )
    output_path = tmp_path / "dashboard.html"
    generate_spend_charts.write_spend_chart(
        spend,
        output_path,
        window=7,
        txns=prepared,
        outlier_report=outliers,
        accounts=accounts,
    )
    html_text = output_path.read_text()
    assert "Net Worth &amp; Account Balances" in html_text
    assert "$18,800.00" in html_text
    assert "Month-to-Date Net Spend" in html_text
    assert "Capped Net" in html_text
    assert "Raw Gross" in html_text
    assert "Price Increase" in html_text
    assert "</script>Gym" not in html_text
    assert "<\\/script>Gym" in html_text


def test_load_transactions_from_sheets_uses_google_credentials_only(
    monkeypatch: MonkeyPatch,
) -> None:
    called = []

    def fake_google_creds():
        called.append("google")
        return "creds"

    class FakeWorksheet:
        def get_as_df(self, numerize: bool = False) -> pd.DataFrame:
            return _sample_txns()

    class FakeSheet:
        def worksheet_by_title(self, title: str) -> FakeWorksheet:
            return FakeWorksheet()

    class FakeClient:
        def open(self, title: str) -> FakeSheet:
            return FakeSheet()

    monkeypatch.setattr(
        generate_spend_charts.auth, "GetGoogleCredentials", fake_google_creds
    )
    monkeypatch.setattr(
        generate_spend_charts.pygsheets,
        "authorize",
        lambda custom_credentials: FakeClient(),
    )

    df = generate_spend_charts.load_transactions_from_sheets()
    assert called == ["google"]
    assert len(df) == 3


def test_load_transactions_from_sheets_uses_spreadsheet_id_when_set(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPREADSHEET_ID", "sheet-key-456")
    opened: list[tuple[str, str]] = []

    class FakeWorksheet:
        def get_as_df(self, numerize: bool = False) -> pd.DataFrame:
            return _sample_txns()

    class FakeSheet:
        def worksheet_by_title(self, title: str) -> FakeWorksheet:
            return FakeWorksheet()

    class FakeClient:
        def open_by_key(self, key: str) -> FakeSheet:
            opened.append(("key", key))
            return FakeSheet()

        def open(self, title: str) -> FakeSheet:
            opened.append(("title", title))
            return FakeSheet()

    monkeypatch.setattr(
        generate_spend_charts.auth, "GetGoogleCredentials", lambda: "creds"
    )
    monkeypatch.setattr(
        generate_spend_charts.pygsheets,
        "authorize",
        lambda custom_credentials: FakeClient(),
    )

    df = generate_spend_charts.load_transactions_from_sheets()
    assert opened == [("key", "sheet-key-456")]
    assert len(df) == 3


def test_write_spend_chart_clamps_daily_xaxis_to_data_bounds(
    tmp_path: Path, category_config: MonkeyPatch
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )
    output_path = tmp_path / "clamped.html"
    generate_spend_charts.write_spend_chart(spend, output_path, window=2)
    html_text = output_path.read_text()
    min_date = spend["Date"].min().strftime("%Y-%m-%d")
    max_date = spend["Date"].max().strftime("%Y-%m-%d")
    assert f'"range":["{min_date}","{max_date}"]' in html_text
    assert f'"clipmin":"{min_date}"' in html_text
    assert f'"clipmax":"{max_date}"' in html_text


def test_other_audit_includes_services_other_and_default_top_n_keeps_13_categories(
    category_config: MonkeyPatch,
) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "City Of Mountain View",
                "Amount": -50.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "o1",
                "Description": "City Of Mountain View",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Mystery Vendor",
                "Amount": -25.0,
                "Category": "Uncategorized",
                "Account": "Card",
                "ID": "o2",
                "Description": "Mystery Vendor",
            },
            {
                "Date": "2026-06-03",
                "Merchant": "Hgstoday",
                "Amount": -200.0,
                "Category": "Meal Delivery",
                "Account": "Card",
                "ID": "o3",
                "Description": "Hgstoday",
            },
        ]
    )
    prepared = generate_spend_charts._prepare_transactions(txns, skip_cleanup=True)
    other_rows = generate_spend_charts._build_merchant_rows(
        prepared, only_other=True, limit=50
    )
    assert {row["merchant"] for row in other_rows} == {
        "City Of Mountain View",
        "Mystery Vendor",
    }
    assert generate_spend_charts.DEFAULT_TOP_N_CATEGORIES == 13
    colors = generate_spend_charts._category_colors(["Meal Delivery", "Other"])
    assert colors["Other"] == generate_spend_charts.PLOTLY_COLORWAY[-1]
    assert colors["Meal Delivery"] != colors["Other"]


def _extract_embedded_json(html_text: str, script_id: str) -> dict[str, object]:
    pattern = (
        rf'<script id="{re.escape(script_id)}" type="application/json">(.*?)</script>'
    )
    match = re.search(pattern, html_text, flags=re.DOTALL)
    assert match is not None, f"Missing embedded JSON script {script_id}"
    return json.loads(match.group(1))


def test_prepare_monthly_heatmap_data_includes_gross_and_capped_modes(
    category_config: MonkeyPatch,
) -> None:
    spend = generate_spend_charts.prepare_spend_data(
        _outlier_txns(),
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
    )

    monthly = generate_spend_charts.prepare_monthly_heatmap_data(spend)
    shopping = monthly[monthly["Category"] == "Shopping"].iloc[0]
    assert shopping[generate_spend_charts.SPEND_COLUMN] == 1495.0
    assert shopping[generate_spend_charts.DISPLAY_SPEND_COLUMN] == 95.0
    assert shopping[generate_spend_charts.GROSS_SPEND_COLUMN] == 1500.0
    assert shopping[generate_spend_charts.DISPLAY_GROSS_SPEND_COLUMN] == 100.0

    payload = generate_spend_charts._build_heatmap_payload(monthly)
    assert payload is not None
    assert payload["months"] == ["2026-01"]
    shopping_idx = payload["categories"].index("Shopping")
    assert payload["modes"]["capped_net"][shopping_idx] == [95.0]
    assert payload["modes"]["raw_net"][shopping_idx] == [1495.0]
    assert payload["modes"]["capped_gross"][shopping_idx] == [100.0]
    assert payload["modes"]["raw_gross"][shopping_idx] == [1500.0]


def test_build_explorer_payload_includes_daily_merchant_table_and_gross_outliers(
    category_config: MonkeyPatch,
) -> None:
    prepared = generate_spend_charts._prepare_transactions(
        _outlier_txns(), skip_cleanup=True
    )
    spend = generate_spend_charts.prepare_spend_data(
        prepared,
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
        apply_category_rules=False,
    )
    outliers = generate_spend_charts.build_outlier_report(
        prepared, spend, cap_daily_spend=100.0
    )

    payload = generate_spend_charts.build_explorer_payload(
        spend, txns=prepared, outlier_report=outliers
    )
    assert len(payload["outliers"]) == 1
    assert payload["outliers"][0]["daily_spend"] == 1500.0
    assert payload["outliers"][0]["daily_gross"] == 1500.0
    assert payload["outliers"][0]["excess_gross"] == 1400.0

    md = payload["merchant_daily"]
    assert md["dates"] == ["2026-01-01", "2026-01-03", "2026-01-04"]
    rows_by_merchant = {
        md["merchants"][row[1]]: (
            md["dates"][row[0]],
            md["categories"][row[2]],
            row[3],
            row[4],
            row[5],
        )
        for row in md["rows"]
    }
    assert rows_by_merchant["Refunded Store"] == (
        "2026-01-03",
        "Shopping",
        1,
        -5.0,
        0.0,
    )
    assert rows_by_merchant["Furniture Store"] == (
        "2026-01-04",
        "Shopping",
        1,
        1500.0,
        1500.0,
    )


def test_write_spend_chart_embeds_chart_sync_metadata_for_filters(
    tmp_path: Path, category_config: MonkeyPatch
) -> None:
    prepared = generate_spend_charts._prepare_transactions(
        _outlier_txns(), skip_cleanup=True
    )
    spend = generate_spend_charts.prepare_spend_data(
        prepared,
        top_n_categories=None,
        cap_daily_spend=100.0,
        skip_cleanup=True,
        apply_category_rules=False,
    )
    outliers = generate_spend_charts.build_outlier_report(
        prepared, spend, cap_daily_spend=100.0
    )

    full_path = tmp_path / "full.html"
    generate_spend_charts.write_spend_chart(
        spend, full_path, window=2, txns=prepared, outlier_report=outliers
    )
    full_html = full_path.read_text()
    sync = _extract_embedded_json(full_html, "spend-chart-sync")
    assert sync["heatmap_xaxis"] == "xaxis4"
    assert sync["heatmap_yaxis"] == "yaxis4"
    assert sync["daily_xaxes"] == ["xaxis", "xaxis2", "xaxis3"]
    assert sync["mode_keys"] == ["capped_net", "raw_net", "capped_gross", "raw_gross"]
    assert sync["date_bounds"] == {"min": "2026-01-01", "max": "2026-01-04"}
    assert isinstance(sync["heatmap"], dict)
    assert sync["heatmap"]["months"] == ["2026-01"]
    assert "plotly_relayout" in full_html
    assert "plotly_restyle" in full_html
    assert "plotly_buttonclicked" in full_html
    assert 'id="exp-active-filters"' in full_html

    compact_path = tmp_path / "compact.html"
    generate_spend_charts.write_spend_chart(
        spend,
        compact_path,
        window=2,
        include_total_spend=False,
        include_category_share=False,
        include_heatmap=True,
    )
    compact_sync = _extract_embedded_json(compact_path.read_text(), "spend-chart-sync")
    assert compact_sync["heatmap_xaxis"] == "xaxis2"
    assert compact_sync["heatmap_yaxis"] == "yaxis2"
    assert compact_sync["daily_xaxes"] == ["xaxis"]

    no_hm_path = tmp_path / "no_heatmap.html"
    generate_spend_charts.write_spend_chart(
        spend, no_hm_path, window=2, include_heatmap=False
    )
    no_hm_sync = _extract_embedded_json(no_hm_path.read_text(), "spend-chart-sync")
    assert no_hm_sync["heatmap"] is None
    assert no_hm_sync["heatmap_trace_idx"] is None
