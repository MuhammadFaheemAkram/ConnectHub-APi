"""
@MENTIONS AND #HASHTAGS in post and comment text: pure functions, no database.

    find_mentions("Thanks @Maya_Chen and @omar_malik! cc @maya_chen")  -> ["maya_chen", "omar_malik"]
    find_hashtags("Loving #Android and #android_dev 🎉 #2026")            -> ["android", "android_dev"]

RULES
  - A mention is "@" + something that could be a handle (3-30 of a-z 0-9 _),
    NOT glued to a word before it: "sara@example.com" is an email, not a
    mention of @example. Same for "#": "issue#42" isn't a hashtag.
  - Case doesn't matter, duplicates count once, order of first appearance is kept.
  - At most 10 of each per post. A spam post mentioning 500 people would
    otherwise send 500 notifications (Phase 5).
  - A hashtag must start with a letter (#2026 is a number, not a topic) and
    may use any alphabet: #پاکستان and #日本 are real topics. str.casefold()
    is a stronger lower() for every language ("Straße" -> "strasse").

THE TEXT ITSELF IS NEVER CHANGED: we store what the person typed. Mentions
are RESOLVED to user ids when the post is saved (post_mentions), so a link
keeps pointing at the right person even if they change their handle later.
The apps still find @ and # in the text themselves to style them; the
`mentions` list in the response says which @handles are real people (and
their ids), so the app knows which ones to make tappable.
"""

import re

MAX_MENTIONS = 10
MAX_HASHTAGS = 10
MAX_HASHTAG_LENGTH = 50

# (?<![\w@]) = "not right after a letter, digit, _ or @": skips emails and "@@x".
MENTION_PATTERN = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{3,30})(?![A-Za-z0-9_])")
# [^\W\d_] = "a letter in any alphabet" (a word character that is neither a digit nor "_").
HASHTAG_PATTERN = re.compile(r"(?<![\w#&])#([^\W\d_]\w{0,49})", re.UNICODE)


def find_mentions(text: str) -> list[str]:
    """Distinct lower-case handles, in order of first appearance, at most MAX_MENTIONS."""
    handles: list[str] = []
    for match in MENTION_PATTERN.finditer(text):
        handle = match.group(1).lower()
        if handle not in handles:
            handles.append(handle)
        if len(handles) == MAX_MENTIONS:
            break
    return handles


def find_hashtags(text: str) -> list[str]:
    """Distinct case-folded tags without the '#', in order, at most MAX_HASHTAGS."""
    tags: list[str] = []
    for match in HASHTAG_PATTERN.finditer(text):
        tag = match.group(1).casefold()[:MAX_HASHTAG_LENGTH]
        if tag not in tags:
            tags.append(tag)
        if len(tags) == MAX_HASHTAGS:
            break
    return tags


def normalize_tag(value: str) -> str:
    """What a user types in a hashtag URL or search -> the stored form: "#Android" -> "android"."""
    text = value.strip()
    if text.startswith("#"):
        text = text[1:]
    return text.casefold()
