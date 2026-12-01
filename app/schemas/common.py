"""
Building blocks shared by all schemas (CamelModel and TimeZoneName from Momentum).

DATES ON THE WIRE
-----------------
Every instant leaves the API as ISO-8601 in UTC: "2026-12-01T09:30:00Z".
PostgreSQL returns TIMESTAMPTZ values as aware datetimes in UTC (the engine
sets the session time zone, app/core/database.py), and `UtcDateTime` below
writes them with a "Z". The phone parses that into an Instant / Date and
formats it in ITS OWN time zone ("2 h ago", "Yesterday 14:05"). The server
never sends local times or pre-formatted text like "2h ago".
"""

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlsplit
from zoneinfo import available_timezones

from pydantic import AfterValidator, BaseModel, ConfigDict, PlainSerializer, StringConstraints
from pydantic.alias_generators import to_camel


class CamelModel(BaseModel):
    """
    snake_case in Python (`avatar_url`), camelCase in JSON (`avatarUrl`), the
    keys the Android and iOS DTOs use. Converted automatically both ways.

      from_attributes=True  -> can be built straight from a SQLAlchemy object
      populate_by_name=True -> snake_case input also accepted (handy in tests)
    """

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        from_attributes=True,
    )


def _as_utc_z(value: datetime) -> str:
    """2026-12-01 09:30:00.123+00:00 -> "2026-12-01T09:30:00.123Z" (milliseconds, UTC, "Z")."""
    if value.tzinfo is None:
        raise ValueError("Naive datetime reached the API: every instant must be timezone-aware")
    utc = value.astimezone(UTC)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


# Out: always "YYYY-MM-DDTHH:MM:SS.mmmZ". Milliseconds: both platforms' ISO
# parsers handle them (java.time.Instant.parse; ISO8601FormatStyle with
# fractional seconds on iOS), and microseconds would be noise for a phone.
UtcDateTime = Annotated[datetime, PlainSerializer(_as_utc_z, return_type=str)]


# Loaded once: the set of IANA names this Python knows ("Asia/Karachi", ...).
KNOWN_TIME_ZONES = available_timezones()


def check_time_zone(value: str) -> str:
    if value not in KNOWN_TIME_ZONES:
        raise ValueError("Unknown time zone. Use an IANA name such as Asia/Karachi or Europe/London")
    return value


TimeZoneName = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64), AfterValidator(check_time_zone)]


def check_https_url(value: str) -> str:
    """
    Only https:// links with a host. http:// would show a mixed-content
    warning (or be blocked: Android's cleartext policy, iOS's ATS), and
    javascript:/file: URLs are an attack, not an avatar.
    """
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.netloc:
        raise ValueError("Use an https:// link")
    return value


HttpsUrl = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500), AfterValidator(check_https_url)]
