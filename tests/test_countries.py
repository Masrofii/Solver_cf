"""Country normalization: user input must never mint dead inventory."""
from __future__ import annotations

import pytest

from gologin_farm.countries import (
    country_label,
    is_valid_country,
    normalize_country,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("DU", "AE"),
        ("dubai", "AE"),
        ("UAE", "AE"),
        ("AE", "AE"),
        ("uk", "GB"),
        ("GBR", "GB"),
        ("USA", "US"),
        ("us", "US"),
        ("de", "DE"),
        ("  fr  ", "FR"),
    ],
)
def test_normalize_country_aliases(raw: str, expected: str) -> None:
    assert normalize_country(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "random", "ANY", "*", "all"])
def test_normalize_country_random_tokens(raw: str | None) -> None:
    assert normalize_country(raw) is None


@pytest.mark.parametrize("raw", ["ZZ", "DUU", "X", "Atlantis", "1A"])
def test_normalize_country_rejects_unknown(raw: str) -> None:
    with pytest.raises(ValueError, match="Unknown country"):
        normalize_country(raw)


def test_is_valid_country_and_label() -> None:
    assert is_valid_country("AE")
    assert not is_valid_country("DU")
    assert country_label("AE") == "AE"
    assert country_label(None) == "random"
    assert country_label("DU") == "random"
