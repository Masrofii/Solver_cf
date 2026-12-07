from __future__ import annotations

import pytest

from gologin_farm.code_fetch import _extract_otp


@pytest.mark.parametrize("text,expected", [
    ("Your code is 123456", "123456"),
    ("OTP: 7890", "7890"),
    ("verification 99887766", "99887766"),
    ("PIN 4567", "4567"),
    ("Use this code: 001122", "001122"),
    ("no code here", None),
    ("Your verification code: 55443322", "55443322"),
    ("Enter OTP 112233 to verify", "112233"),
])
def test_extract_otp(text, expected):
    result = _extract_otp(text)
    assert result == expected


def test_extract_otp_fallback_six_digit():
    # No keyword match, falls back to first standalone 6-digit number
    result = _extract_otp("Hello 345678 goodbye")
    assert result == "345678"


def test_extract_otp_no_match_short():
    # 3-digit numbers don't match
    result = _extract_otp("Call us at 123 for help")
    assert result is None
