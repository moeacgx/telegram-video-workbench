-- Per-chat/topic manual collection and automatic listen-collection progress.
CREATE TABLE telegram_listen_progress (
  chat_id bigint NOT NULL CHECK (chat_id > 0),
  topic_id bigint NOT NULL DEFAULT 0 CHECK (topic_id >= 0),
  mode text NOT NULL DEFAULT 'inherit' CHECK (mode IN ('inherit', 'on', 'off')),
  listen_cursor bigint NOT NULL DEFAULT 0 CHECK (listen_cursor >= 0),
  listen_seeded boolean NOT NULL DEFAULT false,
  listen_inherited boolean NOT NULL DEFAULT false,
  catchup_until bigint NOT NULL DEFAULT 0 CHECK (catchup_until >= 0),
  catchup_latest bigint NOT NULL DEFAULT 0 CHECK (catchup_latest >= 0),
  deferred jsonb NOT NULL DEFAULT '[]'::jsonb,
  tail_album jsonb NOT NULL DEFAULT '{}'::jsonb,
  collect_cursor bigint NOT NULL DEFAULT 0 CHECK (collect_cursor >= 0),
  source_account text NOT NULL DEFAULT '',
  listen_epoch bigint NOT NULL DEFAULT 0,
  listen_seed_at timestamptz,
  listen_seed_id bigint CHECK (listen_seed_id IS NULL OR listen_seed_id > 0),
  revision bigint NOT NULL DEFAULT 0,
  listen_error text,
  listen_checked_at timestamptz,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (chat_id, topic_id)
);

