"""Generate interactive historical spending charts and analytics reports."""

from __future__ import annotations

import argparse
import calendar
import html
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import pandas as pd
import plotly.graph_objects as go  # type: ignore[import-untyped]
import pygsheets
from plotly.subplots import make_subplots  # type: ignore[import-untyped]
from plotly.utils import PlotlyJSONEncoder  # type: ignore[import-untyped]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import auth  # noqa: E402
import config  # noqa: E402
import remote  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_INPUT = Path("transactions_updated.csv")
DEFAULT_OUTPUT = Path("spend_profile.html")
DEFAULT_TOP_N_CATEGORIES = 13
SPEND_COLUMN = "Spend"
GROSS_SPEND_COLUMN = "GrossSpend"
REFUND_COLUMN = "Refund"
DISPLAY_SPEND_COLUMN = "DisplaySpend"
DISPLAY_GROSS_SPEND_COLUMN = "DisplayGrossSpend"
ROLLING_SPEND_COLUMN = "RollingAverageSpend"
RAW_ROLLING_SPEND_COLUMN = "RawRollingAverageSpend"
GROSS_ROLLING_SPEND_COLUMN = "GrossRollingAverageSpend"
RAW_GROSS_ROLLING_SPEND_COLUMN = "RawGrossRollingAverageSpend"
SHARE_PERCENT_COLUMN = "CategorySharePercent"
CAPPED_COLUMN = "IsCapped"
DAILY_CATEGORY_SPEND_COLUMN = "DailyCategorySpend"
DAILY_TOTAL_SPEND_COLUMN = "DailyTotalSpend"
CAP_ATTR = "cap_daily_spend"
PLOTLY_COLORWAY = [
    "#1d5b49",
    "#c45a3b",
    "#3b6e8c",
    "#c98a2e",
    "#7b5e8b",
    "#4f8a7c",
    "#b34a5d",
    "#6b7f3e",
    "#d17a47",
    "#4e5d82",
    "#2e7d7b",
    "#9e5b40",
    "#8c7a3e",
    "#9a9389",
]
_HEATMAP_COLORSCALE = [
    [0.0, "#f6f4ef"],
    [0.12, "#e5efe9"],
    [0.35, "#b7d7ca"],
    [0.65, "#4f8a7c"],
    [1.0, "#154638"],
]
_FAVICON_URI = (
    "data:image/svg+xml,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E"
    "%3Crect width='32' height='32' rx='8' fill='%231d5b49'/%3E"
    "%3Cpath d='M8 21l5-6 4 3 7-8' fill='none' stroke='%23fffefb' "
    "stroke-width='2.6' stroke-linecap='round' stroke-linejoin='round'/%3E"
    "%3C/svg%3E"
)
_MODE_LABELS = {
    "capped_net": "Capped Net",
    "raw_net": "Raw Net",
    "capped_gross": "Capped Gross",
    "raw_gross": "Raw Gross",
}
_CASH_ACCOUNT_TYPES = {"cash", "restricted cash", "checking", "savings", "depository"}
_DEBT_ACCOUNT_TYPES = {"credit", "loan", "mortgage", "debt", "credit card"}
_MAX_EXPLORER_OUTLIERS = 150
_MAX_EMBEDDED_OUTLIERS = 2000
_MAX_EXPLORER_MERCHANTS = 150
_MAX_EXPLORER_OTHER = 100
_MAX_EXPLORER_RECURRING = 80
_OTHER_AUDIT_CATEGORIES = ("Other", "Services/Other", "Uncategorized")


def _job_prefix(job_id: Optional[str]) -> str:
    return f"[report job {job_id}] " if job_id else ""


def _log(job_id: Optional[str], message: str, *args: object) -> None:
    if args:
        logger.info("%s" + message, _job_prefix(job_id), *args)
    else:
        logger.info("%s%s", _job_prefix(job_id), message)


def _atomic_write_text(output_path: Path, content: str) -> None:
    """Write text atomically via a temporary file in the target directory."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(content)
            handle.flush()
            tmp_path = Path(handle.name)
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _normalize_transaction_columns(txns: pd.DataFrame) -> pd.DataFrame:
    """Return a copy of txns with the repo's canonical transaction columns."""
    column_names = list(config.GLOBAL.COLUMN_NAMES)
    raw_columns = list(config.GLOBAL.COLUMNS)
    normalized = txns.copy()

    if all(column in normalized.columns for column in column_names):
        normalized = normalized[column_names]
    elif all(column in normalized.columns for column in raw_columns):
        normalized = normalized[raw_columns]
        normalized.columns = pd.Index(column_names)
    else:
        missing = [
            column for column in column_names if column not in normalized.columns
        ]
        raise ValueError(
            "Input transactions must include canonical columns "
            f"{column_names}; missing {missing}."
        )

    normalized["Merchant"] = normalized["Merchant"].fillna(normalized["Description"])
    normalized["Description"] = normalized["Description"].fillna("")
    normalized["Amount"] = pd.to_numeric(normalized["Amount"], errors="raise")
    return normalized


def load_transactions_from_csv(input_path: Path) -> pd.DataFrame:
    """Load transactions from a local CSV file."""
    return _normalize_transaction_columns(pd.read_csv(input_path))


def load_transactions_from_sheets() -> pd.DataFrame:
    """Load transactions from the configured Google Sheet."""
    client = pygsheets.authorize(custom_credentials=auth.GetGoogleCredentials())
    sheet = auth.open_spreadsheet(client)
    worksheet = sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
    return _normalize_transaction_columns(worksheet.get_as_df(numerize=False))


def _prepare_transactions(
    txns: pd.DataFrame,
    *,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    exclude_categories: Optional[Iterable[str]] = None,
    skip_cleanup: bool = False,
    apply_category_rules: bool = True,
    job_id: Optional[str] = None,
) -> pd.DataFrame:
    """Apply shared transaction cleanup, category rules, and net/gross spend fields."""
    stage_start = time.perf_counter()
    prepared = _normalize_transaction_columns(txns)
    _log(
        job_id,
        "Normalized transaction columns in %s",
        f"{time.perf_counter() - stage_start:.2f}s",
    )
    if apply_category_rules:
        stage_start = time.perf_counter()
        prepared = remote.ApplyCategoryRules(prepared)
        _log(
            job_id,
            "Applied category rules in %s",
            f"{time.perf_counter() - stage_start:.2f}s",
        )
    if not skip_cleanup:
        stage_start = time.perf_counter()
        prepared = remote._cleanTxns(prepared)
        _log(
            job_id,
            "Cleaned transactions in %s",
            f"{time.perf_counter() - stage_start:.2f}s",
        )

    stage_start = time.perf_counter()
    prepared = prepared.copy()
    prepared["Date"] = pd.to_datetime(prepared["Date"], errors="raise").dt.normalize()
    if start_date is not None:
        prepared = prepared[prepared["Date"] >= pd.Timestamp(start_date)]
    if end_date is not None:
        prepared = prepared[prepared["Date"] <= pd.Timestamp(end_date)]

    if exclude_categories:
        excluded = set(exclude_categories)
        prepared = prepared[~prepared["Category"].isin(excluded)]

    prepared = prepared.copy()
    # Debits are negative and credits/refunds are positive in Amount.
    prepared[SPEND_COLUMN] = -prepared["Amount"]
    prepared[GROSS_SPEND_COLUMN] = (-prepared["Amount"]).clip(lower=0.0)
    prepared[REFUND_COLUMN] = prepared["Amount"].clip(lower=0.0)
    _log(
        job_id,
        "Applied date filters and spend projection in %s",
        f"{time.perf_counter() - stage_start:.2f}s",
    )
    return prepared


def _apply_top_n_category_grouping(
    txns: pd.DataFrame, top_n_categories: Optional[int]
) -> pd.DataFrame:
    """Group non-top categories into Other using net spend totals."""
    if top_n_categories is None or txns.empty:
        return txns

    grouped = txns.copy()
    totals = grouped.groupby("Category", sort=False)[SPEND_COLUMN].sum()
    top_categories = set(
        totals.sort_values(ascending=False).head(top_n_categories).index
    )
    grouped["Category"] = grouped["Category"].where(
        grouped["Category"].isin(top_categories), "Other"
    )
    return grouped


def _auto_cap_daily_spend(daily_spend: pd.Series) -> Optional[float]:
    """Return a robust visual cap for unusually large daily category spend."""
    positive_spend = daily_spend[daily_spend > 0]
    if positive_spend.size < 4:
        return None

    trim_threshold = positive_spend.quantile(0.95)
    trimmed_spend = positive_spend[positive_spend < trim_threshold]
    if trimmed_spend.size < 3:
        trimmed_spend = positive_spend

    median = trimmed_spend.median()
    q1 = trimmed_spend.quantile(0.25)
    q3 = trimmed_spend.quantile(0.75)
    iqr = q3 - q1
    iqr_cap = q3 + (3 * iqr) if iqr > 0 else q3 * 3
    cap = float(max(iqr_cap, median * 3))
    if cap <= 0 or cap >= float(positive_spend.max()):
        return None
    return cap


def _empty_spend_grid() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "Date",
            "Category",
            SPEND_COLUMN,
            GROSS_SPEND_COLUMN,
            REFUND_COLUMN,
            DISPLAY_SPEND_COLUMN,
            DISPLAY_GROSS_SPEND_COLUMN,
            ROLLING_SPEND_COLUMN,
            RAW_ROLLING_SPEND_COLUMN,
            GROSS_ROLLING_SPEND_COLUMN,
            RAW_GROSS_ROLLING_SPEND_COLUMN,
            CAPPED_COLUMN,
        ]
    )


def _apply_cap_and_rolling(
    grid: pd.DataFrame, *, effective_cap: Optional[float], window: int
) -> pd.DataFrame:
    grid.attrs[CAP_ATTR] = effective_cap
    grid[DISPLAY_SPEND_COLUMN] = grid[SPEND_COLUMN]
    grid[DISPLAY_GROSS_SPEND_COLUMN] = grid[GROSS_SPEND_COLUMN]
    if effective_cap is not None:
        grid[CAPPED_COLUMN] = grid[SPEND_COLUMN] > effective_cap
        grid[DISPLAY_SPEND_COLUMN] = grid[DISPLAY_SPEND_COLUMN].clip(
            upper=effective_cap
        )
        grid[DISPLAY_GROSS_SPEND_COLUMN] = grid[DISPLAY_GROSS_SPEND_COLUMN].clip(
            upper=effective_cap
        )
    else:
        grid[CAPPED_COLUMN] = False

    rolling_specs = (
        (DISPLAY_SPEND_COLUMN, ROLLING_SPEND_COLUMN),
        (SPEND_COLUMN, RAW_ROLLING_SPEND_COLUMN),
        (DISPLAY_GROSS_SPEND_COLUMN, GROSS_ROLLING_SPEND_COLUMN),
        (GROSS_SPEND_COLUMN, RAW_GROSS_ROLLING_SPEND_COLUMN),
    )
    grouped = grid.groupby("Category", group_keys=False)
    for src_col, dst_col in rolling_specs:
        grid[dst_col] = grouped[src_col].transform(
            lambda series: series.rolling(window=window, min_periods=1).mean()
        )
    return grid


def prepare_spend_data(
    txns: pd.DataFrame,
    *,
    window: int = 31,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    exclude_categories: Optional[Iterable[str]] = None,
    top_n_categories: Optional[int] = DEFAULT_TOP_N_CATEGORIES,
    skip_cleanup: bool = False,
    apply_category_rules: bool = True,
    cap_daily_spend: Optional[float] = None,
    auto_cap: bool = True,
    job_id: Optional[str] = None,
) -> pd.DataFrame:
    """Apply category rules and build a daily category spend grid."""
    if window < 1:
        raise ValueError("--window must be at least 1.")
    if top_n_categories is not None and top_n_categories < 1:
        raise ValueError("--top-n-categories must be at least 1 when provided.")
    if cap_daily_spend is not None and cap_daily_spend <= 0:
        raise ValueError("--cap-daily-spend must be greater than 0 when provided.")

    prepared = _prepare_transactions(
        txns,
        start_date=start_date,
        end_date=end_date,
        exclude_categories=exclude_categories,
        skip_cleanup=skip_cleanup,
        apply_category_rules=apply_category_rules,
        job_id=job_id,
    )
    if prepared.empty:
        return _empty_spend_grid()

    prepared = _apply_top_n_category_grouping(prepared, top_n_categories)
    _log(
        job_id,
        "Applied top-N grouping to %d transactions across %d categories",
        len(prepared),
        prepared["Category"].nunique(),
    )

    stage_start = time.perf_counter()
    daily = (
        prepared.groupby(["Date", "Category"], as_index=True)[
            [SPEND_COLUMN, GROSS_SPEND_COLUMN, REFUND_COLUMN]
        ]
        .sum()
        .sort_index()
    )
    _log(
        job_id,
        "Aggregated daily category spend in %s",
        f"{time.perf_counter() - stage_start:.2f}s",
    )
    effective_cap = cap_daily_spend
    if effective_cap is None and auto_cap:
        stage_start = time.perf_counter()
        effective_cap = _auto_cap_daily_spend(daily[SPEND_COLUMN])
        _log(
            job_id,
            "Computed automatic visual cap in %s",
            f"{time.perf_counter() - stage_start:.2f}s",
        )

    stage_start = time.perf_counter()
    dates = pd.date_range(prepared["Date"].min(), prepared["Date"].max(), freq="D")
    categories = pd.Index(sorted(prepared["Category"].unique()), name="Category")
    complete_index = pd.MultiIndex.from_product(
        [dates.rename("Date"), categories], names=["Date", "Category"]
    )
    grid = daily.reindex(complete_index, fill_value=0.0).reset_index()
    _log(
        job_id,
        "Built dense spend grid with %d rows in %s",
        len(grid),
        f"{time.perf_counter() - stage_start:.2f}s",
    )
    stage_start = time.perf_counter()
    grid = _apply_cap_and_rolling(grid, effective_cap=effective_cap, window=window)
    _log(
        job_id,
        "Computed rolling spend series in %s",
        f"{time.perf_counter() - stage_start:.2f}s",
    )
    return grid


def prepare_monthly_heatmap_data(spend_data: pd.DataFrame) -> pd.DataFrame:
    """Aggregate daily category spend by calendar month."""
    if spend_data.empty:
        return pd.DataFrame(
            columns=[
                "Month",
                "Category",
                SPEND_COLUMN,
                DISPLAY_SPEND_COLUMN,
                GROSS_SPEND_COLUMN,
                DISPLAY_GROSS_SPEND_COLUMN,
            ]
        )

    monthly = spend_data.copy()
    monthly["Month"] = monthly["Date"].dt.to_period("M").dt.to_timestamp()
    cols = [SPEND_COLUMN, DISPLAY_SPEND_COLUMN]
    for optional_col in (GROSS_SPEND_COLUMN, DISPLAY_GROSS_SPEND_COLUMN):
        if optional_col in monthly.columns:
            cols.append(optional_col)
    aggregated = (
        monthly.groupby(["Month", "Category"], as_index=False)[cols]
        .sum()
        .sort_values(["Category", "Month"])
    )
    if GROSS_SPEND_COLUMN not in aggregated.columns:
        aggregated[GROSS_SPEND_COLUMN] = aggregated[SPEND_COLUMN].clip(lower=0.0)
    if DISPLAY_GROSS_SPEND_COLUMN not in aggregated.columns:
        aggregated[DISPLAY_GROSS_SPEND_COLUMN] = aggregated[DISPLAY_SPEND_COLUMN].clip(
            lower=0.0
        )
    return aggregated


