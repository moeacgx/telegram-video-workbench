-- Allow information_schema.columns validation without exposing source or credential rows.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON service_secrets, console_sources TO wvb_publish;
  END IF;
END $$;
