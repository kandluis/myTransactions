import yaml
import pytest

from scripts import generate_keyword_map


def test_format_yaml_map_block_round_trips_special_chars_and_literals() -> None:
    values = {
        "normal key": "Groceries",
        "true": "Shopping",
        "no": "Food/Dining Restaurants",
        "null": "Services/Other",
        "-leading-dash": "Utilities",
        'Joe\'s "Best" Cafe: #1': "Food/Dining Coffee/Cafes",
        r"Back\Slash\1": "Shopping",
        "12345": "Financial",
    }

    rendered = generate_keyword_map.format_yaml_map_block(
        "EXACT_MERCHANT_TO_CATEGORY_MAP", values
    )
    parsed = yaml.safe_load(rendered)

    assert parsed == {"EXACT_MERCHANT_TO_CATEGORY_MAP": values}


def test_replace_config_section_preserves_backslashes_safely() -> None:
    original = (
        "OTHER_KEY: 1\n"
        "EXACT_MERCHANT_TO_CATEGORY_MAP:\n"
        "  old: Shopping\n"
        "NEXT_SECTION:\n"
        "  keep: true\n"
    )
    values = {r"Shop \1 \d \\Test": "Shopping"}

    updated = generate_keyword_map.replace_config_section(
        original, "EXACT_MERCHANT_TO_CATEGORY_MAP", values
    )
    parsed = yaml.safe_load(updated)

    assert parsed["OTHER_KEY"] == 1
    assert parsed["EXACT_MERCHANT_TO_CATEGORY_MAP"] == values
    assert parsed["NEXT_SECTION"] == {"keep": True}


def test_generate_keyword_map_brand_keywords_override_stale_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        generate_keyword_map,
        "load_config_map",
        lambda: {"costco": "StaleCategory", "mycustomshop": "Shopping"},
    )

    result = generate_keyword_map.generate_keyword_map()

    assert result["costco"] == "Groceries"
    assert result["mycustomshop"] == "Shopping"


def test_normalize_preserves_word_boundaries_for_matching() -> None:
    assert generate_keyword_map.normalize("Nurture Life") == "nurture life"
    assert (
        generate_keyword_map.find_keyword_category(
            "Foobar Market", {"foo bar": "Groceries"}
        )
        is None
    )
    assert (
        generate_keyword_map.find_keyword_category(
            "Foo Bar Market", {"foo bar": "Groceries"}
        )
        == "Groceries"
    )


def test_generate_dynamic_keywords_discovers_shared_phrase() -> None:
    merchants = [
        "Blue Bottle Roasters One",
        "Blue Bottle Roasters Two",
        "Unrelated Shop",
    ]
    labels = {
        "Blue Bottle Roasters One": "Food/Dining Coffee/Cafes",
        "Blue Bottle Roasters Two": "Food/Dining Coffee/Cafes",
    }

    expanded = generate_keyword_map.generate_dynamic_keywords({}, merchants, labels)

    assert any(
        "blue bottle" in key and cat == "Food/Dining Coffee/Cafes"
        for key, cat in expanded.items()
    )
    matched, unmatched = generate_keyword_map.compute_coverage(expanded, merchants)
    assert "Blue Bottle Roasters One" in matched
    assert "Blue Bottle Roasters Two" in matched
    assert "Unrelated Shop" in unmatched
