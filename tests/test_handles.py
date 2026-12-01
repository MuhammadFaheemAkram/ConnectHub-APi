"""
The @handle rules (app/domain/handles.py): pure functions, no database.
"""

import random

import pytest

from app.domain.handles import (
    MAX_LENGTH,
    base_handle,
    handle_candidates,
    handle_problem,
    normalize_handle,
)


@pytest.mark.parametrize(
    "typed, stored",
    [
        ("maya_chen", "maya_chen"),
        ("@Maya_Chen", "maya_chen"),
        ("  MAYA_CHEN  ", "maya_chen"),
    ],
)
def test_normalize_makes_one_form(typed, stored):
    assert normalize_handle(typed) == stored


@pytest.mark.parametrize("handle", ["abc", "maya_chen", "a1_", "x" * 30, "dev2026"])
def test_good_handles(handle):
    assert handle_problem(handle) is None


@pytest.mark.parametrize(
    "handle, fragment",
    [
        ("ab", "3 to 30"),  # too short
        ("x" * 31, "3 to 30"),  # too long
        ("maya.chen", "3 to 30"),  # dot not allowed
        ("maya chen", "3 to 30"),  # space
        ("Maya", "3 to 30"),  # upper case never reaches storage
        ("___", "letter"),  # no letter
        ("2026", "letter"),
        ("admin", "reserved"),
        ("settings", "reserved"),  # would clash with a page URL
    ],
)
def test_bad_handles_say_why(handle, fragment):
    problem = handle_problem(handle)
    assert problem is not None
    assert fragment in problem


@pytest.mark.parametrize(
    "name, email, expected",
    [
        ("Maya Chen", "m@x.com", "maya_chen"),
        ("Zoë Ångström", "z@x.com", "zoe_angstrom"),  # accents folded to ASCII
        ("  Sara   Ahmed!! ", "s@x.com", "sara_ahmed"),  # runs of other characters -> one "_"
        ("محمد", "muhammad.ali@x.com", "muhammad_ali"),  # no ASCII form -> the email's local part
        ("Al", "al@x.com", "al_hub"),  # too short -> padded
        ("Support", "sara@x.com", "sara"),  # reserved name -> the email's local part
        ("Admin", "admin@x.com", "member"),  # both reserved -> the generic fallback
    ],
)
def test_base_handle_from_name_then_email(name, email, expected):
    assert base_handle(name, email) == expected


def test_base_handle_leaves_room_for_a_number():
    base = base_handle("A" * 80, "a@x.com")
    assert len(base) <= 24
    for candidate in handle_candidates(base):
        assert len(candidate) <= MAX_LENGTH
        assert handle_problem(candidate) is None


def test_candidates_start_with_the_base_and_are_distinct():
    candidates = handle_candidates("maya_chen", count=8, rng=random.Random(7))
    assert candidates[0] == "maya_chen"
    assert len(candidates) == 9
    assert len(set(candidates)) == 9
    for candidate in candidates[1:]:
        suffix = candidate.removeprefix("maya_chen")
        assert suffix.isdigit()
        assert 2 <= len(suffix) <= 4
