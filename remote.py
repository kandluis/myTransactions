import logging
import os
import re
import socket
from datetime import date, datetime, timezone
from typing import Any, Optional, cast
from zoneinfo import ZoneInfo

import pandas as pd
import pygsheets

import auth
import config
import empower
import utils

logger = logging.getLogger(__name__)

SCRAPE_LAST_UPDATED_CELL = "D5"
ACCOUNTS_COLUMNS = ["Name", "Type", "Balance", "inferredType"]
DEFAULT_MAX_DROP_RATIO = 0.05
DEFAULT_MAX_DROP_ROWS = 50
_PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
_CARD_MASK_RE = re.compile(r"\bx{2,}\b", flags=re.IGNORECASE)
_TRUTHY_STRINGS = {"1", "true", "yes", "y"}


def _trim(merchant: str) -> str:
    """Removes non-alpha characters and standalone card-mask tokens, then titles it."""
    trimmed = "".join(ch for ch in merchant if ch.isalpha() or ch.isspace())
    without_masks = _CARD_MASK_RE.sub(" ", trimmed)
    return " ".join(without_masks.split()).title()


def _exact_merchant_alias(normalized: str) -> str:
    """Applies exact-match merchant aliases without substring collisions."""
    exact_aliases = getattr(config.GLOBAL, "EXACT_MERCHANT_NORMALIZATION_MAP", {})
    if not exact_aliases:
        return normalized
    alias_lookup = {k.lower(): v for k, v in exact_aliases.items()}
    return alias_lookup.get(normalized.lower(), normalized)


def _normalize(merchant: str) -> str:
    """Normalizes a merchant string by applying a series of cleaning rules."""
    merchant = merchant.lower()
    for prefix in config.GLOBAL.STARTS_WITH_REMOVAL:
        if merchant.startswith(prefix.lower()):
            merchant = merchant[len(prefix) :]
    if merchant.startswith("amzn mktp "):
        merchant = f"Amazon {merchant[10:]}"
    for suffix in config.GLOBAL.ENDS_WITH_REMOVAL:
        if merchant.endswith(suffix.lower()):
            merchant = merchant[: len(merchant) - len(suffix)]
    for src, dst in config.GLOBAL.MERCHANT_NORMALIZATION_PAIRS:
        merchant = merchant.replace(src.lower(), dst.lower())
    normalized = _exact_merchant_alias(_trim(merchant))
    normalized_lower = normalized.lower()
    for simple_name in sorted(
        config.GLOBAL.MERCHANT_NORMALIZATION, key=len, reverse=True
    ):
        pattern = rf"\b{re.escape(simple_name.lower())}\b"
        if re.search(pattern, normalized_lower):
            return simple_name
    return normalized


def _Normalize(value: str) -> str:
    """Normalizes a string by removing special characters and title-casing it."""
    return " ".join(
        "".join(
            ch for ch in value if ch.isalnum() or ch.isspace() or ch in ("/")
        ).split()
    ).title()


def _NormalizeMerchant(merchant: str) -> str:
    """Normalizes a merchant string by repeatedly applying cleaning rules."""
    max_goes = 30
    while max_goes > 0:
        norm = _normalize(merchant)
        max_goes = 0 if norm == merchant or len(norm) == 0 else max_goes - 1
        merchant = norm
        if 0 < max_goes < 5:
            logger.warning("Might enter a cycle with %s", merchant)
    return merchant


