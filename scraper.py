import argparse
import fcntl
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import pandas as pd
import pygsheets

import auth
import config
import empower
import plaid_source
import remote
import utils

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

DEFAULT_SCRAPE_LOCK_FILE = Path(os.getenv("SCRAPE_LOCK_FILE", "/tmp/scraper.lock"))
DURABLE_STATUS_MAX_ATTEMPTS = 3
DURABLE_STATUS_RETRY_DELAYS = (1, 2)

_ERROR_CODE_PRIORITY: dict[str, int] = {
    "reauthentication_required": 3,
    "account_access_required": 2,
    "partial_sync_failed": 1,
    "sync_failed": 0,
}
_HELD_LOCKS = threading.local()


def _held_lock_set() -> set[Path]:
    held = getattr(_HELD_LOCKS, "paths", None)
    if held is None:
        held = set()
        _HELD_LOCKS.paths = held
    return held


@contextmanager
def _scrape_stage(stage: str, *, item_id: str = ""):
    """Add context to unexpected failures without logging successful stages."""
    try:
        yield
    except Exception:
        logger.exception("Scrape stage failed stage=%s item_id=%r", stage, item_id)
        raise


def _log_item_failure(
    item_id: str, operation: str, error: plaid_source.PlaidError
) -> None:
    logger.warning(
        "Plaid item failed item_id=%r operation=%s error_code=%s request_id=%r",
        item_id,
        operation,
        error.code,
        error.request_id,
    )


def _select_higher_priority_error(
    current: Optional[plaid_source.PlaidError],
    incoming: plaid_source.PlaidError,
) -> plaid_source.PlaidError:
    if current is None:
        return incoming
    if _ERROR_CODE_PRIORITY.get(incoming.code, 0) > _ERROR_CODE_PRIORITY.get(
        current.code, 0
    ):
        return incoming
    return current


def _error_code_for_exception(exc: Exception) -> str:
    if isinstance(exc, plaid_source.PlaidError):
        return exc.code
    if isinstance(exc, empower.PersonalCapitalCloudflareChallengeException):
        return "empower_cloudflare_challenge"
    return "sync_failed"


@contextmanager
def acquire_scrape_lock(lock_path: Path = DEFAULT_SCRAPE_LOCK_FILE):
    """Acquire a non-blocking cross-process lock (re-entrant within one thread)."""
    resolved = lock_path.resolve()
    held = _held_lock_set()
    if resolved in held:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise utils.ScraperError("scrape already running") from exc
        held.add(resolved)
        try:
            yield
        finally:
            held.discard(resolved)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def scrape_lock_available(lock_path: Path = DEFAULT_SCRAPE_LOCK_FILE) -> bool:
    """Return whether the scraper lock can be acquired right now."""
    try:
        with acquire_scrape_lock(lock_path):
            return True
    except utils.ScraperError:
        return False


def _open_sheet(sheets_credentials: object) -> pygsheets.Spreadsheet:
    client = pygsheets.authorize(custom_credentials=sheets_credentials)
    return auth.open_spreadsheet(client)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _claim_durable_scrape_job() -> Optional[str]:
    """Mark a queued manual job running on the one-shot scraper Machine."""
    try:
        sheet = _open_sheet(auth.GetGoogleCredentials())
        store = plaid_source.SheetStateStore(sheet)
        state = store.load()
        job = state.get("scrape_job")
        if not isinstance(job, dict) or job.get("state") != "queued":
            return None
        job["state"] = "running"
        job["started_at"] = _utc_now()
        job["error"] = ""
        job["error_code"] = ""
        state["scrape_job"] = job
        store.save(state)
        return str(job.get("job_id", "")) or None
    except Exception:
        logger.exception("Could not claim the durable manual scrape job")
        return None