-- Shared Telegram flood-wait deadlines between API and Agent processes.
CREATE TABLE telegram_flood_waits (
  account_key text PRIMARY KEY,
  blocked_until timestamptz NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Ordinary groups allocate message IDs per reading account. Keep that account
-- beside the source identity so assets and receipts never collide across rebindings.
ALTER TABLE intake_assets ADD COLUMN source_account text NOT NULL DEFAULT '';
ALTER TABLE intake_assets ADD COLUMN source_conflict boolean NOT NULL DEFAULT false;
ALTER TABLE intake_assets ADD COLUMN source_conflict_chats bigint[];
DROP INDEX intake_assets_source_message;
CREATE UNIQUE INDEX intake_assets_source_message
  ON intake_assets (source_chat_id, source_message_id, source_account)
  WHERE source_chat_id IS NOT NULL AND NOT retired;
DROP INDEX intake_source_generation;
CREATE UNIQUE INDEX intake_source_generation
  ON intake_assets (source_chat_id, source_message_id, source_account, generation)
  WHERE source_chat_id IS NOT NULL;
CREATE INDEX intake_assets_source_conflict_source
  ON intake_assets (source_chat_id, source_message_id)
  WHERE source_conflict AND NOT retired;
CREATE INDEX intake_assets_source_conflict_message
  ON intake_assets (source_message_id)
  WHERE source_conflict AND NOT retired;
CREATE INDEX intake_assets_source_conflict_chats
  ON intake_assets USING gin (source_conflict_chats)
  WHERE source_conflict AND NOT retired;
CREATE INDEX telegram_intake_jobs_auto_cleanup
  ON telegram_intake_jobs (created_at, id)
  WHERE state = 'failed' AND source_snapshot->>'auto_cleanup' = 'true';

-- Old prefix stripping changed the stored identity of basic groups whose chat id
-- started with 100. Move those assets to the current Telethon-offset identity.
WITH old_ordinary_jobs AS (
  SELECT j.id, j.results, j.message_ids, j.created_at, j.state, j.source_peer, j.account,
         abs(j.source_peer) AS new_chat,
         substr(abs(j.source_peer)::text, 4)::bigint AS old_chat
  FROM telegram_intake_jobs j
  WHERE j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
    AND left(abs(j.source_peer)::text, 3) = '100'
    AND length(abs(j.source_peer)::text) > 3
),
any_job_receipts AS (
  SELECT DISTINCT item->>'receipt' AS receipt_id
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE item->>'receipt' IS NOT NULL
),
explicit_assets AS (
  SELECT a.id, oj.new_chat, oj.account
  FROM intake_assets a
  JOIN old_ordinary_jobs oj ON a.source_chat_id = oj.old_chat
  JOIN intake_receipts r ON r.asset_id = a.id
  WHERE a.origin = 'source'
    AND EXISTS (
      SELECT 1 FROM jsonb_array_elements(oj.results) item
      WHERE item->>'receipt' = r.id::text
    )
    AND NOT EXISTS (
      SELECT 1
      FROM telegram_intake_jobs other_job
      CROSS JOIN LATERAL jsonb_array_elements(other_job.results) item
      WHERE other_job.source_peer <> oj.source_peer
        AND other_job.state <> 'queued'
        AND item->>'receipt' = r.id::text
    )
),
fallback_assets AS (
  SELECT a.id, oj.new_chat, oj.account
  FROM intake_assets a
  JOIN old_ordinary_jobs oj ON a.source_chat_id = oj.old_chat
  JOIN intake_receipts r ON r.asset_id = a.id
  WHERE a.origin = 'source'
    AND NOT EXISTS (SELECT 1 FROM explicit_assets e WHERE e.id = a.id)
    AND NOT EXISTS (
      SELECT 1 FROM intake_receipts r2
      JOIN any_job_receipts ar ON ar.receipt_id = r2.id::text
      WHERE r2.asset_id = a.id
    )
    AND oj.state <> 'queued'
    AND oj.message_ids @> jsonb_build_array(a.source_message_id)
    AND r.updated_at >= oj.created_at
    AND NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(oj.results) item
      WHERE item->>'messageId' = a.source_message_id::text
        AND item->>'status' IS NOT NULL
        AND item->>'status' NOT IN ('sent', 'unknown')
    )
    AND NOT EXISTS (
      SELECT 1 FROM telegram_intake_jobs other_job
      WHERE other_job.source_peer <> oj.source_peer
        AND other_job.state <> 'queued'
        AND (CASE
               WHEN other_job.source_peer >= 0 THEN other_job.source_peer
               WHEN other_job.source_peer <= -1000000000001 THEN -other_job.source_peer - 1000000000000
               ELSE abs(other_job.source_peer)
             END) = a.source_chat_id
        AND other_job.message_ids @> jsonb_build_array(a.source_message_id)
    )
),
old_assets AS (
  SELECT id, min(new_chat) AS new_chat, min(account) AS account
  FROM (SELECT * FROM explicit_assets UNION ALL SELECT * FROM fallback_assets) candidates
  GROUP BY id
  HAVING count(DISTINCT new_chat) = 1 AND count(DISTINCT account) = 1
)
UPDATE intake_assets a
SET source_chat_id = oa.new_chat, source_account = oa.account
FROM old_assets oa
WHERE a.id = oa.id;