def _cleanTxns(txns: pd.DataFrame) -> pd.DataFrame:
    """Normalizes columns and filters out ignored transactions."""
    cleaned = txns.copy()
    if cleaned.empty:
        return cleaned
    cleaned["Category"] = cleaned["Category"].map(_Normalize)
    cleaned["Merchant"] = cleaned["Merchant"].map(_NormalizeMerchant)
    cleaned["Account"] = cleaned["Account"].map(_Normalize)
    cleaned["Description"] = cleaned["Description"].map(_Normalize)

    ignored_category = cleaned["Category"].isin(
        [_Normalize(category) for category in config.GLOBAL.IGNORED_CATEGORIES]
    )
    ignored_merchant = cleaned["Merchant"].isin(
        [_NormalizeMerchant(merchant) for merchant in config.GLOBAL.IGNORED_MERCHANTS]
    )
    ignored_prefixes = [
        _NormalizeMerchant(prefix)
        for prefix in getattr(config.GLOBAL, "IGNORED_MERCHANT_PREFIXES", [])
    ]
    ignored_merchant_prefix = cleaned["Merchant"].map(
        lambda merchant: any(
            prefix and merchant.startswith(prefix) for prefix in ignored_prefixes
        )
    )
    ignored_txn_ids = {str(txn_id) for txn_id in config.GLOBAL.IGNORED_TXNS}
    ignored_txn = cleaned["ID"].astype(str).isin(ignored_txn_ids)
    ignored_account = cleaned["Account"].isin(
        [_Normalize(account) for account in config.GLOBAL.SKIPPED_ACCOUNTS]
    )
    return cleaned[
        ~(
            ignored_category
            | ignored_merchant
            | ignored_merchant_prefix
            | ignored_txn
            | ignored_account
        )
    ]


def _apply_exact_merchant_rules(
    updated: pd.DataFrame,
) -> tuple[pd.Series, pd.Series]:
    """Apply EXACT_MERCHANT_TO_CATEGORY_MAP using normalized merchant names first."""
    exact_map = getattr(config.GLOBAL, "EXACT_MERCHANT_TO_CATEGORY_MAP", {})
    matched = pd.Series(False, index=updated.index)
    if not exact_map:
        return updated["Category"], matched

    merchant_norm_map: dict[str, str] = {}
    raw_norm_map: dict[str, str] = {}
    for key, category in exact_map.items():
        raw_norm_map[_Normalize(key).lower()] = category
        merchant_key = _NormalizeMerchant(key).lower()
        if merchant_key:
            merchant_norm_map[merchant_key] = category

    categories: list[Any] = []
    matched_flags: list[bool] = []
    for _, row in updated.iterrows():
        raw_merchant = str(row["Merchant"])
        norm_merchant = _NormalizeMerchant(raw_merchant).lower()
        norm_raw = _Normalize(raw_merchant).lower()
        if norm_merchant in merchant_norm_map:
            categories.append(merchant_norm_map[norm_merchant])
            matched_flags.append(True)
        elif norm_raw in raw_norm_map:
            categories.append(raw_norm_map[norm_raw])
            matched_flags.append(True)
        else:
            categories.append(row["Category"])
            matched_flags.append(False)
    return (
        pd.Series(categories, index=updated.index),
        pd.Series(matched_flags, index=updated.index),
    )


def _apply_keyword_merchant_rules(
    updated: pd.DataFrame, exact_matched: pd.Series
) -> pd.Series:
    """Apply MERCHANT_TO_CATEGORY_MAP with word-boundary regex sorted post-norm."""
    merchant_to_cat = getattr(config.GLOBAL, "MERCHANT_TO_CATEGORY_MAP", {})
    if not merchant_to_cat:
        return updated["Category"]

    normalized_pairs: list[tuple[str, str]] = []
    for keyword, category in merchant_to_cat.items():
        kw_norm = _NormalizeMerchant(keyword).lower()
        if kw_norm:
            normalized_pairs.append((kw_norm, category))
    normalized_pairs.sort(key=lambda item: len(item[0]), reverse=True)
    compiled_rules = [
        (re.compile(rf"\b{re.escape(kw_norm)}\b"), category)
        for kw_norm, category in normalized_pairs
    ]

    result_categories: list[Any] = []
    for idx, row in updated.iterrows():
        if bool(exact_matched.at[idx]):
            result_categories.append(row["Category"])
            continue
        merchant_norm = _NormalizeMerchant(str(row["Merchant"])).lower()
        matched_cat: Any = row["Category"]
        for pattern, category in compiled_rules:
            if pattern.search(merchant_norm):
                matched_cat = category
                break
        result_categories.append(matched_cat)
    return pd.Series(result_categories, index=updated.index)


