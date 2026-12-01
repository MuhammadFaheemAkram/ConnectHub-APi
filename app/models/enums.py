"""
Fixed lists of values, stored as PostgreSQL ENUM types.

UPPER-CASE on the wire, as in the earlier APIs ("ANDROID", "IOS"). The apps map
them in their DTOs.

StrEnum: each member IS a string, so it compares and serializes as one.
Kotlin: `enum class Platform { ANDROID, IOS }`.
"""

from enum import StrEnum


class Platform(StrEnum):
    """Which app an installation is. Push payloads differ a little per platform (Phase 5)."""

    ANDROID = "ANDROID"
    IOS = "IOS"


class Language(StrEnum):
    """
    The app languages, as ISO 639-1 codes (not "English"): codes are stable,
    names are translated. Android offers English/Spanish/French, iOS adds
    German; the API accepts all four and each app shows the ones it supports.
    Used later for push texts ("Maya liked your post" in the user's language).
    """

    EN = "en"
    ES = "es"
    FR = "fr"
    DE = "de"
