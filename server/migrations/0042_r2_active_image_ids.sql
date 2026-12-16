-- Gate subsequent site writes without giving API or publisher the reader's object view.
CREATE VIEW r2_active_image_ids AS SELECT opaque_id FROM r2_readable_images;
REVOKE ALL ON r2_active_image_ids FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT ON r2_active_image_ids TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT SELECT ON r2_active_image_ids TO wvb_publish;
  END IF;
END $$;