def _apply_category_map(categories: pd.Series) -> pd.Series:
    """Apply CATEGORY_MAP remappings and normalize category strings."""
    category_map = getattr(config.GLOBAL, "CATEGORY_MAP", {})
    if category_map:
        category_map_norm = {_Normalize(k).lower(): v for k, v in category_map.items()}
        categories = categories.map(
            lambda cat: category_map_norm.get(_Normalize(str(cat)).lower(), str(cat))
        )
    return categories.map(_Normalize)


def ApplyCategoryRules(txns: pd.DataFrame) -> pd.DataFrame:
    """Applies exact merchant, keyword merchant, and category maps to transactions."""
    updated = txns.copy()
    if updated.empty:
        return updated

    updated["Category"], exact_matched = _apply_exact_merchant_rules(updated)
    updated["Category"] = _apply_keyword_merchant_rules(updated, exact_matched)
    updated["Category"] = _apply_category_map(updated["Category"])
    return updated


def load_sheet_overrides(sheet: Any) -> pd.DataFrame:
    """Load optional manual overrides from the Overrides worksheet if present."""
    title = getattr(config.GLOBAL, "OVERRIDES_SHEET_TITLE", "Overrides")
    try:
        ws = sheet.worksheet_by_title(title=title)
        df = ws.get_as_df(numerize=False)
    except Exception:
        return pd.DataFrame(columns=["ID", "Merchant", "Category", "Ignored"])

    if not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame(columns=["ID", "Merchant", "Category", "Ignored"])

    cols = {str(col).strip() for col in df.columns}
    # Guard against generic test mocks returning Raw - All Transactions.
    if "Amount" in cols or "Account" in cols:
        return pd.DataFrame(columns=["ID", "Merchant", "Category", "Ignored"])
    if not (cols & {"ID", "Merchant"}) or not (cols & {"Category", "Ignored"}):
        return pd.DataFrame(columns=["ID", "Merchant", "Category", "Ignored"])

    normalized = df.copy()
    normalized.columns = pd.Index([str(col).strip() for col in normalized.columns])
    for col in ("ID", "Merchant", "Category", "Ignored"):
        if col not in normalized.columns:
            normalized[col] = ""
    return normalized[["ID", "Merchant", "Category", "Ignored"]]


def _is_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in _TRUTHY_STRINGS