def prepare_total_spend_data(spend_data: pd.DataFrame, *, window: int) -> pd.DataFrame:
    """Build total daily rolling spend series (net & gross, capped & raw)."""
    if spend_data.empty:
        return pd.DataFrame(
            columns=[
                "Date",
                SPEND_COLUMN,
                DISPLAY_SPEND_COLUMN,
                GROSS_SPEND_COLUMN,
                DISPLAY_GROSS_SPEND_COLUMN,
                REFUND_COLUMN,
                ROLLING_SPEND_COLUMN,
                RAW_ROLLING_SPEND_COLUMN,
                GROSS_ROLLING_SPEND_COLUMN,
                RAW_GROSS_ROLLING_SPEND_COLUMN,
            ]
        )

    cols = [SPEND_COLUMN, DISPLAY_SPEND_COLUMN]
    for optional_col in (GROSS_SPEND_COLUMN, DISPLAY_GROSS_SPEND_COLUMN, REFUND_COLUMN):
        if optional_col in spend_data.columns:
            cols.append(optional_col)

    daily_total = (
        spend_data.groupby("Date", as_index=False)[cols].sum().sort_values("Date")
    )
    if GROSS_SPEND_COLUMN not in daily_total.columns:
        daily_total[GROSS_SPEND_COLUMN] = daily_total[SPEND_COLUMN].clip(lower=0.0)
    if DISPLAY_GROSS_SPEND_COLUMN not in daily_total.columns:
        daily_total[DISPLAY_GROSS_SPEND_COLUMN] = daily_total[
            DISPLAY_SPEND_COLUMN
        ].clip(lower=0.0)
    if REFUND_COLUMN not in daily_total.columns:
        daily_total[REFUND_COLUMN] = (-daily_total[SPEND_COLUMN]).clip(lower=0.0)

    daily_total[ROLLING_SPEND_COLUMN] = (
        daily_total[DISPLAY_SPEND_COLUMN].rolling(window=window, min_periods=1).mean()
    )
    daily_total[RAW_ROLLING_SPEND_COLUMN] = (
        daily_total[SPEND_COLUMN].rolling(window=window, min_periods=1).mean()
    )
    daily_total[GROSS_ROLLING_SPEND_COLUMN] = (
        daily_total[DISPLAY_GROSS_SPEND_COLUMN]
        .rolling(window=window, min_periods=1)
        .mean()
    )
    daily_total[RAW_GROSS_ROLLING_SPEND_COLUMN] = (
        daily_total[GROSS_SPEND_COLUMN].rolling(window=window, min_periods=1).mean()
    )
    return daily_total


def prepare_category_share_data(spend_data: pd.DataFrame) -> pd.DataFrame:
    """Build valid non-negative category share percentages from rolling spend."""
    if spend_data.empty:
        return pd.DataFrame(
            columns=[
                "Date",
                "Category",
                SHARE_PERCENT_COLUMN,
                ROLLING_SPEND_COLUMN,
                RAW_ROLLING_SPEND_COLUMN,
            ]
        )

    share_data = spend_data.copy()
    # Clamp negative rolling net spend (heavy refund periods) to 0 so
    # Plotly groupnorm="percent" shares stay valid and sum to 100%.
    non_negative_rolling = share_data[ROLLING_SPEND_COLUMN].clip(lower=0.0)
    total_rolling = non_negative_rolling.groupby(share_data["Date"]).transform("sum")
    share_data[SHARE_PERCENT_COLUMN] = non_negative_rolling.div(total_rolling).mul(100)
    share_data.loc[total_rolling <= 0, SHARE_PERCENT_COLUMN] = pd.NA
    return share_data


def build_outlier_report(
    txns: pd.DataFrame,
    spend_data: pd.DataFrame,
    *,
    cap_daily_spend: Optional[float] = None,
) -> pd.DataFrame:
    """Return transactions belonging to unusually large daily category spikes."""
    if txns.empty or spend_data.empty:
        return pd.DataFrame()

    category_spend = spend_data[["Date", "Category", SPEND_COLUMN]].copy()
    daily_totals = spend_data.groupby("Date", as_index=False)[[SPEND_COLUMN]].sum()
    daily_totals = daily_totals.rename(columns={SPEND_COLUMN: DAILY_TOTAL_SPEND_COLUMN})
    category_spend = category_spend.merge(daily_totals, on="Date", how="left")
    category_spend = category_spend.rename(
        columns={SPEND_COLUMN: DAILY_CATEGORY_SPEND_COLUMN}
    )

    effective_cap = cap_daily_spend
    if effective_cap is None:
        effective_cap = spend_data.attrs.get(CAP_ATTR)

    if effective_cap is not None:
        spikes = category_spend[
            category_spend[DAILY_CATEGORY_SPEND_COLUMN] > effective_cap
        ].copy()
        spikes["OutlierReason"] = f"daily category spend over ${effective_cap:,.2f}"
    else:
        q1 = daily_totals[DAILY_TOTAL_SPEND_COLUMN].quantile(0.25)
        q3 = daily_totals[DAILY_TOTAL_SPEND_COLUMN].quantile(0.75)
        iqr = q3 - q1
        threshold = q3 + (3 * iqr)
        spikes = category_spend[
            category_spend[DAILY_TOTAL_SPEND_COLUMN] > threshold
        ].copy()
        spikes["OutlierReason"] = f"daily total spend over ${threshold:,.2f}"

    if spikes.empty:
        return pd.DataFrame(
            columns=[
                "Date",
                "Category",
                "Merchant",
                "Amount",
                SPEND_COLUMN,
                DAILY_CATEGORY_SPEND_COLUMN,
                DAILY_TOTAL_SPEND_COLUMN,
                "OutlierReason",
            ]
        )

    outlier_txns = txns.merge(
        spikes[
            [
                "Date",
                "Category",
                DAILY_CATEGORY_SPEND_COLUMN,
                DAILY_TOTAL_SPEND_COLUMN,
                "OutlierReason",
            ]
        ],
        on=["Date", "Category"],
        how="inner",
    )
    return outlier_txns.sort_values(
        ["Date", DAILY_CATEGORY_SPEND_COLUMN, SPEND_COLUMN],
        ascending=[True, False, False],
    )


def write_outlier_report(outlier_report: pd.DataFrame, output_path: Path) -> None:
    """Write outlier transactions atomically to a CSV file."""
    _atomic_write_text(output_path, outlier_report.to_csv(index=False))


def _format_dates(series: pd.Series) -> list[str]:
    return [str(val) for val in series.dt.strftime("%Y-%m-%d").tolist()]


def _round_series(series: pd.Series) -> list[Optional[float]]:
    return [None if pd.isna(val) else round(float(val), 2) for val in series.tolist()]


def _classify_account_bucket(account_type: str, inferred_type: str) -> str:
    raw = account_type.strip().lower()
    inferred = inferred_type.strip().lower()
    candidate = inferred if (not raw or raw.startswith("unknown")) else raw
    if candidate in _CASH_ACCOUNT_TYPES or "cash" in candidate:
        return "cash"
    if candidate in _DEBT_ACCOUNT_TYPES or any(
        token in candidate for token in ("credit", "loan", "mortgage", "debt")
    ):
        return "debt"
    return "investments"


def summarize_accounts(
    accounts: Optional[pd.DataFrame],
) -> Optional[dict[str, float | int]]:
    """Summarize account balances into Cash, Credit/Debt, Investments, and Net Worth."""
    if accounts is None or accounts.empty or "Balance" not in accounts.columns:
        return None

    frame = accounts.copy()
    frame["Balance"] = pd.to_numeric(frame["Balance"], errors="coerce")
    frame = frame.dropna(subset=["Balance"])
    if frame.empty:
        return None

    totals = {"cash": 0.0, "debt": 0.0, "investments": 0.0}
    for _, row in frame.iterrows():
        bucket = _classify_account_bucket(
            str(row.get("Type", "")),
            str(row.get("inferredType", "")),
        )
        totals[bucket] += float(row["Balance"])

    net_worth = totals["cash"] + totals["investments"] - totals["debt"]
    return {
        "cash": round(totals["cash"], 2),
        "credit_debt": round(totals["debt"], 2),
        "investments": round(totals["investments"], 2),
        "net_worth": round(net_worth, 2),
        "account_count": int(len(frame)),
    }


