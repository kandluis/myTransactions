# We test several internal-only details. Its easier this way.
import remote
from scripts import generate_keyword_map

import argparse
import auth
import pandas as pd
import pytest
import utils


from unittest.mock import call, MagicMock

from google.oauth2 import service_account

from _pytest.monkeypatch import MonkeyPatch


from typing import Iterator


@pytest.fixture()
def config(monkeypatch: MonkeyPatch) -> Iterator[MonkeyPatch]:
    monkeypatch.setattr(remote.config.GLOBAL, "MERCHANT_NORMALIZATION", [])
    yield monkeypatch


def test_normalize() -> None:
    assert remote._Normalize("Title String 123") == "Title String 123"
    assert remote._Normalize("title string 123") == "Title String 123"
    assert remote._Normalize("T$it^&le str90/4ing 123") == "Title Str90/4Ing 123"


def test_normalize_merchant(config: MonkeyPatch) -> None:
    assert remote._NormalizeMerchant("Normal Merchant") == "Normal Merchant"
    assert remote._NormalizeMerchant("wEirD CasES") == "Weird Cases"
    assert remote._NormalizeMerchant("  Extra   Spaces ") == "Extra Spaces"
    assert remote._NormalizeMerchant("Non-#%23&@(%C%*@4)ha$#2%(s") == "Nonchas"
    assert remote._NormalizeMerchant("aPLpay merchant xxxx") == "Merchant"
    assert remote._NormalizeMerchant("gGLpay merchant xxxx") == "Merchant"
    assert remote._NormalizeMerchant("Amzn Mktp MEr424cHant") == "Amazon Merchant"

    with config.context() as c:
        assert remote._NormalizeMerchant("Normal Merchant") == "Normal Merchant"
        # Spaces don't count.
        assert remote._NormalizeMerchant("Nor mal Merchant") == "Nor Mal Merchant"
        # Neither do special chars.
        res = remote._NormalizeMerchant("N$%*@%*$or m$*%$a@$(%l Merchant")
        assert res == "Nor Mal Merchant"

    with config.context() as c:
        c.setattr(
            remote.config.GLOBAL, "MERCHANT_NORMALIZATION", ["Airbnb", "Chipotle"]
        )

        assert remote._NormalizeMerchant("Airbnb Long TxN 1234") == "Airbnb"
        assert remote._NormalizeMerchant("Chi#$%$#%124potle Tx14x435") == "Chipotle"


def test_apply_category_rules(config: MonkeyPatch) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2023-12-08",
                "Merchant": "Starbucks Coffee",
                "Amount": -5.50,
                "Category": "Dining",
                "Account": "Checking",
                "ID": "123",
                "Description": "Starbucks Coffee",
            },
            {
                "Date": "2023-12-09",
                "Merchant": "Amazon.com",
                "Amount": -45.00,
                "Category": "Merchandise",
                "Account": "Checking",
                "ID": "456",
                "Description": "Amazon Purchase",
            },
            {
                "Date": "2023-12-10",
                "Merchant": "Random Merchant",
                "Amount": -100.00,
                "Category": "Old Category",
                "Account": "Checking",
                "ID": "789",
                "Description": "Some random purchase",
            },
        ]
    )

    with config.context() as c:
        c.setattr(
            remote.config.GLOBAL,
            "MERCHANT_TO_CATEGORY_MAP",
            {"Starbucks": "Food/Dining Coffee", "Amazon": "Shopping"},
        )
        c.setattr(
            remote.config.GLOBAL, "CATEGORY_MAP", {"Old Category": "New Category"}
        )
        c.setattr(
            remote.config.GLOBAL, "MERCHANT_NORMALIZATION", ["Starbucks", "Amazon"]
        )

        updated = remote.ApplyCategoryRules(txns)

        assert updated.loc[0, "Category"] == "Food/Dining Coffee"
        assert updated.loc[1, "Category"] == "Shopping"
        assert updated.loc[2, "Category"] == "New Category"


def test_apply_category_rules_prefers_exact_merchant(config: MonkeyPatch) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "Store",
                "Amount": -10.00,
                "Category": "Unknown",
                "Account": "Checking",
                "ID": "exact-1",
                "Description": "Store",
            },
            {
                "Date": "2026-01-02",
                "Merchant": "Google Store",
                "Amount": -20.00,
                "Category": "Unknown",
                "Account": "Checking",
                "ID": "keyword-1",
                "Description": "Google Store",
            },
        ]
    )

    with config.context() as c:
        c.setattr(
            remote.config.GLOBAL,
            "EXACT_MERCHANT_TO_CATEGORY_MAP",
            {"Store": "Shopping"},
        )
        c.setattr(
            remote.config.GLOBAL,
            "MERCHANT_TO_CATEGORY_MAP",
            {"store": "Services/Other"},
        )
        c.setattr(remote.config.GLOBAL, "CATEGORY_MAP", {})

        updated = remote.ApplyCategoryRules(txns)

        assert updated.loc[0, "Category"] == "Shopping"
        assert updated.loc[1, "Category"] == "Services/Other"


