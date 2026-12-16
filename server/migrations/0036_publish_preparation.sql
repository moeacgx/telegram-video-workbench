-- A pending time point has no attachment or origin until FFmpeg succeeds.
-- Keep delivery serialized with 0034/0035 retention, but leave new originals
-- unrequested until submission. Existing downloads and verified rows survive.
CREATE OR REPLACE FUNCTION enqueue_telegram_original() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'sent' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('wvb-media-retention:' || NEW.asset_id::text, 0));
  END IF;
  RETURN NEW;
END;
$$;

ALTER TABLE frames ALTER COLUMN image_attachment_id DROP NOT NULL;
ALTER TABLE frames ADD CONSTRAINT pending_frame_without_origin
  CHECK (image_attachment_id IS NOT NULL OR origin_id IS NULL);

CREATE TABLE publish_preparations (
  work_id uuid NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
  version integer NOT NULL,
  site text NOT NULL,
  make_public boolean NOT NULL,
  defaults_revision bigint NOT NULL,
  service_revision bigint NOT NULL,
  state text NOT NULL DEFAULT 'active' CHECK (state IN ('active','failed','submitted')),
  stage text NOT NULL DEFAULT '等待处理',
  error text,
  waiting_for uuid,
  waiting_since timestamptz,
  due timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (work_id,version)
);
CREATE INDEX preparation_due ON publish_preparations(due) WHERE state='active';
REVOKE ALL ON publish_preparations FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT, INSERT ON publish_preparations TO wvb_api;
    GRANT UPDATE(state,stage,error,waiting_for,waiting_since,due) ON publish_preparations TO wvb_api;
    GRANT UPDATE(image_attachment_id,origin_id) ON frames TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON publish_preparations TO wvb_publish;
  END IF;
END $$;