WITH old_ordinary_jobs AS (
  SELECT j.id, j.results, j.message_ids, j.created_at, j.state, j.source_peer, j.account,
         abs(j.source_peer) AS new_chat,
         substr(abs(j.source_peer)::text, 4)::bigint AS old_chat
  FROM telegram_intake_jobs j
  WHERE j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
    AND left(abs(j.source_peer)::text, 3) = '100'
    AND length(abs(j.source_peer)::text) > 3
),
other_receipts AS (
  SELECT DISTINCT j.source_peer, item->>'receipt' AS receipt_id
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE item->>'receipt' IS NOT NULL AND j.state <> 'queued'
),
old_ambiguous_chat AS (
  SELECT a.id, min(o.new_chat) AS new_chat
  FROM intake_assets a
  JOIN old_ordinary_jobs o ON a.source_chat_id = o.old_chat
  JOIN intake_receipts r ON r.asset_id = a.id
  WHERE a.origin = 'source' AND a.source_account = ''
    AND (
      EXISTS (SELECT 1 FROM jsonb_array_elements(o.results) item
              WHERE item->>'receipt' = r.id::text)
      OR (o.state <> 'queued' AND o.message_ids @> jsonb_build_array(a.source_message_id)
          AND r.updated_at >= o.created_at)
    )
    AND NOT EXISTS (
      SELECT 1
      FROM other_receipts e
      JOIN intake_receipts r2 ON r2.id::text = e.receipt_id
      WHERE r2.asset_id = a.id AND e.source_peer <> o.source_peer
    )
    AND NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(o.results) item
      WHERE item->>'messageId' = a.source_message_id::text
        AND item->>'status' IS NOT NULL
        AND item->>'status' NOT IN ('sent', 'unknown')
    )
    AND NOT EXISTS (
      SELECT 1 FROM telegram_intake_jobs other_job
      WHERE other_job.source_peer <> o.source_peer
        AND other_job.state <> 'queued'
        AND (CASE
               WHEN other_job.source_peer >= 0 THEN other_job.source_peer
               WHEN other_job.source_peer <= -1000000000001 THEN -other_job.source_peer - 1000000000000
               ELSE abs(other_job.source_peer)
             END) = a.source_chat_id
        AND other_job.message_ids @> jsonb_build_array(a.source_message_id)
    )
  GROUP BY a.id
  HAVING count(DISTINCT o.new_chat) = 1
)
UPDATE intake_assets a
SET source_chat_id = oa.new_chat, source_account = 'user:0'
FROM old_ambiguous_chat oa
WHERE a.id = oa.id AND a.source_account = '';

