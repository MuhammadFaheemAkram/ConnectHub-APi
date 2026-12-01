"""@mentions and #hashtags found in text (app/domain/text_entities.py)."""

import pytest

from app.domain.text_entities import MAX_MENTIONS, find_hashtags, find_mentions, normalize_tag


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Thanks @maya_chen!", ["maya_chen"]),
        ("@Maya_Chen and @maya_chen are one person", ["maya_chen"]),  # case + duplicates
        ("cc @omar, @nadia_khan.", ["omar", "nadia_khan"]),  # punctuation ends a handle
        ("mail me at sara@example.com", []),  # an email, not a mention
        ("@ab is too short, @x" + "y" * 30 + " is too long", []),
        ("(@ada)", ["ada"]),
        ("@@ada", []),
    ],
)
def test_find_mentions(text, expected):
    assert find_mentions(text) == expected


def test_mentions_are_capped():
    text = " ".join(f"@user_{number}" for number in range(25))
    assert len(find_mentions(text)) == MAX_MENTIONS


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Loving #Android and #android", ["android"]),
        ("#android_dev #iOS17", ["android_dev", "ios17"]),
        ("issue#42 and #2026", []),  # glued to a word / a number
        ("#پاکستان #日本 #Straße", ["پاکستان", "日本", "strasse"]),  # any alphabet; casefold
        ("&#39; is an HTML entity", []),
    ],
)
def test_find_hashtags(text, expected):
    assert find_hashtags(text) == expected


def test_normalize_tag():
    assert normalize_tag("#Android") == "android"
    assert normalize_tag("  STRASSE ") == "strasse"
