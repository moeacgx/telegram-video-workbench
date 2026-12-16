CREATE TABLE telegram_bot_settings (
  singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
  revision bigint NOT NULL DEFAULT 0,
  sealed_token text
);
INSERT INTO telegram_bot_settings DEFAULT VALUES;
CREATE VIEW telegram_bot_settings_status AS
  SELECT revision,sealed_token IS NOT NULL AS saved FROM telegram_bot_settings;
ALTER TABLE telegram_worker_presence ADD COLUMN config_revision bigint;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT ON telegram_bot_settings_status TO wvb_api;
    GRANT SELECT(singleton,revision),UPDATE(revision,sealed_token) ON telegram_bot_settings TO wvb_api;
    GRANT UPDATE(config_revision),SELECT(config_revision) ON telegram_worker_presence TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_bot') THEN
    GRANT SELECT ON telegram_bot_settings TO wvb_bot;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON telegram_bot_settings TO wvb_publish;
  END IF;
END $$;