def _index_overrides(
    overrides: pd.DataFrame,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_merchant: dict[str, dict[str, Any]] = {}
    for _, row in overrides.iterrows():
        rule = {
            "merchant": str(row.get("Merchant", "") or "").strip(),
            "category": str(row.get("Category", "") or "").strip(),
            "ignored": _is_truthy(row.get("Ignored", "")),
        }
        txn_id = str(row.get("ID", "") or "").strip()
        if txn_id:
            by_id[txn_id] = rule
        elif rule["merchant"]:
            merchant_key = _NormalizeMerchant(str(rule["merchant"])).lower()
            if merchant_key:
                by_merchant[merchant_key] = rule
    return by_id, by_merchant


def apply_sheet_overrides(
    txns: pd.DataFrame, overrides: Optional[pd.DataFrame]
) -> pd.DataFrame:
    """Apply manual Sheet overrides (by ID first, then Merchant) after rule cleanup."""
    if txns.empty or overrides is None or overrides.empty:
        return txns.copy()

    by_id, by_merchant = _index_overrides(overrides)
    if not by_id and not by_merchant:
        return txns.copy()

    result = txns.copy()
    keep_mask: list[bool] = []
    for idx, row in result.iterrows():
        txn_id = str(row.get("ID", "") or "").strip()
        merchant_key = _NormalizeMerchant(str(row.get("Merchant", "") or "")).lower()
        rule = by_id.get(txn_id) or by_merchant.get(merchant_key)
        if rule is None:
            keep_mask.append(True)
            continue
        if rule["ignored"]:
            keep_mask.append(False)
            continue
        if rule["category"]:
            result.at[idx, "Category"] = _Normalize(rule["category"])
        if txn_id in by_id and rule["merchant"]:
            result.at[idx, "Merchant"] = _NormalizeMerchant(str(rule["merchant"]))
        keep_mask.append(True)
    return result.loc[keep_mask].reset_index(drop=True)


def log_categorization_audit(
    txns: pd.DataFrame, *, ignored_count: int = 0
) -> dict[str, int]:
    """Compute and log a structured categorization audit summary."""
    total = len(txns)
    if total > 0 and "Category" in txns.columns:
        categories = txns["Category"].astype(str)
        uncategorized = int((categories == "Uncategorized").sum())
        services_other = int((categories == "Services/Other").sum())
    else:
        uncategorized = 0
        services_other = 0
    summary = {
        "total": total,
        "uncategorized": uncategorized,
        "services_other": services_other,
        "ignored": ignored_count,
    }
    if total > 0 or ignored_count > 0:
        logger.info(
            "Categorization audit total=%d uncategorized=%d "
            "services_other=%d ignored=%d",
            total,
            uncategorized,
            services_other,
            ignored_count,
        )
    return summary


def Authenticate(
    creds: auth.Credentials, options: utils.ScraperOptions
) -> empower.PersonalCapital:
    """Logs into Personal Capital and retrieves an active API connection."""
    pc = empower.PersonalCapital()
    session_file = os.getenv("SESSION_FILE_PATH", ".session.pkl")

    if pc.load_session(session_file) and pc.is_logged_in():
        logger.info("Restored session from file.")
        return pc

    logger.info("Session not found or expired. Logging in...")
    pc.login(email=creds.username, password=creds.password)
    pc.save_session(session_file)
    return pc


def RetrieveAccounts(conn: empower.PersonalCapital) -> pd.DataFrame:
    """Retrieves the latest account information from Personal Capital."""

    def getAccountType(originalType: str) -> str:
        for substring, accountType in sorted(
            config.GLOBAL.ACCOUNT_NAME_TO_TYPE_MAP,
            key=lambda x: len(x[0]),
            reverse=True,
        ):
            if substring.lower() in originalType.lower():
                return accountType
        logger.warning("No account type for account with type: %s", originalType)
        return "Unknown - %s" % (originalType)

    accounts = conn.get_account_data()["accounts"]
    rows = [
        {
            "Name": account["name"],
            "Type": getAccountType(account["name"]),
            "Balance": account["balance"],
            "inferredType": account["accountType"],
        }
        for account in accounts
        if not account["closedDate"] and account.get("name") is not None
    ]
    return pd.DataFrame(rows, columns=ACCOUNTS_COLUMNS)


def _get_old_transactions(
    sheet: pygsheets.Spreadsheet,
) -> tuple[pd.DataFrame, Optional[date]]:
    """Fetches old transactions from the Google Sheet and determines the cutoff date."""
    all_txns_ws: pygsheets.Worksheet = sheet.worksheet_by_title(
        title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
    )
    old_txns: pd.DataFrame = all_txns_ws.get_as_df(numerize=False)
    old_txns = old_txns.reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
    if old_txns.empty or config.GLOBAL.NUM_TXN_FOR_CUTOFF <= 0:
        return old_txns, None

    parsed_dates = pd.to_datetime(old_txns["Date"], errors="coerce").dropna()
    if parsed_dates.empty:
        return old_txns, None

    sorted_dates = parsed_dates.sort_values(ignore_index=True)
    cutoff_idx = max(0, len(sorted_dates) - config.GLOBAL.NUM_TXN_FOR_CUTOFF)
    cutoff_date = max(
        sorted_dates.iloc[cutoff_idx].date(),
        datetime.strptime(config.GLOBAL.PC_MIGRATION_DATE, "%Y-%m-%d").date(),
    )
    return old_txns, cutoff_date


def _get_new_transactions(
    conn: empower.PersonalCapital, cutoff: Optional[date]
) -> pd.DataFrame:
    """Fetches new transactions from Personal Capital."""
    resp = conn.get_transaction_data(start_date=cutoff)
    raw_txns = cast(list[dict[str, Any]], resp.get("transactions", []))
    if not raw_txns:
        return pd.DataFrame()
    txns = pd.json_normalize(raw_txns)
    if cutoff and "transactionDate" in txns.columns:
        txns = txns[txns.transactionDate >= cutoff.strftime("%Y-%m-%d")]
    return txns


def _select_spending_transactions(txns: pd.DataFrame) -> pd.DataFrame:
    """Select normal spending plus narrowly identified misclassified purchases."""
    if txns.empty:
        return txns.copy()
    normal_spending = txns.isSpending | txns.isCashOut
    fallback_columns = {
        "accountName",
        "status",
        "isCredit",
        "categoryName",
        "transactionType",
    }
    misclassified_card_purchase = pd.Series(False, index=txns.index)
    if fallback_columns.issubset(txns.columns):
        misclassified_card_purchase = (
            txns.accountName.isin(config.GLOBAL.MISCLASSIFIED_CARD_PURCHASE_ACCOUNTS)
            & txns.status.eq("posted")
            & txns.isCredit.eq(False)
            & txns.categoryName.eq("Uncategorized")
            & txns.transactionType.eq("Unknown")
        )
    not_investment = (
        txns.investmentType.isna()
        if "investmentType" in txns.columns
        else pd.Series(True, index=txns.index)
    )
    return txns[(normal_spending | misclassified_card_purchase) & not_investment].copy()


def _deduplicate_empower_transactions(combined: pd.DataFrame) -> pd.DataFrame:
    """Deduplicate by ID when present while falling back to IDENTIFIER_COLUMNS."""
    if combined.empty:
        return combined.reset_index(drop=True)
    if "ID" in combined.columns:
        ids = combined["ID"].astype(str).str.strip()
        has_id = ids.ne("") & ids.ne("nan") & ids.ne("None")
        if bool(has_id.all()):
            return combined.drop_duplicates(
                subset=["ID"], keep="last", ignore_index=True
            )
    return combined.drop_duplicates(
        subset=config.GLOBAL.IDENTIFIER_COLUMNS, ignore_index=True
    )


def RetrieveTransactions(
    conn: empower.PersonalCapital, sheet: pygsheets.Spreadsheet
) -> pd.DataFrame:
    """Retrieves, cleans, and merges transactions from Personal Capital."""
    old_txns, cutoff = _get_old_transactions(sheet)
    new_txns = _get_new_transactions(conn, cutoff)

    spend_txns = _select_spending_transactions(new_txns)
    if spend_txns.empty:
        spend_txns = pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES)
    else:
        spend_txns["amount"] = spend_txns["amount"] * spend_txns["isCredit"].map(
            lambda isCredit: 1 if isCredit else -1
        )
        for col in config.GLOBAL.COLUMNS:
            if col not in spend_txns.columns:
                spend_txns[col] = pd.NA
        spend_txns = spend_txns[config.GLOBAL.COLUMNS]
        spend_txns.columns = pd.Index(config.GLOBAL.COLUMN_NAMES)
        spend_txns = spend_txns.sort_values("Date", ascending=True)
        spend_txns["Merchant"] = spend_txns["Merchant"].fillna(
            spend_txns["Description"]
        )

    if cutoff and not old_txns.empty:
        old_txns = old_txns[old_txns.Date < cutoff.strftime("%Y-%m-%d")]

    if config.GLOBAL.CLEAN_UP_OLD_TXNS:
        combined = pd.concat([old_txns, spend_txns], ignore_index=True)
        combined = ApplyCategoryRules(combined)
        combined = _cleanTxns(combined)
    else:
        spend_txns = ApplyCategoryRules(spend_txns)
        spend_txns = _cleanTxns(spend_txns)
        combined = pd.concat([old_txns, spend_txns], ignore_index=True)

    return _deduplicate_empower_transactions(combined)


