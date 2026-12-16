ALTER TABLE r2_buckets ADD COLUMN registered boolean NOT NULL DEFAULT true;

DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT UPDATE (label,registered) ON r2_buckets TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_r2_creator') THEN
    GRANT UPDATE (label,registered) ON r2_buckets TO wvb_r2_creator;
  END IF;
END $$;
