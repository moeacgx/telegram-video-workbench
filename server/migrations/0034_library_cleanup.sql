ALTER TABLE intake_assets ADD COLUMN trashed_at timestamptz;
ALTER TABLE intake_assets ADD COLUMN cleanup_revision bigint NOT NULL DEFAULT 0;
CREATE INDEX intake_assets_trash ON intake_assets (created_at DESC, id DESC) WHERE trashed_at IS NOT NULL;
CREATE INDEX episodes_asset_id ON episodes (asset_id);

-- An evicted file can be recovered using the retained verification and relay identity.
ALTER TABLE telegram_original_jobs DROP CONSTRAINT telegram_original_jobs_state_check;
ALTER TABLE telegram_original_jobs ADD CONSTRAINT telegram_original_jobs_state_check
  CHECK (state IN ('queued', 'claimed', 'ready', 'failed', 'missing'));

CREATE OR REPLACE FUNCTION enqueue_telegram_original() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'sent' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('wvb-media-retention:' || NEW.asset_id::text, 0));
    INSERT INTO telegram_original_jobs (asset_id)
      SELECT id FROM intake_assets WHERE id = NEW.asset_id AND media_kind = 'video' AND trashed_at IS NULL
      ON CONFLICT (asset_id) DO NOTHING;
  END IF;
  RETURN NEW;
END;
$$;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT UPDATE (trashed_at, cleanup_revision) ON intake_assets TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES (trashed_at, cleanup_revision) ON intake_assets TO wvb_publish;
  END IF;
END $$;
