from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

_SPACES = " \u00a0\u2007\u2009\u202f"
_QUOTES = "'\u2019\u02bc"
_AMOUNT = re.compile(rf"\d{{1,3}}(?:[{_SPACES}{_QUOTES}]\d{{3}})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)*|(?<![\w.,])\.\d\d(?!\d)")
_SPLIT_CENTS = re.compile(r"(\d)\s?[€£$]\s?(\d{2})(?!\d)")
_NOT_A_PRICE = re.compile(r"\s*(?:%|percent\b|x\s)", re.I)
_NEGATIVE = re.compile(r"(?:^|[^\d\s])\s*[-\u2212][^\d\s]{0,3}\s?$")
_ISO_CODE = re.compile(r"(?<![A-Z])([A-Z]{3})(?![A-Z])")

CURRENCIES = frozenset(
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB "
    "EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HRK HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA "
    "MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC "
    "SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XOF XPF YER ZAR ZMW ZWG".split()
)
_NO_DECIMALS = frozenset("BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX VND VUV XAF XOF XPF".split())
_THREE_DECIMALS = frozenset("BHD IQD JOD KWD LYD OMR TND".split())
_COMMA_CURRENCIES = frozenset("ALL ARS BAM BGN BRL BYN CLP COP CZK DKK EUR HRK HUF IDR ISK MKD NOK PLN PYG RON RSD RUB SEK TRY UAH UYU VND".split())
_COMMA_LANGUAGES = frozenset("az be bg bs ca cs da de el es et eu fi fr gl hr hu hy id is it ka kk lt lv mk nb nl nn no pl pt ro ru sk sl sq sr sv tr uk vi".split())
_POINT_REGIONS = frozenset("CH DO GT HN LI MX NI PA PE PR SV US".split())

_REGION_CURRENCY = {
    "AR": "ARS",
    "AU": "AUD",
    "BR": "BRL",
    "CA": "CAD",
    "CH": "CHF",
    "CL": "CLP",
    "CN": "CNY",
    "CO": "COP",
    "DK": "DKK",
    "GB": "GBP",
    "HK": "HKD",
    "IN": "INR",
    "IS": "ISK",
    "JP": "JPY",
    "MX": "MXN",
    "NO": "NOK",
    "NZ": "NZD",
    "SE": "SEK",
    "SG": "SGD",
    "TW": "TWD",
    "UK": "GBP",
    "US": "USD",
    "UY": "UYU",
}
_LANGUAGE_CURRENCY = {"da": "DKK", "is": "ISK", "ja": "JPY", "nb": "NOK", "nn": "NOK", "no": "NOK", "sv": "SEK", "zh": "CNY"}
_SYMBOLS = (
    (re.compile(r"(?<![A-Za-z])US\s?\$"), "USD"),
    (re.compile(r"(?<![A-Za-z])(?:CA|C)\s?\$"), "CAD"),
    (re.compile(r"(?<![A-Za-z])(?:AU|A)\s?\$"), "AUD"),
    (re.compile(r"(?<![A-Za-z])NZ\s?\$"), "NZD"),
    (re.compile(r"(?<![A-Za-z])HK\s?\$"), "HKD"),
    (re.compile(r"(?<![A-Za-z])NT\s?\$"), "TWD"),
    (re.compile(r"(?<![A-Za-z])(?:MX|Mex)\s?\$"), "MXN"),
    (re.compile(r"(?<![A-Za-z])S\s?\$"), "SGD"),
    (re.compile(r"(?<![A-Za-z])R\s?\$"), "BRL"),
    (re.compile(r"€"), "EUR"),
    (re.compile(r"£"), "GBP"),
    (re.compile(r"₹|\bRs\.?(?=\s?\d)"), "INR"),
    (re.compile(r"₽|\bруб", re.I), "RUB"),
    (re.compile(r"₩|원"), "KRW"),
    (re.compile(r"₺|\bTL\b"), "TRY"),
    (re.compile(r"₪"), "ILS"),
    (re.compile(r"₫"), "VND"),
    (re.compile(r"฿"), "THB"),
    (re.compile(r"₴|\bгрн", re.I), "UAH"),
    (re.compile(r"₦"), "NGN"),
    (re.compile(r"₱"), "PHP"),
    (re.compile(r"\bzł", re.I), "PLN"),
    (re.compile(r"\bKč", re.I), "CZK"),
    (re.compile(r"\bFt\b"), "HUF"),
    (re.compile(r"\bRM(?=\s?\d)"), "MYR"),
    (re.compile(r"\bRp\.?(?=\s?\d)"), "IDR"),
    (re.compile(r"円"), "JPY"),
)
_DOLLARS = frozenset("ARS AUD CAD CLP COP HKD MXN NZD SGD TWD USD UYU".split())


