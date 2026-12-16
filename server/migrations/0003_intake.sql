-- 0003: intake lane — one asset row per media item, one receipt row per delivery attempt.
-- Append-only: 0001 (drafts, episodes, frames, attachments) and 0002 (account_sessions) are untouched.
--
-- Three entrances share these tables: authorized source history, the bot's private chat, and the
-- relay channel itself. Each keeps its own stable identity so dedupe never depends on a file name:
--   source history / relay copy  -> (source_chat_id, source_message_id)
--   bot private chat             -> (bot_id, dm chat_id, message_id) in intake_bot_messages
--   relay channel                -> (relay_chat_id, relay_message_id) in intake_receipts
-- An unknown source identity stays NULL on both columns; there is no fallback that guesses it.

CREATE TABLE intake_assets (
  id                uuid        PRIMARY KEY,
  -- which entrance registered this media first; it is not the media's identity
  origin            text        NOT NULL CHECK (origin IN ('source', 'bot_dm', 'relay')),
  -- source message identity, both columns present or both NULL
  source_chat_id    bigint,
  source_message_id bigint,
  -- forum group topic: the topic root message id, stable across renames
  source_topic_id   bigint,
  -- album membership: grouped id, 1-based position inside the album (TGClone group_index), size when known
  album_group_id    bigint,
  album_index       integer,
  album_size        integer,
  media_kind        text        NOT NULL CHECK (media_kind IN ('video', 'document')),
  -- display only. Never part of an identity check, never used to merge two messages.
  file_name         text        CHECK (file_name IS NULL OR length(file_name) BETWEEN 1 AND 300),
  caption           text,
  size_bytes        bigint      CHECK (size_bytes IS NULL OR size_bytes >= 0),
  duration_ms       integer     CHECK (duration_ms IS NULL OR duration_ms >= 0),
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT intake_assets_source_pair CHECK (
    (source_chat_id IS NULL) = (source_message_id IS NULL)),
  CONSTRAINT intake_assets_source_positive CHECK (
    source_chat_id IS NULL OR (source_chat_id > 0 AND source_message_id > 0)),
  CONSTRAINT intake_assets_topic_needs_source CHECK (
    source_topic_id IS NULL OR (source_chat_id IS NOT NULL AND source_topic_id > 0)),
  CONSTRAINT intake_assets_album_pair CHECK (
    (album_group_id IS NULL) = (album_index IS NULL)),
  CONSTRAINT intake_assets_album_needs_source CHECK (
    album_group_id IS NULL OR source_chat_id IS NOT NULL),
  CONSTRAINT intake_assets_album_index CHECK (album_index IS NULL OR album_index >= 1),
  CONSTRAINT intake_assets_album_size CHECK (
    album_size IS NULL OR (album_index IS NOT NULL AND album_size >= album_index)),
  -- history collection always knows which source message it read
  CONSTRAINT intake_assets_source_origin CHECK (
    origin <> 'source' OR (source_chat_id IS NOT NULL AND source_message_id IS NOT NULL))
);

-- A known source message is imported exactly once per workbench.
CREATE UNIQUE INDEX intake_assets_source_message
  ON intake_assets (source_chat_id, source_message_id)
  WHERE source_chat_id IS NOT NULL;

-- Album order is read back by position, never by arrival order.
CREATE INDEX intake_assets_album
  ON intake_assets (source_chat_id, album_group_id, album_index)
  WHERE album_group_id IS NOT NULL;

-- Two same-named forum topics in different groups stay apart; this index serves topic-scoped reads.
CREATE INDEX intake_assets_topic
  ON intake_assets (source_chat_id, source_topic_id)
  WHERE source_topic_id IS NOT NULL;

CREATE TABLE intake_bot_messages (
  id         uuid        PRIMARY KEY,
  asset_id   uuid        NOT NULL REFERENCES intake_assets (id) ON DELETE RESTRICT,
  bot_id     bigint      NOT NULL CHECK (bot_id > 0),
  chat_id    bigint      NOT NULL CHECK (chat_id > 0),
  message_id bigint      NOT NULL CHECK (message_id > 0),
  created_at timestamptz NOT NULL DEFAULT now(),
  -- private intake dedupes by bot identity, chat and message, not by whoever forwarded it
  CONSTRAINT intake_bot_messages_identity UNIQUE (bot_id, chat_id, message_id)
);

CREATE INDEX intake_bot_messages_asset ON intake_bot_messages (asset_id);

CREATE TABLE intake_receipts (
  id               uuid        PRIMARY KEY,
  asset_id         uuid        NOT NULL REFERENCES intake_assets (id) ON DELETE RESTRICT,
  lane             text        NOT NULL CHECK (lane IN ('forward', 'resend', 'dm', 'relay')),
  -- deterministic per attempt, so a repeated event cannot open a second receipt
  dedupe_key       text        NOT NULL CHECK (dedupe_key ~ '^[a-z]+(:-?[0-9]+){2,4}(:[a-z]+)?$'),
  status           text        NOT NULL CHECK (status IN
                     ('pending', 'sent', 'unsupported_form', 'permission_denied',
                      'content_protected', 'unknown', 'absent')),
  relay_chat_id    bigint,
  relay_message_id bigint,
  -- transport handle used to check an unknown result before anything is resent
  ticket           text        CHECK (ticket IS NULL OR length(ticket) BETWEEN 1 AND 200),
  error            text        CHECK (error IS NULL OR length(error) <= 500),
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT intake_receipts_key UNIQUE (dedupe_key),
  CONSTRAINT intake_receipts_relay_pair CHECK (
    (relay_chat_id IS NULL) = (relay_message_id IS NULL)),
  CONSTRAINT intake_receipts_relay_positive CHECK (
    relay_chat_id IS NULL OR (relay_chat_id > 0 AND relay_message_id > 0)),
  -- a receipt may only claim "delivered" by naming the relay message it was delivered as
  CONSTRAINT intake_receipts_sent_has_relay CHECK (
    status <> 'sent' OR relay_message_id IS NOT NULL)
);

-- One relay message carries one asset: a channel observation and a send receipt for the same
-- message are the same row, merged in one transaction instead of duplicated.
CREATE UNIQUE INDEX intake_receipts_relay_message
  ON intake_receipts (relay_chat_id, relay_message_id)
  WHERE relay_message_id IS NOT NULL;

CREATE INDEX intake_receipts_asset ON intake_receipts (asset_id, created_at);
CREATE INDEX intake_receipts_open ON intake_receipts (asset_id) WHERE status = 'pending';
