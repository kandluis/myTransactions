"""Generate interactive historical spending charts and analytics reports."""

from __future__ import annotations

import argparse
import calendar
import html
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Optional

import pandas as pd
import plotly.graph_objects as go  # type: ignore[import-untyped]
import pygsheets
from plotly.subplots import make_subplots  # type: ignore[import-untyped]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import auth  # noqa: E402
import config  # noqa: E402
import remote  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_INPUT = Path("transactions_updated.csv")
DEFAULT_OUTPUT = Path("spend_profile.html")
DEFAULT_TOP_N_CATEGORIES = 10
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
    "#2563eb",
    "#ef4444",
    "#10b981",
    "#8b5cf6",
    "#f59e0b",
    "#06b6d4",
    "#ec4899",
    "#84cc16",
    "#f97316",
    "#6366f1",
    "#64748b",
]
_CASH_ACCOUNT_TYPES = {"cash", "restricted cash", "checking", "savings", "depository"}
_DEBT_ACCOUNT_TYPES = {"credit", "loan", "mortgage", "debt", "credit card"}
_MAX_EXPLORER_OUTLIERS = 150
_MAX_EXPLORER_MERCHANTS = 150
_MAX_EXPLORER_OTHER = 100
_MAX_EXPLORER_RECURRING = 80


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
            columns=["Month", "Category", SPEND_COLUMN, DISPLAY_SPEND_COLUMN]
        )

    monthly = spend_data.copy()
    monthly["Month"] = monthly["Date"].dt.to_period("M").dt.to_timestamp()
    return (
        monthly.groupby(["Month", "Category"], as_index=False)[
            [SPEND_COLUMN, DISPLAY_SPEND_COLUMN]
        ]
        .sum()
        .sort_values(["Category", "Month"])
    )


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


def _build_outlier_explorer_rows(
    spend_data: pd.DataFrame,
    outlier_report: Optional[pd.DataFrame],
) -> list[dict[str, Any]]:
    cap = spend_data.attrs.get(CAP_ATTR)
    if outlier_report is not None and not outlier_report.empty:
        rows: list[dict[str, Any]] = []
        grouped = outlier_report.groupby(["Date", "Category"], sort=False)
        for (date_val, category), group in grouped:
            daily_spend = float(group[DAILY_CATEGORY_SPEND_COLUMN].iloc[0])
            excess = max(0.0, daily_spend - float(cap)) if cap is not None else 0.0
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
                    "excess": round(excess, 2),
                    "merchants": ", ".join(top_merchants),
                    "txn_count": int(len(group)),
                }
            )
        rows.sort(key=lambda item: (-item["daily_spend"], item["date"]))
        return rows[:_MAX_EXPLORER_OUTLIERS]

    if spend_data.empty:
        return []
    capped = spend_data[spend_data[CAPPED_COLUMN]]
    if capped.empty:
        return []
    fallback_rows = [
        {
            "date": pd.Timestamp(row["Date"]).strftime("%Y-%m-%d"),
            "category": str(row["Category"]),
            "daily_spend": round(float(row[SPEND_COLUMN]), 2),
            "excess": round(
                max(0.0, float(row[SPEND_COLUMN]) - float(cap)) if cap else 0.0, 2
            ),
            "merchants": "",
            "txn_count": 1,
        }
        for _, row in capped.sort_values(SPEND_COLUMN, ascending=False)
        .head(_MAX_EXPLORER_OUTLIERS)
        .iterrows()
    ]
    return fallback_rows


def _build_merchant_rows(
    txns: Optional[pd.DataFrame], *, only_other: bool, limit: int
) -> list[dict[str, Any]]:
    if txns is None or txns.empty:
        return []
    frame = txns.copy()
    if only_other:
        frame = frame[frame["Category"].isin({"Other", "Uncategorized"})]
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


def build_explorer_payload(
    spend_data: pd.DataFrame,
    *,
    txns: Optional[pd.DataFrame] = None,
    outlier_report: Optional[pd.DataFrame] = None,
) -> dict[str, list[dict[str, Any]]]:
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


