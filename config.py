from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import yaml

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"

_REQUIRED_SCHEMA: Dict[str, type] = {
    "COLUMNS": list,
    "COLUMN_NAMES": list,
    "IDENTIFIER_COLUMNS": list,
    "RAW_TRANSACTIONS_TITLE": str,
    "RAW_ACCOUNTS_TITLE": str,
    "SETTINGS_SHEET_TITLE": str,
    "WORKSHEET_TITLE": str,
    "CLEAN_UP_OLD_TXNS": bool,
    "NUM_TXN_FOR_CUTOFF": int,
    "PC_MIGRATION_DATE": str,
    "SKIPPED_ACCOUNTS": list,
    "IGNORED_MERCHANTS": list,
    "IGNORED_CATEGORIES": list,
    "IGNORED_TXNS": list,
    "MERCHANT_NORMALIZATION": list,
    "ACCOUNT_NAME_TO_TYPE_MAP": list,
    "MERCHANT_NORMALIZATION_PAIRS": list,
    "STARTS_WITH_REMOVAL": list,
    "ENDS_WITH_REMOVAL": list,
}

_OPTIONAL_SCHEMA: Dict[str, type] = {
    "OVERRIDES_SHEET_TITLE": str,
    "MISCLASSIFIED_CARD_PURCHASE_ACCOUNTS": list,
    "HISTORICAL_ACCOUNT_ALIASES": dict,
    "PLAID_TOYOTA_DEBIT_SIGN_CORRECTIONS": dict,
    "IGNORED_MERCHANT_PREFIXES": list,
    "EXACT_MERCHANT_NORMALIZATION_MAP": dict,
    "CATEGORY_MAP": dict,
    "EXACT_MERCHANT_TO_CATEGORY_MAP": dict,
    "MERCHANT_TO_CATEGORY_MAP": dict,
}


def _validate_config(config_data: Any) -> Dict[str, Any]:
    """Validate required keys and basic value types in config.yaml."""
    if not isinstance(config_data, dict):
        raise ValueError("config.yaml must contain a top-level mapping")
    for key, expected_type in _REQUIRED_SCHEMA.items():
        if key not in config_data:
            raise ValueError(f"Missing required config key: {key}")
        value = config_data[key]
        if expected_type is int and isinstance(value, bool):
            raise ValueError(f"Config key {key} must be int, not bool")
        if not isinstance(value, expected_type):
            raise ValueError(
                f"Config key {key} must be {expected_type.__name__}, "
                f"got {type(value).__name__}"
            )
    for key, expected_type in _OPTIONAL_SCHEMA.items():
        if key in config_data and not isinstance(config_data[key], expected_type):
            raise ValueError(
                f"Config key {key} must be {expected_type.__name__}, "
                f"got {type(config_data[key]).__name__}"
            )
    return config_data


class Config:
    """A class capturing configurable settings for the scraper."""

    COLUMNS: List[str]
    COLUMN_NAMES: List[str]
    IDENTIFIER_COLUMNS: List[str]
    RAW_TRANSACTIONS_TITLE: str
    RAW_ACCOUNTS_TITLE: str
    SETTINGS_SHEET_TITLE: str
    OVERRIDES_SHEET_TITLE: str = "Overrides"
    WORKSHEET_TITLE: str
    CLEAN_UP_OLD_TXNS: bool
    MISCLASSIFIED_CARD_PURCHASE_ACCOUNTS: List[str]
    SKIPPED_ACCOUNTS: List[str]
    HISTORICAL_ACCOUNT_ALIASES: Dict[str, str]
    PLAID_TOYOTA_DEBIT_SIGN_CORRECTIONS: Dict[str, float]
    IGNORED_MERCHANTS: List[str]
    IGNORED_MERCHANT_PREFIXES: List[str]
    IGNORED_CATEGORIES: List[str]
    NUM_TXN_FOR_CUTOFF: int
    PC_MIGRATION_DATE: str
    IGNORED_TXNS: List[str | int]
    MERCHANT_NORMALIZATION: List[str]
    EXACT_MERCHANT_NORMALIZATION_MAP: Dict[str, str]
    ACCOUNT_NAME_TO_TYPE_MAP: List[Tuple[str, str]]
    MERCHANT_NORMALIZATION_PAIRS: List[Tuple[str, str]]
    STARTS_WITH_REMOVAL: List[str]
    ENDS_WITH_REMOVAL: List[str]
    CATEGORY_MAP: Dict[str, str]
    EXACT_MERCHANT_TO_CATEGORY_MAP: Dict[str, str]
    MERCHANT_TO_CATEGORY_MAP: Dict[str, str]

    def __init__(self: "Config", config_path: Optional[Path] = None) -> None:
        resolved_path = config_path or DEFAULT_CONFIG_PATH
        with open(resolved_path, "r", encoding="utf-8") as f:
            raw_data = yaml.safe_load(f)
        config_data = _validate_config(raw_data)
        for key, value in config_data.items():
            setattr(self, key, value)


# Global config.
GLOBAL: Config = Config()
