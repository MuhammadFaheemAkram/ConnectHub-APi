"""
SEARCH (Phase 5): people, posts, hashtags. Three different problems, three tools.

PEOPLE: names people can't spell -> pg_trgm
    A trigram is 3 letters in a row: "nadia" -> "  n", " na", "nad", "adi", "dia", "ia ".
    word_similarity(query, name) = how many of the query's trigrams appear in
    the best-matching part of the name (0..1). Measured on our people:
        "nadya" vs "Nadia Khan"         0.50     (a typo still matches)
        "hoper" vs "Grace Hopper"       0.63
        "grace" vs "Ada Lovelace"       0.33     (unrelated: stays out)
    So: take the 200 closest names from the GiST index (`<->>`), keep those
    >= 0.45, rank by the score, then by followers (a famous Nadia first).

POSTS: words in text -> full-text search
    posts.search_vector = to_tsvector('simple', content): the post's words,
    lower-cased (a generated column, GIN-indexed). The query becomes a tsquery:
        "offline cache"  -> 'offline' & 'cache':*
    every word must appear; the LAST word is a PREFIX (:*) because the person
    is probably still typing it ("cac" finds "cache"). Results newest first,
    keyset-paged like every feed.

HASHTAGS: "#and" -> android, android_dev -> a prefix range on the hashtag_stats
    materialized view (refreshed every 10 minutes), most-used first.

Everywhere: no disabled accounts, nothing across a block, nothing from muted people.
"""

import re

from sqlalchemy import Float, func, select, text, tuple_
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.cursor import Cursor
from app.core.exceptions import AppError
from app.domain.handles import normalize_handle
from app.domain.text_entities import normalize_tag
from app.models import Post, User
from app.models.hashtag_stats import hashtag_stats
from app.repositories import PostRow
from app.repositories.graph_repository import not_blocked_either_way
from app.repositories.post_repository import not_muted, visible_posts_condition
from app.schemas import Page, PostResponse, UserSummary
from app.services.post_service import PostService

PEOPLE_THRESHOLD = 0.45
CANDIDATE_POOL = 200  # people: the nearest names read from the index before ranking
WORD = re.compile(r"\w+", re.UNICODE)
MAX_QUERY_WORDS = 8


class SearchTimeoutError(AppError):
    """503: the search took too long (the database cancelled it). The app may say "try more specific words"."""

    status_code = 503
    code = "SEARCH_TIMEOUT"


async def run_with_timeout(db: AsyncSession, statement, milliseconds: int):
    """
    A SAFETY NET for search: even with good statistics, the planner can
    misjudge a rare combination of words and walk millions of rows. SET LOCAL
    statement_timeout makes PostgreSQL cancel THIS transaction's statements
    after `milliseconds`, so one bad search can't hold a connection (and a CPU)
    for seconds while everyone else waits.
    """
    await db.execute(text(f"SET LOCAL statement_timeout = {int(milliseconds)}"))
    try:
        return await db.execute(statement)
    except DBAPIError as error:
        if "statement timeout" in str(error.orig):
            await db.rollback()
            raise SearchTimeoutError("This search took too long. Try more specific words.")
        raise


def escape_like(value: str) -> str:
    """'50%_off' -> '50\\%\\_off': the user's % and _ are letters, not wildcards."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def to_prefix_tsquery(query: str) -> str | None:
    """
    'Offline  cache!' -> "offline & cache:*". Only \\w+ pieces survive, so the
    result is always valid tsquery syntax (no injection through & | ! ( ) :).
    None when there are no words at all.
    """
    words = []
    for word in WORD.findall(query.casefold()):
        words.append(word)
    if not words:
        return None
    words = words[:MAX_QUERY_WORDS]
    words[-1] = words[-1] + ":*"
    return " & ".join(words)


class SearchService:
    def __init__(self, db: AsyncSession, viewer: User):
        self.db = db
        self.viewer = viewer
        self.post_service = PostService(db, viewer)

    async def people(self, query: str, limit: int) -> list[UserSummary]:
        """
        CANDIDATES, THEN RANKING (the first version scored EVERY matching name:
        206-271 ms on 50,000 users when a query matched most of them).

            1. the CANDIDATE_POOL closest names, straight from the GiST index:
                   ORDER BY search_name <->> :q LIMIT 200        (1-11 ms measured)
               `<->>` = 1 - word_similarity: the index walks names closest-first
               and stops after 200, however many names would match.
            2. among those: drop weak matches (< 0.45), blocked and disabled
               people; rank by score, then by followers; keep `limit`.

        The price: with thousands of EQUALLY good matches (a very common name),
        the 200 candidates are some of them, not necessarily the most followed.
        """
        q = normalize_handle(query)  # "@Nadia" -> "nadia"
        # return_type: SQLAlchemy can't know this operator returns a number (a distance).
        distance = User.search_name.op("<->>", return_type=Float)(q)
        candidates = (
            select(User.id.label("id"), (1 - distance).label("score"))
            .where(User.disabled_at.is_(None))
            .order_by(distance)
            .limit(CANDIDATE_POOL)
            .subquery("candidates")
        )
        statement = (
            select(User)
            .join(candidates, candidates.c.id == User.id)
            .where(candidates.c.score >= PEOPLE_THRESHOLD, not_blocked_either_way(self.viewer.id, User.id))
            .order_by(candidates.c.score.desc(), User.followers_count.desc(), User.id)
            .limit(limit)
        )
        users = list(await self.db.scalars(statement))
        return await self.post_service.profiles.summaries_of(users)

    async def posts(self, query: str, cursor: Cursor | None, limit: int) -> Page[PostResponse]:
        tsquery = to_prefix_tsquery(query)
        if tsquery is None:
            return Page[PostResponse](items=[], next_cursor=None)
        statement = (
            select(Post, User)
            .join(User, User.id == Post.author_id)
            .where(
                Post.search_vector.op("@@")(func.to_tsquery("simple", tsquery)),
                visible_posts_condition(self.viewer.id),
                not_muted(self.viewer.id, Post.author_id),
            )
        )
        if cursor is not None:
            statement = statement.where(tuple_(Post.created_at, Post.id) < tuple_(cursor.created_at, cursor.id))
        statement = statement.order_by(Post.created_at.desc(), Post.id.desc()).limit(limit + 1)
        rows = []
        for post, author in await run_with_timeout(self.db, statement, settings.search_timeout_ms):
            rows.append(PostRow(post=post, author=author, sort_time=post.created_at))
        return await self.post_service.build_page(rows, limit)

    async def hashtags(self, query: str, limit: int) -> list[tuple[str, int]]:
        """
        From the hashtag_stats MATERIALIZED VIEW (app/models/hashtag_stats.py):
        an index range on the prefix, most-used first. Counting live posts per
        tag on every keystroke took 107 ms for a busy prefix; this is ~1 ms,
        with counts up to 10 minutes old.
        """
        tag = normalize_tag(query)
        if not tag:
            return []
        statement = (
            select(hashtag_stats.c.tag, hashtag_stats.c.post_count)
            .where(hashtag_stats.c.tag.like(escape_like(tag) + "%"))
            .order_by(hashtag_stats.c.post_count.desc(), hashtag_stats.c.tag)
            .limit(limit)
        )
        result = []
        for tag_value, count in await self.db.execute(statement):
            result.append((tag_value, count))
        return result
