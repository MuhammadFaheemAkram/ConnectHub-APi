"""
HASHTAG STATS (Phase 5): a MATERIALIZED VIEW, not a table we write.

    hashtag_stats   tag, post_count      (live posts only)

The question "which tags start with 'and', most used first?" is asked on
every keystroke of the hashtag search. Answering it from post_hashtags means
counting live posts per tag each time: measured 107 ms for "tag1" on the
benchmark database (300,000 tag rows). A materialized view stores the
ANSWER of that GROUP BY as a table:

    REFRESH MATERIALIZED VIEW CONCURRENTLY hashtag_stats     (the worker, every 10 minutes)

and the search becomes an index range on it (~1 ms). CONCURRENTLY: readers
keep using the old contents while the new ones are computed (it needs a
UNIQUE index, here on tag).

THE TRADE-OFF: counts are up to 10 minutes old, and a brand-new tag shows
up in suggestions after the next refresh. Fine for autocomplete; the tag's
own page (/hashtags/{tag}/posts) is always live.

Not part of Base.metadata (create_all can't build a view): the migration
creates it, and the tests create it from the same SQL below.
"""

from sqlalchemy import Column, Integer, MetaData, String, Table

CREATE_SQL = [
    """
    CREATE MATERIALIZED VIEW hashtag_stats AS
    SELECT ph.tag AS tag, count(*)::integer AS post_count
    FROM post_hashtags ph
    JOIN posts p ON p.id = ph.post_id AND p.deleted_at IS NULL
    GROUP BY ph.tag
    """,
    # CONCURRENTLY refreshes need a unique index.
    "CREATE UNIQUE INDEX uq_hashtag_stats_tag ON hashtag_stats (tag)",
    # Prefix search: LIKE 'and%' under a non-C collation needs text_pattern_ops.
    "CREATE INDEX ix_hashtag_stats_prefix ON hashtag_stats (tag text_pattern_ops)",
]
DROP_SQL = "DROP MATERIALIZED VIEW IF EXISTS hashtag_stats"
REFRESH_SQL = "REFRESH MATERIALIZED VIEW CONCURRENTLY hashtag_stats"

# A Table description for SELECTs, on its OWN MetaData (so create_all ignores it).
hashtag_stats = Table(
    "hashtag_stats",
    MetaData(),
    Column("tag", String(50), primary_key=True),
    Column("post_count", Integer),
)
