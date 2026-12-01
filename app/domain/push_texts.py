"""
The words of a push, in the RECIPIENT's language (Phase 5). Pure functions.

    push_text(LIKE, "fr", "Maya Chen", others=12, snippet="Shipping small...")
        -> ("Maya Chen et 12 autres ont aimé votre publication", "Shipping small...")

The SERVER writes the text (not the app) because the phone may be asleep: the
OS shows the notification without starting the app. So the server must know
the person's language (`/settings` language: en, es, fr, de).
The in-app Activity list is different: the API sends structured data
(kind, actors, actorCount, post) and the APP writes the sentence, in the
phone's current language.
"""

from app.models import NotificationKind

SNIPPET_LENGTH = 100

# {actor}, {others}: filled in below. "one" = only the actor; "many" = actor + others.
TEMPLATES = {
    "en": {
        NotificationKind.LIKE: ("{actor} liked your post", "{actor} and {others} others liked your post"),
        NotificationKind.COMMENT: ("{actor} commented on your post", "{actor} and {others} others commented on your post"),
        NotificationKind.FOLLOW: ("{actor} started following you", "{actor} and {others} others started following you"),
        NotificationKind.MENTION: ("{actor} mentioned you", "{actor} mentioned you"),
        NotificationKind.NEW_POST: ("{actor} posted", "{actor} posted"),
    },
    "es": {
        NotificationKind.LIKE: ("A {actor} le gustó tu publicación", "A {actor} y {others} más les gustó tu publicación"),
        NotificationKind.COMMENT: ("{actor} comentó tu publicación", "{actor} y {others} más comentaron tu publicación"),
        NotificationKind.FOLLOW: ("{actor} empezó a seguirte", "{actor} y {others} más empezaron a seguirte"),
        NotificationKind.MENTION: ("{actor} te mencionó", "{actor} te mencionó"),
        NotificationKind.NEW_POST: ("{actor} publicó", "{actor} publicó"),
    },
    "fr": {
        NotificationKind.LIKE: ("{actor} a aimé votre publication", "{actor} et {others} autres ont aimé votre publication"),
        NotificationKind.COMMENT: ("{actor} a commenté votre publication", "{actor} et {others} autres ont commenté votre publication"),
        NotificationKind.FOLLOW: ("{actor} vous suit", "{actor} et {others} autres vous suivent"),
        NotificationKind.MENTION: ("{actor} vous a mentionné", "{actor} vous a mentionné"),
        NotificationKind.NEW_POST: ("{actor} a publié", "{actor} a publié"),
    },
    "de": {
        NotificationKind.LIKE: ("{actor} gefällt dein Beitrag", "{actor} und {others} weiteren gefällt dein Beitrag"),
        NotificationKind.COMMENT: ("{actor} hat deinen Beitrag kommentiert", "{actor} und {others} weitere haben deinen Beitrag kommentiert"),
        NotificationKind.FOLLOW: ("{actor} folgt dir jetzt", "{actor} und {others} weitere folgen dir jetzt"),
        NotificationKind.MENTION: ("{actor} hat dich erwähnt", "{actor} hat dich erwähnt"),
        NotificationKind.NEW_POST: ("{actor} hat etwas gepostet", "{actor} hat etwas gepostet"),
    },
}  # fmt: skip


def snippet(text: str | None) -> str:
    """The first ~100 characters, cut at a word when possible, with an ellipsis."""
    if not text:
        return ""
    text = " ".join(text.split())  # newlines and runs of spaces -> one space
    if len(text) <= SNIPPET_LENGTH:
        return text
    cut = text[:SNIPPET_LENGTH]
    if " " in cut[60:]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,.;:") + "…"


def push_text(kind: NotificationKind, language: str, actor: str, others: int, body_source: str | None) -> tuple[str, str]:
    """(title, body). Unknown language -> English."""
    templates = TEMPLATES.get(language, TEMPLATES["en"])
    one, many = templates[kind]
    if others > 0:
        title = many.format(actor=actor, others=others)
    else:
        title = one.format(actor=actor, others=others)
    return title, snippet(body_source)