def _add_total_spend_trace(
    fig: go.Figure, total_spend: pd.DataFrame, *, include_customdata: bool
) -> None:
    hovertemplate = "Displayed rolling spend: $%{y:,.2f}<extra>Total rolling</extra>"
    trace_kwargs: dict[str, object] = {}
    if include_customdata:
        trace_kwargs["customdata"] = _round_series(
            total_spend[RAW_ROLLING_SPEND_COLUMN]
        )
        hovertemplate = (
            "Displayed rolling spend: $%{y:,.2f}<br>"
            "Raw rolling spend: $%{customdata:,.2f}<extra>Total rolling</extra>"
        )
    fig.add_trace(
        go.Scatter(
            x=_format_dates(total_spend["Date"]),
            y=_round_series(total_spend[ROLLING_SPEND_COLUMN]),
            mode="lines",
            name="Total rolling spend",
            line={"color": "#1d4ed8", "width": 2.2},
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
                "color": "#dc2626",
                "size": 7,
                "symbol": "diamond",
                "line": {"color": "#ffffff", "width": 1},
            },
            text=hover_texts,
            hovertemplate="%{text}<extra>Outlier day</extra>",
        ),
        row=row,
        col=1,
    )
    return marker_df


def _category_colors(categories: list[str]) -> dict[str, str]:
    return {
        category: PLOTLY_COLORWAY[index % len(PLOTLY_COLORWAY)]
        for index, category in enumerate(categories)
    }


def _add_category_area_traces(
    fig: go.Figure,
    spend_data: pd.DataFrame,
    categories: list[str],
    category_colors: dict[str, str],
    *,
    row: int,
    include_customdata: bool,
) -> None:
    for category in categories:
        category_data = spend_data[spend_data["Category"] == category]
        hovertemplate = "$%{y:,.2f}<extra>%{fullData.name}</extra>"
        trace_kwargs: dict[str, object] = {}
        if include_customdata:
            hovertemplate = (
                "$%{y:,.2f} (capped: %{customdata})<extra>%{fullData.name}</extra>"
            )
            trace_kwargs["customdata"] = category_data[CAPPED_COLUMN].tolist()
        fig.add_trace(
            go.Scatter(
                x=_format_dates(category_data["Date"]),
                y=_round_series(category_data[ROLLING_SPEND_COLUMN]),
                mode="lines",
                stackgroup="category_spend",
                hoveron="points+fills",
                name=category,
                legendgroup=category,
                line={"color": category_colors[category], "width": 1.2},
                hovertemplate=hovertemplate,
                **trace_kwargs,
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
) -> None:
    for category in categories:
        category_data = share_data[share_data["Category"] == category]
        fig.add_trace(
            go.Scatter(
                x=_format_dates(category_data["Date"]),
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


def _add_monthly_heatmap(
    fig: go.Figure, monthly_spend: pd.DataFrame, *, row: int
) -> None:
    if monthly_spend.empty:
        return

    category_order = (
        monthly_spend.groupby("Category")[SPEND_COLUMN]
        .sum()
        .sort_values(ascending=False)
        .index.tolist()
    )
    displayed = (
        monthly_spend.pivot(
            index="Category", columns="Month", values=DISPLAY_SPEND_COLUMN
        )
        .reindex(category_order)
        .fillna(0.0)
        .round(2)
    )
    uncapped = (
        monthly_spend.pivot(index="Category", columns="Month", values=SPEND_COLUMN)
        .reindex(category_order)
        .fillna(0.0)
        .round(2)
    )
    month_labels = [pd.Timestamp(m).strftime("%Y-%m") for m in displayed.columns]
    fig.add_trace(
        go.Heatmap(
            x=month_labels,
            y=displayed.index.tolist(),
            z=displayed.values.tolist(),
            customdata=uncapped.values.tolist(),
            colorscale="YlGnBu",
            colorbar={"title": "Monthly $", "len": 0.22, "y": 0.1},
            hovertemplate=(
                "%{x} · %{y}<br>"
                "Displayed monthly spend: $%{z:,.2f}<br>"
                "Uncapped monthly spend: $%{customdata:,.2f}<extra></extra>"
            ),
        ),
        row=row,
        col=1,
    )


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


def _build_mode_updatemenus(
    *,
    total_spend: pd.DataFrame,
    spend_data: pd.DataFrame,
    categories: list[str],
    marker_df: Optional[pd.DataFrame],
    total_trace_idx: Optional[int],
    marker_trace_idx: Optional[int],
    category_trace_indices: list[int],
) -> list[dict[str, Any]]:
    """Build client-side Plotly buttons toggling Capped/Raw and Net/Gross spend."""
    has_gross = (
        GROSS_ROLLING_SPEND_COLUMN in spend_data.columns
        and RAW_GROSS_ROLLING_SPEND_COLUMN in spend_data.columns
    )
    modes = [
        ("Capped Net", ROLLING_SPEND_COLUMN),
        ("Raw Net", RAW_ROLLING_SPEND_COLUMN),
    ]
    if has_gross:
        modes.extend(
            [
                ("Capped Gross", GROSS_ROLLING_SPEND_COLUMN),
                ("Raw Gross", RAW_GROSS_ROLLING_SPEND_COLUMN),
            ]
        )

    trace_indices: list[int] = []
    if total_trace_idx is not None:
        trace_indices.append(total_trace_idx)
    if marker_trace_idx is not None:
        trace_indices.append(marker_trace_idx)
    trace_indices.extend(category_trace_indices)
    if not trace_indices:
        return []

    by_category = {cat: spend_data[spend_data["Category"] == cat] for cat in categories}
    buttons: list[dict[str, Any]] = []
    for label, col_name in modes:
        y_values: list[list[Optional[float]]] = []
        if total_trace_idx is not None:
            y_values.append(_round_series(total_spend[col_name]))
        if marker_trace_idx is not None and marker_df is not None:
            y_values.append(_round_series(marker_df[col_name]))
        for cat in categories:
            y_values.append(_round_series(by_category[cat][col_name]))
        buttons.append(
            {
                "label": label,
                "method": "restyle",
                "args": [{"y": y_values}, trace_indices],
            }
        )

    return [
        {
            "type": "buttons",
            "direction": "right",
            "x": 0.0,
            "xanchor": "left",
            "y": 1.07,
            "yanchor": "top",
            "showactive": True,
            "bgcolor": "#f1f5f9",
            "bordercolor": "#cbd5e1",
            "font": {"size": 12},
            "buttons": buttons,
        }
    ]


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
            "bgcolor": "#f8fafc",
            "activecolor": "#dbeafe",
            "font": {"size": 11},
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
    updatemenus: list[dict[str, Any]],
    date_bounds: Optional[tuple[str, str]] = None,
) -> None:
    height = max(520, num_rows * 310)
    fig.update_layout(
        hovermode="x unified",
        height=height,
        margin={"l": 64, "r": 24, "t": 96, "b": 48},
        paper_bgcolor="#ffffff",
        plot_bgcolor="#fafcff",
        font={"family": "Inter, -apple-system, BlinkMacSystemFont, sans-serif"},
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.08,
            "xanchor": "right",
            "x": 1.0,
            "font": {"size": 11},
        },
        updatemenus=updatemenus,
    )

    daily_rows = [
        r for r in (row_map["total"], row_map["category"], row_map["share"]) if r
    ]
    _configure_daily_xaxes(fig, daily_rows, date_bounds)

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
            row=row_map["heatmap"],
            col=1,
        )
        fig.update_yaxes(autorange="reversed", row=row_map["heatmap"], col=1)