def _category_movers(
    spend_data: pd.DataFrame, latest_date: pd.Timestamp
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    recent_start = latest_date - pd.Timedelta(days=29)
    prior_end = recent_start - pd.Timedelta(days=1)
    prior_start = prior_end - pd.Timedelta(days=29)
    recent = (
        spend_data[spend_data["Date"] >= recent_start]
        .groupby("Category")[SPEND_COLUMN]
        .sum()
    )
    prior = (
        spend_data[
            (spend_data["Date"] >= prior_start) & (spend_data["Date"] <= prior_end)
        ]
        .groupby("Category")[SPEND_COLUMN]
        .sum()
    )
    movers: list[dict[str, Any]] = []
    for category in sorted(set(recent.index) | set(prior.index)):
        cur_val = float(recent.get(category, 0.0))
        prev_val = float(prior.get(category, 0.0))
        delta = cur_val - prev_val
        pct = ((delta / abs(prev_val)) * 100.0) if abs(prev_val) >= 1.0 else None
        movers.append(
            {
                "category": str(category),
                "current_30d": round(cur_val, 2),
                "prior_30d": round(prev_val, 2),
                "delta": round(delta, 2),
                "pct": round(pct, 1) if pct is not None else None,
            }
        )
    rising = sorted(
        [m for m in movers if m["delta"] > 0],
        key=lambda item: item["delta"],
        reverse=True,
    )[:3]
    falling = sorted(
        [m for m in movers if m["delta"] < 0],
        key=lambda item: item["delta"],
    )[:3]
    return rising, falling


def _prior_month_metrics(
    daily: pd.DataFrame, latest_date: pd.Timestamp
) -> tuple[float, Optional[float]]:
    cur_month_start = latest_date.replace(day=1)
    prior_month_end = cur_month_start - pd.Timedelta(days=1)
    prior_month_start = prior_month_end.replace(day=1)
    prior_mask = (daily["Date"] >= prior_month_start) & (
        daily["Date"] <= prior_month_end
    )
    prior_month_spend = float(daily.loc[prior_mask, SPEND_COLUMN].sum())

    past = daily[daily["Date"] < cur_month_start].copy()
    if past.empty:
        return round(prior_month_spend, 2), None
    past["Month"] = past["Date"].dt.to_period("M")
    monthly_totals = past.groupby("Month")[SPEND_COLUMN].sum().sort_index()
    recent_three = monthly_totals.tail(3)
    three_month_avg = float(recent_three.mean()) if not recent_three.empty else None
    return (
        round(prior_month_spend, 2),
        round(three_month_avg, 2) if three_month_avg is not None else None,
    )


def build_kpi_summary(spend_data: pd.DataFrame) -> dict[str, Any]:
    """Compute executive KPI metrics and category movers from spend_data."""
    if spend_data.empty:
        return {"empty": True}

    cols = [SPEND_COLUMN]
    if REFUND_COLUMN in spend_data.columns:
        cols.append(REFUND_COLUMN)
    daily = spend_data.groupby("Date", as_index=False)[cols].sum().sort_values("Date")
    latest_date = pd.Timestamp(daily["Date"].max())
    month_start = latest_date.replace(day=1)
    year_start = latest_date.replace(month=1, day=1)
    days_in_month = calendar.monthrange(latest_date.year, latest_date.month)[1]

    mtd_spend = float(daily.loc[daily["Date"] >= month_start, SPEND_COLUMN].sum())
    mtd_pace = (mtd_spend / max(latest_date.day, 1)) * days_in_month
    prior_month, three_month_avg = _prior_month_metrics(daily, latest_date)
    trailing_30d = float(
        daily.loc[
            daily["Date"] >= latest_date - pd.Timedelta(days=29), SPEND_COLUMN
        ].sum()
    )
    trailing_90d = float(
        daily.loc[
            daily["Date"] >= latest_date - pd.Timedelta(days=89), SPEND_COLUMN
        ].sum()
    )
    ytd_spend = float(daily.loc[daily["Date"] >= year_start, SPEND_COLUMN].sum())
    refunds_90d = (
        float(
            daily.loc[
                daily["Date"] >= latest_date - pd.Timedelta(days=89), REFUND_COLUMN
            ].sum()
        )
        if REFUND_COLUMN in daily.columns
        else 0.0
    )
    refunds_total = (
        float(daily[REFUND_COLUMN].sum()) if REFUND_COLUMN in daily.columns else 0.0
    )
    rising, falling = _category_movers(spend_data, latest_date)
    return {
        "empty": False,
        "latest_date": latest_date.strftime("%Y-%m-%d"),
        "mtd_spend": round(mtd_spend, 2),
        "mtd_pace": round(mtd_pace, 2),
        "mtd_day": int(latest_date.day),
        "days_in_month": int(days_in_month),
        "prior_month_spend": prior_month,
        "three_month_avg": three_month_avg,
        "trailing_30d_spend": round(trailing_30d, 2),
        "trailing_90d_spend": round(trailing_90d, 2),
        "ytd_spend": round(ytd_spend, 2),
        "refunds_90d": round(refunds_90d, 2),
        "refunds_total": round(refunds_total, 2),
        "rising_categories": rising,
        "falling_categories": falling,
    }


def _detect_cadence(gaps: pd.Series, count: int) -> Optional[str]:
    if gaps.empty or count < 2:
        return None
    median_gap = float(gaps.median())
    if 25 <= median_gap <= 36:
        in_band = float(((gaps >= 20) & (gaps <= 45)).mean())
        return "Monthly" if in_band >= 0.6 else None
    if 330 <= median_gap <= 400:
        return "Annual"
    return None


def _recurring_status(
    latest_amount: float,
    prior_median: float,
    drift_pct: float,
    first_date: pd.Timestamp,
    latest_date: pd.Timestamp,
) -> str:
    if latest_amount - prior_median >= 1.0 and drift_pct >= 5.0:
        return "Price Increase"
    if (latest_date - first_date).days <= 90:
        return "New"
    return "Stable"


def _classify_recurring_group(
    merchant: str,
    category: str,
    group: pd.DataFrame,
    latest_date: pd.Timestamp,
) -> Optional[dict[str, Any]]:
    ordered = group.sort_values("Date")
    unique_dates = ordered.groupby("Date", as_index=False)[GROSS_SPEND_COLUMN].sum()
    gaps = unique_dates["Date"].diff().dt.days.dropna()
    cadence = _detect_cadence(gaps, len(unique_dates))
    if cadence is None:
        return None

    amounts = unique_dates[GROSS_SPEND_COLUMN]
    median_amount = float(amounts.median())
    if median_amount <= 0 or float(amounts.std(ddof=0)) / median_amount > 0.35:
        return None

    first_date = pd.Timestamp(unique_dates["Date"].iloc[0])
    if cadence == "Monthly" and len(unique_dates) == 2:
        if (latest_date - first_date).days > 95:
            return None

    latest_amount = float(amounts.iloc[-1])
    prior_median = float(amounts.iloc[:-1].median())
    drift_pct = (
        ((latest_amount - prior_median) / prior_median) * 100.0
        if prior_median > 0
        else 0.0
    )
    status = _recurring_status(
        latest_amount, prior_median, drift_pct, first_date, latest_date
    )
    return {
        "merchant": merchant,
        "category": category,
        "cadence": cadence,
        "count": int(len(unique_dates)),
        "avg_amount": round(float(amounts.mean()), 2),
        "latest_amount": round(latest_amount, 2),
        "drift_pct": round(drift_pct, 1),
        "status": status,
        "last_seen": pd.Timestamp(unique_dates["Date"].iloc[-1]).strftime("%Y-%m-%d"),
    }


def detect_recurring_charges(txns: Optional[pd.DataFrame]) -> list[dict[str, Any]]:
    """Detect recurring monthly/annual charges and flag new charges or price drift."""
    if txns is None or txns.empty:
        return []
    required = {"Date", "Merchant", "Category", GROSS_SPEND_COLUMN}
    if not required.issubset(txns.columns):
        return []

    debits = txns[txns[GROSS_SPEND_COLUMN] > 0].copy()
    if debits.empty:
        return []
    debits["Merchant"] = debits["Merchant"].astype(str).str.strip()
    debits = debits[debits["Merchant"] != ""]
    if debits.empty:
        return []

    latest_date = pd.Timestamp(debits["Date"].max())
    results: list[dict[str, Any]] = []
    for (merchant, category), group in debits.groupby(
        ["Merchant", "Category"], sort=False
    ):
        detected = _classify_recurring_group(
            str(merchant), str(category), group, latest_date
        )
        if detected is not None:
            results.append(detected)

    priority = {"Price Increase": 0, "New": 1, "Stable": 2}
    results.sort(
        key=lambda item: (priority.get(str(item["status"]), 3), -item["latest_amount"])
    )
    return results[:_MAX_EXPLORER_RECURRING]


def _outlier_excess(amount: float, cap: Optional[float]) -> float:
    return round(max(0.0, amount - float(cap)) if cap is not None else 0.0, 2)


def _build_outlier_explorer_rows(
    spend_data: pd.DataFrame,
    outlier_report: Optional[pd.DataFrame],
) -> list[dict[str, Any]]:
    cap = spend_data.attrs.get(CAP_ATTR)
    if outlier_report is not None and not outlier_report.empty:
        rows: list[dict[str, Any]] = []
        has_gross = GROSS_SPEND_COLUMN in outlier_report.columns
        grouped = outlier_report.groupby(["Date", "Category"], sort=False)
        for (date_val, category), group in grouped:
            daily_spend = float(group[DAILY_CATEGORY_SPEND_COLUMN].iloc[0])
            daily_gross = (
                float(group[GROSS_SPEND_COLUMN].sum())
                if has_gross
                else max(0.0, daily_spend)
            )
            top_merchants = (
                group.groupby("Merchant")[SPEND_COLUMN]
                .sum()
                .sort_values(ascending=False)
                .head(3)
                .index.astype(str)
                .tolist()
            )
            rows.append(
                {
                    "date": pd.Timestamp(str(date_val)).strftime("%Y-%m-%d"),
                    "category": str(category),
                    "daily_spend": round(daily_spend, 2),
                    "daily_gross": round(daily_gross, 2),
                    "excess": _outlier_excess(daily_spend, cap),
                    "excess_gross": _outlier_excess(daily_gross, cap),
                    "merchants": ", ".join(top_merchants),
                    "txn_count": int(len(group)),
                }
            )
        rows.sort(key=lambda item: (-item["daily_spend"], item["date"]))
        return rows[:_MAX_EMBEDDED_OUTLIERS]

    if spend_data.empty:
        return []
    capped = spend_data[spend_data[CAPPED_COLUMN]]
    if capped.empty:
        return []
    has_gross = GROSS_SPEND_COLUMN in spend_data.columns
    fallback_rows = []
    for _, row in (
        capped.sort_values(SPEND_COLUMN, ascending=False)
        .head(_MAX_EMBEDDED_OUTLIERS)
        .iterrows()
    ):
        daily_spend = float(row[SPEND_COLUMN])
        daily_gross = (
            float(row[GROSS_SPEND_COLUMN]) if has_gross else max(0.0, daily_spend)
        )
        fallback_rows.append(
            {
                "date": pd.Timestamp(row["Date"]).strftime("%Y-%m-%d"),
                "category": str(row["Category"]),
                "daily_spend": round(daily_spend, 2),
                "daily_gross": round(daily_gross, 2),
                "excess": _outlier_excess(daily_spend, cap),
                "excess_gross": _outlier_excess(daily_gross, cap),
                "merchants": "",
                "txn_count": 1,
            }
        )
    return fallback_rows


def _build_merchant_rows(
    txns: Optional[pd.DataFrame], *, only_other: bool, limit: int
) -> list[dict[str, Any]]:
    if txns is None or txns.empty:
        return []
    frame = txns.copy()
    if only_other:
        frame = frame[frame["Category"].isin(set(_OTHER_AUDIT_CATEGORIES))]
    if frame.empty:
        return []
    grouped = (
        frame.groupby(["Merchant", "Category"], as_index=False)
        .agg(
            txn_count=(SPEND_COLUMN, "size"),
            total_spend=(SPEND_COLUMN, "sum"),
            last_seen=("Date", "max"),
        )
        .sort_values("total_spend", ascending=False)
        .head(limit)
    )
    return [
        {
            "merchant": str(row["Merchant"]),
            "category": str(row["Category"]),
            "txn_count": int(row["txn_count"]),
            "total_spend": round(float(row["total_spend"]), 2),
            "avg_ticket": round(
                float(row["total_spend"]) / max(int(row["txn_count"]), 1), 2
            ),
            "last_seen": pd.Timestamp(row["last_seen"]).strftime("%Y-%m-%d"),
        }
        for _, row in grouped.iterrows()
    ]


def _build_merchant_daily_table(txns: Optional[pd.DataFrame]) -> dict[str, Any]:
    """Build compact dictionary-encoded daily merchant aggregates for filtering."""
    empty: dict[str, Any] = {"dates": [], "merchants": [], "categories": [], "rows": []}
    if txns is None or txns.empty:
        return empty
    required = {"Date", "Merchant", "Category", SPEND_COLUMN}
    if not required.issubset(txns.columns):
        return empty

    frame = txns.copy()
    frame["_date_str"] = pd.to_datetime(frame["Date"]).dt.strftime("%Y-%m-%d")
    frame["_merchant_str"] = frame["Merchant"].astype(str)
    frame["_category_str"] = frame["Category"].astype(str)
    if GROSS_SPEND_COLUMN not in frame.columns:
        frame[GROSS_SPEND_COLUMN] = frame[SPEND_COLUMN].clip(lower=0.0)

    grouped = frame.groupby(
        ["_date_str", "_merchant_str", "_category_str"], as_index=False
    ).agg(
        txn_count=(SPEND_COLUMN, "size"),
        net_spend=(SPEND_COLUMN, "sum"),
        gross_spend=(GROSS_SPEND_COLUMN, "sum"),
    )
    dates = sorted(grouped["_date_str"].unique().tolist())
    merchants = sorted(grouped["_merchant_str"].unique().tolist())
    categories = sorted(grouped["_category_str"].unique().tolist())
    date_idx = {val: idx for idx, val in enumerate(dates)}
    merchant_idx = {val: idx for idx, val in enumerate(merchants)}
    cat_idx = {val: idx for idx, val in enumerate(categories)}
    rows = [
        [
            date_idx[d],
            merchant_idx[m],
            cat_idx[c],
            int(cnt),
            round(float(net_val), 2),
            round(float(gross_val), 2),
        ]
        for d, m, c, cnt, net_val, gross_val in zip(
            grouped["_date_str"],
            grouped["_merchant_str"],
            grouped["_category_str"],
            grouped["txn_count"],
            grouped["net_spend"],
            grouped["gross_spend"],
        )
    ]
    return {
        "dates": dates,
        "merchants": merchants,
        "categories": categories,
        "rows": rows,
    }


def build_explorer_payload(
    spend_data: pd.DataFrame,
    *,
    txns: Optional[pd.DataFrame] = None,
    outlier_report: Optional[pd.DataFrame] = None,
) -> dict[str, Any]:
    """Build bounded JSON-serializable tables for the client-side drill-down UI."""
    return {
        "outliers": _build_outlier_explorer_rows(spend_data, outlier_report),
        "top_merchants": _build_merchant_rows(
            txns, only_other=False, limit=_MAX_EXPLORER_MERCHANTS
        ),
        "other_audit": _build_merchant_rows(
            txns, only_other=True, limit=_MAX_EXPLORER_OTHER
        ),
        "recurring": detect_recurring_charges(txns),
        "merchant_daily": _build_merchant_daily_table(txns),
    }


def _outlier_day_details(
    spend_data: pd.DataFrame, outlier_report: Optional[pd.DataFrame]
) -> dict[pd.Timestamp, tuple[str, str]]:
    capped_cats = (
        spend_data[spend_data[CAPPED_COLUMN]]
        .groupby("Date")["Category"]
        .apply(lambda s: ", ".join(sorted({str(v) for v in s})))
        .to_dict()
    )
    top_merchants_by_date: dict[pd.Timestamp, str] = {}
    if outlier_report is not None and not outlier_report.empty:
        for date_val, group in outlier_report.groupby("Date", sort=False):
            merchants = (
                group.groupby("Merchant")[SPEND_COLUMN]
                .sum()
                .sort_values(ascending=False)
                .head(3)
                .index.astype(str)
                .tolist()
            )
            top_merchants_by_date[pd.Timestamp(str(date_val))] = ", ".join(merchants)
    return {
        pd.Timestamp(str(dt)): (
            str(cats),
            top_merchants_by_date.get(pd.Timestamp(str(dt)), ""),
        )
        for dt, cats in capped_cats.items()
    }


def _trace_x_and_shared_flag(
    series: pd.Series, shared_dates: list[str]
) -> tuple[list[str], bool]:
    formatted = _format_dates(series)
    if len(shared_dates) >= 2 and formatted == shared_dates:
        return shared_dates, True
    return formatted, False


def _add_total_spend_trace(
    fig: go.Figure,
    total_spend: pd.DataFrame,
    *,
    include_customdata: bool,
    shared_dates: list[str],
    shared_x_traces: list[int],
) -> None:
    hovertemplate = (
        "Displayed rolling spend: $%{y:,.2f}/day<extra>Total rolling</extra>"
    )
    trace_kwargs: dict[str, object] = {}
    if include_customdata:
        trace_kwargs["customdata"] = _round_series(
            total_spend[RAW_ROLLING_SPEND_COLUMN]
        )
        hovertemplate = (
            "Displayed rolling spend: $%{y:,.2f}/day<br>"
            "Raw rolling spend: $%{customdata:,.2f}/day<extra>Total rolling</extra>"
        )
    x_vals, is_shared = _trace_x_and_shared_flag(total_spend["Date"], shared_dates)
    if is_shared:
        shared_x_traces.append(len(fig.data))
    fig.add_trace(
        go.Scatter(
            x=x_vals,
            y=_round_series(total_spend[ROLLING_SPEND_COLUMN]),
            mode="lines",
            name="Total rolling spend",
            fill="tozeroy",
            fillcolor="rgba(29, 91, 73, 0.06)",
            line={"color": "#1d5b49", "width": 2.2},
            hovertemplate=hovertemplate,
            **trace_kwargs,
        ),
        row=1,
        col=1,
    )


def _add_outlier_markers(
    fig: go.Figure,
    spend_data: pd.DataFrame,
    total_spend: pd.DataFrame,
    *,
    row: int,
    outlier_report: Optional[pd.DataFrame] = None,
) -> Optional[pd.DataFrame]:
    """Plot capped outlier days ON the rolling average curve to preserve Y scale."""
    capped_totals = (
        spend_data[spend_data[CAPPED_COLUMN]]
        .groupby("Date", as_index=False)[[SPEND_COLUMN]]
        .sum()
        .sort_values("Date")
    )
    if capped_totals.empty:
        return None

    marker_df = capped_totals.merge(
        total_spend[
            [
                "Date",
                ROLLING_SPEND_COLUMN,
                RAW_ROLLING_SPEND_COLUMN,
                GROSS_ROLLING_SPEND_COLUMN,
                RAW_GROSS_ROLLING_SPEND_COLUMN,
            ]
        ],
        on="Date",
        how="left",
    )
    details = _outlier_day_details(spend_data, outlier_report)
    hover_texts: list[str] = []
    for _, row_data in marker_df.iterrows():
        dt = pd.Timestamp(row_data["Date"])
        cats, merchants = details.get(dt, ("", ""))
        parts = [f"Raw spike: ${float(row_data[SPEND_COLUMN]):,.2f}"]
        if cats:
            parts.append(f"Category: {html.escape(cats)}")
        if merchants:
            parts.append(f"Top: {html.escape(merchants)}")
        hover_texts.append("<br>".join(parts))

    fig.add_trace(
        go.Scatter(
            x=_format_dates(marker_df["Date"]),
            y=_round_series(marker_df[ROLLING_SPEND_COLUMN]),
            mode="markers",
            name="Capped/outlier days",
            marker={
                "color": "rgba(166, 58, 43, 0.22)",
                "size": 5,
                "symbol": "circle",
                "line": {"color": "#a63a2b", "width": 1.3},
            },
            text=hover_texts,
            hovertemplate="%{text}<extra>Outlier day</extra>",
        ),
        row=row,
        col=1,
    )
    return marker_df


def _category_colors(categories: list[str]) -> dict[str, str]:
    non_other_palette = PLOTLY_COLORWAY[:-1]
    other_color = PLOTLY_COLORWAY[-1]
    colors: dict[str, str] = {}
    color_index = 0
    for category in categories:
        if category == "Other":
            colors[category] = other_color
        else:
            colors[category] = non_other_palette[color_index % len(non_other_palette)]
            color_index += 1
    return colors


def _add_category_area_traces(
    fig: go.Figure,
    spend_data: pd.DataFrame,
    categories: list[str],
    category_colors: dict[str, str],
    *,
    row: int,
    shared_dates: list[str],
    shared_x_traces: list[int],
) -> None:
    for category in categories:
        category_data = spend_data[spend_data["Category"] == category]
        x_vals, is_shared = _trace_x_and_shared_flag(
            category_data["Date"], shared_dates
        )
        if is_shared:
            shared_x_traces.append(len(fig.data))
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=_round_series(category_data[ROLLING_SPEND_COLUMN]),
                mode="lines",
                stackgroup="category_spend",
                hoveron="points+fills",
                name=category,
                legendgroup=category,
                line={"color": category_colors[category], "width": 1.1},
                hovertemplate="$%{y:,.2f}/day<extra>%{fullData.name}</extra>",
            ),
            row=row,
            col=1,
        )


def _add_category_share_traces(
    fig: go.Figure,
    share_data: pd.DataFrame,
    categories: list[str],
    category_colors: dict[str, str],
    *,
    row: int,
    shared_dates: list[str],
    shared_x_traces: list[int],
) -> None:
    for category in categories:
        category_data = share_data[share_data["Category"] == category]
        x_vals, is_shared = _trace_x_and_shared_flag(
            category_data["Date"], shared_dates
        )
        if is_shared:
            shared_x_traces.append(len(fig.data))
        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=_round_series(category_data[SHARE_PERCENT_COLUMN]),
                mode="lines",
                stackgroup="category_share",
                groupnorm="percent",
                hoveron="points+fills",
                name=category,
                legendgroup=category,
                showlegend=False,
                line={"color": category_colors[category], "width": 1},
                hovertemplate="%{y:.1f}%<extra>%{fullData.name}</extra>",
            ),
            row=row,
            col=1,
        )


def _pivot_monthly_mode(
    monthly_spend: pd.DataFrame,
    category_order: list[str],
    column: str,
) -> pd.DataFrame:
    return (
        monthly_spend.pivot(index="Category", columns="Month", values=column)
        .reindex(category_order)
        .fillna(0.0)
        .round(2)
    )