def test_config_category_rules_for_costco_and_meal_delivery(
    config: MonkeyPatch,
) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-01-01",
                "Merchant": "Costco Wholesale",
                "Amount": -100.00,
                "Category": "Shopping",
                "Account": "Checking",
                "ID": "costco-1",
                "Description": "Costco Wholesale",
            },
            {
                "Date": "2026-01-02",
                "Merchant": "Thistleco Thistleco",
                "Amount": -80.00,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "thistle-1",
                "Description": "Thistleco Thistleco",
            },
            {
                "Date": "2026-01-03",
                "Merchant": "Cookunity",
                "Amount": -90.00,
                "Category": "Food/Dining Restaurants",
                "Account": "Checking",
                "ID": "cookunity-1",
                "Description": "Cookunity",
            },
            {
                "Date": "2026-01-04",
                "Merchant": "Nurture Life",
                "Amount": -75.00,
                "Category": "Food/Dining Restaurants",
                "Account": "Checking",
                "ID": "nurture-1",
                "Description": "Nurture Life",
            },
            {
                "Date": "2026-01-05",
                "Merchant": "Sp Cerebelly Erie Co",
                "Amount": -60.00,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "cerebelly-1",
                "Description": "Sp Cerebelly Erie Co",
            },
            {
                "Date": "2026-01-06",
                "Merchant": "Hgstoday",
                "Amount": -55.00,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "hgstoday-1",
                "Description": "Hgstoday",
            },
            {
                "Date": "2026-01-07",
                "Merchant": "Sp Hgstoday Hgstoday",
                "Amount": -65.00,
                "Category": "Groceries",
                "Account": "Checking",
                "ID": "sp-hgstoday-1",
                "Description": "Sp Hgstoday Hgstoday",
            },
            {
                "Date": "2026-01-08",
                "Merchant": "Doordash",
                "Amount": -40.00,
                "Category": "Food/Dining Restaurants",
                "Account": "Checking",
                "ID": "doordash-1",
                "Description": "Doordash",
            },
            {
                "Date": "2026-01-09",
                "Merchant": "Instacart",
                "Amount": -50.00,
                "Category": "Food/Dining Restaurants",
                "Account": "Checking",
                "ID": "instacart-1",
                "Description": "Instacart",
            },
            {
                "Date": "2026-01-10",
                "Merchant": "El Camino Hospital Ica",
                "Amount": -30.00,
                "Category": "Uncategorized",
                "Account": "Checking",
                "ID": "el-camino-1",
                "Description": "El Camino Hospital Ica Xxxxxx7220 Ca",
            },
        ]
    )

    updated = remote.ApplyCategoryRules(txns)

    assert list(updated["Category"]) == [
        "Groceries",
        "Meal Delivery",
        "Meal Delivery",
        "Meal Delivery",
        "Meal Delivery",
        "Meal Delivery",
        "Meal Delivery",
        "Food/Dining Restaurants",
        "Food/Dining Restaurants",
        "Healthcare",
    ]


def test_keyword_generator_preserves_costco_and_meal_delivery() -> None:
    assert generate_keyword_map.BRAND_KEYWORDS["costco"] == "Groceries"
    assert generate_keyword_map.BRAND_KEYWORDS["thistle"] == "Meal Delivery"
    assert generate_keyword_map.BRAND_KEYWORDS["cookunity"] == "Meal Delivery"
    assert generate_keyword_map.BRAND_KEYWORDS["hgstoday"] == "Meal Delivery"
    assert generate_keyword_map.BRAND_KEYWORDS["nurture life"] == "Meal Delivery"
    assert generate_keyword_map.BRAND_KEYWORDS["cerebelly"] == "Meal Delivery"
    assert generate_keyword_map.BRAND_KEYWORDS["doordash"] == "Food/Dining Restaurants"


def test_select_spending_transactions_includes_only_safe_smartly_fallback(
    config: MonkeyPatch,
) -> None:
    txns = pd.DataFrame(
        [
            {
                "accountName": "Smartly",
                "status": "posted",
                "isCredit": False,
                "categoryName": "Uncategorized",
                "transactionType": "Unknown",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "included-smartly",
            },
            {
                "accountName": "Smartly",
                "status": "pending",
                "isCredit": False,
                "categoryName": "Uncategorized",
                "transactionType": "Unknown",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "pending-smartly",
            },
            {
                "accountName": "Smartly",
                "status": "posted",
                "isCredit": True,
                "categoryName": "Uncategorized",
                "transactionType": "Unknown",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "smartly-refund",
            },
            {
                "accountName": "Smartly",
                "status": "posted",
                "isCredit": False,
                "categoryName": "Transfers",
                "transactionType": "Transfer",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "smartly-transfer",
            },
            {
                "accountName": "Other Card",
                "status": "posted",
                "isCredit": False,
                "categoryName": "Uncategorized",
                "transactionType": "Unknown",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "other-card",
            },
            {
                "accountName": "Other Card",
                "status": "pending",
                "isCredit": False,
                "categoryName": "Groceries",
                "transactionType": "Purchase",
                "isSpending": True,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "existing-behavior",
            },
            {
                "accountName": "Smartly",
                "status": "posted",
                "isCredit": False,
                "categoryName": "Uncategorized",
                "transactionType": "Unknown",
                "isSpending": False,
                "isCashOut": False,
                "investmentType": "Transfer",
                "userTransactionId": "investment-transfer",
            },
        ]
    )

    with config.context() as c:
        c.setattr(
            remote.config.GLOBAL,
            "MISCLASSIFIED_CARD_PURCHASE_ACCOUNTS",
            ["Smartly"],
        )
        included = remote._select_spending_transactions(txns)

    assert included.userTransactionId.tolist() == [
        "included-smartly",
        "existing-behavior",
    ]