def _fmt_money(value: Optional[float]) -> str:
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _render_delta_pill(current: float, baseline: Optional[float], label: str) -> str:
    if baseline is None or abs(baseline) < 1.0:
        return f'<span class="pill neutral">{html.escape(label)}: —</span>'
    delta_pct = ((current - baseline) / abs(baseline)) * 100.0
    css_cls = "up" if delta_pct > 2 else ("down" if delta_pct < -2 else "neutral")
    sign = "+" if delta_pct > 0 else ""
    return (
        f'<span class="pill {css_cls}">'
        f"{sign}{delta_pct:.1f}% vs {html.escape(label)}</span>"
    )


def _render_accounts_section(
    account_summary: Optional[dict[str, float | int]],
) -> str:
    if not account_summary:
        return ""
    return (
        '<section class="card networth-bar" aria-label="Account Balances Snapshot">'
        '<div class="section-head"><h2>Net Worth &amp; Account Balances</h2>'
        f'<span class="subtle">{account_summary["account_count"]} accounts</span></div>'
        '<div class="kpi-grid cols-4">'
        f'<div class="kpi"><span>Net Worth</span>'
        f'<b>{_fmt_money(float(account_summary["net_worth"]))}</b></div>'
        f'<div class="kpi"><span>Cash</span>'
        f'<b>{_fmt_money(float(account_summary["cash"]))}</b></div>'
        f'<div class="kpi"><span>Investments &amp; Assets</span>'
        f'<b>{_fmt_money(float(account_summary["investments"]))}</b></div>'
        f'<div class="kpi"><span>Credit &amp; Debt</span>'
        f'<b class="debt">{_fmt_money(float(account_summary["credit_debt"]))}</b></div>'
        "</div></section>"
    )


