-- Hand-uploaded gallery images are attachments, without a fabricated video time or origin.
ALTER TABLE frames ALTER COLUMN ms DROP NOT NULL;
ALTER TABLE frames ADD COLUMN source_kind text NOT NULL DEFAULT 'frame';
ALTER TABLE frames ADD COLUMN file_name text;
ALTER TABLE frames ADD CONSTRAINT frames_image_source CHECK (
  (source_kind='frame' AND ms IS NOT NULL AND file_name IS NULL)
  OR (source_kind='upload' AND ms IS NULL AND origin_id IS NULL AND image_attachment_id IS NOT NULL)
);
CREATE TABLE editor_image_uploads (
  attachment_id uuid PRIMARY KEY REFERENCES attachments(id),
  created_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON editor_image_uploads FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT, INSERT ON editor_image_uploads TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON editor_image_uploads TO wvb_publish;
  END IF;
END $$;