class Price(NamedTuple):
    amount: float
    currency: str | None


def _split_locale(locale: str | None) -> tuple[str, str]:
    """Lowercase language and uppercase region of a tag such as ``pt-BR`` or ``de_CH``."""
    parts = re.split(r"[-_]", (locale or "").strip())
    region = next((p.upper() for p in parts[1:] if len(p) == 2), "")
    return parts[0].lower(), region


def _region_currency(locale: str | None, default: str | None = None) -> str | None:
    language, region = _split_locale(locale)
    return _REGION_CURRENCY.get(region) or _LANGUAGE_CURRENCY.get(language) or default


def currency_code(value: object, locale: str | None = None) -> str | None:
    """ISO 4217 code of a code, symbol or price text.
    @param locale str - settles symbols several currencies share, such as ``$`` and ``kr``
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()[:200]
    if text.upper() in CURRENCIES:
        return text.upper()
    for match in _ISO_CODE.finditer(text):
        if match[1] in CURRENCIES:
            return match[1]
    for pattern, code in _SYMBOLS:
        if pattern.search(text):
            return code
    if "$" in text:
        local = _region_currency(locale, "USD")
        return local if local in _DOLLARS else "USD"
    if "\u00a5" in text or "\uffe5" in text:
        return "CNY" if _region_currency(locale) == "CNY" else "JPY"
    if re.search(r"\bkr\b", text, re.I):
        local = _region_currency(locale)
        return local if local in ("SEK", "NOK", "DKK", "ISK") else None
    return None


def _uses_comma(locale: str | None, currency: str | None) -> bool:
    """Whether prices of a locale, or of a currency when the locale is unknown, have a decimal comma."""
    language, region = _split_locale(locale)
    if language:
        return language in _COMMA_LANGUAGES and region not in _POINT_REGIONS
    return currency in _COMMA_CURRENCIES


def _ascii_digits(text: str) -> str:
    """Arabic, Persian, full-width and other digits and separators as ASCII."""
    text = text.translate({0x066B: ".", 0x066C: ",", 0xFF0C: ",", 0xFF0E: "."})
    return "".join(str(unicodedata.digit(ch)) if not ch.isascii() and unicodedata.digit(ch, None) is not None else ch for ch in text)


def _to_decimal(token: str, locale: str | None, currency: str | None) -> Decimal | None:
    """Value of a number whose separators may mark either thousands or decimals."""
    token = re.sub(rf"[{_SPACES}{_QUOTES}]", "", token)
    marks = [ch for ch in token if ch in ".,"]
    decimal = ""
    if marks:
        last = marks[-1]
        digits_after = len(token) - token.rfind(last) - 1
        if len(set(marks)) == 2:
            decimal = last
        elif len(marks) == 1:
            local = "," if _uses_comma(locale, currency) else "."
            is_group = digits_after == 3 and token[0] != "0" and token.index(last) <= 3
            if not is_group or currency in _THREE_DECIMALS or (last == local and currency not in _NO_DECIMALS):
                decimal = last
    whole, _, fraction = token.rpartition(decimal) if decimal else (token, "", "")
    whole = re.sub(r"[.,]", "", whole)
    try:
        return Decimal(f"{whole or 0}.{fraction or 0}")
    except InvalidOperation:
        return None


def parse_price(value: object, *, currency: str | None = None, locale: str | None = None) -> Price | None:
    """Read the first price in a number or text, whatever separators its locale uses.
    @param currency str - ISO code used when the text names none
    @param locale str - language tag of the page, for ambiguous separators and symbols
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Price(float(value), currency) if 0 <= value < 10**12 else None
    if not isinstance(value, str):
        return None
    text = _SPLIT_CENTS.sub(r"\1.\2", found := _ascii_digits(value[:500]))
    code = currency_code(found, locale) or currency
    for match in _AMOUNT.finditer(text):
        if _NOT_A_PRICE.match(text, match.end()) or _NEGATIVE.search(text[: match.start()]):
            continue
        amount = _to_decimal(match[0], locale, code)
        if amount is not None and amount < Decimal(10) ** 12:
            return Price(float(amount), code)
    return None


def amounts_in(text: str, locale: str | None = None) -> set[float]:
    """Every number in a text, read as prices of the given locale."""
    found = (_to_decimal(match[0], locale, None) for match in _AMOUNT.finditer(_ascii_digits(text)))
    return {float(amount) for amount in found if amount is not None}