def _build_heatmap_payload(
    monthly_spend: pd.DataFrame,
) -> Optional[dict[str, Any]]:
    """Build JSON-serializable monthly matrices across modes for client filtering."""
    if monthly_spend.empty:
        return None
    category_order = (
        monthly_spend.groupby("Category")[SPEND_COLUMN]
        .sum()
        .sort_values(ascending=False)
        .index.tolist()
    )
    capped_net = _pivot_monthly_mode(
        monthly_spend, category_order, DISPLAY_SPEND_COLUMN
    )
    raw_net = _pivot_monthly_mode(monthly_spend, category_order, SPEND_COLUMN)
    gross_col = (
        GROSS_SPEND_COLUMN
        if GROSS_SPEND_COLUMN in monthly_spend.columns
        else SPEND_COLUMN
    )
    capped_gross_col = (
        DISPLAY_GROSS_SPEND_COLUMN
        if DISPLAY_GROSS_SPEND_COLUMN in monthly_spend.columns
        else DISPLAY_SPEND_COLUMN
    )
    capped_gross = _pivot_monthly_mode(monthly_spend, category_order, capped_gross_col)
    raw_gross = _pivot_monthly_mode(monthly_spend, category_order, gross_col)
    month_labels = [pd.Timestamp(m).strftime("%Y-%m") for m in capped_net.columns]
    return {
        "months": month_labels,
        "categories": capped_net.index.tolist(),
        "modes": {
            "capped_net": capped_net.values.tolist(),
            "raw_net": raw_net.values.tolist(),
            "capped_gross": capped_gross.values.tolist(),
            "raw_gross": raw_gross.values.tolist(),
        },
    }


def _compute_heatmap_zmax(matrix: list[list[float]]) -> float:
    """Return a robust 97th-percentile upper color bound across positive values."""
    positives = sorted(
        float(val)
        for row in matrix
        for val in row
        if val is not None and math.isfinite(float(val)) and float(val) > 0
    )
    if not positives:
        return 1.0
    pos = 0.97 * (len(positives) - 1)
    low = int(math.floor(pos))
    high = min(len(positives) - 1, low + 1)
    zmax = positives[low] + (pos - low) * (positives[high] - positives[low])
    return round(max(1.0, zmax), 2)


def _heatmap_colorbar_config(fig: go.Figure, *, row: int) -> dict[str, Any]:
    axis_obj = getattr(fig.layout, _row_axis_layout_name(row, "y"), None)
    domain = getattr(axis_obj, "domain", None)
    if domain and len(domain) == 2:
        y0, y1 = float(domain[0]), float(domain[1])
        cb_len = round(max(0.12, y1 - y0), 3)
        cb_y = round((y0 + y1) / 2.0, 3)
    else:
        cb_len = 0.22
        cb_y = 0.11
    return {
        "title": {"text": "Monthly $", "font": {"size": 11, "color": "#6e685f"}},
        "len": cb_len,
        "y": cb_y,
        "yanchor": "middle",
        "thickness": 12,
        "outlinewidth": 0,
        "tickprefix": "$",
        "tickfont": {"size": 10, "color": "#6e685f"},
    }


def _add_monthly_heatmap(
    fig: go.Figure, monthly_spend: pd.DataFrame, *, row: int
) -> Optional[int]:
    payload = _build_heatmap_payload(monthly_spend)
    if payload is None:
        return None

    z_values = payload["modes"]["capped_net"]
    zmax = _compute_heatmap_zmax(z_values)
    trace_idx = len(fig.data)
    fig.add_trace(
        go.Heatmap(
            x=payload["months"],
            y=payload["categories"],
            z=z_values,
            zmin=0,
            zmax=zmax,
            customdata=payload["modes"]["raw_net"],
            colorscale=_HEATMAP_COLORSCALE,
            colorbar=_heatmap_colorbar_config(fig, row=row),
            hovertemplate=(
                "%{x} · %{y}<br>"
                "Capped Net monthly spend: $%{z:,.2f}<br>"
                "Raw Net monthly spend: $%{customdata:,.2f}<extra></extra>"
            ),
        ),
        row=row,
        col=1,
    )
    return trace_idx


def _build_subplot_spec(
    *,
    include_total_spend: bool,
    include_category_share: bool,
    include_heatmap: bool,
) -> tuple[list[str], list[float], dict[str, Optional[int]]]:
    titles: list[str] = []
    heights: list[float] = []
    row_map: dict[str, Optional[int]] = {
        "total": None,
        "category": None,
        "share": None,
        "heatmap": None,
    }
    row_idx = 1
    if include_total_spend:
        titles.append("Total rolling daily spend")
        heights.append(0.20 if include_heatmap else 0.26)
        row_map["total"] = row_idx
        row_idx += 1
    titles.append("Rolling daily spend by category")
    heights.append(
        0.32
        if include_total_spend
        else (0.44 if include_category_share or include_heatmap else 1.0)
    )
    row_map["category"] = row_idx
    row_idx += 1
    if include_category_share:
        titles.append("Rolling category share of spend")
        heights.append(
            0.22 if include_total_spend else (0.30 if include_heatmap else 0.42)
        )
        row_map["share"] = row_idx
        row_idx += 1
    if include_heatmap:
        titles.append("Monthly category spend (sorted by total)")
        heights.append(
            0.26 if include_total_spend else (0.28 if include_category_share else 0.42)
        )
        row_map["heatmap"] = row_idx
    return titles, heights, row_map


def _mode_specs(spend_data: pd.DataFrame) -> list[tuple[str, str]]:
    has_gross = (
        GROSS_ROLLING_SPEND_COLUMN in spend_data.columns
        and RAW_GROSS_ROLLING_SPEND_COLUMN in spend_data.columns
    )
    specs = [
        ("capped_net", ROLLING_SPEND_COLUMN),
        ("raw_net", RAW_ROLLING_SPEND_COLUMN),
    ]
    if has_gross:
        specs.extend(
            [
                ("capped_gross", GROSS_ROLLING_SPEND_COLUMN),
                ("raw_gross", RAW_GROSS_ROLLING_SPEND_COLUMN),
            ]
        )
    return specs


def _dedupe_mode_series(
    values: list[Optional[float]],
    prior_series: dict[str, list[Optional[float]]],
) -> Any:
    for ref_key, ref_vals in prior_series.items():
        if values == ref_vals:
            return None if ref_key == "capped_net" else ref_key
    return values


def _build_mode_y_payload(
    *,
    total_spend: pd.DataFrame,
    spend_data: pd.DataFrame,
    categories: list[str],
    marker_df: Optional[pd.DataFrame],
    total_trace_idx: Optional[int],
    marker_trace_idx: Optional[int],
    category_trace_indices: list[int],
) -> tuple[list[int], dict[str, list[Any]]]:
    """Build compact alternate-mode y arrays without duplicating Capped Net."""
    trace_indices: list[int] = []
    frames: list[pd.DataFrame] = []
    if total_trace_idx is not None:
        trace_indices.append(total_trace_idx)
        frames.append(total_spend)
    if marker_trace_idx is not None and marker_df is not None:
        trace_indices.append(marker_trace_idx)
        frames.append(marker_df)
    for cat, idx in zip(categories, category_trace_indices):
        trace_indices.append(idx)
        frames.append(spend_data[spend_data["Category"] == cat])
    if not trace_indices:
        return [], {}

    specs = _mode_specs(spend_data)
    alt_modes = specs[1:]
    mode_y: dict[str, list[Any]] = {mode_key: [] for mode_key, _ in alt_modes}
    for frame in frames:
        prior: dict[str, list[Optional[float]]] = {
            "capped_net": _round_series(frame[ROLLING_SPEND_COLUMN])
        }
        for mode_key, col_name in alt_modes:
            vals = _round_series(frame[col_name])
            encoded = _dedupe_mode_series(vals, prior)
            mode_y[mode_key].append(encoded)
            if isinstance(encoded, list):
                prior[mode_key] = vals
    return trace_indices, mode_y


def _daily_date_bounds(spend_data: pd.DataFrame) -> Optional[tuple[str, str]]:
    """Return inclusive (min_date, max_date) ISO strings for daily x-axes."""
    if spend_data.empty or "Date" not in spend_data.columns:
        return None
    dates = pd.to_datetime(spend_data["Date"], errors="coerce").dropna()
    if dates.empty:
        return None
    return (
        pd.Timestamp(dates.min()).strftime("%Y-%m-%d"),
        pd.Timestamp(dates.max()).strftime("%Y-%m-%d"),
    )


def _configure_daily_xaxes(
    fig: go.Figure,
    daily_rows: list[int],
    date_bounds: Optional[tuple[str, str]],
    *,
    range_selector_y: float,
) -> None:
    if not daily_rows:
        return
    primary_xaxis_kwargs: dict[str, Any] = {
        "rangeselector": {
            "buttons": [
                {"count": 3, "label": "3M", "step": "month", "stepmode": "backward"},
                {"count": 6, "label": "6M", "step": "month", "stepmode": "backward"},
                {"count": 1, "label": "YTD", "step": "year", "stepmode": "todate"},
                {"count": 1, "label": "1Y", "step": "year", "stepmode": "backward"},
                {"count": 3, "label": "3Y", "step": "year", "stepmode": "backward"},
                {"step": "all", "label": "All"},
            ],
            "x": 0.0,
            "xanchor": "left",
            "y": range_selector_y,
            "yanchor": "bottom",
            "bgcolor": "#f1eee7",
            "activecolor": "#d9eae3",
            "bordercolor": "#e4dfd5",
            "borderwidth": 1,
            "font": {"color": "#1c1917", "size": 11},
        }
    }
    if date_bounds is not None:
        min_date, max_date = date_bounds
        primary_xaxis_kwargs["range"] = [min_date, max_date]
        primary_xaxis_kwargs["autorangeoptions"] = {
            "clipmin": min_date,
            "clipmax": max_date,
        }
    fig.update_xaxes(row=daily_rows[0], col=1, **primary_xaxis_kwargs)
    for synced_row in daily_rows[1:]:
        fig.update_xaxes(matches="x", showticklabels=True, row=synced_row, col=1)


def _configure_chart_layout(
    fig: go.Figure,
    row_map: dict[str, Optional[int]],
    *,
    num_rows: int,
    categories: list[str],
    date_bounds: Optional[tuple[str, str]] = None,
) -> None:
    has_heatmap = row_map["heatmap"] is not None
    max_cat_len = max((len(str(c)) for c in categories), default=0)
    margin_l = min(220, max(172, max_cat_len * 7 + 20)) if has_heatmap else 76
    margin_r = 78 if has_heatmap else 28
    margin_t = 148
    margin_b = 52
    height = max(560, num_rows * 320 + 60)
    plot_height = max(240, height - margin_t - margin_b)
    range_selector_y = round(1.0 + (28.0 / plot_height), 4)
    legend_y = round(1.0 + (66.0 / plot_height), 4)

    fig.update_layout(
        template="none",
        hovermode="x unified",
        height=height,
        margin={"l": margin_l, "r": margin_r, "t": margin_t, "b": margin_b},
        paper_bgcolor="#fffefb",
        plot_bgcolor="#fffefb",
        font={
            "family": (
                '-apple-system, BlinkMacSystemFont, "SF Pro Text", '
                '"Segoe UI", system-ui, sans-serif'
            ),
            "color": "#1c1917",
            "size": 12,
        },
        hoverlabel={
            "bgcolor": "#fffefb",
            "bordercolor": "#cec7ba",
            "font": {"color": "#1c1917", "size": 12},
        },
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": legend_y,
            "xanchor": "left",
            "x": 0.0,
            "bgcolor": "rgba(255,254,251,0)",
            "font": {"size": 11, "color": "#44403c"},
        },
    )
    fig.update_annotations(font={"size": 13, "color": "#1c1917"})
    fig.update_xaxes(
        gridcolor="#ede9e0",
        zerolinecolor="#d8d2c6",
        linecolor="#e4dfd5",
        tickfont={"color": "#6e685f", "size": 11},
        title_font={"color": "#6e685f", "size": 11},
    )
    fig.update_yaxes(
        gridcolor="#ede9e0",
        zerolinecolor="#d8d2c6",
        linecolor="#e4dfd5",
        tickfont={"color": "#6e685f", "size": 11},
        title_font={"color": "#6e685f", "size": 11},
    )

    daily_rows = [
        r for r in (row_map["total"], row_map["category"], row_map["share"]) if r
    ]
    _configure_daily_xaxes(
        fig, daily_rows, date_bounds, range_selector_y=range_selector_y
    )

    if row_map["total"] is not None:
        fig.update_yaxes(
            title_text="Rolling $/day", tickprefix="$", row=row_map["total"], col=1
        )
    if row_map["category"] is not None:
        fig.update_yaxes(
            title_text="Category $/day", tickprefix="$", row=row_map["category"], col=1
        )
    if row_map["share"] is not None:
        fig.update_yaxes(
            title_text="Share %",
            range=[0, 100],
            ticksuffix="%",
            row=row_map["share"],
            col=1,
        )
    if row_map["heatmap"] is not None:
        fig.update_xaxes(
            matches=None,
            title_text="Month",
            showticklabels=True,
            showgrid=False,
            row=row_map["heatmap"],
            col=1,
        )
        fig.update_yaxes(
            autorange="reversed",
            showgrid=False,
            tickfont={"color": "#1c1917", "size": 11},
            row=row_map["heatmap"],
            col=1,
        )


def _fmt_money(value: Optional[float]) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _format_human_date(iso_date: str) -> str:
    try:
        ts = pd.Timestamp(iso_date)
        return f"{ts.strftime('%b')} {ts.day}, {ts.year}"
    except Exception:
        return iso_date


def _render_delta_inline(current: float, baseline: Optional[float], label: str) -> str:
    if baseline is None or abs(baseline) < 1.0:
        return f'<span class="delta neutral">{html.escape(label)} —</span>'
    delta_pct = ((current - baseline) / abs(baseline)) * 100.0
    css_cls = "up" if delta_pct > 2 else ("down" if delta_pct < -2 else "neutral")
    sign = "+" if delta_pct > 0 else ""
    return (
        f'<span class="delta {css_cls}">'
        f"{sign}{delta_pct:.1f}% vs {html.escape(label)}</span>"
    )


def _render_accounts_section(
    account_summary: Optional[dict[str, float | int]],
) -> str:
    if not account_summary:
        return ""
    count = int(account_summary["account_count"])
    acct_label = "1 account" if count == 1 else f"{count} accounts"
    return (
        '<section class="card ledger-card" aria-label="Account Balances Snapshot">'
        '<div class="section-head"><h2>Net Worth &amp; Account Balances</h2>'
        f'<span class="subtle">{acct_label}</span></div>'
        '<div class="ledger-strip cols-4">'
        '<div class="ledger-item"><span class="ledger-label">Net Worth</span>'
        f'<b class="ledger-val">{_fmt_money(float(account_summary["net_worth"]))}'
        "</b></div>"
        '<div class="ledger-item"><span class="ledger-label">Cash</span>'
        f'<b class="ledger-val">{_fmt_money(float(account_summary["cash"]))}'
        "</b></div>"
        '<div class="ledger-item">'
        '<span class="ledger-label">Investments &amp; Assets</span>'
        f'<b class="ledger-val">{_fmt_money(float(account_summary["investments"]))}'
        "</b></div>"
        '<div class="ledger-item"><span class="ledger-label">Credit &amp; Debt</span>'
        f'<b class="ledger-val debt">'
        f'{_fmt_money(float(account_summary["credit_debt"]))}</b></div>'
        "</div></section>"
    )


