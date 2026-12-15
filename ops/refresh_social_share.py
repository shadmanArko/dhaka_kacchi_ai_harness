"""Refreshes `social_share` - a separate, isolated Postgres database holding
a decoupled copy of organic social media performance data, shared with an
outside collaborator over a tunnel-only SSH login + the social_share_reader
role (SELECT-only). See deploy/CLAUDE.md's "Social share database" section
for the full design and one-time setup.

Two independent steps, each in its own transaction:
  1. social_post_metrics - the original flat table (three platforms, latest
     numbers only). Its shape is a contract with people already querying it.
  2. the full product - posts, metric history, followers and YouTube
     (deploy/postgres-init/02-social-share-tables.sql).
Step 1 commits first, so a problem in step 2 (for example its tables not
having been created yet) can never leave the original table stale.

Full-refresh design (TRUNCATE then bulk insert), not incremental upsert:
this is a derived data PRODUCT, not a source of truth, so mirroring the
current state exactly is simpler and safer than merge logic that would need
to handle rows that no longer exist upstream.

Run via `make refresh-social-share`, scheduled daily on cron after the
ingest jobs land fresh data (deploy/CLAUDE.md) - a run before they finish
would ship yesterday's numbers, not today's.
"""

from __future__ import annotations

import sys

import psycopg
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from warehouse.config import ConfigError, load_settings, load_social_share_target_settings

# One row per post, its platform-native fields, and its latest metrics
# snapshot - a flat, self-explanatory shape for an outside reader who has
# never seen this repo's internal social_post/social_metrics_snapshot split.
# LATERAL + ORDER BY captured_at DESC LIMIT 1 picks the latest snapshot per
# post even though today there is only ever one (see ml/01-data/report.md's
# identical reasoning) - correct now and if periodic re-snapshots are ever
# added later.
# WHICH PLATFORMS LEAVE THE BUILDING is an explicit allowlist, not "whatever is
# in social_post". This query used to have no platform filter at all, so the
# first YouTube ingest followed by the next daily refresh would have handed an
# outside collaborator YouTube data nobody had decided to share. Adding a
# platform to this tuple is a deliberate act - sharing it is a decision, not a
# side effect of ingesting it.
SHARED_PLATFORMS = ("instagram", "facebook", "threads")

# COALESCE(..., 0) is a compatibility shim, not a statement of fact: the shared
# table's metric columns are NOT NULL (deploy/postgres-init/01-init-databases.sh,
# a one-time init script this repo cannot alter from a migration), and the
# warehouse columns became nullable in 0030. For the three shared platforms
# every value is already a real integer, so this changes nothing today; it
# exists so a future NULL cannot make TRUNCATE-then-INSERT fail halfway.
EXTRACT_SQL = """
    SELECT
        sp.id,
        sp.platform,
        sp.content_type,
        sp.posted_at,
        sp.caption,
        sp.permalink,
        COALESCE(m.impressions, 0) AS impressions,
        COALESCE(m.reach, 0)       AS reach,
        COALESCE(m.likes, 0)       AS likes,
        COALESCE(m.comments, 0)    AS comments,
        COALESCE(m.shares, 0)      AS shares,
        COALESCE(m.saves, 0)       AS saves,
        COALESCE(m.clicks, 0)      AS clicks
    FROM social_post sp
    JOIN LATERAL (
        SELECT impressions, reach, likes, comments, shares, saves, clicks
        FROM social_metrics_snapshot s
        WHERE s.social_post_id = sp.id
        ORDER BY s.captured_at DESC
        LIMIT 1
    ) m ON true
    WHERE sp.platform = ANY(:platforms)
    ORDER BY sp.posted_at
"""

INSERT_SQL = """
    INSERT INTO social_post_metrics
        (id, platform, content_type, posted_at, caption, permalink,
         impressions, reach, likes, comments, shares, saves, clicks, refreshed_at)
    VALUES
        (:id, :platform, :content_type, :posted_at, :caption, :permalink,
         :impressions, :reach, :likes, :comments, :shares, :saves, :clicks, now())
"""

# The full product's own allowlist, separate from SHARED_PLATFORMS on purpose:
# YouTube was added here by the owner's decision (2026-12-15), and must still
# not appear in social_post_metrics, whose NOT NULL columns would show the
# metrics YouTube never reports as zeros.
PRODUCT_PLATFORMS = ("instagram", "facebook", "threads", "youtube")

# table -> (columns, SELECT producing exactly those columns). Parents first:
# the order is the insert order, and children reference posts.
#
# The CASEs undo hardcoded zeros. The Instagram, Facebook and Threads ingesters
# store 0 for metrics the platform has no such number for (see each module's
# docstring and migration 0030); a reader would take that for "nobody saved it".
PRODUCT_TABLES: dict[str, tuple[str, str]] = {
    "posts": (
        "id, platform, content_type, posted_at, caption, permalink",
        """
        SELECT id, platform, content_type, posted_at, caption, permalink
        FROM social_post
        WHERE platform = ANY(%(platforms)s)
        """,
    ),
    "post_metrics_history": (
        "post_id, captured_at, views, impressions, reach, likes, comments, shares, saves, clicks",
        """
        SELECT s.social_post_id, s.captured_at, s.views,
               CASE WHEN p.platform <> 'instagram' THEN s.impressions END,
               CASE WHEN p.platform <> 'threads' THEN s.reach END,
               s.likes, s.comments, s.shares,
               CASE WHEN p.platform NOT IN ('facebook', 'threads') THEN s.saves END,
               CASE WHEN p.platform NOT IN ('instagram', 'threads') THEN s.clicks END
        FROM social_metrics_snapshot s
        JOIN social_post p ON p.id = s.social_post_id
        WHERE p.platform = ANY(%(platforms)s)
        """,
    ),
    "follower_history": (
        "platform, day, followers, read_at",
        """
        SELECT platform, day, followers, followers_fetched_at
        FROM social_account_daily
        WHERE platform = ANY(%(platforms)s) AND followers IS NOT NULL
        """,
    ),
    # fetched_at is NULL on a row only the follower job wrote (migration 0035):
    # that day has no YouTube analytics, so it gets no row here.
    "youtube_channel_daily": (
        "day, views, watch_minutes, avg_view_seconds, subscribers_gained, "
        "subscribers_lost, likes, comments, shares",
        """
        SELECT day, views, watch_minutes, avg_view_seconds, subscribers_gained,
               subscribers_lost, likes, comments, shares
        FROM social_account_daily
        WHERE platform = 'youtube' AND fetched_at IS NOT NULL
        """,
    ),
    "youtube_video_daily": (
        "post_id, day, views, watch_minutes, avg_view_seconds, subscribers_gained, "
        "subscribers_lost, likes, comments, shares",
        """
        SELECT d.social_post_id, d.day, d.views, d.watch_minutes, d.avg_view_seconds,
               d.subscribers_gained, d.subscribers_lost, d.likes, d.comments, d.shares
        FROM social_post_daily d
        JOIN social_post p ON p.id = d.social_post_id
        WHERE p.platform = 'youtube'
        """,
    ),
    "youtube_traffic_daily": (
        "day, source_type, views, watch_minutes",
        """
        SELECT day, source_type, views, watch_minutes
        FROM social_traffic_source_daily
        WHERE platform = 'youtube'
        """,
    ),
}


def refresh_product(source: Connection, target: Connection) -> dict[str, int]:
    """Replace every product table from the warehouse. The caller owns both
    transactions; `source` must be REPEATABLE READ, so that a post ingested
    mid-refresh cannot give a history row whose post was not copied.

    Streams through COPY: the history grows by a row per post per day.
    """
    # TRUNCATE waits for every open read. Without a limit, one forgotten open
    # transaction in a reader's SQL client would hang this job - and then every
    # other reader queued behind it - indefinitely.
    target.execute(text("SET LOCAL lock_timeout = '60s'"))
    target.execute(text(f"TRUNCATE {', '.join(PRODUCT_TABLES)}"))

    source_raw = source.connection.driver_connection
    target_raw = target.connection.driver_connection
    counts: dict[str, int] = {}
    for table, (columns, select) in PRODUCT_TABLES.items():
        counts[table] = 0
        with (
            source_raw.cursor(name=f"share_{table}") as reader,
            target_raw.cursor() as writer,
            writer.copy(f"COPY {table} ({columns}) FROM STDIN") as copy,
        ):
            reader.execute(select, {"platforms": list(PRODUCT_PLATFORMS)})
            for row in reader:
                copy.write_row(row)
                counts[table] += 1
    return counts


def run() -> int:
    source_settings = load_settings()
    target_settings = load_social_share_target_settings()

    source_engine = create_engine(source_settings.sqlalchemy_url)
    target_engine = create_engine(target_settings.sqlalchemy_url)

    with source_engine.connect() as conn:
        rows = [
            dict(row)
            for row in conn.execute(
                text(EXTRACT_SQL), {"platforms": list(SHARED_PLATFORMS)}
            ).mappings()
        ]

    # TRUNCATE + insert in one transaction: the reader role never sees a
    # half-refreshed (or briefly empty) table, only the old snapshot or the
    # new one.
    with target_engine.begin() as conn:
        conn.execute(text("TRUNCATE social_post_metrics"))
        if rows:
            conn.execute(text(INSERT_SQL), rows)

    print(f"refreshed social_share.social_post_metrics: {len(rows)} row(s)")

    snapshot_engine = source_engine.execution_options(isolation_level="REPEATABLE READ")
    try:
        with snapshot_engine.connect() as source, target_engine.begin() as target:
            counts = refresh_product(source, target)
    except (SQLAlchemyError, psycopg.Error) as exc:
        print(
            f"social_post_metrics is refreshed, but the full product is NOT: {exc}\n"
            "  If a table is missing, run deploy/postgres-init/02-social-share-tables.sql "
            "(deploy/CLAUDE.md, 'Social share database').",
            file=sys.stderr,
        )
        return 1
    for table, count in counts.items():
        print(f"refreshed social_share.{table}: {count} row(s)")
    return 0


def main() -> int:
    try:
        return run()
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
