CREATE TABLE telegram_application (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    revision bigint NOT NULL DEFAULT 0,
    enabled boolean,
    api_id text,
    api_hash text,
    relay text,
    relay_name text,
    relay_account text
);
INSERT INTO telegram_application DEFAULT VALUES;
ALTER TABLE console_sources ADD COLUMN topic_id text;
ALTER TABLE console_sources ADD COLUMN topic_name text;
ALTER TABLE console_sources DROP CONSTRAINT console_sources_peer_key;
ALTER TABLE console_sources ADD CONSTRAINT console_sources_scope_key UNIQUE NULLS NOT DISTINCT(peer,topic_id);
ALTER TABLE telegram_intake_jobs ADD COLUMN source_snapshot jsonb;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT,UPDATE ON telegram_application TO wvb_api;
    GRANT INSERT(source_snapshot),SELECT(source_snapshot) ON telegram_intake_jobs TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_agent') THEN
    GRANT SELECT ON telegram_application TO wvb_agent;
    GRANT SELECT(source_snapshot) ON telegram_intake_jobs TO wvb_agent;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_bot') THEN
    GRANT SELECT ON telegram_application TO wvb_bot;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON telegram_application TO wvb_publish;
  END IF;
END $$;