def _render_movers_list(items: list[dict[str, Any]], css_cls: str, title: str) -> str:
    if not items:
        body = '<li class="subtle">No significant shift in the last 30 days.</li>'
    else:
        rows = []
        for item in items:
            sign = "+" if item["delta"] > 0 else ""
            pct_str = f" ({sign}{item['pct']:.1f}%)" if item["pct"] is not None else ""
            rows.append(
                "<li>"
                f'<span class="mover-cat">{html.escape(str(item["category"]))}</span>'
                f'<b class="mover-val {css_cls}">{sign}'
                f'{_fmt_money(float(item["delta"]))}{html.escape(pct_str)}</b>'
                "</li>"
            )
        body = "".join(rows)
    return f'<div class="mover-box"><h3>{html.escape(title)}</h3><ul>{body}</ul></div>'


def _render_kpi_section(kpis: dict[str, Any]) -> str:
    if kpis.get("empty"):
        return ""
    pace_vs_prior = _render_delta_inline(
        float(kpis["mtd_pace"]), float(kpis["prior_month_spend"]), "prior mo"
    )
    pace_vs_avg = _render_delta_inline(
        float(kpis["mtd_pace"]), kpis.get("three_month_avg"), "3m avg"
    )
    rising_html = _render_movers_list(
        kpis.get("rising_categories", []), "up-txt", "Top Rising Categories (30d)"
    )
    falling_html = _render_movers_list(
        kpis.get("falling_categories", []), "down-txt", "Top Falling Categories (30d)"
    )
    return (
        '<section class="card ledger-card" aria-label="Executive Spending Summary">'
        '<div class="ledger-strip cols-4">'
        '<div class="ledger-item">'
        '<span class="ledger-label">Month-to-Date Net Spend</span>'
        f'<b class="ledger-val">{_fmt_money(float(kpis["mtd_spend"]))}</b>'
        f'<div class="ledger-sub">Pace {_fmt_money(float(kpis["mtd_pace"]))}/mo · '
        f'day {kpis["mtd_day"]} of {kpis["days_in_month"]}</div>'
        f'<div class="delta-line">{pace_vs_prior}'
        f'<span class="sep" aria-hidden="true">·</span>{pace_vs_avg}</div></div>'
        '<div class="ledger-item">'
        '<span class="ledger-label">Trailing 30d / 90d Net</span>'
        f'<b class="ledger-val">{_fmt_money(float(kpis["trailing_30d_spend"]))}</b>'
        f'<div class="ledger-sub">90d: '
        f'{_fmt_money(float(kpis["trailing_90d_spend"]))}</div></div>'
        '<div class="ledger-item">'
        '<span class="ledger-label">Year-to-Date Net Spend</span>'
        f'<b class="ledger-val">{_fmt_money(float(kpis["ytd_spend"]))}</b>'
        f'<div class="ledger-sub">Prior mo: '
        f'{_fmt_money(float(kpis["prior_month_spend"]))}</div></div>'
        '<div class="ledger-item">'
        '<span class="ledger-label">Refunds &amp; Credits</span>'
        f'<b class="ledger-val down-txt">{_fmt_money(float(kpis["refunds_90d"]))}</b>'
        f'<div class="ledger-sub">90d offset · Total '
        f'{_fmt_money(float(kpis["refunds_total"]))}</div></div>'
        "</div>"
        f'<div class="movers-grid">{rising_html}{falling_html}</div>'
        "</section>"
    )


def _axis_layout_name(axis_ref: Optional[str], axis: str) -> str:
    """Convert a Plotly trace axis reference ('x', 'x4', None) to a layout key."""
    if not axis_ref or axis_ref == axis:
        return f"{axis}axis"
    if axis_ref.startswith(axis):
        return f"{axis}axis{axis_ref[len(axis):]}"
    return f"{axis}axis"


def _row_axis_layout_name(row: int, axis: str) -> str:
    return f"{axis}axis" if row == 1 else f"{axis}axis{row}"


def _build_chart_sync_payload(
    *,
    fig: go.Figure,
    row_map: dict[str, Optional[int]],
    monthly_spend: pd.DataFrame,
    spend_data: pd.DataFrame,
    categories: list[str],
    category_trace_indices: list[int],
    heatmap_trace_idx: Optional[int],
    date_bounds: Optional[tuple[str, str]],
    mode_trace_indices: list[int],
    mode_y: dict[str, list[Any]],
) -> dict[str, Any]:
    """Build client-side chart metadata so filters propagate to heatmap & explorer."""
    daily_rows = [
        r for r in (row_map["total"], row_map["category"], row_map["share"]) if r
    ]
    daily_xaxes = [_row_axis_layout_name(r, "x") for r in daily_rows]
    mode_keys = [key for key, _ in _mode_specs(spend_data)]
    heatmap_xaxis: Optional[str] = None
    heatmap_yaxis: Optional[str] = None
    if heatmap_trace_idx is not None and heatmap_trace_idx < len(fig.data):
        hm_trace = fig.data[heatmap_trace_idx]
        heatmap_xaxis = _axis_layout_name(getattr(hm_trace, "xaxis", None), "x")
        heatmap_yaxis = _axis_layout_name(getattr(hm_trace, "yaxis", None), "y")
    return {
        "heatmap": (
            _build_heatmap_payload(monthly_spend)
            if heatmap_trace_idx is not None
            else None
        ),
        "heatmap_trace_idx": heatmap_trace_idx,
        "heatmap_xaxis": heatmap_xaxis,
        "heatmap_yaxis": heatmap_yaxis,
        "daily_xaxes": daily_xaxes,
        "categories": categories,
        "category_trace_indices": category_trace_indices,
        "legend_trace_indices": list(range(len(fig.data))),
        "mode_keys": mode_keys,
        "mode_trace_indices": mode_trace_indices,
        "mode_y": mode_y,
        "other_categories": list(_OTHER_AUDIT_CATEGORIES),
        "date_bounds": (
            {"min": date_bounds[0], "max": date_bounds[1]}
            if date_bounds is not None
            else None
        ),
        "display_limits": {
            "outliers": _MAX_EXPLORER_OUTLIERS,
            "top_merchants": _MAX_EXPLORER_MERCHANTS,
            "other_audit": _MAX_EXPLORER_OTHER,
            "recurring": _MAX_EXPLORER_RECURRING,
        },
    }