def test_select_spending_transactions_fails_closed_without_fallback_metadata() -> None:
    txns = pd.DataFrame(
        [
            {
                "isSpending": True,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "normal-spend",
            },
            {
                "isSpending": False,
                "isCashOut": False,
                "investmentType": None,
                "userTransactionId": "not-spend",
            },
        ]
    )

    included = remote._select_spending_transactions(txns)

    assert included.userTransactionId.tolist() == ["normal-spend"]


def test_authenticate(
    mocker, test_env: MonkeyPatch, test_creds: service_account.Credentials
) -> None:
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args = parser.parse_args([])
    options = utils.ScraperOptions.fromArgsAndEnv(args)
    creds = auth.GetCredentials()

    mock_pc = mocker.patch("empower.PersonalCapital").return_value
    mock_pc.load_session.return_value = False
    conn = remote.Authenticate(creds, options)

    mock_pc.login.assert_called_once_with(email=creds.username, password=creds.password)
    assert conn == mock_pc


def test_authenticate_with_session(
    mocker, test_env: MonkeyPatch, test_creds: service_account.Credentials
) -> None:
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args = parser.parse_args([])
    options = utils.ScraperOptions.fromArgsAndEnv(args)
    creds = auth.GetCredentials()

    mock_pc = mocker.patch("empower.PersonalCapital").return_value
    mock_pc.load_session.return_value = True
    mock_pc.is_logged_in.return_value = True
    conn = remote.Authenticate(creds, options)

    mock_pc.login.assert_not_called()
    assert conn == mock_pc


def test_retrieve_accounts_txns(
    config: MonkeyPatch, mockApi: MagicMock, mockSheet: MagicMock
) -> None:
    # Only new txns.
    with config.context() as c:
        c.setattr(remote.config.GLOBAL, "PC_MIGRATION_DATE", "1970-01-01")
        data = remote.RetrieveTransactions(mockApi, mockSheet)
        compare = data.compare(
            pd.DataFrame(
                [
                    {
                        "Date": "2023-12-08",
                        "Merchant": "Alcatraz Cruises",
                        "Amount": -90.50,
                        "Category": "Travel",
                        "Account": "Citi Double Cash Card",
                        "ID": 13500164302,
                        "Description": "Alcatraz Cruises",
                    },
                    {
                        "Date": "2023-12-09",
                        "Merchant": "Waterbar",
                        "Amount": -64.46,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Platinum Card Belinda",
                        "ID": 13500164328,
                        "Description": "Waterbar",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Disney Plus",
                        "Amount": 7.99,
                        "Category": "Entertainment",
                        "Account": "Platinum Card Luis",
                        "ID": 13500164304,
                        "Description": "Disney Plus",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Whole Foods Market",
                        "Amount": -65.28,
                        "Category": "Groceries",
                        "Account": "Chase Amazon Luis",
                        "ID": 13568745214,
                        "Description": "Whole Foods Market",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Taj Campton Psan Francisco",
                        "Amount": -34.88,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Platinum Card Belinda",
                        "ID": 13500164330,
                        "Description": "Gglpay Taj Campton Psan Francisco Ca",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Chargepoint",
                        "Amount": -2.95,
                        "Category": "Transportation",
                        "Account": "Citi Double Cash Card",
                        "ID": 13507386301,
                        "Description": "Chargepoint",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Teaspoon",
                        "Amount": -6.25,
                        "Category": "Food/Dining Coffee/Cafes",
                        "Account": "Citi Double Cash Card",
                        "ID": 13500164298,
                        "Description": "Parteaspoon Saratoga San Jose Ca",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Walmart",
                        "Amount": -19.18,
                        "Category": "Shopping",
                        "Account": "Citi Double Cash Card",
                        "ID": 13507386299,
                        "Description": "Walmart",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Chickfila",
                        "Amount": -6.97,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Citi Double Cash Card",
                        "ID": 13514522240,
                        "Description": "Chickfila",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Costco",
                        "Amount": -97.66,
                        "Category": "Groceries",
                        "Account": "Chase Amazon Luis",
                        "ID": 13568745207,
                        "Description": "Costco",
                    },
                ]
            )
        )
        assert compare.empty, compare


