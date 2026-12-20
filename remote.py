import auth
import utils
import config
import empower
import pandas as pd
import pygsheets
import logging
import socket
import os

from datetime import datetime, timezone, timedelta
from datetime import date

from typing import (
    Any,
    cast,
    Optional,
)

logger = logging.getLogger(__name__)

SCRAPE_LAST_UPDATED_CELL = "D5"


def _trim(merchant: str) -> str:
    """Removes non-alphanumeric characters from a string and titles it."""
    trimmed = []
    for ch in merchant:
        if ch.isalpha() or ch.isspace():
            trimmed.append(ch)
    return " ".join("".join(trimmed).replace("xx", "").split()).title()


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
            n = len(prefix)
            merchant = merchant[n:]
    if merchant.startswith("amzn mktp "):
        merchant = f"Amazon {merchant[10:]}"
    for suffix in config.GLOBAL.ENDS_WITH_REMOVAL:
        if merchant.endswith(suffix.lower()):
            merchant = merchant[: len(merchant) - len(suffix)]
    for src, dst in config.GLOBAL.MERCHANT_NORMALIZATION_PAIRS:
        merchant = merchant.replace(src.lower(), dst.lower())
    normalized = _exact_merchant_alias(_trim(merchant))
    for simpleName in config.GLOBAL.MERCHANT_NORMALIZATION:
        if simpleName.lower() in normalized.lower():
            return simpleName
    return normalized


def _Normalize(value: str) -> str:
    """Normalizes a string by removing special characters and title-casing it.

    Args:
      value: The string to be normalized.

    Returns:
      The normalized string.
    """
    return " ".join(
        "".join(
            ch for ch in value if ch.isalnum() or ch.isspace() or ch in ("/")
        ).split()
    ).title()


def _NormalizeMerchant(merchant: str) -> str:
    """Normalizes a merchant string by repeatedly applying cleaning rules.

    This function repeatedly applies the `_normalize` function to a merchant
    string until the string is stable (i.e., no more changes are made) or
    a maximum number of iterations is reached. This is to handle cases
    where multiple cleaning rules need to be applied in sequence.

    Args:
      merchant: The merchant string to be normalized.

    Returns:
      The normalized merchant string.
    """
    # Keep normalizing until stable or if we'll end up empty.
    maxGoes = 30
    while maxGoes > 0:
        norm = _normalize(merchant)
        maxGoes = 0 if norm == merchant or len(norm) == 0 else maxGoes - 1
        merchant = norm
        if maxGoes > 0 and maxGoes < 5:
            logger.warning(f"Might enter a cycle with {merchant}")
    return merchant


def _cleanTxns(txns: pd.DataFrame) -> pd.DataFrame:
    """Cleans a DataFrame of transactions.

    This function normalizes data and filters out ignored transactions.

    This function performs the following cleaning steps:
    1.  Normalizes the 'Category', 'Merchant', 'Account', and 'Description'
        columns.
    2.  Filters out transactions based on ignored categories, merchants,
        transaction IDs, and accounts as defined in the global configuration.

    Args:
        txns: The DataFrame of transactions to clean. A copy is made.

    Returns:
        The cleaned DataFrame of transactions.
    """
    cleaned = txns[:]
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
    ignored_merchant_prefix = cleaned["Merchant"].map(
        lambda merchant: any(
            merchant.startswith(_NormalizeMerchant(prefix))
            for prefix in getattr(config.GLOBAL, "IGNORED_MERCHANT_PREFIXES", [])
        )
    )
    ignored_txn_ids = {str(txn_id) for txn_id in config.GLOBAL.IGNORED_TXNS}
    ignored_txn = cleaned["ID"].astype(str).isin(ignored_txn_ids)
    ignored_account = cleaned["Account"].isin(
        [_Normalize(account) for account in config.GLOBAL.SKIPPED_ACCOUNTS]
    )
    cleaned = cleaned[
        ~(
            ignored_category
            | ignored_merchant
            | ignored_merchant_prefix
            | ignored_txn
            | ignored_account
        )
    ]
    return cleaned


