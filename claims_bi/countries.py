"""Normalize country labels independently of question interpretation."""

COUNTRY_CODES = {
    "brunei": "BN",
    "cambodia": "KH",
    "indonesia": "ID",
    "laos": "LA",
    "malaysia": "MY",
    "myanmar": "MM",
    "philippines": "PH",
    "singapore": "SG",
    "thailand": "TH",
    "timor-leste": "TL",
    "vietnam": "VN",
    "viet nam": "VN",
    "hong kong": "HK",
    "china": "CN",
    "australia": "AU",
    "india": "IN",
    "japan": "JP",
    "united states": "US",
    "united kingdom": "GB",
}
COUNTRY_ALIASES = {
    **COUNTRY_CODES,
    "singaporean": "SG",
    "malaysian": "MY",
    "indonesian": "ID",
    "vietnamese": "VN",
    "thai": "TH",
    "filipino": "PH",
    "australian": "AU",
}