_EXPLORER_SYNC_SCRIPT = """<script>
(function() {
  const csvLink = document.getElementById('outliers-csv-link');
  const href = csvLink ? csvLink.getAttribute('href') : '';
  if (csvLink && window.location.search && !href.includes('?')) {
    csvLink.href = href + window.location.search;
  }
  const raw = document.getElementById('spend-explorer-data');
  if (!raw) return;
  const DATA = JSON.parse(raw.textContent || '{}');
  const syncEl = document.getElementById('spend-chart-sync');
  const SYNC = syncEl ? JSON.parse(syncEl.textContent || '{}') : {};
  const MODE_META = {
    capped_net: {
      label: 'Capped Net', rawKey: 'raw_net', rawLabel: 'Raw Net',
      isGross: false, isCapped: true
    },
    raw_net: {
      label: 'Raw Net', rawKey: 'raw_net', rawLabel: 'Raw Net',
      isGross: false, isCapped: false
    },
    capped_gross: {
      label: 'Capped Gross', rawKey: 'raw_gross', rawLabel: 'Raw Gross',
      isGross: true, isCapped: true
    },
    raw_gross: {
      label: 'Raw Gross', rawKey: 'raw_gross', rawLabel: 'Raw Gross',
      isGross: true, isCapped: false
    }
  };
  const MODE_KEYS = Array.isArray(SYNC.mode_keys)
    ? SYNC.mode_keys : ['capped_net', 'raw_net'];
  const MODE_TRACE_INDICES = Array.isArray(SYNC.mode_trace_indices)
    ? SYNC.mode_trace_indices : [];
  const MODE_Y = (SYNC.mode_y && typeof SYNC.mode_y === 'object') ? SYNC.mode_y : {};
  const DAILY_XAXES = Array.isArray(SYNC.daily_xaxes) && SYNC.daily_xaxes.length
    ? SYNC.daily_xaxes : ['xaxis'];
  const CAT_TRACE_INDICES = Array.isArray(SYNC.category_trace_indices)
    ? SYNC.category_trace_indices : [];
  const ALL_CATEGORIES = Array.isArray(SYNC.categories) ? SYNC.categories : [];
  const OTHER_CATS = new Set(
    Array.isArray(SYNC.other_categories)
      ? SYNC.other_categories
      : ['Other', 'Services/Other', 'Uncategorized']
  );
  const MIN_DATE = (SYNC.date_bounds && SYNC.date_bounds.min) || null;
  const MAX_DATE = (SYNC.date_bounds && SYNC.date_bounds.max) || null;
  const DISPLAY_LIMITS = SYNC.display_limits || {
    outliers: 150, top_merchants: 150, other_audit: 100, recurring: 80
  };
  let initialModeY = null;
  if (Array.isArray(window.__SPEND_BOOT_DATA__) && MODE_TRACE_INDICES.length) {
    initialModeY = MODE_TRACE_INDICES.map(i => {
      const tr = window.__SPEND_BOOT_DATA__[i];
      return tr && Array.isArray(tr.y) ? tr.y : [];
    });
    delete window.__SPEND_BOOT_DATA__;
  }
  let activeTab = 'outliers', sortKey = 'daily_spend', sortAsc = false;
  let filterStart = null, filterEnd = null;
  let activeCategories = null;
  let activeMode = 'capped_net';
  let isSyncingChart = false;
  let gd = null;
  const searchEl = document.getElementById('exp-search');
  const catEl = document.getElementById('exp-cat');
  const countEl = document.getElementById('exp-count');
  const activeFiltersEl = document.getElementById('exp-active-filters');
  const modeButtons = Array.from(
    document.querySelectorAll('#spend-mode-toggle .seg-btn')
  );
  const thead = document.querySelector('#exp-table thead');
  const tbody = document.querySelector('#exp-table tbody');
  const moneyFmt = {minimumFractionDigits: 2, maximumFractionDigits: 2};

  function round2(n) {
    return Math.round(n * 100) / 100;
  }
  function computeHeatmapZmax(matrix) {
    const positives = [];
    for (let r = 0; r < matrix.length; r++) {
      const row = matrix[r] || [];
      for (let c = 0; c < row.length; c++) {
        const v = Number(row[c]);
        if (Number.isFinite(v) && v > 0) positives.push(v);
      }
    }
    if (!positives.length) return 1;
    positives.sort((a, b) => a - b);
    const pos = 0.97 * (positives.length - 1);
    const lo = Math.floor(pos);
    const hi = Math.min(positives.length - 1, lo + 1);
    const zmax = positives[lo] + (pos - lo) * (positives[hi] - positives[lo]);
    return Math.max(1, round2(zmax));
  }
  function captureInitialModeY() {
    if (initialModeY || !gd || !Array.isArray(gd.data) || !MODE_TRACE_INDICES.length) {
      return;
    }
    initialModeY = MODE_TRACE_INDICES.map(i => {
      const tr = gd.data[i];
      return tr && Array.isArray(tr.y) ? tr.y.slice() : [];
    });
  }
  function getModeY(modeKey) {
    captureInitialModeY();
    if (!initialModeY) return null;
    if (modeKey === 'capped_net') return initialModeY;
    const entry = MODE_Y[modeKey];
    if (!Array.isArray(entry)) return null;
    return entry.map((val, idx) => {
      if (val === null) return initialModeY[idx];
      if (typeof val === 'string' && Array.isArray(MODE_Y[val])) {
        const ref = MODE_Y[val][idx];
        return ref === null ? initialModeY[idx] : ref;
      }
      return val;
    });
  }
  function syncModeButtons() {
    for (const btn of modeButtons) {
      const isActive = btn.dataset.mode === activeMode;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    }
  }
  function setMode(modeKey) {
    if (!MODE_META[modeKey] || modeKey === activeMode) return;
    activeMode = modeKey;
    syncModeButtons();
    const nextY = getModeY(modeKey);
    if (gd && typeof Plotly !== 'undefined' && nextY && MODE_TRACE_INDICES.length) {
      isSyncingChart = true;
      Promise.resolve(Plotly.restyle(gd, {y: nextY}, MODE_TRACE_INDICES))
        .catch(() => null)
        .finally(() => {
          isSyncingChart = false;
          applyAllFilters();
        });
      return;
    }
    applyAllFilters();
  }
  function isGrossMode() {
    const meta = MODE_META[activeMode];
    return Boolean(meta && meta.isGross);
  }
  function getSchemas() {
    const gross = isGrossMode();
    const spendHdr = gross ? 'Total Gross Spend' : 'Total Net Spend';
    const dailyHdr = gross ? 'Daily Gross' : 'Daily Spend';
    return {
      outliers: [
        ['date', 'Date', 'str'], ['category', 'Category', 'str'],
        ['daily_spend', dailyHdr, 'money'], ['excess', 'Above Cap', 'money'],
        ['merchants', 'Top Merchants', 'str'], ['txn_count', 'Txns', 'num']
      ],
      top_merchants: [
        ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
        ['txn_count', 'Txns', 'num'], ['total_spend', spendHdr, 'money'],
        ['avg_ticket', 'Avg Ticket', 'money'], ['last_seen', 'Last Seen', 'str']
      ],
      other_audit: [
        ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
        ['txn_count', 'Txns', 'num'], ['total_spend', spendHdr, 'money'],
        ['avg_ticket', 'Avg Ticket', 'money'], ['last_seen', 'Last Seen', 'str']
      ],
      recurring: [
        ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
        ['cadence', 'Cadence', 'str'], ['count', 'Count', 'num'],
        ['avg_amount', 'Avg', 'money'], ['latest_amount', 'Latest', 'money'],
        ['drift_pct', 'Drift %', 'pct'], ['status', 'Status', 'badge']
      ]
    };
  }
  function fmtVal(val, kind) {
    if (val === null || val === undefined || val === '') return '—';
    if (kind === 'money') {
      const n = Number(val);
      return (n < 0 ? '-$' : '$') + Math.abs(n).toLocaleString(undefined, moneyFmt);
    }
    if (kind === 'pct') {
      return (Number(val) > 0 ? '+' : '') + Number(val).toFixed(1) + '%';
    }
    return String(val);
  }
  function toIsoDate(val) {
    if (val === null || val === undefined) return null;
    if (typeof val === 'number' && isFinite(val)) {
      return new Date(val).toISOString().slice(0, 10);
    }
    const s = String(val).trim();
    const m = s.match(/^(\\d{4}-\\d{2}-\\d{2})/);
    if (m) return m[1];
    const d = new Date(s);
    return isNaN(d.getTime()) ? null : d.toISOString().slice(0, 10);
  }
  function dateInRange(dateStr) {
    if (!dateStr) return true;
    if (filterStart && dateStr < filterStart) return false;
    if (filterEnd && dateStr > filterEnd) return false;
    return true;
  }
  function categoryActive(cat) {
    return activeCategories === null || activeCategories.has(cat);
  }
  function sameCategoryFilter(a, b) {
    if (a === null && b === null) return true;
    if (a === null || b === null || a.size !== b.size) return false;
    for (const v of a) {
      if (!b.has(v)) return false;
    }
    return true;
  }
  function buildMerchantRows(onlyOther) {
    const md = DATA.merchant_daily;
    const gross = isGrossMode();
    if (!md || !Array.isArray(md.rows) || !md.rows.length) {
      const fallbackKey = onlyOther ? 'other_audit' : 'top_merchants';
      return (DATA[fallbackKey] || []).filter(r =>
        categoryActive(r.category) && dateInRange(r.last_seen)
      );
    }
    const dates = md.dates || [];
    const merchants = md.merchants || [];
    const cats = md.categories || [];
    const agg = new Map();
    for (let i = 0; i < md.rows.length; i++) {
      const row = md.rows[i];
      const dateStr = dates[row[0]];
      if (!dateInRange(dateStr)) continue;
      const cat = cats[row[2]];
      if (onlyOther && !OTHER_CATS.has(cat)) continue;
      if (!categoryActive(cat)) continue;
      const mIdx = row[1];
      const cIdx = row[2];
      const key = mIdx + '\\0' + cIdx;
      const spendVal = gross ? row[5] : row[4];
      let entry = agg.get(key);
      if (!entry) {
        entry = {
          merchant: merchants[mIdx],
          category: cat,
          txn_count: 0,
          total_spend: 0,
          last_seen: dateStr
        };
        agg.set(key, entry);
      }
      entry.txn_count += row[3];
      entry.total_spend += spendVal;
      if (dateStr > entry.last_seen) entry.last_seen = dateStr;
    }
    const out = [];
    for (const entry of agg.values()) {
      const total = round2(entry.total_spend);
      out.push({
        merchant: entry.merchant,
        category: entry.category,
        txn_count: entry.txn_count,
        total_spend: total,
        avg_ticket: round2(total / Math.max(entry.txn_count, 1)),
        last_seen: entry.last_seen
      });
    }
    return out;
  }
  function buildRecurringRows() {
    const base = (DATA.recurring || []).filter(r => categoryActive(r.category));
    if (!filterStart && !filterEnd) return base;
    const md = DATA.merchant_daily;
    if (!md || !Array.isArray(md.rows) || !md.rows.length) {
      return base.filter(r => dateInRange(r.last_seen));
    }
    const dates = md.dates || [];
    const merchants = md.merchants || [];
    const cats = md.categories || [];
    const byKey = new Map();
    for (let i = 0; i < md.rows.length; i++) {
      const row = md.rows[i];
      const gross = row[5];
      if (!(gross > 0)) continue;
      const dateStr = dates[row[0]];
      if (!dateInRange(dateStr)) continue;
      const cat = cats[row[2]];
      if (!categoryActive(cat)) continue;
      const mName = String(merchants[row[1]] || '').trim();
      const key = mName + '\\0' + cat;
      let dateMap = byKey.get(key);
      if (!dateMap) {
        dateMap = new Map();
        byKey.set(key, dateMap);
      }
      dateMap.set(dateStr, (dateMap.get(dateStr) || 0) + gross);
    }
    const filtered = [];
    for (const rec of base) {
      const key = String(rec.merchant || '').trim() + '\\0' + rec.category;
      const dateMap = byKey.get(key);
      if (!dateMap || !dateMap.size) continue;
      const sortedDates = [...dateMap.keys()].sort();
      let sum = 0;
      for (const dt of sortedDates) sum += dateMap.get(dt);
      const lastDt = sortedDates[sortedDates.length - 1];
      filtered.push({
        merchant: rec.merchant,
        category: rec.category,
        cadence: rec.cadence,
        count: sortedDates.length,
        avg_amount: round2(sum / sortedDates.length),
        latest_amount: round2(dateMap.get(lastDt)),
        drift_pct: rec.drift_pct,
        status: rec.status,
        last_seen: lastDt
      });
    }
    return filtered;
  }
  function getTabRows(tab) {
    if (tab === 'outliers') {
      const gross = isGrossMode();
      const out = [];
      for (const r of (DATA.outliers || [])) {
        if (!dateInRange(r.date) || !categoryActive(r.category)) continue;
        out.push({
          date: r.date,
          category: r.category,
          daily_spend: gross && r.daily_gross !== undefined
            ? r.daily_gross : r.daily_spend,
          excess: gross && r.excess_gross !== undefined
            ? r.excess_gross : r.excess,
          merchants: r.merchants,
          txn_count: r.txn_count
        });
      }
      return out;
    }
    if (tab === 'top_merchants') return buildMerchantRows(false);
    if (tab === 'other_audit') return buildMerchantRows(true);
    if (tab === 'recurring') return buildRecurringRows();
    return [];
  }
  function populateCategories() {
    const prev = catEl.value;
    const rows = getTabRows(activeTab);
    const cats = [...new Set(rows.map(r => r.category).filter(Boolean))].sort();
    catEl.textContent = '';
    const allOpt = document.createElement('option');
    allOpt.value = ''; allOpt.textContent = 'All categories';
    catEl.appendChild(allOpt);
    for (const c of cats) {
      const opt = document.createElement('option');
      opt.value = c; opt.textContent = c;
      catEl.appendChild(opt);
    }
    catEl.value = cats.includes(prev) ? prev : '';
  }
  function renderActiveFilterBar() {
    if (!activeFiltersEl) return;
    activeFiltersEl.textContent = '';
    const tags = [];
    if (filterStart || filterEnd) {
      const s = filterStart || MIN_DATE || '…';
      const e = filterEnd || MAX_DATE || '…';
      tags.push('Date: ' + s + ' to ' + e);
    }
    if (activeMode !== 'capped_net' && MODE_META[activeMode]) {
      tags.push('Basis: ' + MODE_META[activeMode].label);
    }
    if (activeCategories !== null) {
      const totalCats = ALL_CATEGORIES.length || CAT_TRACE_INDICES.length;
      if (activeCategories.size > 0 && activeCategories.size <= 2) {
        tags.push('Categories: ' + [...activeCategories].sort().join(', '));
      } else {
        tags.push('Categories: ' + activeCategories.size + ' of ' + totalCats);
      }
    }
    if (!tags.length) {
      activeFiltersEl.hidden = true;
      return;
    }
    activeFiltersEl.hidden = false;
    const lbl = document.createElement('span');
    lbl.className = 'subtle';
    lbl.textContent = 'Active chart filters';
    activeFiltersEl.appendChild(lbl);
    for (const text of tags) {
      const tag = document.createElement('span');
      tag.className = 'filter-tag';
      tag.textContent = text;
      activeFiltersEl.appendChild(tag);
    }
    const resetBtn = document.createElement('button');
    resetBtn.type = 'button';
    resetBtn.className = 'reset-btn';
    resetBtn.textContent = 'Reset chart filters';
    resetBtn.onclick = resetChartFilters;
    activeFiltersEl.appendChild(resetBtn);
  }
  function render() {
    const schemas = getSchemas();
    const cols = schemas[activeTab] || [];
    const q = (searchEl.value || '').trim().toLowerCase();
    const cat = catEl.value;
    let rows = getTabRows(activeTab).filter(r => {
      if (cat && r.category !== cat) return false;
      if (!q) return true;
      return Object.values(r).some(v => String(v).toLowerCase().includes(q));
    });
    rows = rows.slice().sort((a, b) => {
      const av = a[sortKey], bv = b[sortKey];
      if (typeof av === 'number' && typeof bv === 'number') {
        return sortAsc ? av - bv : bv - av;
      }
      const sa = String(av), sb = String(bv);
      return sortAsc ? sa.localeCompare(sb) : sb.localeCompare(sa);
    });
    const totalCount = rows.length;
    const limit = DISPLAY_LIMITS[activeTab] || 150;
    const visibleRows = rows.slice(0, limit);
    if (totalCount > visibleRows.length) {
      countEl.textContent = 'Showing ' + visibleRows.length
        + ' of ' + totalCount + ' rows';
    } else {
      countEl.textContent = totalCount + ' row' + (totalCount === 1 ? '' : 's');
    }
    thead.textContent = '';
    const trHead = document.createElement('tr');
    for (const [key, label, kind] of cols) {
      const th = document.createElement('th');
      if (kind === 'money' || kind === 'num' || kind === 'pct') th.className = 'num';
      th.textContent = label + (sortKey === key ? (sortAsc ? ' ▲' : ' ▼') : '');
      th.onclick = () => {
        sortAsc = (sortKey === key) ? !sortAsc : false;
        sortKey = key;
        render();
      };
      trHead.appendChild(th);
    }
    thead.appendChild(trHead);
    tbody.textContent = '';
    if (!visibleRows.length) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = cols.length; td.className = 'subtle empty-cell';
      td.textContent = 'No matching records.';
      tr.appendChild(td); tbody.appendChild(tr); return;
    }
    for (const row of visibleRows) {
      const tr = document.createElement('tr');
      for (const [key, , kind] of cols) {
        const td = document.createElement('td');
        if (kind === 'money' || kind === 'num' || kind === 'pct') td.className = 'num';
        if (kind === 'badge') {
          const span = document.createElement('span');
          const txt = String(row[key] || '');
          const cls = txt === 'Price Increase'
            ? 'up' : (txt === 'New' ? 'warn' : 'neutral');
          span.className = 'tag ' + cls;
          span.textContent = txt;
          td.appendChild(span);
        } else {
          td.textContent = fmtVal(row[key], kind);
        }
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
  }
  function updateHeatmap() {
    const hm = SYNC.heatmap;
    const hmIdx = SYNC.heatmap_trace_idx;
    if (!hm || typeof hmIdx !== 'number' || !gd || typeof Plotly === 'undefined') {
      return;
    }
    const startMonth = filterStart ? filterStart.slice(0, 7) : null;
    const endMonth = filterEnd ? filterEnd.slice(0, 7) : null;
    const monthIndices = [];
    const months = [];
    for (let i = 0; i < hm.months.length; i++) {
      const m = hm.months[i];
      if (startMonth && m < startMonth) continue;
      if (endMonth && m > endMonth) continue;
      monthIndices.push(i);
      months.push(m);
    }
    const meta = MODE_META[activeMode] || MODE_META.capped_net;
    const modeMatrix = (hm.modes && hm.modes[activeMode])
      || (hm.modes && hm.modes.capped_net) || [];
    const rawMatrix = (hm.modes && hm.modes[meta.rawKey]) || modeMatrix;
    const catEntries = [];
    for (let c = 0; c < hm.categories.length; c++) {
      const cat = hm.categories[c];
      if (!categoryActive(cat)) continue;
      let total = 0;
      const zRow = [];
      const rawRow = [];
      for (let j = 0; j < monthIndices.length; j++) {
        const mIdx = monthIndices[j];
        const zv = modeMatrix[c] ? modeMatrix[c][mIdx] : 0;
        const rv = rawMatrix[c] ? rawMatrix[c][mIdx] : 0;
        total += rv;
        zRow.push(zv);
        rawRow.push(rv);
      }
      catEntries.push({cat, total, zRow, rawRow});
    }
    catEntries.sort((a, b) => (b.total - a.total) || a.cat.localeCompare(b.cat));
    const y = catEntries.map(e => e.cat);
    const z = catEntries.map(e => e.zRow);
    const zmax = computeHeatmapZmax(z);
    const customdata = catEntries.map(e => e.rawRow);
    const hoverTpl = meta.isCapped
      ? '%{x} · %{y}<br>' + meta.label + ' monthly spend: $%{z:,.2f}<br>'
        + meta.rawLabel + ' monthly spend: $%{customdata:,.2f}<extra></extra>'
      : '%{x} · %{y}<br>' + meta.label + ' monthly spend: $%{z:,.2f}<extra></extra>';
    const relayoutPatch = {};
    if (SYNC.heatmap_xaxis) {
      const compactMonths = months.length > 0 && months.length <= 18;
      relayoutPatch[SYNC.heatmap_xaxis + '.autorange'] = true;
      relayoutPatch[SYNC.heatmap_xaxis + '.tickmode'] = compactMonths
        ? 'linear' : 'auto';
      relayoutPatch[SYNC.heatmap_xaxis + '.dtick'] = compactMonths ? 'M1' : null;
      relayoutPatch[SYNC.heatmap_xaxis + '.tickformat'] = compactMonths
        ? '%b %Y' : null;
    }
    if (SYNC.heatmap_yaxis) {
      relayoutPatch[SYNC.heatmap_yaxis + '.autorange'] = 'reversed';
    }
    isSyncingChart = true;
    Promise.resolve(
      Plotly.restyle(
        gd,
        {
          visible: true,
          x: [months],
          y: [y],
          z: [z],
          zmin: [0],
          zmax: [zmax],
          customdata: [customdata],
          hovertemplate: [hoverTpl]
        },
        [hmIdx]
      )
    )
      .then(() => Object.keys(relayoutPatch).length
        ? Plotly.relayout(gd, relayoutPatch) : null)
      .catch(() => null)
      .finally(() => { isSyncingChart = false; });
  }
  function applyAllFilters() {
    updateHeatmap();
    renderActiveFilterBar();
    populateCategories();
    render();
  }
  function readVisibleCategories() {
    if (!gd || !Array.isArray(gd.data) || !CAT_TRACE_INDICES.length) {
      return null;
    }
    const visible = new Set();
    for (const idx of CAT_TRACE_INDICES) {
      const tr = gd.data[idx];
      if (!tr) continue;
      if (tr.visible !== 'legendonly' && tr.visible !== false) {
        visible.add(tr.name);
      }
    }
    return visible.size === CAT_TRACE_INDICES.length ? null : visible;
  }
  function handleRelayout(ev) {
    if (isSyncingChart || !ev || typeof ev !== 'object') return;
    let touched = false;
    let reset = false;
    let nextStart = filterStart;
    let nextEnd = filterEnd;
    for (const ax of DAILY_XAXES) {
      if (ev[ax + '.autorange'] === true) {
        touched = true;
        reset = true;
        break;
      }
      if (Array.isArray(ev[ax + '.range']) && ev[ax + '.range'].length >= 2) {
        touched = true;
        nextStart = toIsoDate(ev[ax + '.range'][0]);
        nextEnd = toIsoDate(ev[ax + '.range'][1]);
        break;
      }
      const r0Key = ax + '.range[0]';
      const r1Key = ax + '.range[1]';
      if (r0Key in ev || r1Key in ev) {
        touched = true;
        const layoutRange = (gd && gd.layout && gd.layout[ax]
          && gd.layout[ax].range)
          || (gd && gd._fullLayout && gd._fullLayout[ax]
            && gd._fullLayout[ax].range)
          || [];
        nextStart = toIsoDate(r0Key in ev ? ev[r0Key] : layoutRange[0]);
        nextEnd = toIsoDate(r1Key in ev ? ev[r1Key] : layoutRange[1]);
        break;
      }
    }
    if (!touched) return;
    if (reset) {
      filterStart = null;
      filterEnd = null;
    } else {
      if (nextStart && nextEnd && nextStart > nextEnd) {
        const tmp = nextStart; nextStart = nextEnd; nextEnd = tmp;
      }
      if (MIN_DATE && MAX_DATE && nextStart && nextEnd
          && nextStart <= MIN_DATE && nextEnd >= MAX_DATE) {
        filterStart = null;
        filterEnd = null;
      } else {
        filterStart = nextStart;
        filterEnd = nextEnd;
      }
    }
    applyAllFilters();
  }
  function handleRestyle() {
    if (isSyncingChart || !gd) return;
    const nextCats = readVisibleCategories();
    const hmIdx = SYNC.heatmap_trace_idx;
    const hmTrace = typeof hmIdx === 'number' && gd.data ? gd.data[hmIdx] : null;
    const hmHidden = Boolean(
      hmTrace && hmTrace.visible !== undefined && hmTrace.visible !== true
    );
    if (!sameCategoryFilter(activeCategories, nextCats) || hmHidden) {
      activeCategories = nextCats;
      applyAllFilters();
    }
  }
  function handleButtonClicked(ev) {
    if (!ev) return;
    let nextMode = null;
    if (typeof ev.active === 'number' && MODE_KEYS[ev.active]) {
      nextMode = MODE_KEYS[ev.active];
    } else if (ev.button && ev.button.label) {
      const lbl = String(ev.button.label).toLowerCase().replace(/\\s+/g, '_');
      if (MODE_META[lbl]) nextMode = lbl;
    }
    if (nextMode && nextMode !== activeMode) {
      activeMode = nextMode;
      syncModeButtons();
      applyAllFilters();
    }
  }
  function resetChartFilters() {
    filterStart = null;
    filterEnd = null;
    activeCategories = null;
    activeMode = 'capped_net';
    syncModeButtons();
    if (!gd || typeof Plotly === 'undefined') {
      applyAllFilters();
      return;
    }
    isSyncingChart = true;
    const tasks = [];
    const relayoutUpdate = {};
    relayoutUpdate[DAILY_XAXES[0] + '.autorange'] = true;
    const baseY = getModeY('capped_net');
    if (baseY && MODE_TRACE_INDICES.length) {
      tasks.push(() => Plotly.restyle(gd, {y: baseY}, MODE_TRACE_INDICES));
    }
    const visIndices = Array.isArray(SYNC.legend_trace_indices)
      ? SYNC.legend_trace_indices : [];
    if (visIndices.length) {
      tasks.push(() => Plotly.restyle(gd, {visible: true}, visIndices));
    }
    tasks.push(() => Plotly.relayout(gd, relayoutUpdate));
    let chain = Promise.resolve();
    for (const fn of tasks) {
      chain = chain.then(() => fn());
    }
    chain
      .catch(() => null)
      .finally(() => {
        isSyncingChart = false;
        applyAllFilters();
      });
  }
  function bindChart(attempt) {
    if (gd) return;
    const el = document.getElementById('spend-chart')
      || document.querySelector('.chart-card .plotly-graph-div');
    if (el && typeof el.on === 'function') {
      gd = el;
      captureInitialModeY();
      gd.on('plotly_relayout', handleRelayout);
      gd.on('plotly_restyle', handleRestyle);
      gd.on('plotly_buttonclicked', handleButtonClicked);
      return;
    }
    if (attempt < 20) {
      setTimeout(() => bindChart(attempt + 1), 150);
    }
  }
  for (const btn of modeButtons) {
    btn.onclick = () => setMode(btn.dataset.mode);
  }
  for (const btn of document.querySelectorAll('.tab')) {
    btn.onclick = () => {
      document.querySelectorAll('.tab').forEach(b => {
        b.classList.remove('active');
        b.setAttribute('aria-selected', 'false');
      });
      btn.classList.add('active');
      btn.setAttribute('aria-selected', 'true');
      activeTab = btn.dataset.tab;
      sortKey = activeTab === 'outliers'
        ? 'daily_spend'
        : (activeTab === 'recurring' ? 'latest_amount' : 'total_spend');
      sortAsc = false;
      populateCategories();
      render();
    };
  }
  searchEl.oninput = render;
  catEl.onchange = render;
  syncModeButtons();
  renderActiveFilterBar();
  populateCategories();
  render();
  bindChart(0);
  window.addEventListener('load', () => bindChart(20));
})();
</script>"""


