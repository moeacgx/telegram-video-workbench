ALTER TABLE intake_assets ADD COLUMN submitted_at timestamptz;

-- Already submitted work belongs to the publication queue, including retries.
UPDATE intake_assets a SET submitted_at = clock_timestamp()
WHERE EXISTS (
  SELECT 1 FROM publish_original_pins p
  WHERE lower(replace(p.asset_id, '-', '')) = replace(a.id::text, '-', '')
) OR EXISTS (
  SELECT 1 FROM publish_preparations p
  JOIN drafts d ON (d.id,d.version) = (p.work_id,p.version)
  JOIN episodes e ON e.draft_id = d.id
  WHERE lower(replace(e.asset_id, '-', '')) = replace(a.id::text, '-', '')
);

DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT UPDATE (submitted_at) ON intake_assets TO wvb_api;
  END IF;
END $$;
