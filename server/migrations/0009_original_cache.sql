-- 中转送达与原片入队在同一个事务提交。旧素材可以按 UUID 单独请求补齐。
CREATE TABLE telegram_original_jobs (
  asset_id uuid PRIMARY KEY REFERENCES intake_assets (id) ON DELETE RESTRICT,
  state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'claimed', 'ready', 'failed')),
  attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  lease_token uuid,
  lease_until timestamptz,
  available_at timestamptz NOT NULL DEFAULT now(),
  verified jsonb CHECK (verified IS NULL OR jsonb_typeof(verified) = 'object'),
  error text,
  CHECK ((state = 'claimed') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
  CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
  CHECK (state <> 'ready' OR verified IS NOT NULL)
);

CREATE INDEX telegram_original_jobs_pending ON telegram_original_jobs (available_at, asset_id)
  WHERE state IN ('queued', 'claimed');

CREATE FUNCTION enqueue_telegram_original() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'sent' THEN
    INSERT INTO telegram_original_jobs (asset_id)
      SELECT id FROM intake_assets WHERE id = NEW.asset_id AND media_kind = 'video'
      ON CONFLICT (asset_id) DO NOTHING;
  END IF;
  RETURN NEW;
END;
$$;

CREATE TRIGGER telegram_original_on_delivery
  AFTER INSERT OR UPDATE OF status ON intake_receipts
  FOR EACH ROW EXECUTE FUNCTION enqueue_telegram_original();
