-- 0053: Background auto-cover synthesis plan on drafts + controlled cover replacement on publish_jobs.

ALTER TABLE drafts ADD COLUMN auto_cover jsonb;

-- Allow controlled replacement of ONLY the video cover attachment (and clearing its watermark/frame-origin fields)
-- on an existing publish_jobs row while keeping every other frozen snapshot field strictly immutable.
CREATE OR REPLACE FUNCTION reject_publish_snapshot_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.site = NEW.site
     AND OLD.work_id = NEW.work_id
     AND OLD.version = NEW.version
     AND (OLD.snapshot - 'cover') = (NEW.snapshot - 'cover')
     AND OLD.snapshot ? 'cover'
     AND NEW.snapshot ? 'cover'
     AND jsonb_typeof(OLD.snapshot->'cover') = 'object'
     AND jsonb_typeof(NEW.snapshot->'cover') = 'object'
     AND (OLD.snapshot->'cover' - 'attachment_id' - 'watermark' - 'frame_id' - 'episode_id' - 'asset_id' - 'ms' - 'origin' - 'name')
       = (NEW.snapshot->'cover' - 'attachment_id' - 'watermark' - 'frame_id' - 'episode_id' - 'asset_id' - 'ms' - 'origin' - 'name')
  THEN
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'confirmed publication snapshots are immutable';
END;
$$;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT UPDATE (snapshot) ON publish_jobs TO wvb_api;
    GRANT INSERT ON publish_attachment_pins TO wvb_api;
    GRANT UPDATE (status, token, claim_action, leased_until, updated_at, attempts, retry_at, checkpoint, receipt, reason)
      ON publish_steps TO wvb_api;
  END IF;
END $$;
