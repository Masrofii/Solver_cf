"""
Country code normalization for every user-facing picker and API.

Users type what they know: "DU" for Dubai, "UK" for the United Kingdom,
"USA" for the States. The A-shape provider only understands ISO-3166-1
alpha-2 codes, so anything that is not normalized before minting produces
hundreds of dead proxies under a country that does not exist (the old
`/extractgb 20 DU` failure: 1,440 minted lines, zero working exits).

One table, one validator. Everything that accepts a country goes through
`normalize_country()`.
"""
from __future__ import annotations

# ISO 3166-1 alpha-2 (official assignments only).
ISO_CODES: frozenset[str] = frozenset(
    """
    AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ
    BA BB BD BE BF BG BH BI BJ BL BM BN BO BQ BR BS BT BV BW BY BZ
    CA CC CD CF CG CH CI CK CL CM CN CO CR CU CV CW CX CY CZ
    DE DJ DK DM DO DZ
    EC EE EG EH ER ES ET
    FI FJ FK FM FO FR
    GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY
    HK HM HN HR HT HU
    ID IE IL IM IN IO IQ IR IS IT
    JE JM JO JP
    KE KG KH KI KM KN KP KR KW KY KZ
    LA LB LC LI LK LR LS LT LU LV LY
    MA MC MD ME MF MG MH MK ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ
    NA NC NE NF NG NI NL NO NP NR NU NZ
    OM
    PA PE PF PG PH PK PL PM PN PR PS PT PW PY
    QA
    RE RO RS RU RW
    SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ
    TC TD TF TG TH TJ TK TL TM TN TO TR TT TV TW TZ
    UA UG UM US UY UZ
    VA VC VE VG VI VN VU
    WF WS
    YE YT
    ZA ZM ZW
    """.split()
)

# Anything a human is likely to type -> ISO code.
ALIASES: dict[str, str] = {
    # Gulf / Middle East
    "DU": "AE",          # Dubai (common mistake: DU is not a country code)
    "DXB": "AE",
    "DUBAI": "AE",
    "UAE": "AE",
    "EMIRATES": "AE",
    "ABUDHABI": "AE",
    "KSA": "SA",
    "SAUDI": "SA",
    "RIYADH": "SA",
    "DOHA": "QA",
    "QATAR": "QA",
    "KUWAIT": "KW",
    "MANAMA": "BH",
    "BAHRAIN": "BH",
    "MUSCAT": "OM",
    "OMAN": "OM",
    "TELAVIV": "IL",
    "ISRAEL": "IL",
    # Common abbreviations
    "UK": "GB",
    "GBR": "GB",
    "ENG": "GB",
    "LONDON": "GB",
    "USA": "US",
    "US": "US",
    "AMERICA": "US",
    "NYC": "US",
    "NEWYORK": "US",
    "CANADA": "CA",
    "TORONTO": "CA",
    "MEXICO": "MX",
    "BRAZIL": "BR",
    "SAOPAULO": "BR",
    "ARGENTINA": "AR",
    "GERMANY": "DE",
    "DEU": "DE",
    "BERLIN": "DE",
    "FRANCE": "FR",
    "FRA": "FR",
    "PARIS": "FR",
    "SPAIN": "ES",
    "ESP": "ES",
    "MADRID": "ES",
    "ITALY": "IT",
    "ITA": "IT",
    "MILAN": "IT",
    "NETHERLANDS": "NL",
    "HOLLAND": "NL",
    "AMSTERDAM": "NL",
    "POLAND": "PL",
    "SWEDEN": "SE",
    "NORWAY": "NO",
    "DENMARK": "DK",
    "FINLAND": "FI",
    "IRELAND": "IE",
    "PORTUGAL": "PT",
    "ROMANIA": "RO",
    "TURKEY": "TR",
    "TURKIYE": "TR",
    "ISTANBUL": "TR",
    "RUSSIA": "RU",
    "RUS": "RU",
    "UKRAINE": "UA",
    "JAPAN": "JP",
    "JPN": "JP",
    "TOKYO": "JP",
    "SOUTHKOREA": "KR",
    "KOREA": "KR",
    "CHINA": "CN",
    "HONGKONG": "HK",
    "HK": "HK",
    "SINGAPORE": "SG",
    "SGP": "SG",
    "MALAYSIA": "MY",
    "INDONESIA": "ID",
    "THAILAND": "TH",
    "VIETNAM": "VN",
    "PHILIPPINES": "PH",
    "INDIA": "IN",
    "MUMBAI": "IN",
    "PAKISTAN": "PK",
    "BANGLADESH": "BD",
    "AUSTRALIA": "AU",
    "AUS": "AU",
    "SYDNEY": "AU",
    "NEWZEALAND": "NZ",
    "SOUTHAFRICA": "ZA",
    "EGYPT": "EG",
    "CAIRO": "EG",
    "NIGERIA": "NG",
    "KENYA": "KE",
    "MOROCCO": "MA",
    "COLOMBIA": "CO",
    "CHILE": "CL",
    "CZECHIA": "CZ",
    "CZECH": "CZ",
    "GREECE": "GR",
    "CROATIA": "HR",
    "HUNGARY": "HU",
    "BULGARIA": "BG",
    "SERBIA": "RS",
    "SLOVAKIA": "SK",
    "LATVIA": "LV",
    "LITHUANIA": "LT",
    "ESTONIA": "EE",
    "AUSTRIA": "AT",
    "SWITZERLAND": "CH",
    "BELGIUM": "BE",
}

_RANDOM_TOKENS = {"", "*", "RANDOM", "ANY", "ALL", "MIX", "MIXED", "GLOBAL"}


def normalize_country(value: str | None) -> str | None:
    """Return an ISO-3166 alpha-2 code, or None for random/empty.

    Raises ValueError with a human-readable message for unknown values so the
    bot/panel can tell the operator instead of minting dead stock.
    """
    raw = str(value or "").strip().upper()
    compact = "".join(ch for ch in raw if ch.isalnum())
    if compact in _RANDOM_TOKENS or raw in _RANDOM_TOKENS:
        return None
    code = ALIASES.get(compact, compact)
    if len(code) != 2 or code not in ISO_CODES:
        raise ValueError(
            f"Unknown country '{value}'. Use a 2-letter ISO code — "
            "e.g. AE (Dubai/UAE), GB (UK), US, DE, FR, SA, QA."
        )
    return code


def is_valid_country(code: str | None) -> bool:
    raw = str(code or "").strip().upper()
    return len(raw) == 2 and raw in ISO_CODES


def country_label(code: str | None) -> str:
    """Stable label for logs and messages ('random' when unset)."""
    if not code:
        return "random"
    code = str(code).strip().upper()
    return code if is_valid_country(code) else "random"