def _render_movers_list(items: list[dict[str, Any]], css_cls: str, title: str) -> str:
    if not items:
        body = '<li class="subtle">No significant shift in last 30d.</li>'
    else:
        rows = []
        for item in items:
            sign = "+" if item["delta"] > 0 else ""
            pct_str = f" ({sign}{item['pct']:.1f}%)" if item["pct"] is not None else ""
            rows.append(
                "<li>"
                f"<span>{html.escape(str(item['category']))}</span>"
                f'<b class="{css_cls}">{sign}{_fmt_money(float(item["delta"]))}'
                f"{html.escape(pct_str)}</b>"
                "</li>"
            )
        body = "".join(rows)
    return f'<div class="mover-box"><h3>{html.escape(title)}</h3><ul>{body}</ul></div>'


def _render_kpi_section(kpis: dict[str, Any]) -> str:
    if kpis.get("empty"):
        return ""
    pace_vs_prior = _render_delta_pill(
        float(kpis["mtd_pace"]), float(kpis["prior_month_spend"]), "prior mo"
    )
    pace_vs_avg = _render_delta_pill(
        float(kpis["mtd_pace"]), kpis.get("three_month_avg"), "3m avg"
    )
    rising_html = _render_movers_list(
        kpis.get("rising_categories", []), "up-txt", "Top Rising Categories (30d)"
    )
    falling_html = _render_movers_list(
        kpis.get("falling_categories", []), "down-txt", "Top Falling Categories (30d)"
    )
    return (
        '<section class="card" aria-label="Executive Spending Summary">'
        '<div class="kpi-grid cols-4">'
        '<div class="kpi"><span>Month-to-Date Net Spend</span>'
        f'<b>{_fmt_money(float(kpis["mtd_spend"]))}</b>'
        f'<div class="subtle">Pace: {_fmt_money(float(kpis["mtd_pace"]))}/mo '
        f'(day {kpis["mtd_day"]}/{kpis["days_in_month"]})</div>'
        f'<div class="pills">{pace_vs_prior}{pace_vs_avg}</div></div>'
        '<div class="kpi"><span>Trailing 30d / 90d Net</span>'
        f'<b>{_fmt_money(float(kpis["trailing_30d_spend"]))}</b>'
        f'<div class="subtle">90d: {_fmt_money(float(kpis["trailing_90d_spend"]))}'
        "</div></div>"
        '<div class="kpi"><span>Year-to-Date Net Spend</span>'
        f'<b>{_fmt_money(float(kpis["ytd_spend"]))}</b>'
        f'<div class="subtle">Prior mo: {_fmt_money(float(kpis["prior_month_spend"]))}'
        "</div></div>"
        '<div class="kpi"><span>Refunds &amp; Credits</span>'
        f'<b class="down-txt">{_fmt_money(float(kpis["refunds_90d"]))}</b>'
        f'<div class="subtle">90d offset · Total: '
        f'{_fmt_money(float(kpis["refunds_total"]))}</div></div>'
        "</div>"
        f'<div class="movers-grid">{rising_html}{falling_html}</div>'
        "</section>"
    )