WITH job_receipts AS (
  SELECT j.account, item->>'receipt' AS receipt_id, j.created_at,
         CASE
           WHEN j.source_peer >= 0 THEN j.source_peer
           WHEN j.source_peer <= -1000000000001 THEN -j.source_peer - 1000000000000
           ELSE abs(j.source_peer)
         END AS chat_id
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE j.account <> ''
    AND j.state <> 'queued'
    AND j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
    AND item->>'receipt' IS NOT NULL
),
ambiguous_accounts AS (
  SELECT r.asset_id
  FROM intake_receipts r
  JOIN job_receipts jr ON jr.receipt_id = r.id::text
  GROUP BY r.asset_id
  HAVING count(DISTINCT jr.account) > 1
),
expanded_job_receipts AS (
  SELECT j.source_peer, j.source_snapshot, item->>'receipt' AS receipt_id
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE item->>'receipt' IS NOT NULL AND j.state <> 'queued'
),
expanded_other_receipts AS (
  SELECT DISTINCT e.receipt_id,
         CASE
           WHEN e.source_peer >= 0 THEN e.source_peer
           WHEN e.source_peer <= -1000000000001 THEN -e.source_peer - 1000000000000
           ELSE abs(e.source_peer)
         END AS chat_id
  FROM expanded_job_receipts e
  WHERE NOT (
    e.source_peer >= -1000000000000 AND e.source_peer < 0
    AND (e.source_snapshot IS NULL
         OR (e.source_snapshot->>'kind' = 'group'
             AND COALESCE((e.source_snapshot->>'forum')::boolean, false) = false))
  )
),
explicit_other_assets AS (
  SELECT DISTINCT r.asset_id
  FROM expanded_other_receipts e
  JOIN intake_receipts r ON r.id::text = e.receipt_id
),
ordinary_job_receipts AS (
  SELECT DISTINCT item->>'receipt' AS receipt_id, abs(j.source_peer) AS chat_id
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE item->>'receipt' IS NOT NULL
    AND j.state <> 'queued'
    AND j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
),
asset_receipt_chats AS (
  SELECT r.asset_id,
         array_agg(DISTINCT evidence.chat_id ORDER BY evidence.chat_id) AS chats,
         count(DISTINCT evidence.identity) AS identities
  FROM (
    SELECT receipt_id, 'ordinary:'||chat_id AS identity, chat_id FROM ordinary_job_receipts
    UNION
    SELECT receipt_id, 'other:'||chat_id AS identity, chat_id FROM expanded_other_receipts
  ) evidence
  JOIN intake_receipts r ON r.id::text = evidence.receipt_id
  GROUP BY r.asset_id
),
conflict_assets AS (
  SELECT asset_id, chats AS conflict_chats
  FROM asset_receipt_chats
  WHERE identities > 1
),
receipt_match AS (
  SELECT DISTINCT ON (a.id) a.id AS asset_id, jr.account
  FROM intake_assets a
  JOIN intake_receipts r ON r.asset_id = a.id AND r.lane IN ('forward', 'resend')
  JOIN job_receipts jr ON jr.receipt_id = r.id::text
  WHERE a.origin = 'source' AND a.source_account = ''
    AND a.source_chat_id = jr.chat_id
    AND a.id NOT IN (SELECT asset_id FROM ambiguous_accounts)
    AND a.id NOT IN (SELECT asset_id FROM explicit_other_assets)
    AND a.id NOT IN (SELECT asset_id FROM conflict_assets)
  ORDER BY a.id, jr.created_at
),
job_messages AS (
  SELECT CASE
           WHEN j.source_peer >= 0 THEN j.source_peer
           WHEN j.source_peer <= -1000000000001 THEN -j.source_peer - 1000000000000
           ELSE abs(j.source_peer)
         END AS chat_id,
         m.value::bigint AS message_id,
         j.source_peer,
         j.account,
         j.created_at
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements_text(j.message_ids) m
  WHERE j.account <> ''
    AND j.state IN ('claimed', 'needs_reconcile', 'failed')
    AND j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
    AND m.value ~ '^[0-9]+$'
    AND NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(j.results) item
      WHERE item->>'messageId' = m.value
        AND item->>'status' IS NOT NULL
        AND item->>'status' NOT IN ('sent', 'unknown')
    )
),
job_match AS (
  SELECT a.id AS asset_id, min(jm.account) AS account, count(DISTINCT jm.account) AS n
  FROM intake_assets a
  JOIN job_messages jm ON jm.chat_id = a.source_chat_id AND jm.message_id = a.source_message_id
  WHERE a.origin = 'source' AND a.source_account = ''
    AND a.id NOT IN (SELECT asset_id FROM ambiguous_accounts)
    AND a.id NOT IN (SELECT asset_id FROM explicit_other_assets)
    AND a.id NOT IN (SELECT asset_id FROM conflict_assets)
    AND NOT EXISTS (
      SELECT 1 FROM telegram_intake_jobs other_job
      WHERE other_job.source_peer <> jm.source_peer
        AND other_job.state <> 'queued'
        AND (CASE
               WHEN other_job.source_peer >= 0 THEN other_job.source_peer
               WHEN other_job.source_peer <= -1000000000001 THEN -other_job.source_peer - 1000000000000
               ELSE abs(other_job.source_peer)
             END) = a.source_chat_id
        AND other_job.message_ids @> jsonb_build_array(a.source_message_id)
    )
    AND EXISTS (
      SELECT 1 FROM intake_receipts r
      WHERE r.asset_id = a.id AND r.updated_at >= jm.created_at
    )
  GROUP BY a.id
)
UPDATE intake_assets a
SET source_account = CASE WHEN a.id IN (SELECT asset_id FROM conflict_assets) THEN ''
                          ELSE COALESCE(rm.account, jm.account, 'user:0') END,
    source_conflict = (a.id IN (SELECT asset_id FROM conflict_assets)),
    source_conflict_chats = (
      SELECT c.conflict_chats FROM conflict_assets c WHERE c.asset_id = a.id)
FROM (SELECT id FROM intake_assets WHERE origin = 'source'
      AND (source_account = '' OR id IN (SELECT asset_id FROM conflict_assets))) candidates