def _safe_json_embed(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")


def _plotly_cdn_script_tag() -> str:
    """Return Plotly's versioned CDN <script> tag with SRI integrity."""
    snippet = go.Figure().to_html(
        include_plotlyjs="cdn",
        full_html=False,
        div_id="_plotly_cdn_probe",
        validate=False,
    )
    match = re.search(
        r'<script[^>]+src="https://cdn\.plot\.ly/plotly-[^"]+"[^>]*></script>',
        snippet,
    )
    if match:
        return match.group(0)
    return (
        '<script charset="utf-8" '
        'src="https://cdn.plot.ly/plotly-latest.min.js"></script>'
    )


def _serialize_chart_html(
    fig: go.Figure,
    *,
    shared_dates: list[str],
    shared_x_traces: list[int],
) -> str:
    """Serialize Plotly figure with deduplicated daily x arrays and XSS-safe JSON."""
    fig_dict = fig.to_plotly_json()
    layout = fig_dict.get("layout", {})
    if isinstance(layout, dict):
        layout.pop("template", None)
    traces = fig_dict.get("data", [])
    if shared_dates and shared_x_traces:
        for idx in shared_x_traces:
            if 0 <= idx < len(traces) and isinstance(traces[idx], dict):
                traces[idx].pop("x", None)
    spec = {
        "dates": shared_dates if shared_x_traces else [],
        "shared_x": shared_x_traces,
        "data": traces,
        "layout": layout,
        "config": {"responsive": True, "displaylogo": False},
    }
    safe_spec = json.dumps(spec, separators=(",", ":"), cls=PlotlyJSONEncoder).replace(
        "</", "<\\/"
    )
    cdn_tag = _plotly_cdn_script_tag()
    return (
        '<div class="plotly-wrap">'
        f"{cdn_tag}"
        '<div id="spend-chart" class="plotly-graph-div" style="width:100%;"></div>'
        f'<script id="spend-chart-spec" type="application/json">{safe_spec}</script>'
        "<script>(function(){"
        "var el=document.getElementById('spend-chart-spec');"
        "if(!el||typeof Plotly==='undefined')return;"
        "var spec=JSON.parse(el.textContent||'{}');"
        "var dates=spec.dates||[];var sx=spec.shared_x||[];"
        "for(var i=0;i<sx.length;i++){"
        "var tr=spec.data[sx[i]];if(tr)tr.x=dates;}"
        "window.__SPEND_BOOT_DATA__=spec.data;"
        "Plotly.newPlot('spend-chart',spec.data,spec.layout,spec.config);"
        "})();</script>"
        "</div>"
    )


def _render_mode_toolbar(mode_keys: list[str]) -> str:
    buttons = []
    for idx, mode_key in enumerate(mode_keys):
        label = _MODE_LABELS.get(mode_key, mode_key)
        active_cls = " active" if idx == 0 else ""
        pressed = "true" if idx == 0 else "false"
        buttons.append(
            f'<button type="button" class="seg-btn{active_cls}" '
            f'data-mode="{html.escape(mode_key)}" aria-pressed="{pressed}">'
            f"{html.escape(label)}</button>"
        )
    return (
        '<div class="chart-toolbar">'
        '<div class="chart-toolbar-group">'
        '<span class="toolbar-label">Spend basis</span>'
        '<div class="segmented" id="spend-mode-toggle" role="group" '
        f'aria-label="Spend calculation mode">{"".join(buttons)}</div>'
        "</div>"
        '<span class="toolbar-hint">Click legend to filter · drag chart to zoom</span>'
        "</div>"
    )


def _render_site_topbar() -> str:
    return (
        '<header class="topbar" id="site-nav"><div class="topbar-inner">'
        '<a class="brand" href="/">My Transactions</a>'
        '<nav class="nav" aria-label="Primary">'
        '<a class="nav-link" href="/">Dashboard</a>'
        '<a class="nav-link active" href="/reports/spend_profile.html" '
        'aria-current="page">Spend Report</a>'
        '<a class="nav-link" href="/plaid/connections">Plaid Connections</a>'
        '<a class="nav-link" href="/plaid/connect">Connect Bank</a>'
        "</nav></div></header>"
        "<script>if(location.protocol==='file:'){"
        "var n=document.getElementById('site-nav');if(n)n.hidden=true;}</script>"
    )


def _render_explorer_section(
    explorer_data: dict[str, Any],
    chart_sync: Optional[dict[str, Any]] = None,
) -> str:
    safe_json = _safe_json_embed(explorer_data)
    safe_sync = _safe_json_embed(chart_sync or {})
    return (
        '<section class="card" id="explorer" aria-label="Spend Explorer">\n'
        '<div class="section-head"><h2>Spend Explorer</h2>\n'
        '<span id="exp-count" class="subtle num-inline"></span></div>\n'
        '<div id="exp-active-filters" class="active-filters" hidden></div>\n'
        '<div class="tabs" role="tablist">\n'
        '<button type="button" class="tab active" role="tab" aria-selected="true" '
        'data-tab="outliers">Outliers</button>\n'
        '<button type="button" class="tab" role="tab" aria-selected="false" '
        'data-tab="top_merchants">Top Merchants</button>\n'
        '<button type="button" class="tab" role="tab" aria-selected="false" '
        'data-tab="other_audit">Other &amp; Uncategorized</button>\n'
        '<button type="button" class="tab" role="tab" aria-selected="false" '
        'data-tab="recurring">Recurring &amp; Drift</button>\n'
        "</div>\n"
        '<div class="filters">\n'
        '<input type="search" id="exp-search"\n'
        ' placeholder="Search merchant, category, or date…">\n'
        '<select id="exp-cat"><option value="">All categories</option></select>\n'
        "</div>\n"
        '<div class="table-wrap">\n'
        '<table id="exp-table"><thead></thead><tbody></tbody></table>\n'
        "</div>\n"
        "</section>\n"
        f'<script id="spend-explorer-data" type="application/json">{safe_json}'
        "</script>\n"
        f'<script id="spend-chart-sync" type="application/json">{safe_sync}'
        "</script>\n"
        f"{_EXPLORER_SYNC_SCRIPT}"
    )


def _render_report_html(
    chart_html: str,
    *,
    kpis: dict[str, Any],
    account_summary: Optional[dict[str, float | int]],
    explorer_data: dict[str, Any],
    chart_sync: Optional[dict[str, Any]] = None,
    window: int,
    cap: Optional[float],
    outlier_csv_url: Optional[str],
) -> str:
    meta_parts = [
        (
            f"Latest transaction {_format_human_date(str(kpis['latest_date']))}"
            if not kpis.get("empty")
            else "No transactions in range"
        ),
        f"{window}-day rolling average",
    ]
    if cap is not None:
        meta_parts.append(f"Visual cap ${cap:,.2f}/day")
    meta_caption = " · ".join(html.escape(part) for part in meta_parts)
    csv_href = html.escape(outlier_csv_url or "outliers.csv")
    mode_keys = (
        list(chart_sync["mode_keys"])
        if chart_sync and chart_sync.get("mode_keys")
        else ["capped_net", "raw_net"]
    )
    topbar_html = _render_site_topbar()
    accounts_html = _render_accounts_section(account_summary)
    kpi_html = _render_kpi_section(kpis)
    toolbar_html = _render_mode_toolbar(mode_keys)
    explorer_html = _render_explorer_section(explorer_data, chart_sync=chart_sync)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Historical Spend Profile · My Transactions</title>
<link rel="icon" href="{_FAVICON_URI}">
<style>
:root{{
color-scheme:light;
--bg:#f6f4ef;
--surface:#fffefb;
--surface-subtle:#f1eee7;
--ink:#1c1917;
--ink-soft:#44403c;
--muted:#6e685f;
--line:#e4dfd5;
--line-strong:#cec7ba;
--accent:#1d5b49;
--accent-hover:#154638;
--accent-soft:#e9f2ee;
--danger:#a63a2b;
--danger-soft:#faece9;
--warn:#8a5a18;
--warn-soft:#fbf4e4;
--good:#1d5b49;
--good-soft:#e9f2ee;
--radius-sm:6px;
--radius:10px;
--font-sans:-apple-system,BlinkMacSystemFont,"SF Pro Text",
"Segoe UI",system-ui,sans-serif;
--font-serif:"Iowan Old Style","Palatino Linotype",Georgia,ui-serif,serif;
}}
[hidden]{{display:none !important}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font-family:var(--font-sans);
font-size:14px;line-height:1.55;overflow-x:clip}}
a{{color:var(--accent)}}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{{
outline:2px solid var(--accent);outline-offset:2px}}
.topbar{{position:sticky;top:0;z-index:30;background:rgba(255,254,251,.92);
backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}}
.topbar-inner{{max-width:1120px;margin:0 auto;padding:12px 20px;display:flex;
align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap}}
.brand{{font-family:var(--font-serif);font-size:17px;font-weight:600;
color:var(--ink);text-decoration:none;letter-spacing:-.01em;white-space:nowrap}}
.nav{{display:flex;align-items:center;gap:4px;flex-wrap:wrap}}
.nav-link{{padding:6px 10px;border-radius:var(--radius-sm);font-size:13px;
font-weight:500;color:var(--ink-soft);text-decoration:none;white-space:nowrap}}
.nav-link:hover{{background:var(--surface-subtle);color:var(--ink)}}
.nav-link.active{{background:var(--accent-soft);color:var(--accent);font-weight:600}}
main{{max-width:1120px;margin:0 auto;padding:28px 20px 64px;min-width:0}}
.page-head{{display:flex;justify-content:space-between;align-items:flex-end;
gap:16px;flex-wrap:wrap;margin-bottom:20px}}
h1{{margin:0 0 4px;font-family:var(--font-serif);font-size:28px;font-weight:600;
letter-spacing:-.02em;line-height:1.2;color:var(--ink)}}
h2{{margin:0;font-size:16px;font-weight:600;letter-spacing:-.01em;color:var(--ink)}}
h3{{margin:0 0 10px;font-size:11px;font-weight:600;text-transform:uppercase;
letter-spacing:.07em;color:var(--muted)}}
.meta-caption{{font-size:13px;color:var(--muted);font-variant-numeric:tabular-nums}}
.actions{{display:flex;gap:8px;flex-wrap:wrap}}
.btn{{display:inline-flex;align-items:center;justify-content:center;gap:6px;
padding:8px 13px;border-radius:var(--radius-sm);font-size:13px;font-weight:500;
text-decoration:none;border:1px solid var(--line-strong);background:var(--surface);
color:var(--ink);cursor:pointer;white-space:nowrap;
transition:background .12s ease,border-color .12s ease}}
.btn:hover{{background:var(--surface-subtle);border-color:var(--muted)}}
.card{{background:var(--surface);border:1px solid var(--line);
border-radius:var(--radius);padding:20px;margin-bottom:16px;
box-shadow:0 1px 2px rgba(28,25,23,.04);min-width:0}}
.section-head{{display:flex;justify-content:space-between;align-items:baseline;
gap:12px;margin-bottom:14px}}
.subtle{{font-size:12px;color:var(--muted)}}
.num-inline{{font-variant-numeric:tabular-nums}}
.ledger-strip{{display:grid;min-width:0}}
.cols-4{{grid-template-columns:repeat(4,minmax(0,1fr))}}
.ledger-item{{padding:2px 16px;border-left:1px solid var(--line);min-width:0}}
.ledger-item:first-child{{border-left:none;padding-left:0}}
.ledger-item:last-child{{padding-right:0}}
.ledger-label{{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}}
.ledger-val{{display:block;font-size:22px;font-weight:600;letter-spacing:-.02em;
font-variant-numeric:tabular-nums;color:var(--ink);line-height:1.25}}
.ledger-sub{{font-size:12px;color:var(--muted);margin-top:4px;
font-variant-numeric:tabular-nums}}
.delta-line{{display:flex;align-items:center;gap:6px;flex-wrap:wrap;
margin-top:5px;font-size:12px;font-variant-numeric:tabular-nums}}
.delta{{font-weight:500}}
.delta.up{{color:var(--danger)}}
.delta.down{{color:var(--good)}}
.delta.neutral{{color:var(--muted)}}
.sep{{color:var(--line-strong)}}
.up-txt,.debt{{color:var(--danger)}}
.down-txt{{color:var(--good)}}
.movers-grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:24px;
margin-top:18px;padding-top:16px;border-top:1px solid var(--line)}}
.mover-box{{min-width:0}}
.mover-box ul{{list-style:none;margin:0;padding:0}}
.mover-box li{{display:flex;justify-content:space-between;align-items:baseline;
gap:12px;padding:7px 0;border-bottom:1px solid var(--line);font-size:13px}}
.mover-box li:last-child{{border-bottom:none;padding-bottom:0}}
.mover-cat{{color:var(--ink-soft);overflow:hidden;text-overflow:ellipsis;
white-space:nowrap}}
.mover-val{{font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}}
.chart-card{{padding:0;overflow:hidden}}
.chart-toolbar{{display:flex;justify-content:space-between;align-items:center;
gap:12px;flex-wrap:wrap;padding:12px 18px;border-bottom:1px solid var(--line);
background:var(--surface)}}
.chart-toolbar-group{{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
min-width:0}}
.toolbar-label{{font-size:12px;font-weight:500;color:var(--muted);
white-space:nowrap}}
.toolbar-hint{{font-size:12px;color:var(--muted)}}
.segmented{{display:inline-flex;align-items:center;gap:2px;padding:3px;
border-radius:var(--radius-sm);background:var(--surface-subtle);
border:1px solid var(--line)}}
.seg-btn{{border:1px solid transparent;background:transparent;color:var(--ink-soft);
border-radius:4px;padding:5px 10px;font:inherit;font-size:12px;font-weight:500;
cursor:pointer;white-space:nowrap;transition:background .12s ease,color .12s ease}}
.seg-btn:hover{{color:var(--ink)}}
.seg-btn.active{{background:var(--surface);color:var(--ink);font-weight:600;
border-color:var(--line-strong);box-shadow:0 1px 2px rgba(28,25,23,.06)}}
.plotly-wrap{{padding:6px 8px 4px;overflow-x:auto;max-width:100%}}
.tabs{{display:flex;gap:4px;flex-wrap:wrap;margin-bottom:14px;
border-bottom:1px solid var(--line)}}
.tab{{border:none;border-bottom:2px solid transparent;background:transparent;
color:var(--muted);padding:8px 12px 9px;margin-bottom:-1px;font:inherit;
font-size:13px;font-weight:500;cursor:pointer;white-space:nowrap;
transition:color .12s ease,border-color .12s ease}}
.tab:hover{{color:var(--ink)}}
.tab.active{{color:var(--ink);font-weight:600;border-bottom-color:var(--accent)}}
.filters{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}}
.filters input,.filters select{{border:1px solid var(--line-strong);
border-radius:var(--radius-sm);padding:8px 11px;font:inherit;font-size:13px;
background:var(--surface);color:var(--ink);min-width:0}}
.filters input{{flex:1;min-width:200px}}
.active-filters{{display:flex;align-items:center;gap:8px;flex-wrap:wrap;
margin-bottom:12px;padding:8px 12px;border-radius:var(--radius-sm);
background:var(--surface-subtle);border:1px solid var(--line);font-size:12px}}
.filter-tag{{display:inline-flex;align-items:center;padding:2px 8px;
border-radius:4px;background:var(--surface);border:1px solid var(--line);
color:var(--ink-soft);font-size:12px;font-variant-numeric:tabular-nums}}
.reset-btn{{margin-left:auto;border:1px solid var(--line-strong);
background:var(--surface);color:var(--ink);border-radius:var(--radius-sm);
padding:4px 10px;font:inherit;font-size:12px;font-weight:500;cursor:pointer}}
.reset-btn:hover{{border-color:var(--accent);color:var(--accent)}}
.table-wrap{{overflow-x:auto;max-width:100%}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}}
th{{font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;
color:var(--muted);cursor:pointer;user-select:none;white-space:nowrap;
border-bottom:1px solid var(--line-strong)}}
th.num,td.num{{text-align:right;font-variant-numeric:tabular-nums;
white-space:nowrap}}
tbody tr:hover{{background:var(--surface-subtle)}}
tbody tr:last-child td{{border-bottom:none}}
.tag{{display:inline-block;padding:2px 7px;border-radius:4px;font-size:11px;
font-weight:600;white-space:nowrap}}
.tag.up{{background:var(--danger-soft);color:var(--danger)}}
.tag.warn{{background:var(--warn-soft);color:var(--warn)}}
.tag.neutral{{background:var(--surface-subtle);color:var(--muted)}}
.empty-cell{{text-align:center;padding:24px}}
@media(max-width:900px){{
.cols-4{{grid-template-columns:repeat(2,minmax(0,1fr));row-gap:16px}}
.ledger-item:nth-child(odd){{border-left:none;padding-left:0}}
.ledger-item:nth-child(even){{padding-right:0}}
.toolbar-hint{{display:none}}
}}
@media(max-width:640px){{
.topbar-inner{{padding:10px 14px;gap:8px}}
.nav{{width:100%;gap:2px}}
.nav-link{{padding:5px 8px;font-size:12px}}
main{{padding:18px 14px 48px}}
.page-head{{flex-direction:column;align-items:flex-start}}
.card{{padding:16px}}
.chart-card{{padding:0}}
.chart-toolbar{{padding:12px 14px;flex-direction:column;align-items:flex-start}}
.chart-toolbar-group{{width:100%}}
.segmented{{width:100%;display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}}
.seg-btn{{text-align:center;padding:6px 8px}}
.cols-4,.movers-grid{{grid-template-columns:1fr;row-gap:0}}
.ledger-item{{border-left:none;border-top:1px solid var(--line);padding:12px 0}}
.ledger-item:first-child{{border-top:none;padding-top:0}}
.ledger-item:last-child{{padding-bottom:0}}
.movers-grid{{gap:16px}}
.filters{{flex-direction:column}}
.filters input,.filters select{{width:100%;min-width:0}}
.reset-btn{{margin-left:0}}
}}
</style>
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
<div>
<h1>Historical Spend Profile</h1>
<div class="meta-caption">{meta_caption}</div>
</div>
<div class="actions">
<a class="btn" href="#explorer">Jump to Explorer</a>
<a class="btn" id="outliers-csv-link" href="{csv_href}"
 download="outliers.csv">Download Outliers CSV</a>