def ApplyCategoryRules(txns: pd.DataFrame) -> pd.DataFrame:  # noqa: C901
    """Applies MERCHANT_TO_CATEGORY_MAP and CATEGORY_MAP to transactions.

    Args:
      txns: DataFrame of transactions to transform.

    Returns:
      A DataFrame with updated categories.
    """
    updated = txns.copy()
    if updated.empty:
        return updated

    # 1. Apply Exact Merchant to Category Map
    exact_merchant_to_cat = getattr(config.GLOBAL, "EXACT_MERCHANT_TO_CATEGORY_MAP", {})
    if exact_merchant_to_cat:
        exact_merchant_to_cat_norm = {
            _Normalize(k).lower(): v for k, v in exact_merchant_to_cat.items()
        }

        def map_exact_merchant(row: pd.Series) -> str:
            merchant_norm = _Normalize(str(row["Merchant"])).lower()
            if merchant_norm in exact_merchant_to_cat_norm:
                return exact_merchant_to_cat_norm[merchant_norm]
            return row["Category"]

        updated["Category"] = updated.apply(map_exact_merchant, axis=1)

    # 2. Apply Merchant to Category Map (using keyword matching)
    merchant_to_cat = getattr(config.GLOBAL, "MERCHANT_TO_CATEGORY_MAP", {})
    if merchant_to_cat:
        # Sort keywords descending by length so most specific keywords match first
        sorted_keywords = sorted(
            merchant_to_cat.items(),
            key=lambda item: len(item[0]),
            reverse=True,
        )
        normalized_keywords = [
            (_NormalizeMerchant(keyword).lower(), category)
            for keyword, category in sorted_keywords
        ]
        exact_merchant_names = set()
        if exact_merchant_to_cat:
            exact_merchant_names = {
                _Normalize(k).lower() for k in exact_merchant_to_cat
            }

        def map_merchant(row: pd.Series) -> str:
            exact_merchant_norm = _Normalize(str(row["Merchant"])).lower()
            if exact_merchant_norm in exact_merchant_names:
                return row["Category"]
            merchant_norm = _NormalizeMerchant(str(row["Merchant"])).lower()
            for kw_norm, cat in normalized_keywords:
                if kw_norm in merchant_norm:
                    return cat
            return row["Category"]

        updated["Category"] = updated.apply(map_merchant, axis=1)

    # 3. Apply Category Map (mapping old category names to new ones)
    category_map = getattr(config.GLOBAL, "CATEGORY_MAP", {})
    if category_map:
        category_map_norm = {_Normalize(k).lower(): v for k, v in category_map.items()}

        def map_category(cat: Any) -> str:
            cat_norm = _Normalize(str(cat)).lower()
            if cat_norm in category_map_norm:
                return category_map_norm[cat_norm]
            return str(cat)

        updated["Category"] = updated["Category"].map(map_category)

    # Re-normalize Category column to match format expectations
    updated["Category"] = updated["Category"].map(_Normalize)
    return updated


def Authenticate(
    creds: auth.Credentials, options: utils.ScraperOptions
) -> empower.PersonalCapital:
    """Logs into Personal Capital and retrieves an active API connection.

    Args:
      creds: The credentials for the account to log into.
      options: Options for how to connect.

    Returns:
      The PersonalCapital connection object.
    """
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
    """Retrieves the latest account information from Personal Capital.

    This function fetches the account data, determines the account type based on a
    pre-defined mapping, and returns a cleaned DataFrame of the accounts.

    Args:
      conn: The active PersonalCapital connection object.

    Returns:
      A DataFrame containing the cleaned account information.
    """

    def getAccountType(originalType: str) -> str:
        # Process in sorted order from longest to shortest
        # (more specific ones match first)
        for substring, accountType in sorted(
            config.GLOBAL.ACCOUNT_NAME_TO_TYPE_MAP,
            key=lambda x: len(x[0]),
            reverse=True,
        ):
            if substring.lower() in originalType.lower():
                return accountType
        logger.warning("No account type for account with type: %s" % originalType)
        return "Unknown - %s" % (originalType)

    accounts = conn.get_account_data()["accounts"]
    return pd.DataFrame(
        [
            {
                "Name": account["name"],
                "Type": getAccountType(account["name"]),
                "Balance": account["balance"],
                "inferredType": account["accountType"],
            }
            for account in accounts
            if not account["closedDate"] and account.get("name") is not None
        ]
    )


def _get_old_transactions(
    sheet: pygsheets.Spreadsheet,
) -> tuple[pd.DataFrame, Optional[date]]:
    """Fetches old transactions from the Google Sheet and determines the cutoff date."""
    all_txns_ws: pygsheets.Worksheet = sheet.worksheet_by_title(
        title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
    )
    old_txns: pd.DataFrame = all_txns_ws.get_as_df(numerize=False)
    old_txns = old_txns[config.GLOBAL.COLUMN_NAMES]
    cutoff: Optional[date] = (
        max(
            datetime.strptime(
                old_txns.Date[
                    max(0, old_txns.Date.size - config.GLOBAL.NUM_TXN_FOR_CUTOFF)
                ],
                "%Y-%m-%d",
            ).date(),
            datetime.strptime(config.GLOBAL.PC_MIGRATION_DATE, "%Y-%m-%d").date(),
        )
        if config.GLOBAL.NUM_TXN_FOR_CUTOFF > 0
        else None
    )
    return old_txns, cutoff


