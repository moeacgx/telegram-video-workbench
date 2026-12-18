ALTER TABLE telegram_original_jobs
  ADD COLUMN downloaded_bytes bigint NOT NULL DEFAULT 0 CHECK (downloaded_bytes >= 0),
  ADD COLUMN downloaded_size bigint CHECK (downloaded_size IS NULL OR downloaded_size > 0),
  ADD COLUMN download_started_at timestamptz,
  ADD COLUMN download_updated_at timestamptz,
  ADD COLUMN download_speed_bps bigint CHECK (download_speed_bps IS NULL OR download_speed_bps >= 0);

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_agent') THEN
    GRANT UPDATE (downloaded_bytes, downloaded_size, download_started_at,
                  download_updated_at, download_speed_bps)
      ON telegram_original_jobs TO wvb_agent;
  END IF;
END $$;
