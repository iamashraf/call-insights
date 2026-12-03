import pytest
from insights.redact import redact


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("card 4111 1111 1111 1111 ok", "card [CARD] ok"),
        ("card 4111-1111-1111-1111.", "card [CARD]."),
        ("it's 4111, 1111, 1111, 1111", "it's [CARD]"),
        ("not luhn 4111 1111 1111 1112", "not luhn [NUMBER]"),
        ("ssn 123-45-6789", "ssn [SSN]"),
        ("mail jo.hn+x@example.co.uk now", "mail [EMAIL] now"),
        ("call (415) 555-0134 please", "call [PHONE] please"),
        ("call +1 415 555 0134", "call [PHONE]"),
        ("or 555-0134", "or [PHONE]"),
        ("account 88231904 here", "account [NUMBER] here"),
        ("ref AC88231904", "ref AC[NUMBER]"),
        ("card 4111 - 1111 - 1111 - 1111 ok", "card [CARD] ok"),
        ("card 4111\u20131111\u20131111\u20131111", "card [CARD]"),
        ("card 4111 \u2014 1111 \u2014 1111 \u2014 1111", "card [CARD]"),
        ("card 4111/1111/1111/1111", "card [CARD]"),
        ("card 4111 / 1111 / 1111 / 1111", "card [CARD]"),
        ("ssn 123 - 45 - 6789", "ssn [SSN]"),
        ("ssn 123\u201345\u20136789", "ssn [SSN]"),
        ("ssn 123/45/6789", "ssn [SSN]"),
    ],
)
def test_redacts(text: str, expected: str) -> None:
    assert redact(text) == expected
    assert redact(expected) == expected


@pytest.mark.parametrize(
    "text",
    ["I was charged $49.99 twice", "ending in 4412", "5 to 7 days", "December 2, 2026", "plan 300 or 500"],
)
def test_keeps_ordinary_numbers(text: str) -> None:
    assert redact(text) == text


def test_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PII_REDACTION", "off")
    assert redact("123-45-6789") == "123-45-6789"
    monkeypatch.setenv("PII_REDACTION", "nonsense")
    assert redact("123-45-6789") == "[SSN]"