def _get_new_transactions(
    conn: empower.PersonalCapital, cutoff: Optional[date]
) -> pd.DataFrame:
    """Fetches new transactions from Personal Capital."""
    resp = conn.get_transaction_data(start_date=cutoff)
    txns = pd.json_normalize(cast(list[dict[str, Any]], resp["transactions"]))
    if cutoff:
        txns = txns[txns.transactionDate >= cutoff.strftime("%Y-%m-%d")]
    return txns


def _select_spending_transactions(txns: pd.DataFrame) -> pd.DataFrame:
    """Select normal spending plus narrowly identified misclassified purchases.

    Empower can label a posted debit purchase as ``Uncategorized`` / ``Unknown``
    without setting either spending flag.  The fallback is deliberately limited
    to configured card accounts and excludes pending activity and credits.
    """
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
    return txns[
        (normal_spending | misclassified_card_purchase) & txns.investmentType.isna()
    ].copy()


def RetrieveTransactions(
    conn: empower.PersonalCapital, sheet: pygsheets.Spreadsheet
) -> pd.DataFrame:
    """Retrieves all transactions, cleans them, and merges them with old transactions.

    This function orchestrates the process of fetching old transactions from the
    Google Sheet, fetching new transactions from Personal Capital, cleaning the
    new transactions, and then merging the two sets of transactions into a
    single, deduplicated DataFrame.

    Args:
      conn: The active PersonalCapital connection object.
      sheet: The Google Sheet object from which to fetch old transactions.

    Returns:
      A DataFrame of all transactions, cleaned and deduplicated.
    """
    old_txns, cutoff = _get_old_transactions(sheet)
    new_txns = _get_new_transactions(conn, cutoff)

    spend_txns = _select_spending_transactions(new_txns)
    spend_txns["amount"] = spend_txns["amount"] * spend_txns["isCredit"].map(
        lambda isCredit: 1 if isCredit else -1
    )

    spend_txns = spend_txns[config.GLOBAL.COLUMNS]
    spend_txns.columns = pd.Index(config.GLOBAL.COLUMN_NAMES)
    spend_txns = spend_txns.sort_values("Date", ascending=True)
    spend_txns["Merchant"] = spend_txns["Merchant"].fillna(spend_txns["Description"])

    if cutoff:
        old_txns = old_txns[old_txns.Date < cutoff.strftime("%Y-%m-%d")]

    if config.GLOBAL.CLEAN_UP_OLD_TXNS:
        combined = pd.concat([old_txns, spend_txns])
        combined = ApplyCategoryRules(combined)
        combined = _cleanTxns(combined)
    else:
        spend_txns = ApplyCategoryRules(spend_txns)
        spend_txns = _cleanTxns(spend_txns)
        combined = pd.concat([old_txns, spend_txns])

    deduped_txns = combined.drop_duplicates(
        subset=config.GLOBAL.IDENTIFIER_COLUMNS, ignore_index=True
    )
    return deduped_txns


def UpdateGoogleSheet(
    sheet: pygsheets.Spreadsheet,
    transactions: Optional[pd.DataFrame],
    accounts: Optional[pd.DataFrame],
    *,
    mark_scrape_success: bool = True,
) -> None:
    """Updates the Google Sheet with the latest transaction and account data.

    This function updates the "Raw - All Transactions" and "Raw - All Accounts"
    sheets with the provided DataFrames. It also updates a "Settings" sheet
    with the current timestamp and hostname.

    Args:
      sheet: The Google Sheet object to update.
      transactions: The DataFrame of transactions to upload.
      accounts: The DataFrame of accounts to upload.
      mark_scrape_success: Whether this update represents a complete scrape.
        Partial and accounts-only Plaid updates preserve the freshness marker.
    """
    if transactions is not None:
        all_transactions_ws = sheet.worksheet_by_title(
            title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
        )
        all_transactions_ws.set_dataframe(transactions, "A1", fit=True)

    if accounts is not None:
        all_accounts_ws = sheet.worksheet_by_title(
            title=config.GLOBAL.RAW_ACCOUNTS_TITLE
        )
        all_accounts_ws.set_dataframe(accounts, "A1", fit=True)

    if not mark_scrape_success:
        return

    settings_ws = sheet.worksheet_by_title(title=config.GLOBAL.SETTINGS_SHEET_TITLE)
    # Update with current time.
    today = datetime.now(tz=timezone(-timedelta(hours=8)))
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
