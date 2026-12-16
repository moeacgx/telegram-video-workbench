-- 0002: encrypted Telegram StringSession storage for accounts this workbench authorized itself.
-- Append-only: 0001 (drafts, covers, attachments) is untouched.
--
-- Only ciphertext is stored. Keys live outside the database and are injected per deployment,
-- each row records which key version sealed it so a key rotation can be done one row at a time.
-- account_key binds the ciphertext to one identity: user:<telegram_id> or bot:<bot_id>.

CREATE TABLE account_sessions (
  id           uuid        PRIMARY KEY,
  kind         text        NOT NULL CHECK (kind IN ('user', 'bot')),
  telegram_id  bigint      NOT NULL CHECK (telegram_id > 0),
  account_key  text        NOT NULL CHECK (account_key ~ '^(user|bot):[1-9][0-9]{0,19}$'),
  key_version  text        NOT NULL CHECK (key_version ~ '^[A-Za-z0-9_.-]{1,32}$'),
  nonce        bytea       NOT NULL CHECK (octet_length(nonce) = 12),
  ciphertext   bytea       NOT NULL CHECK (octet_length(ciphertext) >= 17),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  -- One stored session per account identity: a second authorization replaces the first.
  CONSTRAINT account_sessions_identity UNIQUE (kind, telegram_id),
  -- The identity used as associated data must match the row it is stored on, so a ciphertext
  -- cannot be moved to another account and still decrypt.
  CONSTRAINT account_sessions_identity_binding CHECK (account_key = kind || ':' || telegram_id::text)
);

CREATE INDEX account_sessions_account ON account_sessions (account_key);
