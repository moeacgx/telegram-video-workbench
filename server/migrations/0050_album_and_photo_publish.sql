-- 0050: Telegram photo originals for albums and mixed video posts.
-- draft_photos keeps the ordered album photos (and Telegram photos referenced by video drafts).
-- photo_origins proves an attachment came from the verified Telegram original of one asset.

CREATE TABLE photo_origins (
  id                uuid        PRIMARY KEY,
  asset_id          uuid        NOT NULL REFERENCES intake_assets (id),
  attachment_id     uuid        NOT NULL REFERENCES attachments (id),
  original_sha256   char(64)    NOT NULL CHECK (original_sha256 ~ '^[0-9a-f]{64}$'),
  original_size     bigint      NOT NULL CHECK (original_size > 0),
  source_photo_id   bigint,
  created_at        timestamptz NOT NULL DEFAULT now(),
  UNIQUE (asset_id, attachment_id)
);

CREATE INDEX photo_origins_attachment ON photo_origins (attachment_id);

CREATE TABLE draft_photos (
  draft_id      uuid    NOT NULL REFERENCES drafts (id) ON DELETE CASCADE,
  photo_id      uuid    NOT NULL,
  asset_id      text    NOT NULL CHECK (asset_id ~ '^[A-Za-z0-9_-]{1,64}$'),
  position      integer NOT NULL CHECK (position >= 0),
  attachment_id uuid    NOT NULL REFERENCES attachments (id),
  file_name     text    CHECK (file_name IS NULL OR length(file_name) BETWEEN 1 AND 300),
  CONSTRAINT draft_photos_pkey PRIMARY KEY (draft_id, photo_id),
  CONSTRAINT draft_photos_order UNIQUE (draft_id, position) DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX draft_photos_asset ON draft_photos (asset_id);
CREATE INDEX draft_photos_attachment ON draft_photos (attachment_id);

ALTER TABLE drafts ADD COLUMN cover_index integer CHECK (cover_index IS NULL OR cover_index >= 0);
ALTER TABLE drafts ADD COLUMN published_at timestamptz;
ALTER TABLE drafts ADD COLUMN force_noindex boolean;
ALTER TABLE drafts ADD COLUMN cover_photo_id uuid;

ALTER TABLE drafts DROP CONSTRAINT drafts_slot_check;
ALTER TABLE drafts ADD CONSTRAINT drafts_slot_check CHECK (
  slot = 'collection' OR slot = 'collection:' || id::text
  OR slot ~ '^single:[A-Za-z0-9_-]{1,64}$'
  OR slot = 'album:' || id::text
);

ALTER TABLE frames DROP CONSTRAINT frames_image_source;
ALTER TABLE frames ADD CONSTRAINT frames_image_source CHECK (
  (source_kind = 'frame' AND ms IS NOT NULL AND file_name IS NULL)
  OR (source_kind IN ('upload', 'photo') AND ms IS NULL AND origin_id IS NULL AND image_attachment_id IS NOT NULL)
);

REVOKE ALL ON photo_origins, draft_photos FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT ON photo_origins TO wvb_api;
    GRANT SELECT, INSERT, DELETE ON draft_photos TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT SELECT ON photo_origins, draft_photos TO wvb_publish;
  END IF;
END $$;
