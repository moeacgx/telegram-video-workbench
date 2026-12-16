CREATE TABLE asset_titles (
  asset_id uuid PRIMARY KEY REFERENCES intake_assets (id) ON DELETE RESTRICT,
  title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 1024),
  revision bigint NOT NULL CHECK (revision >= 0),
  synced_revision bigint NOT NULL DEFAULT 0 CHECK (synced_revision BETWEEN 0 AND revision),
  state text NOT NULL CHECK (state IN ('idle', 'pending', 'running', 'needs_reconcile', 'synced')),
  queued boolean NOT NULL,
  attempt jsonb,
  error text,
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  CHECK ((state IN ('running', 'needs_reconcile')) = (attempt IS NOT NULL)),
  CHECK (state <> 'synced' OR synced_revision = revision)
);

CREATE INDEX asset_titles_ready ON asset_titles (updated_at, asset_id) WHERE queued;

ALTER TABLE intake_receipts DROP CONSTRAINT intake_receipts_lane_check;
ALTER TABLE intake_receipts ADD CONSTRAINT intake_receipts_lane_check
  CHECK (lane IN ('forward', 'resend', 'dm', 'relay', 'titlecopy'));
CREATE UNIQUE INDEX intake_receipts_title_ticket ON intake_receipts (ticket) WHERE lane = 'titlecopy';

-- 使用部署中的最小权限角色，也兼容单角色的开发数据库。
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT ON asset_titles TO wvb_api;
    GRANT INSERT (asset_id, title, revision, state, queued) ON asset_titles TO wvb_api;
    GRANT UPDATE (title, revision, state, queued, error, updated_at) ON asset_titles TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_bot') THEN
    GRANT SELECT ON asset_titles TO wvb_bot;
    GRANT UPDATE (synced_revision, state, queued, attempt, error, updated_at) ON asset_titles TO wvb_bot;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_agent') THEN
    GRANT SELECT ON asset_titles TO wvb_agent;
    GRANT UPDATE (state, queued, attempt, error, updated_at) ON asset_titles TO wvb_agent;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON asset_titles TO wvb_publish;
  END IF;
END;
$$;
