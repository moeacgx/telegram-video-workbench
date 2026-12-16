CREATE TABLE r2_sealed_credentials (
  ref uuid PRIMARY KEY,
  account_id uuid NOT NULL REFERENCES r2_accounts(id),
  bucket_id uuid,
  purpose text NOT NULL CHECK (purpose IN ('bucket_create','original_write','image_write','gateway_read')),
  generation bigint NOT NULL CHECK (generation>0),
  fingerprint char(64) NOT NULL,
  wrapped_key text NOT NULL,
  fields jsonb NOT NULL,
  FOREIGN KEY(account_id,bucket_id) REFERENCES r2_buckets(account_id,id),
  CHECK ((purpose='bucket_create')=(bucket_id IS NULL))
);
CREATE VIEW r2_credential_refs AS SELECT ref,account_id,bucket_id,purpose,generation,fingerprint FROM r2_sealed_credentials;
CREATE VIEW r2_writer_credentials AS SELECT * FROM r2_sealed_credentials WHERE purpose IN ('original_write','image_write');
CREATE VIEW r2_reader_credentials AS SELECT * FROM r2_sealed_credentials WHERE purpose='gateway_read';
CREATE VIEW r2_creator_credentials AS SELECT * FROM r2_sealed_credentials WHERE purpose='bucket_create';
REVOKE ALL ON r2_sealed_credentials,r2_credential_refs,r2_writer_credentials,r2_reader_credentials,r2_creator_credentials FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT INSERT,REFERENCES ON r2_sealed_credentials TO wvb_api;
    GRANT SELECT ON r2_credential_refs TO wvb_api;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT REFERENCES ON r2_sealed_credentials TO wvb_publish;
    GRANT SELECT ON r2_writer_credentials TO wvb_publish;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_image_reader') THEN
    GRANT SELECT ON r2_reader_credentials TO wvb_image_reader;
  END IF;
  IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_r2_creator') THEN
    GRANT SELECT ON r2_creator_credentials TO wvb_r2_creator;
  END IF;
END $$;
