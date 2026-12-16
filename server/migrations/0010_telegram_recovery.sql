-- 相册读回和分页以源消息 ID 为稳定排序键，兼容之前按选中批次记录的位置。
DROP INDEX intake_assets_album;
CREATE INDEX intake_assets_album ON intake_assets (source_chat_id, album_group_id, source_message_id)
  WHERE album_group_id IS NOT NULL;

CREATE TABLE telegram_intake_events (
  kind text NOT NULL CHECK (kind IN ('dm', 'relay')),
  bot_id bigint NOT NULL CHECK (bot_id >= 0),
  chat_id bigint NOT NULL,
  message_id bigint NOT NULL CHECK (message_id > 0),
  payload jsonb NOT NULL,
  document_id bigint,
  media_ref bytea,
  received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  state text NOT NULL DEFAULT 'queued'
    CHECK (state IN ('queued', 'done', 'needs_reconcile', 'needs_resubmit')),
  next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  error text,
  PRIMARY KEY (kind, bot_id, chat_id, message_id),
  CHECK ((kind = 'dm' AND bot_id > 0 AND chat_id > 0) OR (kind = 'relay' AND bot_id = 0 AND chat_id < 0))
);

CREATE INDEX telegram_intake_events_retry ON telegram_intake_events
  (kind, bot_id, chat_id, next_attempt_at, message_id) WHERE state = 'queued';

CREATE TABLE telegram_bot_progress (
  bot_id bigint PRIMARY KEY,
  last_seen_at timestamptz NOT NULL
);

CREATE TABLE telegram_bot_private_gaps (
  id uuid PRIMARY KEY,
  bot_id bigint NOT NULL,
  possible_from timestamptz,
  through_at timestamptz NOT NULL,
  acknowledged_at timestamptz
);

CREATE TABLE telegram_relay_progress (
  chat_id bigint PRIMARY KEY,
  last_message_id bigint NOT NULL DEFAULT 0,
  checked_at timestamptz,
  next_check_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  error text
);

CREATE TABLE telegram_agent_accounts (
  account text PRIMARY KEY,
  claimable_until timestamptz NOT NULL
);

-- 旧版本只有未开始投递的私聊回执，缺少可恢复的媒体定位信息。
WITH legacy AS (
  UPDATE intake_receipts
     SET status = 'absent', error = '旧版私聊收件缺少可恢复的媒体引用，请重发原消息。', updated_at = now()
   WHERE lane = 'dm' AND status = 'pending' AND NOT attempt_started
   RETURNING dedupe_key, error
)
INSERT INTO telegram_intake_events (kind, bot_id, chat_id, message_id, payload, state, error)
SELECT 'dm', split_part(dedupe_key, ':', 2)::bigint, split_part(dedupe_key, ':', 3)::bigint,
       split_part(dedupe_key, ':', 4)::bigint, '{}'::jsonb, 'needs_resubmit', error
  FROM legacy WHERE dedupe_key ~ '^bot:[0-9]+:[0-9]+:[0-9]+$';
