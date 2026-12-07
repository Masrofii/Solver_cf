"""/split argument parsing: country can appear anywhere after the count."""
from __future__ import annotations

from gologin_farm.telegram_bot import parse_split_args


CFG = {
    "proxy": {"a_shape": {"countries": ["US", "GB", "DE", "JP"]}},
    "panel": {"default_duration_days": 30, "mb_per_proxy": 100.0},
}


def test_count_only():
    count, name, days, limit, country = parse_split_args(["5"], CFG)
    assert count == 5
    assert name.startswith("buyer_random_")
    assert days == 30
    assert limit == 500.0
    assert country is None


def test_count_and_country():
    count, name, days, limit, country = parse_split_args(["5", "DE"], CFG)
    assert count == 5
    assert country == "DE"
    assert name.startswith("buyer_DE_")
    assert days == 30
    assert limit == 500.0


def test_country_after_name():
    count, name, days, limit, country = parse_split_args(["5", "Buyer", "DE"], CFG)
    assert count == 5
    assert name == "Buyer"
    assert country == "DE"
    assert days == 30


def test_country_last_with_all_options():
    count, name, days, limit, country = parse_split_args(
        ["7", "VIP", "14", "2000", "JP"], CFG
    )
    assert count == 7
    assert name == "VIP"
    assert days == 14
    assert limit == 2000.0
    assert country == "JP"


def test_two_letter_name_is_not_country():
    _, name, _, _, country = parse_split_args(["2", "Jo", "30"], CFG)
    assert name == "Jo"
    assert country is None


def test_unlimited_days():
    _, _, days, _, _ = parse_split_args(["3", "Buyer", "unlimited", "US"], CFG)
    assert days == 0
