"""Plaid Transactions Sync source and encrypted Google Sheet state.

The spreadsheet is deliberately the durable store: both Fly process groups can
read it, while the value kept there is an authenticated encrypted blob.  The
only key material lives in ``PLAID_STATE_KEY``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Hashable, Iterable, Mapping, Optional, TypeVar

import pandas as pd
import pygsheets
import requests
from cryptography.fernet import Fernet, InvalidToken

import config
import remote
import utils

STATE_SHEET_TITLE = "Plaid State"
STATE_CELL = "A2"
STATE_MAX_CHUNK_SIZE = 45_000
STATE_MAX_CHUNKS = 200
STATE_WORKSHEET_ROWS = STATE_MAX_CHUNKS + 5
MAX_ITEMS = 10
RESERVED_ITEMS = 1
MAX_IMPORTED_TRANSACTION_IDS = 5_000
MAX_POST_ATTEMPTS = 3
POST_RETRY_DELAYS = (0.5, 1.0)
MAX_SYNC_RESTARTS = 3
MAX_SYNC_PAGES = 100
MAX_TRANSACTIONS_PAGES = 100
_COMPRESSED_STATE_PREFIX = b"\x01"
_RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}
_RETRYABLE_PLAID_CODES = {"RATE_LIMIT_EXCEEDED", "PRODUCT_NOT_READY"}
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "y"}

PLAID_DETAILED_CATEGORY_MAP: dict[str, str] = {
    "FOOD_AND_DRINK_GROCERIES": "Groceries",
    "FOOD_AND_DRINK_COFFEE": "Food/Dining Coffee/Cafes",
    "RENT_AND_UTILITIES_RENT": "Rent",
}

T = TypeVar("T")
logger = logging.getLogger(__name__)


class PlaidError(utils.ScraperError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        request_id: str = "",
        plaid_error_code: str = "",
    ):
        super().__init__(message)
        self.code = code
        self.request_id = request_id
        self.plaid_error_code = plaid_error_code


def _safe_error_message(message: object, payload: dict[str, Any]) -> str:
    """Keep useful Plaid diagnostics without echoing request credentials."""
    value = str(message)
    for field in ("client_id", "secret", "access_token", "public_token", "cursor"):
        secret = payload.get(field)
        if isinstance(secret, str) and secret:
            value = value.replace(secret, "[redacted]")
    return value[:500]


def is_configured() -> bool:
    return bool(os.getenv("PLAID_CLIENT_ID") and os.getenv("PLAID_SECRET"))


def _exclude_pending_enabled() -> bool:
    return os.getenv("PLAID_EXCLUDE_PENDING", "").strip().lower() in _TRUTHY_ENV_VALUES


def _max_tracked_txn_ids() -> int:
    raw = os.getenv("PLAID_MAX_TRACKED_TXN_IDS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return MAX_IMPORTED_TRANSACTION_IDS


def bound_imported_transaction_ids(
    prior_ids: Iterable[Any],
    added_ids: Iterable[str],
    removed_ids: Iterable[str],
    *,
    limit: Optional[int] = None,
) -> list[str]:
    """Maintain a bounded list of tracked Plaid transaction IDs per item."""
    cap = limit if limit is not None else _max_tracked_txn_ids()
    removed = {str(txn_id) for txn_id in removed_ids}
    ordered: list[str] = []
    seen: set[str] = set()
    for txn_id in prior_ids:
        val = str(txn_id)
        if val and val not in removed and val not in seen:
            ordered.append(val)
            seen.add(val)
    for txn_id in added_ids:
        val = str(txn_id)
        if val and val not in removed:
            if val in seen:
                ordered.remove(val)
            ordered.append(val)
            seen.add(val)
    if len(ordered) <= cap:
        return sorted(ordered)
    return ordered[-cap:]


def _fernet() -> Fernet:
    key = os.getenv("PLAID_STATE_KEY", "")
    if not key:
        raise PlaidError("state_decryption_failed", "PLAID_STATE_KEY is not configured")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        derived = base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest())
        return Fernet(derived)


def _read_state_cells(worksheet: Any) -> str:
    if not hasattr(worksheet, "get_values"):
        return str(worksheet.get_value(STATE_CELL) or "").strip()
    end_cell = f"A{STATE_MAX_CHUNKS + 1}"
    try:
        cells = worksheet.get_values(
            "A2",
            end_cell,
            include_tailing_empty=False,
            value_render=pygsheets.ValueRenderOption.UNFORMATTED_VALUE,
        )
    except TypeError:
        cells = worksheet.get_values("A2", end_cell, include_tailing_empty=False)
    chunks: list[str] = []
    for row in cells:
        if not row or not row[0]:
            break
        chunks.append(str(row[0]))
    return "".join(chunks).strip()


def _write_state_cells(worksheet: Any, rows: list[list[str]]) -> None:
    try:
        worksheet.update_values(STATE_CELL, rows, extend=True, parse=False)
    except TypeError:
        worksheet.update_values(STATE_CELL, rows)


class SheetStateStore:
    def __init__(self, spreadsheet: Any):
        self.spreadsheet = spreadsheet

    def _worksheet(self) -> Any:
        try:
            return self.spreadsheet.worksheet_by_title(title=STATE_SHEET_TITLE)
        except Exception:
            ws = self.spreadsheet.add_worksheet(
                STATE_SHEET_TITLE, rows=STATE_WORKSHEET_ROWS, cols=2
            )
            try:
                ws.update_values(
                    "A1", [["Encrypted Plaid state - do not edit"]], parse=False
                )
            except TypeError:
                ws.update_values("A1", [["Encrypted Plaid state - do not edit"]])
            try:
                ws.hidden = True
            except Exception:
                pass
            return ws

    def load(self) -> dict[str, Any]:
        try:
            worksheet = self._worksheet()
            raw = _read_state_cells(worksheet)
            if not raw:
                return {"version": 1, "revision": 0, "items": {}}
            data = _fernet().decrypt(raw.encode())
            if data.startswith(_COMPRESSED_STATE_PREFIX):
                data = zlib.decompress(data[1:])
            value = json.loads(data.decode())
            if not isinstance(value, dict) or not isinstance(
                value.get("items", {}), dict
            ):
                raise ValueError("invalid state shape")
            return value
        except InvalidToken as exc:
            raise PlaidError(
                "state_decryption_failed", "Plaid state cannot be decrypted"
            ) from exc
        except PlaidError:
            raise
        except Exception as exc:
            raise PlaidError(
                "state_decryption_failed", "Plaid state could not be read"
            ) from exc

    def save(self, state: dict[str, Any]) -> None:
        state["revision"] = int(state.get("revision", 0)) + 1
        raw_json = json.dumps(state, separators=(",", ":")).encode()
        compressed = _COMPRESSED_STATE_PREFIX + zlib.compress(raw_json, level=6)
        encrypted = _fernet().encrypt(compressed).decode()
        chunks = [
            encrypted[offset : offset + STATE_MAX_CHUNK_SIZE]
            for offset in range(0, len(encrypted), STATE_MAX_CHUNK_SIZE)
        ]
        if len(chunks) > STATE_MAX_CHUNKS:
            raise PlaidError(
                "state_decryption_failed", "Plaid state is too large to store"
            )
        rows = [[chunk] for chunk in chunks] + [[""]] * (STATE_MAX_CHUNKS - len(chunks))
        _write_state_cells(self._worksheet(), rows)

    def update(self, mutator_fn: Callable[[dict[str, Any]], T]) -> T:
        """Reload latest state, apply mutator in place, persist, and return result."""
        state = self.load()
        result = mutator_fn(state)
        self.save(state)
        return result


def _classify_plaid_error(code: str, message: str, request_id: str) -> PlaidError:
    if code == "NO_ACCOUNTS":
        return PlaidError(
            "account_access_required",
            "Plaid can no longer access this connection's accounts. "
            "Open Manage Plaid connections, reconnect, and select the "
            "original accounts to restore access.",
            request_id=request_id,
            plaid_error_code=code,
        )
    if code in {"ITEM_LOGIN_REQUIRED", "ITEM_LOCKED", "ITEM_NOT_SUPPORTED"}:
        return PlaidError(
            "reauthentication_required",
            "A Plaid connection needs to be reauthenticated",
            request_id=request_id,
            plaid_error_code=code,
        )
    return PlaidError(
        "sync_failed", message, request_id=request_id, plaid_error_code=code
    )


class PlaidClient:
    def __init__(self) -> None:
        env = os.getenv("PLAID_ENV", "production")
        base_url = {
            "sandbox": "https://sandbox.plaid.com",
            "development": "https://development.plaid.com",
            "production": "https://production.plaid.com",
        }.get(env)
        if base_url is None:
            raise PlaidError(
                "sync_failed", "PLAID_ENV must be sandbox, development, or production"
            )
        self.base_url: str = base_url
        self.session: requests.Session = requests.Session()

    def _parse_response(
        self, path: str, response: requests.Response, payload: dict[str, Any]
    ) -> tuple[Optional[dict[str, Any]], Optional[PlaidError], bool]:
        try:
            data = response.json()
        except ValueError:
            logger.warning(
                "Plaid invalid JSON endpoint=%s http_status=%s",
                path,
                response.status_code,
            )
            retryable = response.status_code in _RETRYABLE_HTTP_STATUSES
            return (
                None,
                PlaidError("sync_failed", "Plaid returned an invalid response"),
                retryable,
            )
        if not isinstance(data, dict):
            logger.warning(
                "Plaid invalid response shape endpoint=%s http_status=%s",
                path,
                response.status_code,
            )
            retryable = response.status_code in _RETRYABLE_HTTP_STATUSES
            return (
                None,
                PlaidError("sync_failed", "Plaid returned an invalid response"),
                retryable,
            )
        if not response.ok:
            code = str(data.get("error_code", "sync_failed"))
            request_id = str(data.get("request_id") or "")
            message = _safe_error_message(
                data.get("error_message", "Plaid request failed"), payload
            )
            logger.warning(
                "Plaid API failure endpoint=%s http_status=%s error_code=%r "
                "error_type=%r request_id=%r message=%r",
                path,
                response.status_code,
                code[:100],
                str(data.get("error_type", ""))[:100],
                request_id[:100],
                message,
            )
            retryable = (
                response.status_code in _RETRYABLE_HTTP_STATUSES
                or code in _RETRYABLE_PLAID_CODES
            )
            return None, _classify_plaid_error(code, message, request_id), retryable
        return data, None, False

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "client_id": os.getenv("PLAID_CLIENT_ID", ""),
            "secret": os.getenv("PLAID_SECRET", ""),
            **body,
        }
        last_error: Optional[PlaidError] = None
        for attempt in range(MAX_POST_ATTEMPTS):
            try:
                response = self.session.post(
                    self.base_url + path, json=payload, timeout=45
                )
            except requests.RequestException as exc:
                logger.warning(
                    "Plaid request failed endpoint=%s exception=%s message=%r",
                    path,
                    type(exc).__name__,
                    _safe_error_message(exc, payload),
                )
                last_error = PlaidError("sync_failed", "Plaid request failed")
                if attempt < MAX_POST_ATTEMPTS - 1:
                    time.sleep(POST_RETRY_DELAYS[attempt])
                    continue
                raise last_error from exc

            data, error, retryable = self._parse_response(path, response, payload)
            if error is None and data is not None:
                return data
            last_error = error or PlaidError("sync_failed", "Plaid request failed")
            if retryable and attempt < MAX_POST_ATTEMPTS - 1:
                time.sleep(POST_RETRY_DELAYS[attempt])
                continue
            raise last_error
        raise last_error or PlaidError("sync_failed", "Plaid request failed")

    def create_link_token(
        self, *, update_access_token: Optional[str] = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "user": {"client_user_id": "mytransactions"},
            "client_name": "My Transactions",
            "country_codes": ["US"],
            "language": "en",
        }
        redirect = os.getenv("PLAID_REDIRECT_URI", "")
        if redirect:
            body["redirect_uri"] = redirect
        if update_access_token:
            body["access_token"] = update_access_token
            body["update"] = {"account_selection_enabled": True}
        else:
            body["products"] = ["transactions"]
            body["transactions"] = {"days_requested": 90}
        return self._post("/link/token/create", body)

    def exchange_public_token(self, public_token: str) -> dict[str, Any]:
        return self._post("/item/public_token/exchange", {"public_token": public_token})

    def _sync_once(
        self, access_token: str, initial_cursor: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
        added: list[dict[str, Any]] = []
        modified: list[dict[str, Any]] = []
        removed: list[dict[str, Any]] = []
        current_cursor = initial_cursor
        for _ in range(MAX_SYNC_PAGES):
            data = self._post(
                "/transactions/sync",
                {"access_token": access_token, "cursor": current_cursor, "count": 500},
            )
            added.extend(data.get("added", []))
            modified.extend(data.get("modified", []))
            removed.extend(data.get("removed", []))
            next_cursor = str(data.get("next_cursor") or "")
            has_more = bool(data.get("has_more"))
            if has_more:
                if not next_cursor or next_cursor == current_cursor:
                    raise PlaidError(
                        "sync_failed", "Plaid sync pagination stalled on cursor"
                    )
                current_cursor = next_cursor
                continue
            if not next_cursor and initial_cursor:
                raise PlaidError(
                    "sync_failed", "Plaid sync returned an empty next_cursor"
                )
            return added, modified, removed, next_cursor
        raise PlaidError("sync_failed", "Plaid sync exceeded maximum page limit")

    def sync(
        self, access_token: str, cursor: str = ""
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str]:
        for restart in range(MAX_SYNC_RESTARTS):
            try:
                return self._sync_once(access_token, cursor)
            except PlaidError as exc:
                if (
                    exc.plaid_error_code
                    == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
                    and restart < MAX_SYNC_RESTARTS - 1
                ):
                    logger.warning(
                        "Plaid sync mutated during pagination; restarting from "
                        "initial cursor (attempt %d/%d)",
                        restart + 2,
                        MAX_SYNC_RESTARTS,
                    )
                    continue
                raise
        raise PlaidError("sync_failed", "Plaid sync failed after pagination restarts")

    def transactions(
        self, access_token: str, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        """Fetch a bounded historical window without changing a sync cursor."""
        transactions: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_TRANSACTIONS_PAGES):
            data = self._post(
                "/transactions/get",
                {
                    "access_token": access_token,
                    "start_date": start_date,
                    "end_date": end_date,
                    "options": {"count": 500, "offset": offset},
                },
            )
            page = data.get("transactions", [])
            if not page:
                return transactions
            transactions.extend(page)
            offset += len(page)
            if offset >= int(data.get("total_transactions", len(transactions))):
                return transactions
        raise PlaidError(
            "sync_failed", "Plaid transactions fetch exceeded maximum page limit"
        )

    def accounts(self, access_token: str) -> list[dict[str, Any]]:
        return self._post("/accounts/get", {"access_token": access_token}).get(
            "accounts", []
        )

    def remove_item(self, access_token: str) -> None:
        """Revoke a Plaid Item after its owner explicitly disconnects it."""
        self._post("/item/remove", {"access_token": access_token})


def _account_name(account: dict[str, Any], item: dict[str, Any]) -> str:
    """Resolve an account display name from a Plaid /accounts/get account object."""
    mappings = item.get("account_mappings", {})
    account_id = str(account.get("account_id", ""))
    return str(
        mappings.get(
            account_id,
            account.get("name") or account.get("official_name") or "Unknown Account",
        )
    )


def _transaction_account_name(transaction: dict[str, Any], item: dict[str, Any]) -> str:
    """Resolve an account name for a Plaid transaction without using txn['name']."""
    mappings = item.get("account_mappings", {})
    account_id = str(transaction.get("account_id", ""))
    mapped = mappings.get(account_id)
    if mapped:
        return str(mapped)
    return "Unknown Account"


def _parse_amount(value: Any) -> float:
    """Safely parse numeric or currency-formatted Amount strings."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).strip().replace("$", "").replace(",", "")
    if not cleaned:
        return 0.0
    parsed = pd.to_numeric(cleaned, errors="coerce")
    if pd.isna(parsed):
        return 0.0
    return float(parsed)