LEFT JOIN receipt_match rm ON rm.asset_id = candidates.id
LEFT JOIN job_match jm ON jm.asset_id = candidates.id AND jm.n = 1
  WHERE a.id = candidates.id
  AND (COALESCE(rm.account, jm.account) IS NOT NULL
       OR a.id IN (SELECT asset_id FROM ambiguous_accounts)
       OR a.id IN (SELECT asset_id FROM conflict_assets)
       OR a.id IN (SELECT asset_id FROM job_match WHERE n > 1));

-- A crashed ordinary-group task can leave a receipt without any per-message
-- result. When another chat type also has a task for the same raw chat/message
-- identity, the receipt cannot prove which owner created it; keep the record
-- conflict-marked so neither side silently reuses or duplicates it.
WITH job_messages AS (
  SELECT CASE
           WHEN j.source_peer >= 0 THEN j.source_peer
           WHEN j.source_peer <= -1000000000001 THEN -j.source_peer - 1000000000000
           ELSE abs(j.source_peer)
         END AS chat_id,
         CASE
           WHEN j.source_peer >= -1000000000000 AND j.source_peer < 0
             AND left(abs(j.source_peer)::text, 3) = '100'
             AND length(abs(j.source_peer)::text) > 3
           THEN substr(abs(j.source_peer)::text, 4)::bigint
         END AS old_chat_id,
         m.value::bigint AS message_id,
         j.source_peer,
         j.account,
         j.created_at
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements_text(j.message_ids) m
  WHERE j.account <> ''
    AND j.state IN ('claimed', 'needs_reconcile', 'failed')
    AND j.source_peer >= -1000000000000 AND j.source_peer < 0
    AND (j.source_snapshot IS NULL
         OR (j.source_snapshot->>'kind' = 'group'
             AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))
    AND m.value ~ '^[0-9]+$'
    AND NOT EXISTS (
      SELECT 1 FROM jsonb_array_elements(j.results) item
      WHERE item->>'messageId' = m.value
        AND item->>'status' IS NOT NULL
        AND item->>'status' NOT IN ('sent', 'unknown')
    )
),
explicit_other AS (
  SELECT DISTINCT r.asset_id
  FROM (
    SELECT j.source_peer, j.source_snapshot, item->>'receipt' AS receipt_id
    FROM telegram_intake_jobs j
    CROSS JOIN LATERAL jsonb_array_elements(j.results) item
    WHERE item->>'receipt' IS NOT NULL AND j.state <> 'queued'
  ) e
  JOIN intake_receipts r ON r.id::text = e.receipt_id
  WHERE NOT (
    e.source_peer >= -1000000000000 AND e.source_peer < 0
    AND (e.source_snapshot IS NULL
         OR (e.source_snapshot->>'kind' = 'group'
             AND COALESCE((e.source_snapshot->>'forum')::boolean, false) = false))
  )
),
cross_conflict AS (
  SELECT a.id AS asset_id,
         array_agg(DISTINCT conflicts.conflict_chat ORDER BY conflicts.conflict_chat) AS conflict_chats
  FROM intake_assets a
  JOIN job_messages jm
    ON jm.message_id = a.source_message_id
   AND (jm.chat_id = a.source_chat_id
        OR (jm.old_chat_id IS NOT NULL AND jm.old_chat_id = a.source_chat_id))
  JOIN LATERAL (
    SELECT CASE
             WHEN other_job.source_peer >= 0 THEN other_job.source_peer
             WHEN other_job.source_peer <= -1000000000001 THEN -other_job.source_peer - 1000000000000
             ELSE abs(other_job.source_peer)
           END AS chat_id
    FROM telegram_intake_jobs other_job
    WHERE other_job.source_peer <> jm.source_peer
      AND other_job.state <> 'queued'
      AND other_job.message_ids @> jsonb_build_array(a.source_message_id)
  ) other_chat
    ON other_chat.chat_id = a.source_chat_id
    OR other_chat.chat_id = jm.chat_id
    OR (jm.old_chat_id IS NOT NULL AND other_chat.chat_id = jm.old_chat_id)
  CROSS JOIN LATERAL (
    SELECT DISTINCT conflict.value AS conflict_chat
    FROM unnest(ARRAY[a.source_chat_id, jm.chat_id, jm.old_chat_id, other_chat.chat_id])
      AS conflict(value)
    WHERE conflict.value IS NOT NULL
  ) conflicts
  WHERE a.origin = 'source'
    AND a.source_account = ''
    AND NOT a.source_conflict
    AND a.id NOT IN (SELECT asset_id FROM explicit_other)
    AND EXISTS (
      SELECT 1 FROM intake_receipts r
      WHERE r.asset_id = a.id AND r.lane IN ('forward', 'resend')
        AND r.created_at >= jm.created_at
    )
  GROUP BY a.id
)
UPDATE intake_assets a
SET source_account = '', source_conflict = true,
    source_conflict_chats = c.conflict_chats
