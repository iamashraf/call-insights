"""PII redaction for transcripts, applied before storage and before the LLM."""

import os
import re

# shortcut: pattern-based; numbers spoken as words ("four one one") and spoken emails
# ("john at example dot com") pass through, add an NER step if real customer audio is used.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+")
# A digit run, allowing up to two separator characters between digits.
_DIGITS = re.compile(r"\+?\(?\d(?:[ .,()\-]{0,2}\d)*")
_SSN = re.compile(r"\d{3}-\d{2}-\d{4}")
_PHONE = re.compile(r"\+.*|\(.*|(?:\d{3}[ .\-])?(?:\d{3}[ .\-])\d{4}")


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (1 + i % 2)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def _digits(match: re.Match[str]) -> str:
    text = match.group()
    digits = "".join(c for c in text if c.isdigit())
    if _SSN.fullmatch(text):
        return "[SSN]"
    if len(digits) < 7:
        return text
    if 13 <= len(digits) <= 19 and _luhn(digits):
        return "[CARD]"
    return "[PHONE]" if _PHONE.fullmatch(text) else "[NUMBER]"


def redact(text: str) -> str:
    """On unless PII_REDACTION=off."""
    if os.environ.get("PII_REDACTION", "on").lower() == "off":
        return text
    return _DIGITS.sub(_digits, _EMAIL.sub("[EMAIL]", text))