def _render_explorer_section(explorer_data: dict[str, list[dict[str, Any]]]) -> str:
    safe_json = json.dumps(explorer_data, separators=(",", ":")).replace("</", "<\\/")
    return f"""<section class="card" id="explorer" aria-label="Drill-Down Explorer">
<div class="section-head"><h2>Interactive Drill-Down Explorer</h2>
<span id="exp-count" class="subtle"></span></div>
<div class="tabs" role="tablist">
<button type="button" class="tab active" data-tab="outliers">Outliers</button>
<button type="button" class="tab" data-tab="top_merchants">Top Merchants</button>
<button type="button" class="tab" data-tab="other_audit">
Other &amp; Uncategorized</button>
<button type="button" class="tab" data-tab="recurring">Recurring &amp; Drift</button>
</div>
<div class="filters">
<input type="search" id="exp-search"
 placeholder="Search merchant, category, or date…">
<select id="exp-cat"><option value="">All categories</option></select>
</div>
<div class="table-wrap">
<table id="exp-table"><thead></thead><tbody></tbody></table>
</div>
</section>
<script id="spend-explorer-data" type="application/json">{safe_json}</script>
<script>
(function() {{
  const csvLink = document.getElementById('outliers-csv-link');
  const href = csvLink ? csvLink.getAttribute('href') : '';
  if (csvLink && window.location.search && !href.includes('?')) {{
    csvLink.href = href + window.location.search;
  }}
  const raw = document.getElementById('spend-explorer-data');
  if (!raw) return;
  const DATA = JSON.parse(raw.textContent || '{{}}');
  const SCHEMAS = {{
    outliers: [
      ['date', 'Date', 'str'], ['category', 'Category', 'str'],
      ['daily_spend', 'Daily Spend', 'money'], ['excess', 'Above Cap', 'money'],
      ['merchants', 'Top Merchants', 'str'], ['txn_count', 'Txns', 'num']
    ],
    top_merchants: [
      ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
      ['txn_count', 'Txns', 'num'], ['total_spend', 'Total Net Spend', 'money'],
      ['avg_ticket', 'Avg Ticket', 'money'], ['last_seen', 'Last Seen', 'str']
    ],
    other_audit: [
      ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
      ['txn_count', 'Txns', 'num'], ['total_spend', 'Total Net Spend', 'money'],
      ['avg_ticket', 'Avg Ticket', 'money'], ['last_seen', 'Last Seen', 'str']
    ],
    recurring: [
      ['merchant', 'Merchant', 'str'], ['category', 'Category', 'str'],
      ['cadence', 'Cadence', 'str'], ['count', 'Count', 'num'],
      ['avg_amount', 'Avg', 'money'], ['latest_amount', 'Latest', 'money'],
      ['drift_pct', 'Drift %', 'pct'], ['status', 'Status', 'badge']
    ]
  }};
  let activeTab = 'outliers', sortKey = 'daily_spend', sortAsc = false;
  const searchEl = document.getElementById('exp-search');
  const catEl = document.getElementById('exp-cat');
  const countEl = document.getElementById('exp-count');
  const thead = document.querySelector('#exp-table thead');
  const tbody = document.querySelector('#exp-table tbody');
  const moneyFmt = {{minimumFractionDigits: 2, maximumFractionDigits: 2}};
  function fmtVal(val, kind) {{
    if (val === null || val === undefined || val === '') return '—';
    if (kind === 'money') {{
      const n = Number(val);
      return (n < 0 ? '-$' : '$') + Math.abs(n).toLocaleString(undefined, moneyFmt);
    }}
    if (kind === 'pct') {{
      return (Number(val) > 0 ? '+' : '') + Number(val).toFixed(1) + '%';
    }}
    return String(val);
  }}
  function populateCategories() {{
    const rows = DATA[activeTab] || [];
    const cats = [...new Set(rows.map(r => r.category).filter(Boolean))].sort();
    catEl.textContent = '';
    const allOpt = document.createElement('option');
    allOpt.value = ''; allOpt.textContent = 'All categories';
    catEl.appendChild(allOpt);
    for (const c of cats) {{
      const opt = document.createElement('option');
      opt.value = c; opt.textContent = c;
      catEl.appendChild(opt);
    }}
  }}
  function render() {{
    const cols = SCHEMAS[activeTab] || [];
    const q = (searchEl.value || '').trim().toLowerCase();
    const cat = catEl.value;
    let rows = (DATA[activeTab] || []).filter(r => {{
      if (cat && r.category !== cat) return false;
      if (!q) return true;
      return Object.values(r).some(v => String(v).toLowerCase().includes(q));
    }});
    rows = rows.slice().sort((a, b) => {{
      const av = a[sortKey], bv = b[sortKey];
      if (typeof av === 'number' && typeof bv === 'number') {{
        return sortAsc ? av - bv : bv - av;
      }}
      const sa = String(av), sb = String(bv);
      return sortAsc ? sa.localeCompare(sb) : sb.localeCompare(sa);
    }});
    countEl.textContent = rows.length + ' row' + (rows.length === 1 ? '' : 's');
    thead.textContent = '';
    const trHead = document.createElement('tr');
    for (const [key, label] of cols) {{
      const th = document.createElement('th');
      th.textContent = label + (sortKey === key ? (sortAsc ? ' ▲' : ' ▼') : '');
      th.onclick = () => {{
        sortAsc = (sortKey === key) ? !sortAsc : false;
        sortKey = key;
        render();
      }};
      trHead.appendChild(th);
    }}
    thead.appendChild(trHead);
    tbody.textContent = '';
    if (!rows.length) {{
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = cols.length; td.className = 'subtle empty-cell';
      td.textContent = 'No matching records.';
      tr.appendChild(td); tbody.appendChild(tr); return;
    }}
    for (const row of rows) {{
      const tr = document.createElement('tr');
      for (const [key, , kind] of cols) {{
        const td = document.createElement('td');
        if (kind === 'money' || kind === 'num' || kind === 'pct') td.className = 'num';
        if (kind === 'badge') {{
          const span = document.createElement('span');
          const txt = String(row[key] || '');
          const cls = txt === 'Price Increase'
            ? 'up' : (txt === 'New' ? 'warn' : 'neutral');
          span.className = 'pill ' + cls;
          span.textContent = txt;
          td.appendChild(span);
        }} else {{
          td.textContent = fmtVal(row[key], kind);
        }}
        tr.appendChild(td);
      }}
      tbody.appendChild(tr);
    }}
  }}
  for (const btn of document.querySelectorAll('.tab')) {{
    btn.onclick = () => {{
      document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      activeTab = btn.dataset.tab;
      sortKey = activeTab === 'outliers'
        ? 'daily_spend'
        : (activeTab === 'recurring' ? 'latest_amount' : 'total_spend');
      sortAsc = false;
      populateCategories();
      render();
    }};
  }}
  searchEl.oninput = render;
  catEl.onchange = render;
  populateCategories();
  render();
}})();
</script>"""