FROM cross_conflict c
WHERE a.id = c.asset_id;

-- Conflicting source identity cannot be used to read an original; retire any
-- queued download so the record stays eligible for safe removal instead.
UPDATE telegram_original_jobs j
SET state = 'failed', error = '来源历史聊天类型存在冲突，请核实素材归属。',
    lease_token = NULL, lease_until = NULL
FROM intake_assets a
WHERE a.id = j.asset_id AND a.source_conflict
  AND j.state IN ('queued', 'claimed');

-- Keep conflicting receipts for audit but leave the public identity keys free
-- so either side can register a clean new copy after manual resolution.
UPDATE intake_receipts r
SET dedupe_key = regexp_replace(
      r.dedupe_key, '^src:([0-9]+:[0-9]+(?::[0-9]+)?)(:(?:fwd|resend))$', 'src:\1:0\2')
FROM intake_assets a
WHERE r.asset_id = a.id AND a.source_conflict
  AND r.lane IN ('forward', 'resend')
  AND r.dedupe_key ~ '^src:[0-9]+:[0-9]+(?::[0-9]+)?:(?:fwd|resend)$';

DO $$
DECLARE
  rec record;
  parts text[];
  acct text;
BEGIN
  FOR rec IN
    SELECT r.id, r.dedupe_key, a.source_account, a.source_chat_id
    FROM intake_receipts r JOIN intake_assets a ON a.id = r.asset_id
    WHERE a.source_account <> ''
      AND r.lane IN ('forward', 'resend')
      AND r.dedupe_key LIKE 'src:%'
  LOOP
    parts := string_to_array(rec.dedupe_key, ':');
    acct := split_part(rec.source_account, ':', 2);
    IF array_length(parts, 1) >= 4 AND parts[1] = 'src' AND acct <> ''
       AND parts[array_length(parts, 1)] IN ('fwd', 'resend') THEN
      parts := ARRAY['srcacct', rec.source_chat_id::text] || parts[3:array_length(parts, 1)];
      UPDATE intake_receipts
      SET dedupe_key = array_to_string(parts[1:3] || ARRAY[acct] || parts[4:array_length(parts, 1)], ':')
      WHERE id = rec.id;
    END IF;
  END LOOP;
END $$;

