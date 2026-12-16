-- Display-only profile fields for the administrator's already-authorized accounts.
ALTER TABLE account_sessions ADD COLUMN phone text;
ALTER TABLE account_sessions ADD COLUMN display_name text;
ALTER TABLE account_sessions ADD COLUMN username text;
ALTER TABLE account_sessions ADD COLUMN profile_checked_at timestamptz;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT(phone,display_name,username,profile_checked_at),
          UPDATE(phone,display_name,username,profile_checked_at) ON account_sessions TO wvb_api;
  END IF;
END $$;