def _finish_durable_scrape_job(
    job_id: Optional[str], *, error: Optional[Exception] = None
) -> None:
    """Persist the terminal worker result so web restarts do not lose status."""
    if not job_id:
        return
    for attempt in range(DURABLE_STATUS_MAX_ATTEMPTS):
        try:
            sheet = _open_sheet(auth.GetGoogleCredentials())
            store = plaid_source.SheetStateStore(sheet)
            state = store.load()
            job = state.get("scrape_job")
            if not isinstance(job, dict) or str(job.get("job_id", "")) != job_id:
                return
            job["finished_at"] = _utc_now()
            if error is None:
                job["state"] = "succeeded"
                job["last_successful_at"] = job["finished_at"]
                job["error"] = ""
                job["error_code"] = ""
            else:
                job["state"] = "failed"
                job["error"] = str(error)
                job["error_code"] = _error_code_for_exception(error)
            state["scrape_job"] = job
            store.save(state)
            return
        except Exception:
            if attempt == DURABLE_STATUS_MAX_ATTEMPTS - 1:
                raise
            delay = DURABLE_STATUS_RETRY_DELAYS[attempt]
            logger.warning(
                "Could not persist durable manual scrape result job_id=%s "
                "(attempt %d/%d); retrying in %s seconds",
                job_id,
                attempt + 1,
                DURABLE_STATUS_MAX_ATTEMPTS,
                delay,
                exc_info=True,
            )
            time.sleep(delay)


def _sync_item_transactions(
    client: plaid_source.PlaidClient,
    item_id: str,
    item: dict[str, Any],
    all_added: list[pd.DataFrame],
    modified_ids: set[str],
    removed_ids: set[str],
) -> tuple[Optional[plaid_source.PlaidError], dict[str, Any]]:
    """Synchronize one item and return delta fields for state merging."""
    start = time.monotonic()
    prior_cursor = str(item.get("cursor", ""))
    try:
        added, modified, removed, cursor = client.sync(
            str(item["access_token"]), prior_cursor
        )
        added_frame = plaid_source.transaction_frame(added, item)
        modified_frame = plaid_source.transaction_frame(modified, item)
        all_added.extend([added_frame, modified_frame])

        item_modified_ids = {
            "plaid:" + str(transaction.get("transaction_id", ""))
            for transaction in modified
        }
        item_removed_ids = {
            "plaid:" + str(transaction.get("transaction_id", ""))
            for transaction in removed
        }
        superseded_pending = plaid_source.extract_superseded_pending_ids(
            added + modified
        )
        item_removed_ids |= superseded_pending
        modified_ids.update(item_modified_ids)
        removed_ids.update(item_removed_ids)

        tracked_additions = list(added_frame["ID"].astype(str)) + list(
            modified_frame["ID"].astype(str)
        )
        bounded_ids = plaid_source.bound_imported_transaction_ids(
            item.get("imported_transaction_ids", []),
            tracked_additions,
            item_removed_ids,
        )
        item["imported_transaction_ids"] = bounded_ids
        item["cursor"] = cursor
        duration_ms = int((time.monotonic() - start) * 1000)
        if added or modified or removed:
            logger.info(
                "Plaid item synced item_id=%r added=%d modified=%d removed=%d "
                "duration_ms=%d cursor_changed=%s",
                item_id,
                len(added),
                len(modified),
                len(removed),
                duration_ms,
                cursor != prior_cursor,
            )
        return None, {
            "cursor": cursor,
            "imported_transaction_ids": bounded_ids,
            "raw_count": len(added) + len(modified),
            "kept_count": len(added_frame) + len(modified_frame),
        }
    except plaid_source.PlaidError as exc:
        return exc, {}


def _collect_item_accounts(
    client: plaid_source.PlaidClient,
    item: dict[str, Any],
    accounts: list[dict[str, object]],
) -> Optional[plaid_source.PlaidError]:
    """Collect one item's account snapshot without affecting its cursor."""
    try:
        for account in client.accounts(str(item["access_token"])):
            if (
                item.get("selected_account_ids")
                and account.get("account_id") not in item["selected_account_ids"]
            ):
                continue
            accounts.append(
                {
                    "Name": plaid_source._account_name(account, item),
                    "Type": account.get("type", "Unknown"),
                    "Balance": account.get("balances", {}).get("current"),
                    "inferredType": account.get("subtype", ""),
                }
            )
        return None
    except plaid_source.PlaidError as exc:
        return exc


def _persist_plaid_item_updates(
    store: Any, item_updates: dict[str, dict[str, Any]]
) -> None:
    """Reload latest Plaid state and merge only sync-owned item fields."""

    def _merge(latest_state: dict[str, Any]) -> None:
        latest_items = latest_state.get("items", {})
        if not isinstance(latest_items, dict):
            return
        for item_id, updates in item_updates.items():
            target = latest_items.get(item_id)
            if not isinstance(target, dict):
                continue
            for field in (
                "cursor",
                "imported_transaction_ids",
                "last_sync_at",
                "last_attempt_at",
                "last_success_at",
                "last_error",
            ):
                if field in updates:
                    target[field] = updates[field]
            latest_items[item_id] = target

    if hasattr(store, "update"):
        store.update(_merge)
    else:
        latest_state = store.load()
        _merge(latest_state)
        store.save(latest_state)