-- Seed manual collection progress from verified historical manual jobs. Other
-- intake lanes (DM/relay observation) do not advance the manual collection cursor.
WITH jobs AS (
  SELECT CASE
           WHEN j.source_peer >= 0 THEN j.source_peer
             WHEN j.source_peer <= -1000000000001 THEN -j.source_peer - 1000000000000
             ELSE abs(j.source_peer)
         END AS chat_id,
         j.account,
         (j.source_peer >= -1000000000000 AND j.source_peer < 0
          AND (j.source_snapshot IS NULL
               OR (j.source_snapshot->>'kind' = 'group'
                   AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))) AS ordinary,
         item
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE COALESCE(j.source_snapshot->>'auto_listen', 'false') <> 'true'
    AND item->>'status' = 'sent'
    AND COALESCE(item->>'receipt', '') ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    AND COALESCE(item->>'messageId', '') ~ '^[0-9]+$'
    AND (
      NOT (j.source_peer >= -1000000000000 AND j.source_peer < 0
           AND (j.source_snapshot IS NULL
                OR (j.source_snapshot->>'kind' = 'group'
                    AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false)))
      OR EXISTS (
        SELECT 1 FROM console_sources s
        WHERE s.account = j.account AND s.kind = 'group' AND NOT s.forum
          AND s.peer = j.source_peer AND s.peer >= -1000000000000 AND s.peer < 0
      )
      OR (
        NOT EXISTS (SELECT 1 FROM console_sources s WHERE s.peer = j.source_peer)
        AND NOT EXISTS (
          SELECT 1 FROM telegram_intake_jobs o
          WHERE o.source_peer = j.source_peer AND o.account <> '' AND o.account <> j.account
            AND o.source_peer >= -1000000000000 AND o.source_peer < 0
            AND (o.source_snapshot IS NULL
                 OR (o.source_snapshot->>'kind' = 'group'
                     AND COALESCE((o.source_snapshot->>'forum')::boolean, false) = false))
        )
      )
    )
), delivered AS (
  SELECT jobs.chat_id, jobs.account, jobs.ordinary, a.source_message_id, a.source_topic_id,
         CASE WHEN jobs.ordinary THEN 4611686018427387904 + jobs.chat_id ELSE jobs.chat_id END AS scope_chat
  FROM jobs
  JOIN intake_receipts r ON r.id = (jobs.item->>'receipt')::uuid AND r.status = 'sent'
  JOIN intake_assets a ON a.id = r.asset_id
  WHERE a.source_chat_id = jobs.chat_id
    AND a.source_message_id = (jobs.item->>'messageId')::bigint
    AND NOT a.source_conflict
    AND CASE WHEN jobs.ordinary THEN a.source_account = jobs.account
             ELSE a.source_account = '' END
)
INSERT INTO telegram_listen_progress (chat_id, topic_id, mode, collect_cursor, source_account)
SELECT scope_chat, 0, 'off', max(source_message_id),
       CASE WHEN scope_chat >= 4611686018427387904 THEN max(account) ELSE '' END
FROM delivered
WHERE chat_id > 0
GROUP BY scope_chat
ON CONFLICT (chat_id, topic_id) DO NOTHING;

