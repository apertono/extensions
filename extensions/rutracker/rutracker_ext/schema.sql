-- RuTracker extension schema (FT-593): tables required by moved
-- modules (`release_index.py`, `v4_link.py`, `v4_pick.py`). Assembled from
-- `server/migrations/` with `IF NOT EXISTS`: applied on an empty database, on
-- production (tables already exist) does not change anything. Extension schema (`SET SCHEMA`) —
-- FT-595, not touched here.

-- server/migrations/007_release_index.sql
CREATE TABLE IF NOT EXISTS releases (
    topic_id bigint PRIMARY KEY,
    info_hash text NOT NULL,
    forum_id integer NOT NULL,
    size_bytes bigint,
    registered_at timestamptz,
    title text NOT NULL,
    title_norm text NOT NULL,
    tracks_norm text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS releases_title_fts
    ON releases USING gin (to_tsvector('simple', title_norm));

CREATE INDEX IF NOT EXISTS releases_tracks_fts
    ON releases USING gin (to_tsvector('simple', tracks_norm));

CREATE TABLE IF NOT EXISTS release_seeders (
    topic_id bigint PRIMARY KEY,
    seeders integer NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT now()
);

-- server/migrations/015_release_hash.sql
ALTER TABLE release_seeders ADD COLUMN IF NOT EXISTS info_hash text;

-- server/migrations/016_release_feed.sql
ALTER TABLE releases ADD COLUMN IF NOT EXISTS from_feed boolean NOT NULL DEFAULT false;

-- server/migrations/023_release_mapping.sql
CREATE TABLE IF NOT EXISTS release_mapping (
    fingerprint text PRIMARY KEY,
    topic_id bigint,
    edition_id uuid NOT NULL,
    version_id uuid NOT NULL,
    song_id bigint NOT NULL,
    confidence double precision NOT NULL,
    reason text NOT NULL,
    state text NOT NULL CHECK (state IN ('linked', 'candidate')),
    artist_mbid uuid,
    album text,
    track_count integer,
    position integer,
    year integer,
    duration_ms integer,
    info_hash text,
    file_index integer
);

-- V4 edition choice (FT-021, scripts/acceptance/cases/FT-021.py). `v4_pick.py`
-- reads the three input tables and writes the two output tables.
CREATE TABLE IF NOT EXISTS v4_pick_edition (
    name text PRIMARY KEY,
    kind text NOT NULL
);

CREATE TABLE IF NOT EXISTS v4_pick_request (
    release_id text PRIMARY KEY,
    title text NOT NULL,
    artist text NOT NULL,
    edition text NOT NULL,
    version text NOT NULL
);

CREATE TABLE IF NOT EXISTS v4_pick_file (
    release_id text NOT NULL,
    path text NOT NULL,
    size bigint NOT NULL,
    edition text,
    tags jsonb,
    fingerprint text,
    PRIMARY KEY (release_id, path)
);

CREATE TABLE IF NOT EXISTS v4_pick_choice (
    release_id text PRIMARY KEY,
    path text,
    version text,
    fingerprint text,
    identity boolean NOT NULL,
    accepted boolean NOT NULL
);

CREATE TABLE IF NOT EXISTS v4_play_memory (
    song_key text PRIMARY KEY,
    fingerprint text NOT NULL,
    version text NOT NULL
);