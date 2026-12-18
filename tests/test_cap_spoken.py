"""``cap_spoken``: a long answer ends on its last full sentence that fits."""

from __future__ import annotations

import pytest

from pedro_worker.handlers import cap_spoken


@pytest.mark.parametrize(
    ("text", "limit", "spoken"),
    [
        ("Mix the flour. Add eggs! Roll the dough out.", 30, "Mix the flour. Add eggs!"),
        ("Is it done? Not yet, give it ten minutes.", 20, "Is it done?"),
        ("Mix it.\nRoll the dough out.", 12, "Mix it."),
        # The sentence ends exactly at the limit; its space is the first byte over it.
        ("Mix it. Roll it. Bake it.", 16, "Mix it. Roll it."),
        ("Mix it. Roll it. Bake it.", 15, "Mix it."),
    ],
)
def test_the_cut_is_after_the_last_sentence_that_fits(text: str, limit: int, spoken: str) -> None:
    assert cap_spoken(text, limit) == spoken


def test_a_decimal_point_is_not_a_sentence_end() -> None:
    assert cap_spoken("Mix it. Add 1.5 cups of flour and stir well.", 24) == "Mix it."
    assert cap_spoken("Add 1.5 cups of flour and stir well.", 20) == "Add 1.5 cups of f..."


def test_a_list_number_is_not_a_sentence() -> None:
    assert cap_spoken("1. Mix it. 2. Roll the dough out.", 20) == "1. Mix it."
    assert cap_spoken("1. Mix the flour and the ginger.", 20) == "1. Mix the flour ..."


def test_without_a_sentence_end_the_cut_is_marked() -> None:
    assert cap_spoken("word " * 10, 20) == "word word word wo..."


def test_multibyte_text_is_never_split() -> None:
    assert cap_spoken("Café. " + "é" * 20, 21) == "Café."
    cut = cap_spoken("日" * 20, 20)
    assert cut == "日" * 5 + "..."
    # The limit counts bytes: two of these sentences are 7 characters and 11 bytes.
    assert cap_spoken("éé. éé. éé.", 10) == "éé."
    assert cap_spoken("éé. éé. éé.", 11) == "éé. éé."


def test_text_exactly_at_the_limit_is_unchanged() -> None:
    text = "Mix it. Roll it"
    assert cap_spoken(text, len(text)) == text
    assert cap_spoken("é" * 10, 20) == "é" * 10