def test_retrieve_accounts_txns_old_and_new_cleanup(
    config: MonkeyPatch, mockApi: MagicMock, mockSheet: MagicMock
) -> None:
    # Include both new and old.
    with config.context() as c:
        c.setattr(remote.config.GLOBAL, "PC_MIGRATION_DATE", "1970-01-01")
        c.setattr(remote.config.GLOBAL, "NUM_TXN_FOR_CUTOFF", 0)
        c.setattr(remote.config.GLOBAL, "CLEAN_UP_OLD_TXNS", True)
        data = remote.RetrieveTransactions(mockApi, mockSheet)
        compare = data.compare(
            pd.DataFrame(
                [
                    {
                        "Date": "2015-09-30",
                        "Merchant": "Amazon",
                        "Amount": -9.07,
                        "Category": "Shopping",
                        "Account": "Amazon Store Card",
                        "ID": 799439640,
                        "Description": "Amazon",
                    },
                    {
                        "Date": "2015-10-04",
                        "Merchant": "Yogurt Land",
                        "Amount": -11.92,
                        "Category": "Food/Dining Coffee/Cafes",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426716,
                        "Description": "Yogurt Land",
                    },
                    {
                        "Date": "2015-10-04",
                        "Merchant": "Crimson Services Ma",
                        "Amount": -10.00,
                        "Category": "Education",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426706,
                        "Description": "Crimson Services Ma",
                    },
                    {
                        "Date": "2015-10-04",
                        "Merchant": "Din Tai Fung",
                        "Amount": -37.00,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426710,
                        "Description": "Din Tai Fung",
                    },
                    {
                        "Date": "2015-10-05",
                        "Merchant": "Typhoon Streets Asia",
                        "Amount": -2.00,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426669,
                        "Description": "Typhoon Streets Asia",
                    },
                    {
                        "Date": "2015-10-05",
                        "Merchant": "Typhoon Streets Asia",
                        "Amount": -8.40,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426720,
                        "Description": "Typhoon Streets Asia",
                    },
                    {
                        "Date": "2015-10-13",
                        "Merchant": "Mbta Harvard",
                        "Amount": -10.00,
                        "Category": "Education",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426664,
                        "Description": "Mbta Harvard",
                    },
                    {
                        "Date": "2015-10-16",
                        "Merchant": "Mbta Harvard",
                        "Amount": -10.00,
                        "Category": "Education",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426691,
                        "Description": "Mbta Harvard",
                    },
                    {
                        "Date": "2015-10-16",
                        "Merchant": "Cvs",
                        "Amount": -19.08,
                        "Category": "Healthcare",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426723,
                        "Description": "Cvs",
                    },
                    {
                        "Date": "2015-10-20",
                        "Merchant": "Campus Services",
                        "Amount": -3.95,
                        "Category": "Entertainment",
                        "Account": "Citi Dividend Miles",
                        "ID": 799426671,
                        "Description": "Campus Services",
                    },
                    {
                        "Date": "2023-12-08",
                        "Merchant": "Alcatraz Cruises",
                        "Amount": -90.50,
                        "Category": "Travel",
                        "Account": "Citi Double Cash Card",
                        "ID": 13500164302,
                        "Description": "Alcatraz Cruises",
                    },
                    {
                        "Date": "2023-12-09",
                        "Merchant": "Waterbar",
                        "Amount": -64.46,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Platinum Card Belinda",
                        "ID": 13500164328,
                        "Description": "Waterbar",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Disney Plus",
                        "Amount": 7.99,
                        "Category": "Entertainment",
                        "Account": "Platinum Card Luis",
                        "ID": 13500164304,
                        "Description": "Disney Plus",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Whole Foods Market",
                        "Amount": -65.28,
                        "Category": "Groceries",
                        "Account": "Chase Amazon Luis",
                        "ID": 13568745214,
                        "Description": "Whole Foods Market",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Taj Campton Psan Francisco",
                        "Amount": -34.88,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Platinum Card Belinda",
                        "ID": 13500164330,
                        "Description": "Gglpay Taj Campton Psan Francisco Ca",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Chargepoint",
                        "Amount": -2.95,
                        "Category": "Transportation",
                        "Account": "Citi Double Cash Card",
                        "ID": 13507386301,
                        "Description": "Chargepoint",
                    },
                    {
                        "Date": "2023-12-10",
                        "Merchant": "Teaspoon",
                        "Amount": -6.25,
                        "Category": "Food/Dining Coffee/Cafes",
                        "Account": "Citi Double Cash Card",
                        "ID": 13500164298,
                        "Description": "Parteaspoon Saratoga San Jose Ca",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Walmart",
                        "Amount": -19.18,
                        "Category": "Shopping",
                        "Account": "Citi Double Cash Card",
                        "ID": 13507386299,
                        "Description": "Walmart",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Chickfila",
                        "Amount": -6.97,
                        "Category": "Food/Dining Restaurants",
                        "Account": "Citi Double Cash Card",
                        "ID": 13514522240,
                        "Description": "Chickfila",
                    },
                    {
                        "Date": "2023-12-11",
                        "Merchant": "Costco",
                        "Amount": -97.66,
                        "Category": "Groceries",
                        "Account": "Chase Amazon Luis",
                        "ID": 13568745207,
                        "Description": "Costco",
                    },
                ]
            )
        )
        assert compare.empty, compare

    pass


def test_retrieve_accounts(
    monkeypatch: MonkeyPatch, mockApi: MagicMock, mocker
) -> None:
    # We should match more specific to least specific.
    monkeypatch.setattr(
        remote.config.GLOBAL,
        "ACCOUNT_NAME_TO_TYPE_MAP",
        [
            # Won't match anything.
            ("Amazon", "Savings"),
            ("Amazon Store Card", "Credit"),
            ("Amazon Store", "Checking"),
            ("Investment", "Investment"),
            # Case should not matter.
            ("roth", "Investment"),
            ("Lending", "Loan"),
            ("Brokerage", "Stock"),
            ("Brokerage account - luis", "Retirement"),
            # (Traditional, Other)
        ],
    )

    data = remote.RetrieveAccounts(mockApi)
    data.sort_values(by=["Name"], inplace=True, ignore_index=True)
    expected = pd.DataFrame(
        [
            # Sorted by name.
            {
                "Name": "Amazon Store",
                "Type": "Checking",
                "Balance": 40723.74,
                "inferredType": "Credit",
            },
            {
                "Name": "Amazon Store Card",
                "Type": "Credit",
                "Balance": 0.0,
                "inferredType": "Credit",
            },
            {
                "Name": "Brokerage Account",
                "Type": "Stock",
                "Balance": 0.0,
                "inferredType": "Stock",
            },
            {
                "Name": "Brokerage Account - Luis",
                "Type": "Retirement",
                "Balance": 0.0,
                "inferredType": "Stock",
            },
            {
                "Name": "Investment_101",
                "Type": "Investment",
                "Balance": 17950.9,
                "inferredType": "Stock",
            },
            {
                "Name": "LendingClub",
                "Type": "Loan",
                "Balance": 957.39,
                "inferredType": "Loan",
            },
            {
                "Name": "Roth IRA",
                "Type": "Investment",
                "Balance": 32873.9,
                "inferredType": "Roth",
            },
            {
                "Name": "Traditional IRA",
                "Type": "Unknown - Traditional IRA",
                "Balance": 0.0,
                "inferredType": "IRA",
            },
        ]
    )
    assert data.compare(expected).empty


