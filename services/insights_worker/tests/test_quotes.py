from insights.schemas import MAX_TURN_ID, MAX_WORDS
from insights_worker.quotes import check, normalise, turn_index


def test_normalise_maps_case_space_and_curly_quotes_only() -> None:
    assert normalise("  ‘A’   “B”,\n c! ") == "'a' \"b\", c!"


def test_case_space_and_curly_quotes_match() -> None:
    texts = ["So you can't tell me when I'll get it back?"]
    assert check("t0", "  SO you CAN’T   tell me", texts).ok


def test_punctuation_changes_still_fail() -> None:
    assert not check("t0", "cant tell me", ["So you can't tell me"]).ok


def test_empty_and_trivial_quotes_fail() -> None:
    texts = ["Not today, I'm afraid.", "Right."]
    assert not check("t0", "", texts).ok and not check("t0", "   ", texts).ok
    assert not check("t0", "today", texts).ok  # one word, not the whole turn
    assert check("t1", "right.", texts).ok  # one word that is the whole turn
    assert check("", "", texts).why == "no quote given"


def test_quote_in_other_turn_or_missing_turn_fails() -> None:
    texts = ["I was charged twice.", "I can refund that."]
    assert not check("t0", "refund that", texts).ok
    assert check("t9", "refund that", texts).why and not check("t9", "refund that", texts).ok
    assert not check("1", "refund that", texts).ok and not check("t-1", "refund that", texts).ok
    for turn in ("t١", "t" + "1" * 5000, "t1 "):
        assert not check(turn, "refund that", texts).ok


def test_long_model_text_is_capped_not_raised() -> None:
    result = check("t" * 500, "w " * 5000, ["w"])
    assert not result.ok and len(result.words) == MAX_WORDS and len(result.turn) == MAX_TURN_ID


def test_stored_words_are_redacted_before_they_are_capped() -> None:
    words = "x" * (MAX_WORDS - 6) + " 4111 1111 1111 1111"
    assert "4111" not in check("t0", words, ["x"]).words


def test_words_must_start_and_end_on_word_boundaries() -> None:
    texts = ["I was charged twice."]
    for words in ("arged tw", "e t", "as charged", "charged twic"):
        assert not check("t0", words, texts).ok, words
    assert check("t0", "was charged", texts).ok and check("t0", "charged twice.", texts).ok


def test_turn_ids_with_leading_zeros_name_no_turn() -> None:
    texts = ["a b", "I was charged twice."]
    assert check("t01", "charged twice", texts).why == "no turn has this id"
    assert (turn_index("t01", 2), turn_index("t1", 2), turn_index("t0", 2), turn_index("t2", 2)) == (
        None, 1, 0, None,
    )  # fmt: skip


def test_an_apostrophe_inside_a_word_is_not_a_boundary() -> None:
    texts = ["So you can't tell me, I'm 'fine'"]
    for words in ("t tell me", "m 'fine'", "so you can"):
        assert not check("t0", words, texts).ok, words
    assert check("t0", "can't tell me", texts).ok and check("t0", "I'm 'fine'", texts).ok
    assert check("t0", "is 'fine", ["it is 'fine' ok"]).ok  # a quote mark beside a space is a boundary