def _compute_append_only_rows(
    existing: pd.DataFrame,
    merged: pd.DataFrame,
    *,
    modified_ids: set[str],
    removed_ids: set[str],
    overrides_applied: bool,
) -> Optional[pd.DataFrame]:
    """Return rows safe for append-only Sheets write, else None for full rewrite."""
    if modified_ids or removed_ids or overrides_applied:
        return None
    if existing.empty or len(merged) <= len(existing):
        return None
    existing_ids = set(existing["ID"].astype(str))
    added_mask = ~merged["ID"].astype(str).isin(existing_ids)
    new_rows = merged.loc[added_mask]
    if len(existing) + len(new_rows) != len(merged):
        return None
    max_existing_date = str(existing["Date"].astype(str).max())
    min_new_date = str(new_rows["Date"].astype(str).min())
    if min_new_date < max_existing_date:
        return None
    return new_rows


def _transactions_differ(existing: pd.DataFrame, merged: pd.DataFrame) -> bool:
    if len(existing) != len(merged):
        return True
    if existing.empty:
        return False
    left = existing.reset_index(drop=True).astype(str)
    right = merged.reset_index(drop=True).astype(str)
    return not left.equals(right)


def _raise_plaid_item_errors(
    errors: list[plaid_source.PlaidError],
    has_successful_work: bool,
    *,
    active_items: int,
    transactions_written: bool,
    accounts_written: bool,
    dry_run: bool,
) -> None:
    """Surface incomplete synchronization after successful data is committed."""
    if not errors:
        return
    logger.warning(
        "Plaid scrape incomplete active_items=%d failed_operations=%d "
        "transactions_written=%s accounts_written=%s dry_run=%s",
        active_items,
        len(errors),
        transactions_written,
        accounts_written,
        dry_run,
    )
    if not has_successful_work:
        raise errors[0]
    failed_codes = ", ".join(sorted({error.code for error in errors}))
    raise plaid_source.PlaidError(
        "partial_sync_failed",
        f"One or more Plaid items could not be synchronized: {failed_codes}",
    )


def _sync_active_items(
    client: plaid_source.PlaidClient,
    active: list[tuple[str, dict[str, Any]]],
    options: utils.ScraperOptions,
) -> dict[str, Any]:
    all_added: list[pd.DataFrame] = []
    modified_ids: set[str] = set()
    removed_ids: set[str] = set()
    accounts: list[dict[str, object]] = []
    item_errors: list[plaid_source.PlaidError] = []
    item_updates: dict[str, dict[str, Any]] = {}
    successful_transactions = False
    successful_accounts = False
    accounts_complete = options.scrape_accounts
    raw_txn_total = 0
    kept_txn_total = 0

    for item_id, item in active:
        item_error: Optional[plaid_source.PlaidError] = None
        delta: dict[str, Any] = {}
        if options.scrape_transactions:
            with _scrape_stage("transactions_sync", item_id=item_id):
                txn_error, txn_delta = _sync_item_transactions(
                    client, item_id, item, all_added, modified_ids, removed_ids
                )
            if txn_error is None:
                successful_transactions = True
                delta.update(txn_delta)
                raw_txn_total += int(txn_delta.get("raw_count", 0))
                kept_txn_total += int(txn_delta.get("kept_count", 0))
            else:
                _log_item_failure(item_id, "transactions_sync", txn_error)
                item_error = _select_higher_priority_error(item_error, txn_error)
                item_errors.append(txn_error)
        if options.scrape_accounts:
            with _scrape_stage("accounts", item_id=item_id):
                account_error = _collect_item_accounts(client, item, accounts)
            if account_error is None:
                successful_accounts = True
            else:
                _log_item_failure(item_id, "accounts", account_error)
                item_error = _select_higher_priority_error(item_error, account_error)
                item_errors.append(account_error)
                accounts_complete = False
        now_iso = _utc_now()
        delta["last_sync_at"] = now_iso
        delta["last_attempt_at"] = now_iso
        delta["last_error"] = item_error.code if item_error else ""
        if item_error is None:
            delta["last_success_at"] = now_iso
        item.update(
            {k: v for k, v in delta.items() if k not in ("raw_count", "kept_count")}
        )
        item_updates[item_id] = delta

    return {
        "all_added": all_added,
        "modified_ids": modified_ids,
        "removed_ids": removed_ids,
        "accounts": accounts,
        "item_errors": item_errors,
        "item_updates": item_updates,
        "successful_transactions": successful_transactions,
        "successful_accounts": successful_accounts,
        "accounts_complete": accounts_complete,
        "ignored_count": max(0, raw_txn_total - kept_txn_total),
    }