def test_update_google_sheets(mocker) -> None:
    with mocker.MagicMock() as mockWs, mocker.MagicMock() as mockSheet:
        mockSheet.worksheet_by_title.return_value = mockWs
        remote.UpdateGoogleSheet(mockSheet, transactions=None, accounts=None)

        mockSheet.worksheet_by_title.assert_called_with(
            title=remote.config.GLOBAL.SETTINGS_SHEET_TITLE
        )
        mockWs.set_dataframe.assert_called_once()
        mockWs.update_values.assert_called_once()
        assert mockWs.update_values.call_args.args[0] == remote.SCRAPE_LAST_UPDATED_CELL


def test_update_google_sheets_txns(mocker) -> None:
    with mocker.MagicMock() as mockWs, mocker.MagicMock() as mockSheet:
        mockSheet.worksheet_by_title.return_value = mockWs
        remote.UpdateGoogleSheet(
            mockSheet, transactions=pd.DataFrame(["test"]), accounts=None
        )
        mockSheet.worksheet_by_title.assert_has_calls(
            [
                call(title=remote.config.GLOBAL.RAW_TRANSACTIONS_TITLE),
                call(title=remote.config.GLOBAL.SETTINGS_SHEET_TITLE),
            ],
            any_order=True,
        )
        assert mockWs.set_dataframe.call_count == 2
        mockWs.update_values.assert_called_once()
        assert mockWs.update_values.call_args.args[0] == remote.SCRAPE_LAST_UPDATED_CELL


def test_update_google_sheets_accounts(mocker) -> None:
    with mocker.MagicMock() as mockWs, mocker.MagicMock() as mockSheet:
        mockSheet.worksheet_by_title.return_value = mockWs
        remote.UpdateGoogleSheet(
            mockSheet, transactions=None, accounts=pd.DataFrame(["test"])
        )
        mockSheet.worksheet_by_title.assert_has_calls(
            [
                call(title=remote.config.GLOBAL.RAW_ACCOUNTS_TITLE),
                call(title=remote.config.GLOBAL.SETTINGS_SHEET_TITLE),
            ],
            any_order=True,
        )
        assert mockWs.set_dataframe.call_count == 2
        mockWs.update_values.assert_called_once()
        assert mockWs.update_values.call_args.args[0] == remote.SCRAPE_LAST_UPDATED_CELL


def test_update_google_sheets_all(mocker) -> None:
    with mocker.MagicMock() as mockWs, mocker.MagicMock() as mockSheet:
        mockSheet.worksheet_by_title.return_value = mockWs
        remote.UpdateGoogleSheet(
            mockSheet,
            transactions=pd.DataFrame(["test2"]),
            accounts=pd.DataFrame(["test"]),
        )
        mockSheet.worksheet_by_title.assert_has_calls(
            [
                call(title=remote.config.GLOBAL.RAW_TRANSACTIONS_TITLE),
                call(title=remote.config.GLOBAL.RAW_ACCOUNTS_TITLE),
                call(title=remote.config.GLOBAL.SETTINGS_SHEET_TITLE),
            ],
            any_order=True,
        )
        assert mockWs.set_dataframe.call_count == 3
        mockWs.update_values.assert_called_once()
        assert mockWs.update_values.call_args.args[0] == remote.SCRAPE_LAST_UPDATED_CELL


def test_partial_update_preserves_success_timestamp(mocker) -> None:
    sheet = mocker.MagicMock()
    transactions = pd.DataFrame(["test"])

    remote.UpdateGoogleSheet(sheet, transactions, None, mark_scrape_success=False)

    sheet.worksheet_by_title.assert_called_once_with(
        title=remote.config.GLOBAL.RAW_TRANSACTIONS_TITLE
    )
    worksheet = sheet.worksheet_by_title.return_value
    worksheet.set_dataframe.assert_called_once_with(
        transactions, "A1", fit=True, escape_formulae=True, nan=""
    )
    worksheet.update_values.assert_not_called()


def test_read_last_scrape_at_parses_iso_timestamp(mocker) -> None:
    settings_ws = mocker.MagicMock()
    settings_ws.get_value.return_value = "2026-06-09T12:00:00+00:00"

    parsed = remote.read_last_scrape_at(settings_ws)

    assert parsed is not None
    assert parsed.isoformat() == "2026-06-09T12:00:00+00:00"


def test_normalize_merchant_cycle(config: MonkeyPatch, mocker) -> None:
    mocker.patch.object(remote, "_normalize", side_effect=lambda x: x + "a")
    remote._NormalizeMerchant("g")


def test_retrieve_accounts_unknown_type(
    monkeypatch: MonkeyPatch, mockApi: MagicMock, mocker
) -> None:
    monkeypatch.setattr(remote.config.GLOBAL, "ACCOUNT_NAME_TO_TYPE_MAP", [])
    remote.RetrieveAccounts(mockApi)