def _enforce_row_drop_guard(
    transactions: pd.DataFrame,
    previous_transaction_count: Optional[int],
    *,
    allow_row_drop: bool,
    max_drop_ratio: float,
    max_drop_rows: int,
) -> None:
    """Prevent accidental catastrophic truncation of transaction history."""
    if allow_row_drop or previous_transaction_count is None:
        return
    if previous_transaction_count <= 0:
        return
    dropped = previous_transaction_count - len(transactions)
    if (
        dropped > max_drop_rows
        and (dropped / previous_transaction_count) > max_drop_ratio
    ):
        raise utils.ScraperError(
            f"Refusing to overwrite {config.GLOBAL.RAW_TRANSACTIONS_TITLE}: "
            f"row count dropped from {previous_transaction_count} to "
            f"{len(transactions)} ({dropped} rows). Pass allow_row_drop=True to "
            "override."
        )


def _escape_sheet_cell(value: Any) -> Any:
    """Escape formula-triggering leading characters for Sheets append calls."""
    if pd.isna(value):
        return ""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _write_transactions_worksheet(
    all_transactions_ws: Any,
    transactions: pd.DataFrame,
    append_only_rows: Optional[pd.DataFrame],
) -> None:
    if (
        append_only_rows is not None
        and not append_only_rows.empty
        and hasattr(all_transactions_ws, "append_table")
    ):
        ordered = append_only_rows.reindex(
            columns=config.GLOBAL.COLUMN_NAMES, fill_value=""
        )
        rows = [
            [_escape_sheet_cell(val) for val in record]
            for record in ordered.values.tolist()
        ]
        all_transactions_ws.append_table(
            rows, start="A1", dimension="ROWS", overwrite=False
        )
        return
    all_transactions_ws.set_dataframe(
        transactions, "A1", fit=True, escape_formulae=True, nan=""
    )


