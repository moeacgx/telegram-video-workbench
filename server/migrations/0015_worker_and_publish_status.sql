CREATE TABLE telegram_worker_presence (
  role text PRIMARY KEY CHECK (role IN ('agent', 'bot')),
  seen_at timestamptz NOT NULL
);

ALTER TABLE publish_steps DROP CONSTRAINT publish_steps_status_check;
ALTER TABLE publish_steps ADD CONSTRAINT publish_steps_status_check
  CHECK (status IN ('pending', 'running', 'unknown', 'retry', 'failed', 'succeeded'));

-- 旧任务若已有 Bunny 失败状态的远端证据，升级后直接等人工处理。
UPDATE publish_steps SET status = 'failed', retry_at = NULL,
  reason = 'Bunny 处理失败。请检查同一视频的转码状态，处理后重新核验。'
  WHERE kind = 'bunny_ready' AND status = 'retry' AND checkpoint->'status' IN ('5'::jsonb, '6'::jsonb);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT ON telegram_worker_presence TO wvb_api;
    GRANT UPDATE (seen_at) ON telegram_worker_presence TO wvb_api;
    GRANT UPDATE (status) ON publish_steps TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON telegram_worker_presence TO wvb_publish;
  END IF;
END $$;
