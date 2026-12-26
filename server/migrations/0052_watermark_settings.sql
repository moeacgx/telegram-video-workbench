-- 0052: Watermark designer settings for albums and video screenshots,
-- plus per-draft skip_watermark and synthesized cover flag to prevent double watermarking.

CREATE TABLE watermark_settings (
  singleton  boolean     PRIMARY KEY DEFAULT true CHECK (singleton),
  revision   integer     NOT NULL DEFAULT 1 CHECK (revision >= 1),
  config     jsonb       NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO watermark_settings (singleton, revision, config)
VALUES (true, 1, '{}'::jsonb)
ON CONFLICT (singleton) DO NOTHING;

ALTER TABLE drafts ADD COLUMN skip_watermark boolean NOT NULL DEFAULT false;
ALTER TABLE drafts ADD COLUMN cover_synthesized boolean NOT NULL DEFAULT false;

REVOKE ALL ON watermark_settings FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT, UPDATE ON watermark_settings TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT SELECT ON watermark_settings TO wvb_publish;
  END IF;
END $$;
