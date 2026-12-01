"""
@HANDLE RULES: pure functions, no database (like Momentum's app/domain/).

    normalize_handle("  @Maya_Chen ")   -> "maya_chen"
    handle_problem("ab")                -> "Use 3 to 30 characters: ..."
    base_handle("Zoë Ångström", "z@x.com") -> "zoe_angstrom"
    handle_candidates("maya_chen")      -> ["maya_chen", "maya_chen42", "maya_chen7310", ...]

THE RULES
  - 3 to 30 characters, only a-z, 0-9 and "_";
  - at least one letter ("___" or "2024" aren't names);
  - not a RESERVED word: handles appear in links (connecthub.app/@settings
    would clash with a real page) and could impersonate the service (@admin);
  - always stored lower-case: "@Maya_Chen" IS "@maya_chen".

WHY GENERATE ONE AT SIGN-UP?
Both apps sign up with name + email + password. Asking for a unique handle on
that screen means a round of "taken, try again" before the user has even
started. Instagram and Twitter/X also propose one from the name; the user can
change it in Edit Profile (PATCH /me/profile).

Kotlin analogy: an `object Handles { fun normalize(...) }` of pure functions,
unit-tested without Room or Retrofit.
"""

import random
import re
import unicodedata

MIN_LENGTH = 3
MAX_LENGTH = 30
# Room for a numeric suffix ("maya_chen" + "7310") within MAX_LENGTH.
BASE_MAX_LENGTH = 24

HANDLE_PATTERN = re.compile(r"^[a-z0-9_]{3,30}$")
HAS_LETTER = re.compile(r"[a-z]")
NOT_ALLOWED = re.compile(r"[^a-z0-9]+")

RESERVED_HANDLES = frozenset(
    {
        "about", "account", "admin", "administrator", "api", "app", "connecthub", "explore", "feed",
        "help", "home", "login", "logout", "me", "messages", "moderator", "notifications", "null",
        "official", "privacy", "register", "root", "search", "security", "settings", "signup",
        "staff", "support", "system", "terms", "undefined", "user", "users",
    }
)  # fmt: skip


def normalize_handle(value: str) -> str:
    """What the user typed -> the stored form: trimmed, without a leading '@', lower-case."""
    text = value.strip()
    if text.startswith("@"):
        text = text[1:]
    return text.lower()


def handle_problem(handle: str) -> str | None:
    """
    None if `handle` (already normalized) is acceptable, else a message for
    the person typing it. One function, used by the schema (PATCH /me/profile)
    and by the generator, so the two can never disagree.
    """
    if not HANDLE_PATTERN.match(handle):
        return "Use 3 to 30 characters: letters, numbers and underscores"
    if not HAS_LETTER.search(handle):
        return "A handle needs at least one letter"
    if handle in RESERVED_HANDLES:
        return "This handle is reserved"
    return None


def _slug(text: str) -> str:
    """
    "Zoë Ångström" -> "zoe_angstrom".

    NFKD splits "ë" into "e" + a combining mark; encoding to ASCII with
    errors="ignore" then drops the mark. Letters with no ASCII form (Urdu,
    Chinese, ...) disappear completely, which is why base_handle() has fallbacks.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii").lower()
    joined = NOT_ALLOWED.sub("_", ascii_only).strip("_")
    return joined[:BASE_MAX_LENGTH].strip("_")


def base_handle(name: str, email: str) -> str:
    """
    The handle we'd LIKE to give: from the name, else from the email's
    local part ("sara.ahmed@x.com" -> "sara_ahmed"), else "member".
    """
    for source in (name, email.split("@")[0]):
        candidate = _slug(source)
        if len(candidate) < MIN_LENGTH and candidate != "":
            candidate = candidate + "_hub"  # "Al" -> "al_hub": short names still get their name in
        if handle_problem(candidate) is None:
            return candidate
    return "member"


def handle_candidates(base: str, count: int = 8, rng: random.Random | None = None) -> list[str]:
    """
    `base` first, then `count` variants with a random number (maya_chen42,
    maya_chen7310). The caller asks the database which are free in ONE query
    and takes the first free one.

    Random (not maya_chen1, maya_chen2, ...): with sequential numbers, the
    1,000th "Muhammad Ali" would need 1,000 lookups, and two people signing
    up at once would both try "...2".
    """
    if rng is None:
        rng = random.Random()
    candidates = [base]
    while len(candidates) < count + 1:
        digits = rng.randint(2, 4)  # 2 to 4 digits
        number = rng.randint(10 ** (digits - 1), 10**digits - 1)
        candidate = f"{base}{number}"
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates
