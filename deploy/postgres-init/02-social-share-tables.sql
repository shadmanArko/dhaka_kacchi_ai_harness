-- The history, follower and YouTube tables of the `social_share` data product.
-- `social_post_metrics` (01-init-databases.sh) is untouched: people already
-- query it, so it keeps its exact shape and its three platforms.
--
-- Runs automatically on a brand-new volume. On an EXISTING database run it by
-- hand, once, BEFORE deploying the refresh job that fills these tables (safe to
-- repeat) - see deploy/CLAUDE.md's "Social share database" section:
--   docker compose exec -T postgres psql -U postgres < postgres-init/02-social-share-tables.sql
--
-- Two rules for every table here:
--   NULL = the platform does not report that number. 0 = a real zero.
--   No orders, customers, website visitors or raw API payloads, ever.
-- The descriptions are COMMENTs so the reader sees them in DBeaver/pgAdmin.
\set ON_ERROR_STOP on
\connect social_share

BEGIN;

CREATE TABLE IF NOT EXISTS posts (
    id uuid CONSTRAINT pk_posts PRIMARY KEY,
    platform text NOT NULL,
    content_type text,
    posted_at timestamptz NOT NULL,
    caption text,
    permalink text
);

CREATE TABLE IF NOT EXISTS post_metrics_history (
    post_id uuid NOT NULL CONSTRAINT fk_post_metrics_history_post_id REFERENCES posts (id),
    captured_at timestamptz NOT NULL,
    views bigint,
    impressions bigint,
    reach bigint,
    likes bigint,
    comments bigint,
    shares bigint,
    saves bigint,
    clicks bigint,
    CONSTRAINT pk_post_metrics_history PRIMARY KEY (post_id, captured_at)
);

CREATE TABLE IF NOT EXISTS follower_history (
    platform text NOT NULL,
    day date NOT NULL,
    followers bigint NOT NULL,
    read_at timestamptz NOT NULL,
    CONSTRAINT pk_follower_history PRIMARY KEY (platform, day)
);

CREATE TABLE IF NOT EXISTS youtube_channel_daily (
    day date CONSTRAINT pk_youtube_channel_daily PRIMARY KEY,
    views bigint,
    watch_minutes bigint,
    avg_view_seconds bigint,
    subscribers_gained bigint,
    subscribers_lost bigint,
    likes bigint,
    comments bigint,
    shares bigint
);

CREATE TABLE IF NOT EXISTS youtube_video_daily (
    post_id uuid NOT NULL CONSTRAINT fk_youtube_video_daily_post_id REFERENCES posts (id),
    day date NOT NULL,
    views bigint,
    watch_minutes bigint,
    avg_view_seconds bigint,
    subscribers_gained bigint,
    subscribers_lost bigint,
    likes bigint,
    comments bigint,
    shares bigint,
    CONSTRAINT pk_youtube_video_daily PRIMARY KEY (post_id, day)
);

CREATE TABLE IF NOT EXISTS youtube_traffic_daily (
    day date NOT NULL,
    source_type text NOT NULL,
    views bigint,
    watch_minutes bigint,
    CONSTRAINT pk_youtube_traffic_daily PRIMARY KEY (day, source_type)
);

COMMENT ON TABLE social_post_metrics IS 'Simple view: one row per Instagram, Facebook or Threads post with its latest numbers. Here a number the platform does not report shows as 0; use posts + post_metrics_history to tell the two apart.';
COMMENT ON TABLE posts IS 'One row per published post or video on Instagram, Facebook, Threads and YouTube.';
COMMENT ON TABLE post_metrics_history IS 'One row per post per reading (about once a day). Numbers are running totals up to captured_at: never add readings together, take the latest or subtract two.';
COMMENT ON TABLE follower_history IS 'One row per platform per day: how many followers the account had. A missing day was not read; it is not zero.';
COMMENT ON TABLE youtube_channel_daily IS 'One row per day for the whole YouTube channel. Numbers are for that day only, so they can be added up (except avg_view_seconds). YouTube corrects the last few days afterwards.';
COMMENT ON TABLE youtube_video_daily IS 'One row per YouTube video per day. Numbers are for that day only, so they can be added up (except avg_view_seconds).';
COMMENT ON TABLE youtube_traffic_daily IS 'One row per day per way viewers found the YouTube channel, such as SHORTS or YT_SEARCH.';

COMMENT ON COLUMN posts.id IS 'Joins to post_metrics_history.post_id, youtube_video_daily.post_id and social_post_metrics.id.';
COMMENT ON COLUMN post_metrics_history.views IS 'YouTube only. Other platforms: empty (Threads reports its views under impressions).';
COMMENT ON COLUMN post_metrics_history.impressions IS 'Facebook: times the post was seen. Threads: views. Instagram and YouTube: empty, not reported.';
COMMENT ON COLUMN post_metrics_history.reach IS 'Different people who saw the post. Facebook and Instagram only.';
COMMENT ON COLUMN post_metrics_history.likes IS 'On Facebook only the Like reaction, not love, haha and so on.';
COMMENT ON COLUMN post_metrics_history.comments IS 'On Threads: replies.';
COMMENT ON COLUMN post_metrics_history.shares IS 'Empty for YouTube here; see youtube_video_daily.shares.';
COMMENT ON COLUMN post_metrics_history.saves IS 'Instagram only.';
COMMENT ON COLUMN post_metrics_history.clicks IS 'Facebook only.';
COMMENT ON COLUMN follower_history.day IS 'Berlin calendar day. YouTube''s own daily tables use YouTube''s reporting day, which can differ by a day.';
COMMENT ON COLUMN youtube_channel_daily.avg_view_seconds IS 'An average: never add it up.';
COMMENT ON COLUMN youtube_video_daily.avg_view_seconds IS 'An average: never add it up.';

-- The refresh job owns the tables (TRUNCATE needs more than INSERT/DELETE);
-- readers get SELECT and nothing else.
ALTER TABLE posts OWNER TO social_share_writer;
ALTER TABLE post_metrics_history OWNER TO social_share_writer;
ALTER TABLE follower_history OWNER TO social_share_writer;
ALTER TABLE youtube_channel_daily OWNER TO social_share_writer;
ALTER TABLE youtube_video_daily OWNER TO social_share_writer;
ALTER TABLE youtube_traffic_daily OWNER TO social_share_writer;

GRANT SELECT ON posts, post_metrics_history, follower_history, youtube_channel_daily,
    youtube_video_daily, youtube_traffic_daily TO social_share_reader;

-- The default since Postgres 15, stated here so that it does not depend on the
-- version this database was first created with.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

COMMIT;