def test_retrieve_transactions_no_cleanup(
    config: MonkeyPatch, mockApi: MagicMock, mockSheet: MagicMock
) -> None:
    with config.context() as c:
        c.setattr(remote.config.GLOBAL, "CLEAN_UP_OLD_TXNS", False)
        remote.RetrieveTransactions(mockApi, mockSheet)


def test_exact_merchant_normalization_avoids_substring_collisions(
    config: MonkeyPatch,
) -> None:
    with config.context() as c:
        c.setattr(
            remote.config.GLOBAL,
            "EXACT_MERCHANT_NORMALIZATION_MAP",
            {"Oo": "Ox Lanzhou Handpulled", "Hgs": "Hgstoday"},
        )
        assert remote._NormalizeMerchant("Oo") == "Ox Lanzhou Handpulled"
        assert remote._NormalizeMerchant("Hgs") == "Hgstoday"
        assert remote._NormalizeMerchant("Google") == "Google"
        assert remote._NormalizeMerchant("Food Mart") == "Food Mart"


def test_clean_txns_ignores_integer_ids_against_string_dataframe(
    config: MonkeyPatch,
) -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-03-14",
                "Merchant": "Madison Specs Nj",
                "Amount": -1500.0,
                "Category": "Other Expenses",
                "Account": "Smartly",
                "ID": "100011318281211",
                "Description": "Madison Specs",
            },
            {
                "Date": "2026-03-15",
                "Merchant": "Costco",
                "Amount": -100.0,
                "Category": "Groceries",
                "Account": "Smartly",
                "ID": "999999999999999",
                "Description": "Costco",
            },
        ]
    )

    with config.context() as c:
        c.setattr(remote.config.GLOBAL, "IGNORED_TXNS", [100011318281211])
        cleaned = remote._cleanTxns(txns)

    assert list(cleaned["ID"]) == ["999999999999999"]


def test_config_plaid_category_and_merchant_cleanup_rules() -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-10-26",
                "Merchant": "Oo",
                "Amount": -50.0,
                "Category": "Generalmerchandise",
                "Account": "Smartly",
                "ID": "plaid:oo",
                "Description": "Ox9 Lanzhou Handpulled",
            },
            {
                "Date": "2026-10-26",
                "Merchant": "Hgs",
                "Amount": -220.0,
                "Category": "Homeimprovement",
                "Account": "Smartly",
                "ID": "plaid:hgs",
                "Description": "Sp Hgstoday Hgstoday",
            },
            {
                "Date": "2026-08-20",
                "Merchant": "Pamf Pa",
                "Amount": -150.04,
                "Category": "Medical",
                "Account": "Smartly",
                "ID": "plaid:pamf",
                "Description": "Pamf Pa Online Bill Pa",
            },
            {
                "Date": "2026-12-08",
                "Merchant": "Tubetahoe",
                "Amount": -52.13,
                "Category": "Medical",
                "Account": "Smartly",
                "ID": "plaid:tube",
                "Description": "Fsptube Tahoe South Lake Ta",
            },
            {
                "Date": "2026-11-24",
                "Merchant": "The Bunny Hive Mtv Thebunny",
                "Amount": -296.10,
                "Category": "Generalmerchandise",
                "Account": "Smartly",
                "ID": "plaid:bunny",
                "Description": "The Bunny Hive Mtv Thebunnyhive",
            },
            {
                "Date": "2026-11-16",
                "Merchant": "Mint Mobile",
                "Amount": -82.93,
                "Category": "Transportation",
                "Account": "Platinum Card Luis",
                "ID": "plaid:mint",
                "Description": "Mint Mobile",
            },
            {
                "Date": "2026-06-16",
                "Merchant": "El Camino Real",
                "Amount": -60.96,
                "Category": "Transportation",
                "Account": "Smartly",
                "ID": "emp:elcamino",
                "Description": "El Camino Real",
            },
            {
                "Date": "2026-11-10",
                "Merchant": "Pedro Aguilar Narez Fr",
                "Amount": -6.80,
                "Category": "Transferout",
                "Account": "Smartly",
                "ID": "plaid:pedro",
                "Description": "Pedro Aguilar Narez Fr",
            },
            {
                "Date": "2026-11-10",
                "Merchant": "Online Transfer To Startone Trust Account",
                "Amount": -10000.0,
                "Category": "Transferout",
                "Account": "Chase Joint Checking",
                "ID": "plaid:xfer",
                "Description": "Online Transfer",
            },
            {
                "Date": "2026-12-11",
                "Merchant": "Healthequity Inchealthequi Dec",
                "Amount": 3500.0,
                "Category": "Healthcare",
                "Account": "Starone Savings",
                "ID": "plaid:hsa",
                "Description": "Healthequity",
            },
            {
                "Date": "2026-10-01",
                "Merchant": "Pending Payment",
                "Amount": 38.55,
                "Category": "Loanpayments",
                "Account": "Card",
                "ID": "plaid:loanpay",
                "Description": "Pending Payment",
            },
            {
                "Date": "2026-12-01",
                "Merchant": "Random Bistro",
                "Amount": -45.0,
                "Category": "Foodanddrink",
                "Account": "Smartly",
                "ID": "plaid:food",
                "Description": "Random Bistro",
            },
        ]
    )

    cleaned = remote._cleanTxns(remote.ApplyCategoryRules(txns))

    assert list(cleaned["ID"]) == [
        "plaid:oo",
        "plaid:hgs",
        "plaid:pamf",
        "plaid:tube",
        "plaid:bunny",
        "plaid:mint",
        "emp:elcamino",
        "plaid:pedro",
        "plaid:food",
    ]
    assert list(cleaned["Merchant"]) == [
        "Ox Lanzhou Handpulled",
        "Hgstoday",
        "Palo Alto Medical Foundation",
        "Tubetahoe",
        "The Bunny Hive",
        "Mint Mobile",
        "El Camino Real",
        "Pedro Aguilar",
        "Random Bistro",
    ]
    assert list(cleaned["Category"]) == [
        "Food/Dining Restaurants",
        "Meal Delivery",
        "Healthcare",
        "Entertainment",
        "Education",
        "Utilities",
        "Healthcare",
        "Groceries",
        "Food/Dining Restaurants",
    ]


