CREATE TABLE telegram_original_channel (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  mode text NOT NULL CHECK (mode IN ('auto', 'user', 'bot')),
  account text,
  CHECK ((mode = 'user') = (account IS NOT NULL)),
  CHECK (account IS NULL OR account ~ '^user:[1-9][0-9]{0,18}$')
);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT, UPDATE ON telegram_original_channel TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_agent') THEN
    GRANT SELECT ON telegram_original_channel TO wvb_agent;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_bot') THEN
    GRANT SELECT (verified) ON telegram_original_jobs TO wvb_bot;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON telegram_original_channel TO wvb_publish;
  END IF;
END;
$$;
