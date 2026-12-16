CREATE TABLE frame_origins (
  id uuid PRIMARY KEY,
  asset_id uuid NOT NULL REFERENCES intake_assets (id),
  original_version text NOT NULL CHECK (original_version = 'intake:' || asset_id::text),
  original_sha256 char(64) NOT NULL CHECK (original_sha256 ~ '^[0-9a-f]{64}$'),
  original_size bigint NOT NULL CHECK (original_size > 0),
  ms integer NOT NULL CHECK (ms >= 0 AND ms < 86400000),
  attachment_id uuid NOT NULL REFERENCES attachments (id),
  image_sha256 char(64) NOT NULL CHECK (image_sha256 ~ '^[0-9a-f]{64}$'),
  UNIQUE (asset_id, original_sha256, ms, attachment_id)
);

ALTER TABLE frames ADD COLUMN origin_id uuid REFERENCES frame_origins (id);

-- 自动入队与回收使用同一把素材锁。已有任务状态变化由任务自身的租约保护。
CREATE OR REPLACE FUNCTION enqueue_telegram_original() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'sent' THEN
    PERFORM pg_advisory_xact_lock(hashtextextended('wvb-media-retention:' || NEW.asset_id::text, 0));
    INSERT INTO telegram_original_jobs (asset_id)
      SELECT id FROM intake_assets WHERE id = NEW.asset_id AND media_kind = 'video'
      ON CONFLICT (asset_id) DO NOTHING;
  END IF;
  RETURN NEW;
END;
$$;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT ON frame_origins TO wvb_api;
    GRANT SELECT ON publish_original_pins TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON frame_origins TO wvb_publish;
  END IF;
END $$;
