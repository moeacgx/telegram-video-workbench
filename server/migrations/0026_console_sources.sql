CREATE TABLE console_sources (
  id text PRIMARY KEY, kind text NOT NULL CHECK(kind IN ('channel','group')),
  name text NOT NULL, peer bigint UNIQUE NOT NULL, account text NOT NULL,
  forum boolean NOT NULL, revision bigint NOT NULL DEFAULT 1
);
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT,INSERT,UPDATE ON console_sources TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_agent') THEN
    GRANT SELECT ON console_sources TO wvb_agent;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_bot') THEN
    GRANT SELECT ON console_sources TO wvb_bot;
  END IF;
END $$;