def _resolve_plaid_category(personal_finance_category: Mapping[str, Any]) -> str:
    """Resolve category using Plaid detailed category first, then primary."""
    detailed = str(personal_finance_category.get("detailed", "") or "").upper()
    if detailed in PLAID_DETAILED_CATEGORY_MAP:
        return PLAID_DETAILED_CATEGORY_MAP[detailed]
    if detailed.startswith("TRANSFER_OUT"):
        return "Transferout"
    if detailed.startswith("LOAN_PAYMENTS"):
        return "Loan Payment"
    primary = str(personal_finance_category.get("primary", "") or "")
    return primary or "Uncategorized"


def extract_superseded_pending_ids(
    transactions: Iterable[dict[str, Any]],
) -> set[str]:
    """Return plaid:<id> keys for pending transactions superseded by posted rows."""
    superseded: set[str] = set()
    for txn in transactions:
        pending_id = str(txn.get("pending_transaction_id") or "").strip()
        if pending_id:
            superseded.add("plaid:" + pending_id)
    return superseded


def _is_toyota_payment_debit(
    transaction: dict[str, Any], item: Optional[dict[str, Any]] = None
) -> bool:
    """Keep StarOne's misclassified outbound Toyota payment as spending."""
    descriptions = [
        str(description or "").upper()
        for description in (transaction.get("merchant_name"), transaction.get("name"))
    ]
    normalized_descriptions = {
        re.sub(r"[^A-Z0-9]+", " ", description).strip() for description in descriptions
    }
    try:
        amount = float(transaction.get("amount", 0))
    except (TypeError, ValueError):
        return False
    raw_corrections = getattr(config.GLOBAL, "PLAID_TOYOTA_DEBIT_SIGN_CORRECTIONS", {})
    corrections = {
        remote._Normalize(str(k)).lower(): float(v) for k, v in raw_corrections.items()
    }
    account_key = remote._Normalize(
        _transaction_account_name(transaction, item or {})
    ).lower()
    confirmed_amount = corrections.get(account_key)
    confirmed_sign_error = (
        confirmed_amount is not None
        and amount == -confirmed_amount
        and re.sub(
            r"[^A-Z0-9]+", " ", str(transaction.get("name") or "").upper()
        ).strip()
        == "TOYOTA ACH RTL WEB"
    )
    return "TOYOTA ACH RTL WEB" in normalized_descriptions and (
        amount > 0 or confirmed_sign_error
    )


