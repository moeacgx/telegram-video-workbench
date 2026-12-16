-- 0004: frozen publication queue. Job identity is (site, work_id, version).
-- A job survives editing or removing its draft; its two display orders are
-- independent JSON arrays, with immutable UUIDs on every episode/image.
CREATE TABLE publish_jobs (
  site         text        NOT NULL CHECK (btrim(site) <> ''),
  work_id      uuid        NOT NULL,
  version      integer     NOT NULL CHECK (version > 0),
  snapshot     jsonb       NOT NULL,
  confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (site, work_id, version),
  CONSTRAINT publish_jobs_snapshot_key CHECK ((snapshot -> 'key' = jsonb_build_object(
    'site', site, 'work_id', work_id, 'version', version)) IS TRUE)
);

CREATE FUNCTION reject_publish_snapshot_update() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'confirmed publication snapshots are immutable';
END;
$$;

CREATE TRIGGER publish_jobs_immutable BEFORE UPDATE ON publish_jobs
  FOR EACH ROW EXECUTE FUNCTION reject_publish_snapshot_update();

CREATE TABLE publish_steps (
  site         text        NOT NULL,
  work_id      uuid        NOT NULL,
  version      integer     NOT NULL,
  kind         text        NOT NULL CHECK (kind IN ('source', 'r2_original', 'bunny_upload', 'bunny_ready',
                           'image', 'site_preflight', 'site_draft', 'download', 'site_ready', 'publish')),
  subject      text        NOT NULL,
  status       text        NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'unknown', 'retry', 'succeeded')),
  token        uuid,
  claim_action text        CHECK (claim_action IN ('execute', 'reconcile')),
  leased_until timestamptz,
  updated_at   timestamptz,
  attempts     integer     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
  retry_at     timestamptz,
  checkpoint   jsonb       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(checkpoint) = 'object'),
  receipt      jsonb       CHECK (jsonb_typeof(receipt) = 'object'),
  reason       text,
  PRIMARY KEY (site, work_id, version, kind, subject),
  FOREIGN KEY (site, work_id, version) REFERENCES publish_jobs ON DELETE CASCADE,
  CONSTRAINT publish_steps_lease CHECK (
    (status = 'running' AND token IS NOT NULL AND claim_action IS NOT NULL AND leased_until IS NOT NULL)
    OR (status <> 'running' AND token IS NULL AND claim_action IS NULL AND leased_until IS NULL)
  ),
  CONSTRAINT publish_steps_receipt CHECK ((status = 'succeeded') = (receipt IS NOT NULL))
);

CREATE TABLE publish_attachment_pins (
  site          text    NOT NULL,
  work_id       uuid    NOT NULL,
  version       integer NOT NULL,
  attachment_id uuid    NOT NULL REFERENCES attachments ON DELETE RESTRICT,
  PRIMARY KEY (site, work_id, version, attachment_id),
  FOREIGN KEY (site, work_id, version) REFERENCES publish_jobs ON DELETE CASCADE
);

CREATE INDEX publish_attachment_pins_attachment ON publish_attachment_pins (attachment_id);

-- Original.ref is adapter-defined; it need not point at a local cache row.
-- The material/cache layer can query this durable pin by locator and version.
CREATE TABLE publish_original_pins (
  site           text    NOT NULL,
  work_id        uuid    NOT NULL,
  version        integer NOT NULL,
  episode_id     uuid    NOT NULL,
  asset_id       text    NOT NULL,
  original_ref   text    NOT NULL,
  source_version text    NOT NULL,
  PRIMARY KEY (site, work_id, version, episode_id),
  FOREIGN KEY (site, work_id, version) REFERENCES publish_jobs ON DELETE CASCADE
);

CREATE INDEX publish_original_pins_locator ON publish_original_pins (original_ref, source_version);