def _render_report_html(
    chart_html: str,
    *,
    kpis: dict[str, Any],
    account_summary: Optional[dict[str, float | int]],
    explorer_data: dict[str, list[dict[str, Any]]],
    window: int,
    cap: Optional[float],
    outlier_csv_url: Optional[str],
) -> str:
    freshness = (
        f"Latest transaction: {html.escape(str(kpis['latest_date']))}"
        if not kpis.get("empty")
        else "No transactions in range"
    )
    cap_badge = (
        f'<span class="pill neutral">Visual cap: ${cap:,.2f}/day</span>'
        if cap is not None
        else ""
    )
    csv_href = html.escape(outlier_csv_url or "outliers.csv")
    accounts_html = _render_accounts_section(account_summary)
    kpi_html = _render_kpi_section(kpis)
    explorer_html = _render_explorer_section(explorer_data)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Historical Spend Profile</title>
<style>
:root{{--bg:#f6f8fb;--card:#fff;--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;
--accent:#1d4ed8;--up:#b91c1c;--up-bg:#fee2e2;--down:#047857;--down-bg:#d1fae5;
--warn:#a16207;--warn-bg:#fef3c7}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);
font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
line-height:1.45}}
main{{max-width:1280px;margin:0 auto;padding:24px 18px 56px}}
.topbar{{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;
flex-wrap:wrap;margin-bottom:18px}}
h1{{margin:0 0 6px;font-size:28px;letter-spacing:-.03em}}
h2{{margin:0;font-size:17px;letter-spacing:-.02em}}
h3{{margin:0 0 8px;font-size:13px;text-transform:uppercase;letter-spacing:.06em;
color:var(--muted)}}
.meta{{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:13px;
color:var(--muted)}}
.actions{{display:flex;gap:8px;flex-wrap:wrap}}
.btn{{display:inline-flex;align-items:center;padding:9px 13px;border-radius:10px;
font-size:13px;font-weight:600;text-decoration:none;border:1px solid var(--line);
background:var(--card);color:var(--ink)}}
.btn.primary{{background:var(--accent);border-color:var(--accent);color:#fff}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:18px;margin-bottom:16px;box-shadow:0 4px 16px rgba(15,23,42,.04)}}
.section-head{{display:flex;justify-content:space-between;align-items:center;
gap:12px;margin-bottom:12px}}
.kpi-grid{{display:grid;gap:12px}}.cols-4{{grid-template-columns:repeat(4,1fr)}}
.kpi{{background:#f8fafc;border:1px solid var(--line);border-radius:12px;padding:14px}}
.kpi span{{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}}
.kpi b{{display:block;font-size:22px;letter-spacing:-.03em;
font-variant-numeric:tabular-nums}}
.subtle{{font-size:12px;color:var(--muted)}}
.pills{{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}}
.pill{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;
font-weight:600}}
.pill.up{{background:var(--up-bg);color:var(--up)}}
.pill.down{{background:var(--down-bg);color:var(--down)}}
.pill.warn{{background:var(--warn-bg);color:var(--warn)}}
.pill.neutral{{background:#e2e8f0;color:#334155}}
.up-txt{{color:var(--up)}}.down-txt{{color:var(--down)}}.debt{{color:var(--up)}}
.movers-grid{{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px;
padding-top:14px;border-top:1px solid var(--line)}}
.mover-box ul{{list-style:none;margin:0;padding:0;display:grid;gap:6px}}
.mover-box li{{display:flex;justify-content:space-between;gap:12px;font-size:13px}}
.chart-card{{padding:10px 10px 4px;overflow-x:auto}}
.tabs{{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}}
.tab{{border:1px solid var(--line);background:#f8fafc;color:var(--ink);
border-radius:10px;padding:8px 12px;font:inherit;font-size:13px;font-weight:600;
cursor:pointer}}.tab.active{{background:var(--accent);border-color:var(--accent);
color:#fff}}
.filters{{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px}}
.filters input,.filters select{{border:1px solid #cbd5e1;border-radius:10px;
padding:8px 11px;font:inherit;font-size:13px;background:#fff;color:var(--ink)}}
.filters input{{flex:1;min-width:200px}}
.table-wrap{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}}
th{{font-size:12px;color:var(--muted);cursor:pointer;user-select:none;
white-space:nowrap}}
td.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
.empty-cell{{text-align:center;padding:24px}}
@media(max-width:900px){{.cols-4{{grid-template-columns:repeat(2,1fr)}}}}
@media(max-width:640px){{main{{padding:16px 12px 40px}}
.cols-4,.movers-grid{{grid-template-columns:1fr}}}}
</style>
</head>
<body>
<main>
<header class="topbar">
<div>
<h1>Historical Spend Profile</h1>
<div class="meta"><span>{freshness}</span>
<span class="pill neutral">{window}-day rolling average</span>{cap_badge}</div>
</div>
<div class="actions">
<a class="btn" href="#explorer">Jump to Explorer</a>
<a class="btn primary" id="outliers-csv-link" href="{csv_href}"
 download="outliers.csv">Download Outliers CSV</a>
</div>
</header>
{accounts_html}
{kpi_html}
<section class="card chart-card" aria-label="Interactive Spend Charts">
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
    categories = sorted(spend_data["Category"].unique()) if not spend_data.empty else []
    if include_total_spend and not total_spend.empty and row_map["total"] is not None:
        total_trace_idx = len(fig.data)
        _add_total_spend_trace(fig, total_spend, include_customdata=include_customdata)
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
            include_customdata=include_customdata,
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
            )
        if include_heatmap and row_map["heatmap"] is not None:
            _add_monthly_heatmap(fig, monthly_spend, row=row_map["heatmap"])

    _log(
        job_id,
        "Added %d traces to the figure in %s",
        len(fig.data),
        f"{time.perf_counter() - stage_start:.2f}s",
    )

    stage_start = time.perf_counter()
    updatemenus = _build_mode_updatemenus(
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
        updatemenus=updatemenus,
        date_bounds=_daily_date_bounds(spend_data),
    )
    chart_html = fig.to_html(
        include_plotlyjs="cdn",
        full_html=False,
        config={"responsive": True, "displaylogo": False},
        validate=False,
    )
    full_html = _render_report_html(
        chart_html,
        kpis=build_kpi_summary(spend_data),
        account_summary=summarize_accounts(accounts),
        explorer_data=build_explorer_payload(
            spend_data, txns=txns, outlier_report=outlier_report
        ),
        window=window,
        cap=spend_data.attrs.get(CAP_ATTR),
        outlier_csv_url=outlier_csv_url,
    )
    _log(job_id, "Writing chart HTML to %s", output_path)
    _atomic_write_text(output_path, full_html)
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