def transaction_frame(
    transactions: Iterable[dict[str, Any]], item: dict[str, Any]
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    selected = set(item.get("selected_account_ids", []))
    exclude_pending = _exclude_pending_enabled()
    for txn in transactions:
        if selected and txn.get("account_id") not in selected:
            continue
        if exclude_pending and bool(txn.get("pending")):
            continue
        personal_finance_category = txn.get("personal_finance_category") or {}
        is_toyota_payment = _is_toyota_payment_debit(txn, item)
        if (
            str(personal_finance_category.get("primary", "")).upper() == "TRANSFER_IN"
            and not is_toyota_payment
        ):
            continue
        amount = -float(txn.get("amount", 0))
        if is_toyota_payment:
            amount = -abs(amount)
        merchant = (
            "Toyota"
            if is_toyota_payment
            else txn.get("merchant_name") or txn.get("name") or ""
        )
        category = (
            "Transportation"
            if is_toyota_payment
            else _resolve_plaid_category(personal_finance_category)
        )
        rows.append(
            {
                "Date": txn.get("date", ""),
                "Merchant": merchant,
                "Amount": amount,
                "Category": category,
                "Account": _transaction_account_name(txn, item),
                "ID": "plaid:" + str(txn.get("transaction_id", "")),
                "Description": txn.get("name") or merchant,
            }
        )
    frame = pd.DataFrame(rows, columns=config.GLOBAL.COLUMN_NAMES)
    if frame.empty:
        return frame
    return remote._cleanTxns(remote.ApplyCategoryRules(frame))


def overlap_fingerprint(row: pd.Series) -> str:
    merchant_or_description = str(row.get("Merchant") or row.get("Description", ""))
    return "|".join(
        [
            remote._Normalize(str(row.get("Account", ""))).lower(),
            str(row.get("Date", "")),
            f"{_parse_amount(row.get('Amount', 0)):.2f}",
            remote._NormalizeMerchant(merchant_or_description).lower(),
        ]
    )


def _overlap_components(row: pd.Series) -> tuple[str, float, str]:
    """Return the stable portions of an initial-import overlap key."""
    aliases = getattr(config.GLOBAL, "HISTORICAL_ACCOUNT_ALIASES", {})
    account = str(row.get("Account", ""))
    canonical_account = aliases.get(account, account)
    return (
        remote._Normalize(canonical_account).lower(),
        round(_parse_amount(row.get("Amount", 0)), 2),
        _overlap_merchant(row),
    )


def _overlap_merchant(row: pd.Series) -> str:
    merchant_or_description = str(row.get("Merchant") or row.get("Description", ""))
    return remote._NormalizeMerchant(merchant_or_description).lower()


def _merchants_overlap(left: str, right: str) -> bool:
    """Allow only conservative label variations between transaction sources."""
    if not left or not right:
        return False
    if left == right:
        return True
    if min(len(left), len(right)) >= 4 and (left in right or right in left):
        return True
    left_tokens = set(re.findall(r"[a-z0-9]+", left))
    right_tokens = set(re.findall(r"[a-z0-9]+", right))
    shared_tokens = left_tokens & right_tokens
    return (
        len(shared_tokens) >= 2
        and len(shared_tokens) >= min(len(left_tokens), len(right_tokens)) / 2
    )


def _tolerant_overlap_pairs(
    existing: pd.DataFrame, candidate: pd.DataFrame, max_date_delta_days: int = 3
) -> list[tuple[int, Hashable, Hashable]]:
    """Return all conservative candidate/history overlap pairs."""
    if existing.empty or candidate.empty:
        return []

    old = existing.copy()
    new = candidate.copy()
    old["_overlap_date"] = pd.to_datetime(old["Date"], errors="coerce")
    new["_overlap_date"] = pd.to_datetime(new["Date"], errors="coerce")
    old = old[old["_overlap_date"].notna()]
    new = new[new["_overlap_date"].notna()]

    buckets: dict[tuple[str, float], list[tuple[Hashable, pd.Timestamp, str]]] = {}
    for old_index, row in old.iterrows():
        account, amount, merchant = _overlap_components(row)
        buckets.setdefault((account, amount), []).append(
            (old_index, row["_overlap_date"], merchant)
        )

    possible: list[tuple[int, Hashable, Hashable]] = []
    for new_index, row in new.iterrows():
        account, amount, merchant = _overlap_components(row)
        for old_index, old_date, old_merchant in buckets.get((account, amount), []):
            date_delta = abs((row["_overlap_date"] - old_date).days)
            merchant_matches = _merchants_overlap(merchant, old_merchant)
            allowed_date_delta = max_date_delta_days if merchant == old_merchant else 1
            if date_delta <= allowed_date_delta and merchant_matches:
                possible.append((date_delta, new_index, old_index))
    return possible


def tolerant_overlap_matches(
    existing: pd.DataFrame, candidate: pd.DataFrame, max_date_delta_days: int = 3
) -> list[tuple[Hashable, Hashable]]:
    """Match initial-import rows to existing history, once each."""
    matched_new: set[Hashable] = set()
    matched_old: set[Hashable] = set()
    matches: list[tuple[Hashable, Hashable]] = []
    for _, new_index, old_index in sorted(
        _tolerant_overlap_pairs(existing, candidate, max_date_delta_days)
    ):
        if new_index in matched_new or old_index in matched_old:
            continue
        matched_new.add(new_index)
        matched_old.add(old_index)
        matches.append((old_index, new_index))
    return matches


def reconciliation_details(
    existing: pd.DataFrame, candidate: pd.DataFrame
) -> dict[str, Any]:
    """Return stable row indexes and counts for an initial-import review."""
    matches = tolerant_overlap_matches(existing, candidate)
    possible_counts: dict[Hashable, int] = {}
    for _, candidate_index, _ in _tolerant_overlap_pairs(existing, candidate):
        possible_counts[candidate_index] = possible_counts.get(candidate_index, 0) + 1
    matched_indexes = {candidate_index for _, candidate_index in matches}
    return {
        "matched_indexes": matched_indexes,
        "candidate_indexes": set(candidate.index) - matched_indexes,
        "ambiguous_indexes": {
            candidate_index
            for candidate_index, count in possible_counts.items()
            if count > 1
        },
        "summary": {
            "matched_overlap": len(matches),
            "plaid_only_candidates": len(candidate) - len(matches),
            "ambiguous_matches": sum(count > 1 for count in possible_counts.values()),
            "account_mapping_gaps": (
                int(candidate["Account"].eq("Unknown Account").sum())
                if not candidate.empty
                else 0
            ),
        },
    }


def reconcile(existing: pd.DataFrame, candidate: pd.DataFrame) -> dict[str, int]:
    """Return the count summary used by existing reconciliation callers."""
    return reconciliation_details(existing, candidate)["summary"]


def _filter_incremental_additions(
    result: pd.DataFrame, additions: pd.DataFrame
) -> pd.DataFrame:
    existing_ids = result["ID"].astype(str)
    existing_plaid_ids = set(existing_ids[existing_ids.str.startswith("plaid:")])
    add_ids = additions["ID"].astype(str)
    additions = additions[
        ~(add_ids.str.startswith("plaid:") & add_ids.isin(existing_plaid_ids))
    ]
    if additions.empty:
        return additions

    legacy_rows = result.loc[~existing_ids.str.startswith("plaid:")]
    if legacy_rows.empty:
        return additions

    addition_dates = set(additions["Date"].astype(str))
    relevant_legacy = legacy_rows.loc[
        legacy_rows["Date"].astype(str).isin(addition_dates)
    ]
    if relevant_legacy.empty:
        return additions
    current_fps = set(relevant_legacy.apply(overlap_fingerprint, axis=1))
    return additions[~additions.apply(overlap_fingerprint, axis=1).isin(current_fps)]


def merge_transactions(
    existing: pd.DataFrame,
    additions: pd.DataFrame,
    modified_ids: set[str],
    removed_ids: set[str],
    *,
    initial_import: bool = False,
    superseded_pending_ids: Optional[set[str]] = None,
) -> pd.DataFrame:
    effective_removed = removed_ids | (superseded_pending_ids or set())
    result = existing.copy()
    if "ID" in result:
        result = result[
            ~result["ID"].astype(str).isin(effective_removed | modified_ids)
        ]
    if not additions.empty:
        addition_ids = additions["ID"].astype(str)
        # Strip rows that were added and removed (or superseded) within the same sync.
        additions = additions.loc[~addition_ids.isin(effective_removed)]
        if not additions.empty:
            addition_ids = additions["ID"].astype(str)
            plaid_additions = addition_ids.str.startswith("plaid:")
            # Keep last so modified rows appended after added rows win.
            additions = additions.loc[
                ~(plaid_additions & addition_ids.duplicated(keep="last"))
            ]
        if not additions.empty:
            if initial_import:
                matched_additions = {
                    addition_index
                    for _, addition_index in tolerant_overlap_matches(result, additions)
                }
                additions = additions.drop(index=list(matched_additions))
            else:
                additions = _filter_incremental_additions(result, additions)
        if not additions.empty:
            if result.empty:
                result = additions.reset_index(drop=True)
            else:
                result = pd.concat([result, additions], ignore_index=True)
    return result.sort_values("Date", ascending=True, ignore_index=True, kind="stable")


def initial_window_start() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=90)).isoformat()
