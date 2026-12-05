"""Checks that quoted words were said in the turn the model names. No model."""

import re
from collections.abc import Sequence

from insights.redact import redact
from insights.schemas import MAX_TURN_ID, MAX_WORDS, QuoteCheck

_CURLY = str.maketrans("‘’“”", "''\"\"")
_TURN_ID = re.compile(r"t(0|[1-9][0-9]{0,5})")  # only ids as we write them: "t01" names no turn


def normalise(text: str) -> str:
    return " ".join(text.translate(_CURLY).casefold().split())


def turn_index(turn_id: str, count: int) -> int | None:
    """List position of a turn id such as "t3", or None when no turn of `count` has it."""
    match = _TURN_ID.fullmatch(turn_id)
    return int(match[1]) if match and int(match[1]) < count else None


def _why(turn_id: str, words: str, texts: Sequence[str]) -> str | None:
    said = normalise(words)
    if not said:
        return "no quote given"
    index = turn_index(turn_id, len(texts))
    if index is None:
        return "no turn has this id"
    turn = normalise(texts[index])
    if len(said.split()) == 1 and said != turn:
        return "one word is only a quote when it is the whole turn"
    # Whole words only: "arged tw" is not a quote of "charged twice", nor "t tell" of "can't tell".
    found = re.search(rf"(?<!\w)(?<!\w'){re.escape(said)}(?!\w)(?!'\w)", turn)
    return None if found else "these words are not in that turn"


def check(turn_id: str, words: str, texts: Sequence[str]) -> QuoteCheck:
    why = _why(turn_id, words, texts)
    # Redact before cutting: a cut number could slip past redact().
    return QuoteCheck(
        turn=redact(turn_id)[:MAX_TURN_ID], words=redact(words)[:MAX_WORDS], ok=why is None, why=why
    )
