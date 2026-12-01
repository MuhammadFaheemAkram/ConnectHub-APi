"""
KEYSET CURSORS: "give me the next page AFTER this item", not "skip 40 rows".

Both apps page with numbers today (page 1, 2, 3 = OFFSET 0, 3, 6). On a list
that changes while you scroll, offsets go wrong:

    you load page 1 (items 1-20); meanwhile 3 people follow Maya;
    page 2 = OFFSET 20 now starts at what WAS item 18 -> you see 18, 19, 20 twice.
    (Unfollows do the opposite: items are SKIPPED and you never see them.)

A keyset cursor remembers the LAST ITEM's sort key instead:

    ORDER BY created_at DESC, id DESC
    WHERE (created_at, id) < (:last_created_at, :last_id)      -- "after the last one I saw"
    LIMIT 21                                                    -- one extra: is there a next page?

New rows at the top don't move anything below the cursor, and the database
jumps straight to the position through the index (OFFSET 10000 would read
and throw away 10,000 rows first).

WHY (created_at, id) AND NOT JUST created_at?
Two follows in the same microsecond would share a created_at; with only that
column one of them could be skipped at a page boundary. The id breaks ties,
so the key is unique.

THE CURSOR IS OPAQUE to the app: a base64url string it sends back unchanged.
We may change what's inside later (a score, a different sort) without
changing the apps. Kotlin: Paging 3's `nextKey`, a value the PagingSource
gives back to itself.
"""

import base64
import binascii
import uuid
from dataclasses import dataclass
from datetime import datetime

from app.core.exceptions import AppError

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50


class InvalidCursorError(AppError):
    """422: the cursor wasn't made by us (edited, truncated, from another list version)."""

    status_code = 422
    code = "INVALID_CURSOR"


@dataclass(frozen=True)
class Cursor:
    """The sort key of the last item on a page."""

    created_at: datetime
    id: uuid.UUID

    def encode(self) -> str:
        raw = f"{self.created_at.isoformat()}|{self.id}"
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")

    @staticmethod
    def decode(value: str) -> "Cursor":
        try:
            padded = value + "=" * (-len(value) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
            created_text, id_text = raw.split("|")
            created_at = datetime.fromisoformat(created_text)
            if created_at.tzinfo is None:
                raise ValueError("naive timestamp")
            return Cursor(created_at=created_at, id=uuid.UUID(id_text))
        except (ValueError, UnicodeError, binascii.Error):
            raise InvalidCursorError("This page link is invalid. Load the list again from the start.")


def decode_optional(value: str | None) -> Cursor | None:
    if value is None or value == "":
        return None
    return Cursor.decode(value)