WITH jobs AS (
  SELECT CASE
           WHEN j.source_peer >= 0 THEN j.source_peer
             WHEN j.source_peer <= -1000000000001 THEN -j.source_peer - 1000000000000
             ELSE abs(j.source_peer)
         END AS chat_id,
         j.account,
         (j.source_peer >= -1000000000000 AND j.source_peer < 0
          AND (j.source_snapshot IS NULL
               OR (j.source_snapshot->>'kind' = 'group'
                   AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false))) AS ordinary,
         item
  FROM telegram_intake_jobs j
  CROSS JOIN LATERAL jsonb_array_elements(j.results) item
  WHERE COALESCE(j.source_snapshot->>'auto_listen', 'false') <> 'true'
    AND item->>'status' = 'sent'
    AND COALESCE(item->>'receipt', '') ~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$'
    AND COALESCE(item->>'messageId', '') ~ '^[0-9]+$'
    AND (
      NOT (j.source_peer >= -1000000000000 AND j.source_peer < 0
           AND (j.source_snapshot IS NULL
                OR (j.source_snapshot->>'kind' = 'group'
                    AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false)))
      OR EXISTS (
        SELECT 1 FROM console_sources s
        WHERE s.account = j.account AND s.kind = 'group' AND NOT s.forum
          AND s.peer = j.source_peer AND s.peer >= -1000000000000 AND s.peer < 0
      )
      OR (
        NOT EXISTS (SELECT 1 FROM console_sources s WHERE s.peer = j.source_peer)
        AND NOT EXISTS (
          SELECT 1 FROM telegram_intake_jobs o
          WHERE o.source_peer = j.source_peer AND o.account <> '' AND o.account <> j.account
            AND o.source_peer >= -1000000000000 AND o.source_peer < 0
            AND (o.source_snapshot IS NULL
                 OR (o.source_snapshot->>'kind' = 'group'
                     AND COALESCE((o.source_snapshot->>'forum')::boolean, false) = false))
        )
      )
    )
), delivered AS (
  SELECT jobs.chat_id, jobs.account, jobs.ordinary, a.source_message_id, a.source_topic_id,
         CASE WHEN jobs.ordinary THEN 4611686018427387904 + jobs.chat_id ELSE jobs.chat_id END AS scope_chat
  FROM jobs
  JOIN intake_receipts r ON r.id = (jobs.item->>'receipt')::uuid AND r.status = 'sent'
  JOIN intake_assets a ON a.id = r.asset_id
  WHERE a.source_chat_id = jobs.chat_id
    AND a.source_message_id = (jobs.item->>'messageId')::bigint
    AND NOT a.source_conflict
    AND CASE WHEN jobs.ordinary THEN a.source_account = jobs.account
             ELSE a.source_account = '' END
)
INSERT INTO telegram_listen_progress (chat_id, topic_id, mode, collect_cursor, source_account)
SELECT scope_chat, source_topic_id, 'inherit', max(source_message_id),
       CASE WHEN scope_chat >= 4611686018427387904 THEN max(account) ELSE '' END
FROM delivered
WHERE chat_id > 0 AND source_topic_id IS NOT NULL AND source_topic_id > 0
GROUP BY scope_chat, source_topic_id
ON CONFLICT (chat_id, topic_id) DO NOTHING;

-- A positive non-forum group peer is ambiguous between a basic group and a
-- supergroup until Telegram resolves the actual chat type. Do not guess its
-- identity here: preserve those legacy records and leave an explicit notice
-- for an operator to verify the chat type and migrate them deliberately.
DO $$
DECLARE
  manual_assets bigint;
BEGIN
  SELECT count(DISTINCT a.id) INTO manual_assets
  FROM intake_assets a
  JOIN telegram_intake_jobs j ON j.source_peer = a.source_chat_id
  WHERE a.origin = 'source' AND a.source_account = ''
    AND j.source_peer >= 0
    AND j.source_snapshot->>'kind' = 'group'
    AND COALESCE((j.source_snapshot->>'forum')::boolean, false) = false;
  IF manual_assets > 0 THEN
    RAISE NOTICE '% legacy source assets have positive non-forum group peer evidence; verify the Telegram chat type before manually assigning source_account or migrating their identity.', manual_assets;
  END IF;
END $$;

DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT, UPDATE ON telegram_listen_progress TO wvb_api;
    GRANT SELECT, INSERT, UPDATE ON telegram_flood_waits TO wvb_api;
    GRANT UPDATE(source_snapshot) ON telegram_intake_jobs TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'wvb_agent') THEN
    GRANT SELECT, INSERT, UPDATE ON telegram_listen_progress TO wvb_agent;
    GRANT SELECT, INSERT, UPDATE ON telegram_flood_waits TO wvb_agent;
    GRANT INSERT ON telegram_intake_jobs TO wvb_agent;
    GRANT UPDATE(source_snapshot) ON telegram_intake_jobs TO wvb_agent;
    GRANT UPDATE(source_account) ON intake_assets TO wvb_agent;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON telegram_listen_progress TO wvb_publish;
    GRANT REFERENCES ON telegram_flood_waits TO wvb_publish;
  END IF;
END $$;
