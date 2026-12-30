import argparse
from dataclasses import dataclass


def ConstructArgumentParser() -> argparse.ArgumentParser:
    """Constructs the argument parser for the scraper CLI."""
    parser = argparse.ArgumentParser(
        description="Scrape transaction and account data and sync to Google Sheets."
    )
    parser.add_argument("--dry_run", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--types",
        type=str,
        help='One of "all", "transactions", or "accounts" to specify what to scrape',
        default="all",
    )
    return parser


class ScraperError(Exception):
    """Error raised by the scraper when an exception is encountered."""

    pass


@dataclass
class ScraperOptions:
    """Options controlling a scraper run.

    Properties:
      dry_run: When true, run reads without writing data to Google Sheets.
      scrape_transactions: When true, sync transaction data.
      scrape_accounts: When true, sync account balances.
      debug: When true, dump local CSV debug copies.
    """

    dry_run: bool = False
    scrape_transactions: bool = True
    scrape_accounts: bool = True
    debug: bool = False

    @classmethod
    def fromArgsAndEnv(cls, args: argparse.Namespace) -> "ScraperOptions":
        """Initializes an options object from parsed CLI arguments."""
        types = args.types
        if types.lower() not in ["all", "accounts", "transactions"]:
            raise ScraperError("Type %s is not valid." % (types))

        return cls(
            dry_run=args.dry_run,
            debug=args.debug,
            scrape_transactions=(
                types.lower() == "all" or types.lower() == "transactions"
            ),
            scrape_accounts=types.lower() == "all" or types.lower() == "accounts",
        )
