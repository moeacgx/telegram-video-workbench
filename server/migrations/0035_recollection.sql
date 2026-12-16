-- Keep every previous asset, receipt, draft identity and cache namespace intact.
ALTER TABLE intake_assets ADD COLUMN generation bigint NOT NULL DEFAULT 0 CHECK (generation >= 0);
ALTER TABLE intake_assets ADD COLUMN retired boolean NOT NULL DEFAULT false;
ALTER TABLE intake_assets ADD CONSTRAINT retired_hidden CHECK (NOT retired OR trashed_at IS NOT NULL);
CREATE UNIQUE INDEX intake_source_generation ON intake_assets(source_chat_id, source_message_id, generation)
  WHERE source_chat_id IS NOT NULL;
DROP INDEX intake_assets_source_message;
CREATE UNIQUE INDEX intake_assets_source_message ON intake_assets(source_chat_id, source_message_id)
  WHERE source_chat_id IS NOT NULL AND NOT retired;

ALTER TABLE telegram_intake_jobs ADD COLUMN confirmation_hash text UNIQUE;
ALTER TABLE telegram_intake_jobs ADD COLUMN paused_ids jsonb NOT NULL DEFAULT '[]'::jsonb;

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_agent') THEN
    GRANT UPDATE(retired,trashed_at) ON intake_assets TO wvb_agent;
    GRANT INSERT(generation,trashed_at), SELECT(generation,retired) ON intake_assets TO wvb_agent;
    GRANT SELECT(paused_ids) ON telegram_intake_jobs TO wvb_agent;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT(generation,retired) ON intake_assets TO wvb_api;
    GRANT SELECT(confirmation_hash,paused_ids), INSERT(confirmation_hash), UPDATE(paused_ids) ON telegram_intake_jobs TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_bot') THEN
    GRANT SELECT(generation,retired), INSERT(generation,trashed_at) ON intake_assets TO wvb_bot;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES(generation,retired) ON intake_assets TO wvb_publish;
    GRANT REFERENCES(confirmation_hash,paused_ids) ON telegram_intake_jobs TO wvb_publish;
  END IF;
END $$;
