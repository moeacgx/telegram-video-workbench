ALTER TABLE publish_preparations ADD COLUMN storage_plan jsonb;
ALTER TABLE r2_credential_bindings ADD COLUMN cleared boolean NOT NULL DEFAULT false;
ALTER TABLE r2_operations ADD COLUMN digest text;
ALTER TABLE r2_operations ADD COLUMN dispatched boolean NOT NULL DEFAULT false;
CREATE TABLE r2_legacy (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  provider_account text,
  original_target uuid REFERENCES r2_targets(id),
  image_target uuid REFERENCES r2_targets(id),
  imported_revision bigint NOT NULL
);
CREATE TABLE r2_image_grants (
  opaque_id uuid PRIMARY KEY,
  site text NOT NULL,
  work_id uuid NOT NULL,
  version integer NOT NULL,
  subject text NOT NULL,
  attachment_id uuid NOT NULL,
  target_id uuid NOT NULL REFERENCES r2_targets(id),
  object_key text NOT NULL CHECK (object_key LIKE 'images/%'),
  sha256 char(64) NOT NULL,
  size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 2097152),
  media_type text NOT NULL CHECK (media_type IN ('image/jpeg','image/png','image/webp')),
  expires_at timestamptz NOT NULL,
  UNIQUE(site,work_id,version,subject),
  FOREIGN KEY(site,work_id,version) REFERENCES publish_approvals(site,work_id,version),
  FOREIGN KEY(site,work_id,version,attachment_id) REFERENCES publish_attachment_pins(site,work_id,version,attachment_id)
);
CREATE VIEW r2_readable_images WITH (security_barrier=true) AS
 SELECT g.*, t.domain,b.name,a.provider_account, i.image,
        (SELECT jsonb_agg(jsonb_build_object('episode_id',e->'episode_id','asset_id',e->'asset_id',
                                            'media_revision',e->'media_revision'))
         FROM jsonb_array_elements(j.snapshot->'episodes') AS ep(e)) AS episodes
 FROM r2_image_grants g JOIN publish_jobs j USING(site,work_id,version)
 JOIN publish_approvals p USING(site,work_id,version)
 JOIN publish_attachment_pins pin USING(site,work_id,version,attachment_id)
 JOIN attachments f ON f.id=g.attachment_id AND f.sha256=g.sha256 AND f.size_bytes=g.size_bytes AND f.media_type=g.media_type
 JOIN r2_targets t ON t.id=g.target_id AND t.access='gateway'
 JOIN r2_buckets b ON b.id=t.bucket_id JOIN r2_accounts a ON a.id=b.account_id
 CROSS JOIN LATERAL jsonb_array_elements(jsonb_build_array(j.snapshot->'cover') || (j.snapshot->'gallery')) i(image)
 WHERE g.expires_at>clock_timestamp() AND i.image->>'attachment_id'=g.attachment_id::text
 AND i.image->>'object_key'=g.object_key AND i.image->>'mode'='r2'
 AND i.image->'storage'->>'target_id'=g.target_id::text
 AND i.image->'storage'->>'grant_id'=g.opaque_id::text
 AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(j.snapshot->'episodes') AS ep(e)
                 WHERE e->>'object_key'=g.object_key)
 AND (SELECT CASE WHEN cleared THEN NULL ELSE credential_ref::text END FROM r2_credential_bindings
      WHERE bucket_id=b.id AND purpose='gateway_read' ORDER BY revision DESC LIMIT 1)=i.image->'storage'->>'reader_ref';
REVOKE ALL ON r2_legacy,r2_image_grants,r2_readable_images FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT,INSERT ON r2_legacy TO wvb_api;
    GRANT REFERENCES ON r2_image_grants TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT SELECT ON r2_legacy,publish_attachment_pins TO wvb_publish;
    GRANT INSERT,SELECT ON r2_image_grants TO wvb_publish;
    GRANT SELECT,UPDATE(status,code,updated_at,dispatched) ON r2_operations TO wvb_publish;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_image_reader') THEN
    GRANT SELECT ON r2_readable_images TO wvb_image_reader;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_r2_creator') THEN
    GRANT SELECT ON r2_accounts,r2_buckets,r2_credential_bindings TO wvb_r2_creator;
    GRANT SELECT(revision,singleton),UPDATE(revision,checks) ON service_config TO wvb_r2_creator;
    GRANT INSERT ON r2_buckets,r2_targets TO wvb_r2_creator;
    GRANT SELECT,UPDATE(status,code,updated_at,dispatched) ON r2_operations TO wvb_r2_creator;
  END IF;
END $$;
