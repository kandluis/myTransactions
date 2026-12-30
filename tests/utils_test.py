import argparse
from pathlib import Path
import pytest
import config
import utils

from _pytest.monkeypatch import MonkeyPatch


def test_scraper_options_failure() -> None:
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args: argparse.Namespace = parser.parse_args(["--types=invalid"])

    with pytest.raises(utils.ScraperError):
        utils.ScraperOptions.fromArgsAndEnv(args)


def test_scraper_options_defaults(test_env: MonkeyPatch) -> None:
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args = parser.parse_args([])
    assert utils.ScraperOptions.fromArgsAndEnv(args) == utils.ScraperOptions()
    assert utils.ScraperOptions(dry_run=True, scrape_accounts=False).dry_run is True

    del test_env


def test_scraper_option_args(test_env: MonkeyPatch) -> None:
    parser: argparse.ArgumentParser = utils.ConstructArgumentParser()
    args = parser.parse_args(["--types=accounts", "--debug"])
    expected = utils.ScraperOptions(
        scrape_accounts=True, scrape_transactions=False, debug=True
    )
    assert utils.ScraperOptions.fromArgsAndEnv(args) == expected

    args = parser.parse_args(["--types=transactions", "--debug"])
    expected = utils.ScraperOptions(
        scrape_accounts=False, scrape_transactions=True, debug=True
    )
    assert utils.ScraperOptions.fromArgsAndEnv(args) == expected

    del test_env


def test_config_loads_from_non_repo_cwd(monkeypatch: MonkeyPatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    loaded = config.Config()
    assert loaded.WORKSHEET_TITLE == config.GLOBAL.WORKSHEET_TITLE


def test_config_validates_required_keys(tmp_path: Path):
    bad_cfg = tmp_path / "bad.yaml"
    bad_cfg.write_text("WORKSHEET_TITLE: Test\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Missing required config key"):
        config.Config(config_path=bad_cfg)
