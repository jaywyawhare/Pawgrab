import pytest

from pawgrab.engine.price import currency_code, parse_price


@pytest.mark.parametrize(
    ("text", "locale", "currency", "expected"),
    [
        ("$1,299.00", "en", None, (1299.0, "USD")),
        (".99", "en", "USD", (0.99, "USD")),
        ("Rs.50", "en", None, (50.0, "INR")),
        ("1.299,00 €", "de", None, (1299.0, "EUR")),
        ("1\u202f299,00\u00a0€", "fr-FR", None, (1299.0, "EUR")),
        ("1.299", "de", "EUR", (1299.0, "EUR")),
        ("29.990", "es-CL", "CLP", (29990.0, "CLP")),
        ("29.990", "en", "USD", (29.99, "USD")),
        ("12.500000", "en", "USD", (12.5, "USD")),
        ("CHF 1\u2019299.\u2013", "de-CH", None, (1299.0, "CHF")),
        ("₹1,29,999", "en-IN", None, (129999.0, "INR")),
        ("KWD 1.299", "en", None, (1.299, "KWD")),
        ("\u0661\u066c\u0662\u0669\u0669\u066b\u0665\u0660", "ar", "SAR", (1299.5, "SAR")),
        ("¥12,800", "ja", None, (12800.0, "JPY")),
        ("R$ 1.234,56", "pt-BR", None, (1234.56, "BRL")),
        ("1.234.567 ₫", "vi", None, (1234567.0, "VND")),
        ("499:-", "sv", "SEK", (499.0, "SEK")),
        ("12€99", "fr", None, (12.99, "EUR")),
        ("Save 20% now $15", "en", None, (15.0, "USD")),
        ("$10 - $20", "en", None, (10.0, "USD")),
        ("Price - $20", "en", None, (20.0, "USD")),
        ("save -$5, pay $20", "en", None, (20.0, "USD")),
        (0.5, None, "EUR", (0.5, "EUR")),
    ],
)
def test_parse_price(text, locale, currency, expected):
    assert parse_price(text, locale=locale, currency=currency) == expected


@pytest.mark.parametrize("value", ["", "call us", "-$5", None, True, -3, float("nan"), float("inf"), {"price": 3}, "9" * 400])
def test_parse_price_refuses_non_prices(value):
    assert parse_price(value) is None


@pytest.mark.parametrize(
    ("text", "locale", "code"),
    [
        ("$", "en-CA", "CAD"),
        ("$", "en-GB", "USD"),
        ("A$ 5", None, "AUD"),
        ("kr", "nb-NO", "NOK"),
        ("kr", None, None),
        ("¥", "zh-CN", "CNY"),
        ("usd", None, "USD"),
        ("XYZ", None, None),
    ],
)
def test_currency_code_settles_shared_symbols_by_locale(text, locale, code):
    assert currency_code(text, locale) == code
