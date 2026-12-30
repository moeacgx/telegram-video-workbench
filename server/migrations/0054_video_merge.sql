-- 0054: Video merge jobs, local merged video assets, and collection merge-on-publish option.

ALTER TABLE intake_assets
  DROP CONSTRAINT intake_assets_origin_check,
  ADD CONSTRAINT intake_assets_origin_check
    CHECK (origin IN ('source', 'bot_dm', 'relay', 'merged'));

ALTER TABLE drafts ADD COLUMN merge_episodes boolean NOT NULL DEFAULT false;

CREATE TABLE video_merge_jobs (
  id uuid PRIMARY KEY,
  title text NOT NULL CHECK (length(trim(title)) BETWEEN 1 AND 300),
  source_asset_ids jsonb NOT NULL CHECK (jsonb_typeof(source_asset_ids) = 'array' AND jsonb_array_length(source_asset_ids) BETWEEN 2 AND 50),
  state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'ready', 'failed')),
  stage text NOT NULL DEFAULT '等待合并',
  waiting_for uuid REFERENCES intake_assets (id) ON DELETE RESTRICT,
  waiting_since timestamptz,
  due timestamptz NOT NULL DEFAULT now(),
  result_asset_id uuid REFERENCES intake_assets (id) ON DELETE RESTRICT,
  error text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX video_merge_jobs_pending ON video_merge_jobs (due, created_at)
  WHERE state IN ('queued', 'running');

REVOKE ALL ON video_merge_jobs FROM PUBLIC;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON video_merge_jobs TO wvb_api;
    GRANT INSERT (id, origin, media_kind, file_name, caption, size_bytes, duration_ms, submitted_at)
      ON intake_assets TO wvb_api;
    GRANT INSERT (asset_id, state, verified) ON telegram_original_jobs TO wvb_api;
    GRANT UPDATE (verified) ON telegram_original_jobs TO wvb_api;
    GRANT UPDATE (merge_episodes) ON drafts TO wvb_api;
    GRANT UPDATE (asset_id, title) ON episodes TO wvb_api;
    GRANT UPDATE (episode_id, asset_id, ms, origin_id, source_kind, file_name) ON frames TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON video_merge_jobs TO wvb_publish;
  END IF;
END $$;