def test_categorization_word_boundaries_normalization_and_real_expenses() -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "Steakhouse Grill",
                "Amount": -80.0,
                "Category": "Food/Dining Restaurants",
                "Account": "Card",
                "ID": "plaid:1",
                "Description": "Steakhouse Grill",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Seattle Mariners",
                "Amount": -50.0,
                "Category": "Entertainment",
                "Account": "Card",
                "ID": "plaid:2",
                "Description": "Seattle Mariners",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Photo Studio",
                "Amount": -120.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:3",
                "Description": "Photo Studio",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Steamboat Ski Resort",
                "Amount": -200.0,
                "Category": "Travel",
                "Account": "Card",
                "ID": "plaid:4",
                "Description": "Steamboat Ski Resort",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Oura Ring CA",
                "Amount": -6.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:5",
                "Description": "Oura Ring CA",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "SQ *Oura Ring",
                "Amount": -6.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:6",
                "Description": "SQ *Oura Ring",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "ExxonMobil",
                "Amount": -45.0,
                "Category": "Transportation",
                "Account": "Card",
                "ID": "plaid:7",
                "Description": "ExxonMobil",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "TJ Maxx",
                "Amount": -35.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:8",
                "Description": "TJ Maxx",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Turbotax",
                "Amount": -89.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:9",
                "Description": "Turbotax",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "PAYPAL *EBAY",
                "Amount": -45.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:10",
                "Description": "PAYPAL *EBAY",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Food Bank Donation",
                "Amount": -100.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:11",
                "Description": "Food Bank Donation",
            },
            {
                "Date": "2026-06-01",
                "Merchant": "Generic Wire",
                "Amount": -500.0,
                "Category": "Transferout",
                "Account": "Card",
                "ID": "plaid:12",
                "Description": "Generic Wire",
            },
        ]
    )

    cleaned = remote._cleanTxns(remote.ApplyCategoryRules(txns))
    by_id = cleaned.set_index("ID")

    assert by_id.loc["plaid:1", "Category"] == "Food/Dining Restaurants"
    assert by_id.loc["plaid:2", "Category"] == "Entertainment"
    assert by_id.loc["plaid:3", "Category"] == "Services/Other"
    assert by_id.loc["plaid:4", "Merchant"] == "Steamboat Ski Resort"
    assert by_id.loc["plaid:4", "Category"] == "Travel"
    assert by_id.loc["plaid:5", "Category"] == "Healthcare"
    assert by_id.loc["plaid:6", "Category"] == "Healthcare"
    assert by_id.loc["plaid:7", "Merchant"] == "Exxonmobil"
    assert by_id.loc["plaid:8", "Merchant"] == "Tj Maxx"
    assert by_id.loc["plaid:8", "Category"] == "Shopping"
    assert by_id.loc["plaid:9", "Category"] == "Financial Fees"
    assert by_id.loc["plaid:10", "Category"] == "Shopping"
    assert by_id.loc["plaid:11", "Category"] == "Services/Other"
    assert "plaid:12" not in by_id.index


def test_sheet_overrides_apply_by_id_merchant_and_ignored(mocker) -> None:
    overrides_df = pd.DataFrame(
        [
            {
                "ID": "plaid:1",
                "Merchant": "Custom Merchant",
                "Category": "Education",
                "Ignored": "",
            },
            {
                "ID": "",
                "Merchant": "Coffee Lab",
                "Category": "Food/Dining Coffee/Cafes",
                "Ignored": "",
            },
            {
                "ID": "plaid:3",
                "Merchant": "",
                "Category": "",
                "Ignored": "true",
            },
        ]
    )
    sheet = mocker.MagicMock()
    sheet.worksheet_by_title.return_value.get_as_df.return_value = overrides_df

    loaded = remote.load_sheet_overrides(sheet)
    txns = pd.DataFrame(
        [
            {
                "Date": "2026-06-01",
                "Merchant": "Orig",
                "Amount": -10.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:1",
                "Description": "Orig",
            },
            {
                "Date": "2026-06-02",
                "Merchant": "Coffee Lab",
                "Amount": -5.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "plaid:2",
                "Description": "Coffee Lab",
            },
            {
                "Date": "2026-06-03",
                "Merchant": "Hide Me",
                "Amount": -20.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:3",
                "Description": "Hide Me",
            },
        ]
    )
    result = remote.apply_sheet_overrides(txns, loaded)

    assert result["ID"].tolist() == ["plaid:1", "plaid:2"]
    assert result.loc[0, "Merchant"] == "Custom Merchant"
    assert result.loc[0, "Category"] == "Education"
    assert result.loc[1, "Category"] == "Food/Dining Coffee/Cafes"