def scrape_plaid_and_push(options: utils.ScraperOptions) -> None:
    """Run the configured Plaid cursor sync without requiring Empower secrets."""
    with acquire_scrape_lock():
        with _scrape_stage("load_plaid_state"):
            sheet = _open_sheet(auth.GetGoogleCredentials())
            store = plaid_source.SheetStateStore(sheet)
            state = store.load()
        items = state.get("items", {})
        active = [
            (item_id, item)
            for item_id, item in items.items()
            if item.get("status") == "active"
        ]
        if not active:
            raise plaid_source.PlaidError(
                "no_connected_items", "No approved Plaid accounts are connected"
            )
        client = plaid_source.PlaidClient()
        existing = pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES)
        overrides = pd.DataFrame(columns=["ID", "Merchant", "Category", "Ignored"])
        if options.scrape_transactions:
            with _scrape_stage("read_transactions"):
                tx_ws = sheet.worksheet_by_title(
                    title=config.GLOBAL.RAW_TRANSACTIONS_TITLE
                )
                existing = tx_ws.get_as_df(numerize=False)
                existing = existing.reindex(
                    columns=config.GLOBAL.COLUMN_NAMES, fill_value=""
                )
                overrides = remote.load_sheet_overrides(sheet)

        sync_result = _sync_active_items(client, active, options)
        all_added = sync_result["all_added"]
        modified_ids = sync_result["modified_ids"]
        removed_ids = sync_result["removed_ids"]
        accounts = sync_result["accounts"]
        item_errors = sync_result["item_errors"]
        item_updates = sync_result["item_updates"]
        successful_transactions = sync_result["successful_transactions"]
        successful_accounts = sync_result["successful_accounts"]
        accounts_complete = sync_result["accounts_complete"]

        non_empty_additions = [frame for frame in all_added if not frame.empty]
        additions = (
            pd.concat(non_empty_additions, ignore_index=True)
            if non_empty_additions
            else pd.DataFrame(columns=config.GLOBAL.COLUMN_NAMES)
        )
        merged = plaid_source.merge_transactions(
            existing, additions, modified_ids, removed_ids
        )
        overrides_applied = not overrides.empty
        if overrides_applied:
            merged = remote.apply_sheet_overrides(merged, overrides)

        if not additions.empty or sync_result["ignored_count"] > 0:
            remote.log_categorization_audit(
                additions, ignored_count=sync_result["ignored_count"]
            )

        transactions_changed = successful_transactions and _transactions_differ(
            existing, merged
        )
        has_successful_work = successful_transactions or successful_accounts
        should_mark_success = options.scrape_transactions and not item_errors
        write_accounts = options.scrape_accounts and accounts_complete
        has_sheet_work = transactions_changed or write_accounts or should_mark_success

        if not options.dry_run and has_sheet_work:
            append_rows = (
                _compute_append_only_rows(
                    existing,
                    merged,
                    modified_ids=modified_ids,
                    removed_ids=removed_ids,
                    overrides_applied=overrides_applied,
                )
                if transactions_changed
                else None
            )
            accounts_df = (
                pd.DataFrame(accounts, columns=remote.ACCOUNTS_COLUMNS)
                if write_accounts
                else None
            )
            with _scrape_stage("write_sheet_data"):
                remote.UpdateGoogleSheet(
                    sheet,
                    merged if transactions_changed else None,
                    accounts_df,
                    mark_scrape_success=should_mark_success,
                    previous_transaction_count=(
                        len(existing) if transactions_changed else None
                    ),
                    append_only_rows=append_rows,
                )
            with _scrape_stage("save_plaid_state_after_data_write"):
                _persist_plaid_item_updates(store, item_updates)
        elif not options.dry_run and (item_errors or has_successful_work):
            with _scrape_stage("save_plaid_error_state"):
                _persist_plaid_item_updates(store, item_updates)

        _raise_plaid_item_errors(
            item_errors,
            has_successful_work,
            active_items=len(active),
            transactions_written=not options.dry_run and transactions_changed,
            accounts_written=not options.dry_run
            and successful_accounts
            and accounts_complete,
            dry_run=options.dry_run,
        )


