import argparse
import logging
from typing import cast

import pygsheets

import auth
import config
import remote
import scraper

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Update Google Sheet categories based on rules in config.yaml."
    )
    parser.add_argument(
        "--dry_run",
        action="store_true",
        help="Do not write changes to Google Sheets.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Dump updated transactions to local CSV.",
    )
    parser.add_argument(
        "--max-drop-rows",
        type=int,
        default=remote.DEFAULT_MAX_DROP_ROWS,
        help="Maximum rows allowed to be dropped before aborting the Sheets write.",
    )
    parser.add_argument(
        "--allow-row-drop",
        action="store_true",
        help="Override the pre-write row-count drop guard.",
    )
    return parser


def _log_category_changes(original_df, transformed) -> None:
    changed_mask = original_df["Category"] != transformed["Category"]
    num_changed = int(changed_mask.sum())
    if num_changed <= 0:
        logger.info("No category changes detected.")
        return
    logger.info("Found %d transactions with category changes.", num_changed)
    diff_df = original_df[changed_mask]
    logger.info("Sample category changes (max 20):")
    for idx, row in diff_df.head(20).iterrows():
        idx_int = cast(int, idx)
        new_cat = transformed.loc[idx_int]["Category"]
        logger.info(
            "  Row %d: %s | %s | '%s' -> '%s'",
            idx_int + 2,
            row["Date"],
            row["Merchant"],
            row["Category"],
            new_cat,
        )


def _run_update(args: argparse.Namespace) -> None:
    logger.info("Loading configurations...")
    sheets_creds = auth.GetGoogleCredentials()

    logger.info("Connecting to Google Sheets...")
    client = pygsheets.authorize(custom_credentials=sheets_creds)
    sheet = auth.open_spreadsheet(client)

    logger.info(
        "Fetching transactions from worksheet '%s'...",
        config.GLOBAL.RAW_TRANSACTIONS_TITLE,
    )
    all_txns_ws = sheet.worksheet_by_title(title=config.GLOBAL.RAW_TRANSACTIONS_TITLE)
    original_df = all_txns_ws.get_as_df(numerize=False)
    original_df = original_df.reindex(columns=config.GLOBAL.COLUMN_NAMES, fill_value="")
    overrides = remote.load_sheet_overrides(sheet)

    logger.info("Applying category rules and normalizations...")
    transformed = remote.ApplyCategoryRules(original_df)
    _log_category_changes(original_df, transformed)

    logger.info(
        "Running standard transaction clean-up "
        "(filtering ignored, accounts mapping normalizations)..."
    )
    cleaned = remote._cleanTxns(transformed)
    if not overrides.empty:
        cleaned = remote.apply_sheet_overrides(cleaned, overrides)

    num_filtered = len(transformed) - len(cleaned)
    if num_filtered > 0:
        logger.info("Filtered out %d ignored/skipped transactions.", num_filtered)
    remote.log_categorization_audit(cleaned, ignored_count=max(0, num_filtered))

    if args.dry_run:
        logger.info("[DRY RUN] Bypassing Google Sheets update.")
        output_file = "transactions_updated.csv"
        cleaned.to_csv(output_file, index=False)
        logger.info("[DRY RUN] Saved updated local copy to %s", output_file)
        return

    logger.info("Uploading updated transactions to Google Sheets...")
    remote.UpdateGoogleSheet(
        sheet=sheet,
        transactions=cleaned,
        accounts=None,
        mark_scrape_success=False,
        previous_transaction_count=len(original_df),
        allow_row_drop=args.allow_row_drop,
        max_drop_rows=args.max_drop_rows,
    )
    logger.info("Google Sheet update complete!")
    if args.debug:
        output_file = "transactions_updated.csv"
        cleaned.to_csv(output_file, index=False)
        logger.info("Saved updated local copy to %s", output_file)


def main(argv=None) -> None:
    """Main function for the updater script."""
    args = _build_parser().parse_args(argv)
    if args.dry_run:
        _run_update(args)
        return
    with scraper.acquire_scrape_lock():
        _run_update(args)


if __name__ == "__main__":
    main()
