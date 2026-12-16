-- 0001: drafts, episodes, screenshot points and immutable attachments.
-- Ordering rules: episode order and gallery order are two independent position columns.
-- Stable IDs come from the client (UUIDs); positions only control display order.

CREATE TABLE attachments (
  id           uuid PRIMARY KEY,
  sha256       char(64)    NOT NULL UNIQUE CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  size_bytes   bigint      NOT NULL CHECK (size_bytes > 0),
  media_type   text        NOT NULL CHECK (media_type IN ('image/jpeg', 'image/png', 'image/webp')),
  storage_key  text        NOT NULL UNIQUE,
  created_at   timestamptz NOT NULL DEFAULT now()
);

-- One row per draft slot: 'collection' or 'single:<assetId>'. Single and collection never share a slot.
CREATE TABLE drafts (
  id                  uuid PRIMARY KEY,
  slot                text        NOT NULL UNIQUE
                        CHECK (slot = 'collection' OR slot ~ '^single:[A-Za-z0-9_-]{1,64}$'),
  version             integer     NOT NULL CHECK (version >= 1),
  revision            text,
  title               text        NOT NULL CHECK (btrim(title) <> ''),
  note                text        NOT NULL DEFAULT '',
  source_date         date,
  permission          text        NOT NULL CHECK (permission IN ('公开', '会员', '付费')),
  routes              jsonb,
  fixed_gallery_order boolean,
  cover_kind          text        CHECK (cover_kind IN ('upload', 'frame')),
  cover_id            uuid,
  cover_name          text,
  cover_attachment_id uuid        REFERENCES attachments (id),
  cover_frame_id      uuid,
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT drafts_cover_source CHECK (
       (cover_kind IS NULL     AND cover_attachment_id IS NULL     AND cover_frame_id IS NULL     AND cover_name IS NULL)
    OR (cover_kind = 'upload'  AND cover_attachment_id IS NOT NULL AND cover_frame_id IS NULL     AND cover_name IS NOT NULL)
    OR (cover_kind = 'frame'   AND cover_attachment_id IS NULL     AND cover_frame_id IS NOT NULL AND cover_name IS NOT NULL)
  )
);

CREATE TABLE episodes (
  id        uuid    PRIMARY KEY,
  draft_id  uuid    NOT NULL REFERENCES drafts (id) ON DELETE CASCADE,
  asset_id  text    NOT NULL CHECK (asset_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  title     text    NOT NULL,
  position  integer NOT NULL CHECK (position >= 0),
  CONSTRAINT episodes_order UNIQUE (draft_id, position) DEFERRABLE INITIALLY DEFERRED
);

-- Screenshot point: source asset + integer millisecond on the original timeline.
CREATE TABLE frames (
  id                  uuid    PRIMARY KEY,
  draft_id            uuid    NOT NULL REFERENCES drafts (id) ON DELETE CASCADE,
  episode_id          uuid    NOT NULL REFERENCES episodes (id) ON DELETE CASCADE,
  asset_id            text    NOT NULL CHECK (asset_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  ms                  integer NOT NULL CHECK (ms >= 0),
  position            integer NOT NULL CHECK (position >= 0),
  image_attachment_id uuid    NOT NULL REFERENCES attachments (id),
  CONSTRAINT frames_order UNIQUE (draft_id, position) DEFERRABLE INITIALLY DEFERRED
);

ALTER TABLE drafts
  ADD CONSTRAINT drafts_cover_frame_fk FOREIGN KEY (cover_frame_id) REFERENCES frames (id)
  DEFERRABLE INITIALLY DEFERRED;

CREATE INDEX episodes_draft ON episodes (draft_id, position);
CREATE INDEX frames_draft ON frames (draft_id, position);
CREATE INDEX frames_episode ON frames (episode_id);