</div>
</header>
{accounts_html}
{kpi_html}
<section class="card chart-card" aria-label="Interactive Spend Charts">
{toolbar_html}
{chart_html}
</section>
{explorer_html}
</main>
</body>
</html>"""


def write_spend_chart(
    spend_data: pd.DataFrame,
    output_path: Path,
    *,
    window: int,
    job_id: Optional[str] = None,
    include_heatmap: bool = True,
    include_total_spend: bool = True,
    include_category_share: bool = True,
    include_customdata: bool = True,
    txns: Optional[pd.DataFrame] = None,
    outlier_report: Optional[pd.DataFrame] = None,
    accounts: Optional[pd.DataFrame] = None,
    outlier_csv_url: Optional[str] = None,
) -> None:
    """Write an interactive multi-view spending report atomically to output_path."""
    chart_start = time.perf_counter()
    _log(
        job_id,
        "Starting chart build with %d spend rows across %d categories",
        len(spend_data),
        spend_data["Category"].nunique() if not spend_data.empty else 0,
    )
    total_spend = pd.DataFrame()
    if include_total_spend:
        stage_start = time.perf_counter()
        total_spend = prepare_total_spend_data(spend_data, window=window)
        _log(
            job_id,
            "Prepared total spend series with %d rows in %s",
            len(total_spend),
            f"{time.perf_counter() - stage_start:.2f}s",
        )
    share_data = pd.DataFrame()
    if include_category_share:
        stage_start = time.perf_counter()
        share_data = prepare_category_share_data(spend_data)
        _log(
            job_id,
            "Prepared share series with %d rows in %s",
            len(share_data),
            f"{time.perf_counter() - stage_start:.2f}s",
        )
    monthly_spend = pd.DataFrame()
    if include_heatmap:
        stage_start = time.perf_counter()
        monthly_spend = prepare_monthly_heatmap_data(spend_data)
        _log(
            job_id,
            "Prepared monthly heatmap with %d rows in %s",
            len(monthly_spend),
            f"{time.perf_counter() - stage_start:.2f}s",
        )

    stage_start = time.perf_counter()
    titles, heights, row_map = _build_subplot_spec(
        include_total_spend=include_total_spend,
        include_category_share=include_category_share,
        include_heatmap=include_heatmap,
    )
    fig = make_subplots(
        rows=len(titles),
        cols=1,
        shared_xaxes=False,
        vertical_spacing=0.075,
        row_heights=heights,
        subplot_titles=tuple(titles),
    )
    _log(
        job_id,
        "Created plotly subplots in %s",
        f"{time.perf_counter() - stage_start:.2f}s",
    )

    stage_start = time.perf_counter()
    total_trace_idx: Optional[int] = None
    marker_trace_idx: Optional[int] = None
    marker_df: Optional[pd.DataFrame] = None
    category_trace_indices: list[int] = []
    heatmap_trace_idx: Optional[int] = None
    shared_x_traces: list[int] = []
    shared_dates = (
        _format_dates(pd.Series(sorted(spend_data["Date"].unique())))
        if not spend_data.empty
        else []
    )
    categories = sorted(spend_data["Category"].unique()) if not spend_data.empty else []
    if include_total_spend and not total_spend.empty and row_map["total"] is not None:
        total_trace_idx = len(fig.data)
        _add_total_spend_trace(
            fig,
            total_spend,
            include_customdata=include_customdata,
            shared_dates=shared_dates,
            shared_x_traces=shared_x_traces,
        )
        candidate_idx = len(fig.data)
        marker_df = _add_outlier_markers(
            fig,
            spend_data,
            total_spend,
            row=row_map["total"],
            outlier_report=outlier_report,
        )
        if marker_df is not None:
            marker_trace_idx = candidate_idx

    if categories and row_map["category"] is not None:
        category_colors = _category_colors(categories)
        start_idx = len(fig.data)
        _add_category_area_traces(
            fig,
            spend_data,
            categories,
            category_colors,
            row=row_map["category"],
            shared_dates=shared_dates,
            shared_x_traces=shared_x_traces,
        )
        category_trace_indices = list(range(start_idx, len(fig.data)))
        if (
            include_category_share
            and not share_data.empty
            and row_map["share"] is not None
        ):
            _add_category_share_traces(
                fig,
                share_data,
                categories,
                category_colors,
                row=row_map["share"],
                shared_dates=shared_dates,
                shared_x_traces=shared_x_traces,
            )
        if include_heatmap and row_map["heatmap"] is not None:
            heatmap_trace_idx = _add_monthly_heatmap(
                fig, monthly_spend, row=row_map["heatmap"]
            )

    _log(
        job_id,
        "Added %d traces to the figure in %s",
        len(fig.data),
        f"{time.perf_counter() - stage_start:.2f}s",
    )

    stage_start = time.perf_counter()
    date_bounds = _daily_date_bounds(spend_data)
    mode_trace_indices, mode_y = _build_mode_y_payload(
        total_spend=total_spend,
        spend_data=spend_data,
        categories=categories,
        marker_df=marker_df,
        total_trace_idx=total_trace_idx,
        marker_trace_idx=marker_trace_idx,
        category_trace_indices=category_trace_indices,
    )
    _configure_chart_layout(
        fig,
        row_map,
        num_rows=len(titles),
        categories=categories,
        date_bounds=date_bounds,
    )
    chart_html = _serialize_chart_html(
        fig, shared_dates=shared_dates, shared_x_traces=shared_x_traces
    )
    chart_sync = _build_chart_sync_payload(
        fig=fig,
        row_map=row_map,
        monthly_spend=monthly_spend,
        spend_data=spend_data,
        categories=categories,
        category_trace_indices=category_trace_indices,
        heatmap_trace_idx=heatmap_trace_idx,
        date_bounds=date_bounds,
        mode_trace_indices=mode_trace_indices,
        mode_y=mode_y,
    )
    del fig, share_data, total_spend, monthly_spend, marker_df, mode_y
    full_html = _render_report_html(
        chart_html,
        kpis=build_kpi_summary(spend_data),
        account_summary=summarize_accounts(accounts),
        explorer_data=build_explorer_payload(
            spend_data, txns=txns, outlier_report=outlier_report
        ),
        chart_sync=chart_sync,
        window=window,
        cap=spend_data.attrs.get(CAP_ATTR),
        outlier_csv_url=outlier_csv_url,
    )
    del chart_html, chart_sync
    _log(job_id, "Writing chart HTML to %s", output_path)
    _atomic_write_text(output_path, full_html)
    del full_html
    _log(
        job_id,
        "Wrote chart HTML to %s in %s (size=%s bytes)",
        output_path,
        f"{time.perf_counter() - stage_start:.2f}s",
        output_path.stat().st_size if output_path.exists() else 0,
    )
    _log(
        job_id,
        "Finished chart build in %s",
        f"{time.perf_counter() - chart_start:.2f}s",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate interactive spending charts from transactions."
    )
    parser.add_argument("--source", choices=("csv", "sheets"), default="csv")
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="CSV input path. Defaults to transactions_updated.csv when present.",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--window", type=int, default=31)
    parser.add_argument("--start-date")
    parser.add_argument("--end-date")
    parser.add_argument(
        "--top-n-categories", type=int, default=DEFAULT_TOP_N_CATEGORIES
    )
    parser.add_argument(
        "--cap-daily-spend",
        type=float,
        default=None,
        help=(
            "Visual-only cap for daily category spend before rolling averages. "
            "Overrides the automatic cap."
        ),
    )
    parser.add_argument(
        "--no-auto-cap",
        action="store_true",
        help="Disable the automatic visual cap for unusually large daily spend.",
    )
    parser.add_argument(
        "--outlier-report",
        type=Path,
        default=None,
        help="Optional CSV path for transactions on outlier days/categories.",
    )
    parser.add_argument("--exclude-category", action="append", default=[])
    parser.add_argument("--skip-cleanup", action="store_true")
    return parser


def main(argv: Optional[list[str]] = None) -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
    )
    args = build_parser().parse_args(argv)

    if args.source == "sheets":
        logger.info("Loading transactions from Google Sheets.")
        txns = load_transactions_from_sheets()
    else:
        input_path = args.input or DEFAULT_INPUT
        if not input_path.exists():
            raise FileNotFoundError(
                f"CSV input {input_path} does not exist. Pass --input or run "
                "updater.py --dry_run to create transactions_updated.csv."
            )
        logger.info("Loading transactions from %s.", input_path)
        txns = load_transactions_from_csv(input_path)

    prepared_txns = _prepare_transactions(
        txns,
        start_date=args.start_date,
        end_date=args.end_date,
        exclude_categories=args.exclude_category,
        skip_cleanup=args.skip_cleanup,
    )
    grouped_txns = _apply_top_n_category_grouping(prepared_txns, args.top_n_categories)
    spend_data = prepare_spend_data(
        grouped_txns,
        window=args.window,
        top_n_categories=None,
        skip_cleanup=True,
        apply_category_rules=False,
        cap_daily_spend=args.cap_daily_spend,
        auto_cap=not args.no_auto_cap,
    )
    outlier_report = build_outlier_report(
        grouped_txns,
        spend_data,
        cap_daily_spend=args.cap_daily_spend,
    )
    write_spend_chart(
        spend_data,
        args.output,
        window=args.window,
        txns=grouped_txns,
        outlier_report=outlier_report,
    )
    logger.info("Wrote %s.", args.output)

    if args.outlier_report is not None:
        write_outlier_report(outlier_report, args.outlier_report)
        logger.info("Wrote %s.", args.outlier_report)


if __name__ == "__main__":
    main()
