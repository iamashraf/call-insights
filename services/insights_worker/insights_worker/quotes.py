"""Checks that quoted words were said in the turn the model names. No model."""

import re
from collections.abc import Sequence

from insights.redact import redact
from insights.schemas import MAX_TURN_ID, MAX_WORDS, QuoteCheck

_CURLY = str.maketrans("‘’“”", "''\"\"")
_TURN_ID = re.compile(r"t([0-9]{1,6})")


def normalise(text: str) -> str:
    return " ".join(text.translate(_CURLY).casefold().split())


def _why(turn_id: str, words: str, texts: Sequence[str]) -> str | None:
    said = normalise(words)
    if not said:
        return "no quote given"
    match = _TURN_ID.fullmatch(turn_id)
    if not match or int(match[1]) >= len(texts):
        return "no turn has this id"
    turn = normalise(texts[int(match[1])])
    if len(said.split()) == 1 and said != turn:
        return "one word is only a quote when it is the whole turn"
    return None if said in turn else "these words are not in that turn"


def check(turn_id: str, words: str, texts: Sequence[str]) -> QuoteCheck:
    why = _why(turn_id, words, texts)
    # Redact before cutting: a cut number could slip past redact().
    return QuoteCheck(
        turn=redact(turn_id)[:MAX_TURN_ID], words=redact(words)[:MAX_WORDS], ok=why is None, why=why
    )