def test_load_sheet_overrides_missing_tab_is_graceful_noop(mocker) -> None:
    sheet = mocker.MagicMock()
    sheet.worksheet_by_title.side_effect = KeyError("Overrides")
    loaded = remote.load_sheet_overrides(sheet)
    assert loaded.empty


def test_update_google_sheet_drop_guard_and_append_mode(mocker) -> None:
    sheet = mocker.MagicMock()
    ws = mocker.MagicMock()
    sheet.worksheet_by_title.return_value = ws
    small_df = pd.DataFrame([{"Date": "2026-06-01", "ID": "1"}])

    with pytest.raises(utils.ScraperError, match="Refusing to overwrite"):
        remote.UpdateGoogleSheet(
            sheet,
            small_df,
            None,
            mark_scrape_success=False,
            previous_transaction_count=200,
        )
    ws.set_dataframe.assert_not_called()

    remote.UpdateGoogleSheet(
        sheet,
        small_df,
        None,
        mark_scrape_success=False,
        previous_transaction_count=200,
        allow_row_drop=True,
    )
    ws.set_dataframe.assert_called_once()

    ws.reset_mock()
    append_df = pd.DataFrame(
        [
            {
                "Date": "2026-06-02",
                "Merchant": "=HYPERLINK()",
                "Amount": -5.0,
                "Category": "Shopping",
                "Account": "Card",
                "ID": "plaid:new",
                "Description": "+123",
            }
        ]
    )
    remote.UpdateGoogleSheet(
        sheet,
        append_df,
        None,
        mark_scrape_success=False,
        append_only_rows=append_df,
    )
    ws.append_table.assert_called_once()
    appended_row = ws.append_table.call_args.args[0][0]
    assert appended_row[1] == "'=HYPERLINK()"
    assert appended_row[6] == "'+123"


def test_log_categorization_audit_reports_counts(caplog) -> None:
    df = pd.DataFrame(
        [
            {"Category": "Uncategorized"},
            {"Category": "Services/Other"},
            {"Category": "Groceries"},
        ]
    )
    with caplog.at_level("INFO", logger="remote"):
        summary = remote.log_categorization_audit(df, ignored_count=4)
    assert summary == {
        "total": 3,
        "uncategorized": 1,
        "services_other": 1,
        "ignored": 4,
    }
    assert "uncategorized=1 services_other=1 ignored=4" in caplog.text


def test_real_config_consolidates_legacy_categories_and_fixes_merchants() -> None:
    txns = pd.DataFrame(
        [
            {
                "Date": "2023-05-01",
                "Merchant": "Local Bistro",
                "Amount": -40.0,
                "Category": "Restaurants",
                "Account": "Card",
                "ID": "legacy:1",
                "Description": "Local Bistro",
            },
            {
                "Date": "2023-05-02",
                "Merchant": "Union Cupertino",
                "Amount": -55.0,
                "Category": "Gas Fuel",
                "Account": "Card",
                "ID": "legacy:2",
                "Description": "Union Cupertino",
            },
            {
                "Date": "2024-07-16",
                "Merchant": "Alpdidi Taxi Shanghai",
                "Amount": -12.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "legacy:3",
                "Description": "Alpdidi Taxi Shanghai",
            },
            {
                "Date": "2025-05-31",
                "Merchant": "Best Buy",
                "Amount": -21.89,
                "Category": "Electronics",
                "Account": "Card",
                "ID": "legacy:4",
                "Description": "Best Buy",
            },
            {
                "Date": "2022-01-22",
                "Merchant": "Blueapron",
                "Amount": -62.10,
                "Category": "Uncategorized",
                "Account": "Card",
                "ID": "legacy:5",
                "Description": "Blueapron Order City",
            },
            {
                "Date": "2021-11-27",
                "Merchant": "Kirin Court Chinese Ric",
                "Amount": -180.0,
                "Category": "Services/Other",
                "Account": "Card",
                "ID": "legacy:6",
                "Description": "Kirin Court Chinese Richardson Tx",
            },
            {
                "Date": "2019-05-16",
                "Merchant": "Wealthfront Inc Edi Pym",
                "Amount": -500.0,
                "Category": "Auto Insurance",
                "Account": "Ally Luis Personal Checking",
                "ID": "legacy:7",
                "Description": "Wealthfront Inc Edi Pym",
            },
            {
                "Date": "2016-04-25",
                "Merchant": "Citirds",
                "Amount": -600.0,
                "Category": "Gift",
                "Account": "Ally Luis Personal Checking",
                "ID": "legacy:8",
                "Description": "Citi Cards",
            },
        ]
    )

    cleaned = remote._cleanTxns(remote.ApplyCategoryRules(txns))
    by_id = cleaned.set_index("ID")

    assert by_id.loc["legacy:1", "Category"] == "Food/Dining Restaurants"
    assert by_id.loc["legacy:2", "Category"] == "Transportation"
    assert by_id.loc["legacy:3", "Category"] == "Transportation"
    assert by_id.loc["legacy:4", "Category"] == "Shopping"
    assert by_id.loc["legacy:5", "Category"] == "Meal Delivery"
    assert by_id.loc["legacy:6", "Category"] == "Food/Dining Restaurants"
    assert "legacy:7" not in by_id.index
    assert "legacy:8" not in by_id.index
