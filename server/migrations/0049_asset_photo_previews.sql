-- Full-size photo previews for the library lightbox. Grid thumbnails stay in asset_thumbnails.
CREATE TABLE asset_photo_previews (
  asset_id uuid PRIMARY KEY REFERENCES intake_assets(id) ON DELETE CASCADE,
  media_key text NOT NULL CHECK (length(media_key) = 64),
  session_key text NOT NULL CHECK (length(session_key) = 64),
  document_id bigint NOT NULL CHECK (document_id <> 0),
  document_size bigint NOT NULL CHECK (document_size > 0),
  digest text NOT NULL CHECK (length(digest) = 64),
  jpeg bytea NOT NULL CHECK (octet_length(jpeg) BETWEEN 1 AND 2097152)
);
REVOKE ALL ON asset_photo_previews FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT, INSERT, DELETE ON asset_photo_previews TO wvb_api;
    GRANT UPDATE(media_key, session_key, document_id, document_size, digest, jpeg) ON asset_photo_previews TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON asset_photo_previews TO wvb_publish;
  END IF;
END $$;
