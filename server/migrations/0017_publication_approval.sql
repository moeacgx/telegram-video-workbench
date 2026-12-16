CREATE TABLE publish_approvals (
  site text NOT NULL,
  work_id uuid NOT NULL,
  version integer NOT NULL,
  approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (site, work_id, version),
  FOREIGN KEY (site, work_id, version) REFERENCES publish_jobs ON DELETE RESTRICT
);

REVOKE ALL ON publish_approvals FROM PUBLIC;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    REVOKE ALL ON publish_approvals FROM wvb_api;
    GRANT SELECT ON publish_approvals TO wvb_api;
    GRANT INSERT (site, work_id, version) ON publish_approvals TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    REVOKE ALL ON publish_approvals FROM wvb_publish;
    GRANT SELECT ON publish_approvals TO wvb_publish;
  END IF;
END $$;