def scrape_and_push(
    options: utils.ScraperOptions, creds: Optional[auth.Credentials] = None
) -> Optional[empower.PersonalCapital]:
    """Scrapes Personal Capital (or Plaid when configured) and pushes results."""
    if plaid_source.is_configured():
        scrape_plaid_and_push(options)
        return None

    if creds is None:
        creds = auth.GetCredentials()
    with acquire_scrape_lock():
        logger.info("Logging in...")
        connection: empower.PersonalCapital = remote.Authenticate(creds, options)
        logger.info("Connecting to sheets.")
        client = pygsheets.authorize(custom_credentials=creds.sheets)
        sheet = auth.open_spreadsheet(client)

        def messageWrapper(msg: str, f: Callable[[], pd.DataFrame]) -> pd.DataFrame:
            logger.info(msg)
            sys.stdout.flush()
            return f()

        latestAccounts: Optional[pd.DataFrame] = (
            messageWrapper(
                "Retrieving accounts...", lambda: remote.RetrieveAccounts(connection)
            )
            if options.scrape_accounts
            else None
        )
        latestTransactions: Optional[pd.DataFrame] = (
            messageWrapper(
                "Retrieving transactions...",
                lambda: remote.RetrieveTransactions(connection, sheet),
            )
            if options.scrape_transactions
            else None
        )
        if latestTransactions is not None:
            overrides = remote.load_sheet_overrides(sheet)
            if not overrides.empty:
                latestTransactions = remote.apply_sheet_overrides(
                    latestTransactions, overrides
                )

        logger.info(
            "Retrieval complete.%s",
            "" if options.dry_run else " Uploading to sheets...",
        )
        if not options.dry_run:
            remote.UpdateGoogleSheet(
                sheet=sheet, transactions=latestTransactions, accounts=latestAccounts
            )
            logger.info("Sheets update complete!")
        if latestAccounts is not None and options.debug:
            latestAccounts.to_csv("accounts.csv")
        if latestTransactions is not None and options.debug:
            latestTransactions.to_csv("transactions.csv")

        return connection


def _run_with_durable_job(
    options: utils.ScraperOptions, creds: Optional[auth.Credentials]
) -> None:
    durable_job_id = None if options.dry_run else _claim_durable_scrape_job()
    try:
        _ = scrape_and_push(options, creds)
    except Exception as exc:
        logger.error(
            "Scrape failed job_id=%s source=%s transactions=%s accounts=%s "
            "dry_run=%s error_code=%s",
            durable_job_id or "scheduled-or-cli",
            "plaid" if plaid_source.is_configured() else "empower",
            options.scrape_transactions,
            options.scrape_accounts,
            options.dry_run,
            _error_code_for_exception(exc),
            exc_info=not isinstance(exc, plaid_source.PlaidError),
        )
        if durable_job_id:
            try:
                _finish_durable_scrape_job(durable_job_id, error=exc)
            except Exception:
                logger.exception(
                    "Could not persist durable failure status after scrape error "
                    "job_id=%s",
                    durable_job_id,
                )
        raise

    if not options.dry_run and not durable_job_id:
        durable_job_id = _claim_durable_scrape_job()
    if durable_job_id:
        with _scrape_stage("persist_success_status"):
            _finish_durable_scrape_job(durable_job_id)


def main(argv=None) -> None:
    """Main function for the script."""
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args: argparse.Namespace = parser.parse_args(argv)
    options = utils.ScraperOptions.fromArgsAndEnv(args)
    creds: Optional[auth.Credentials] = (
        None if plaid_source.is_configured() else auth.GetCredentials()
    )

    if options.dry_run:
        _run_with_durable_job(options, creds)
        return

    with acquire_scrape_lock():
        _run_with_durable_job(options, creds)


if __name__ == "__main__":
    main()