def UpdateGoogleSheet(
    sheet: pygsheets.Spreadsheet,
    transactions: Optional[pd.DataFrame],
    accounts: Optional[pd.DataFrame],
    *,
    mark_scrape_success: bool = True,
    previous_transaction_count: Optional[int] = None,
    allow_row_drop: bool = False,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    max_drop_rows: int = DEFAULT_MAX_DROP_ROWS,
    append_only_rows: Optional[pd.DataFrame] = None,
) -> None:
    """Updates the Google Sheet with transaction, account, and status data."""
    if transactions is not None:
        _enforce_row_drop_guard(
            transactions,
            previous_transaction_count,
            allow_row_drop=allow_row_drop,
            max_drop_ratio=max_drop_ratio,
            max_drop_rows=max_drop_rows,
        )
        all_transactions_ws = sheet.worksheet_by_title(
            title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
        )
        _write_transactions_worksheet(
            all_transactions_ws, transactions, append_only_rows
        )

    if accounts is not None:
        if accounts.empty and len(accounts.columns) == 0:
            accounts = pd.DataFrame(columns=ACCOUNTS_COLUMNS)
        all_accounts_ws = sheet.worksheet_by_title(
            title=config.GLOBAL.RAW_ACCOUNTS_TITLE
        )
        all_accounts_ws.set_dataframe(
            accounts, "A1", fit=True, escape_formulae=True, nan=""
        )

    if not mark_scrape_success:
        return

    settings_ws = sheet.worksheet_by_title(title=config.GLOBAL.SETTINGS_SHEET_TITLE)
    today = datetime.now(tz=_PACIFIC_TZ)
    today_string = today.strftime("%d-%B-%Y %H:%M:%S %Z")
    hostname = socket.gethostname()
    scrape_timestamp = datetime.now(timezone.utc).isoformat()
    settings_ws.set_dataframe(
        pd.DataFrame([today_string, hostname]),
        "D2",
    )
    settings_ws.update_values(SCRAPE_LAST_UPDATED_CELL, [[scrape_timestamp]])


def read_last_scrape_at(
    settings_ws: pygsheets.Worksheet,
) -> Optional[datetime]:
    """Read the last machine-readable scrape timestamp from Settings!D5."""
    try:
        raw_value = str(settings_ws.get_value(SCRAPE_LAST_UPDATED_CELL) or "").strip()
    except Exception:
        return None

    if not raw_value:
        return None

    try:
        parsed = datetime.fromisoformat(raw_value)
    except ValueError:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
