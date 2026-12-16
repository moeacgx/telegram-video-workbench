-- Local session observations. These are never a claim that Telegram is currently online.
ALTER TABLE account_sessions ADD COLUMN session_status text NOT NULL DEFAULT 'unverified'
  CHECK(session_status IN ('unverified','authorized','invalid'));
ALTER TABLE account_sessions ADD COLUMN session_checked_at timestamptz;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT DELETE ON account_sessions,telegram_agent_accounts TO wvb_api;
    GRANT SELECT(session_status,session_checked_at),UPDATE(session_status,session_checked_at) ON account_sessions TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_agent') THEN
    GRANT SELECT(updated_at) ON account_sessions TO wvb_agent;
    GRANT UPDATE(session_status,session_checked_at) ON account_sessions TO wvb_agent;
  END IF;
END $$;
