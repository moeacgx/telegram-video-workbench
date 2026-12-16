-- 已有待定回执可能发过。新登记显式以尚未发送开始。
ALTER TABLE intake_receipts ADD COLUMN attempt_started boolean NOT NULL DEFAULT true;
ALTER TABLE intake_receipts ALTER COLUMN attempt_started SET DEFAULT false;

CREATE TABLE telegram_intake_jobs (
  id uuid PRIMARY KEY,
  source_id text NOT NULL,
  account text NOT NULL,
  source_peer bigint NOT NULL,
  message_ids jsonb NOT NULL CHECK (jsonb_typeof(message_ids) = 'array'),
  state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'claimed', 'needs_reconcile', 'failed', 'finished')),
  lease_token uuid,
  lease_until timestamptz,
  available_at timestamptz NOT NULL DEFAULT now(),
  created_at timestamptz NOT NULL DEFAULT now(),
  results jsonb NOT NULL DEFAULT '[]'::jsonb,
  error text,
  CHECK ((state = 'claimed') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)),
  CHECK ((lease_token IS NULL) = (lease_until IS NULL))
);

CREATE INDEX telegram_intake_jobs_ready ON telegram_intake_jobs (account, created_at, id)
  WHERE state IN ('queued', 'claimed', 'needs_reconcile');

CREATE UNIQUE INDEX intake_receipts_delivery_ticket ON intake_receipts (ticket)
  WHERE lane IN ('dm', 'resend') AND ticket IS NOT NULL;
