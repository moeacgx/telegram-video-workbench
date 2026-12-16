CREATE TABLE r2_accounts (
  id uuid PRIMARY KEY,
  provider_account text NOT NULL UNIQUE CHECK (provider_account ~ '^[a-f0-9]{32}$'),
  label text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 36)
);
CREATE TABLE r2_buckets (
  id uuid PRIMARY KEY,
  account_id uuid NOT NULL REFERENCES r2_accounts(id),
  name text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$'),
  label text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 36),
  UNIQUE (account_id,name),
  UNIQUE (account_id,id)
);
CREATE TABLE r2_targets (
  id uuid PRIMARY KEY,
  bucket_id uuid NOT NULL REFERENCES r2_buckets(id),
  revision bigint NOT NULL,
  access text NOT NULL CHECK (access IN ('private','public','gateway')),
  domain text UNIQUE,
  UNIQUE (bucket_id,revision),
  CHECK ((access='private')=(domain IS NULL))
);
CREATE TABLE r2_credential_bindings (
  id uuid PRIMARY KEY,
  account_id uuid NOT NULL REFERENCES r2_accounts(id),
  bucket_id uuid,
  purpose text NOT NULL CHECK (purpose IN ('original_write','image_write','gateway_read','bucket_create')),
  credential_ref uuid NOT NULL,
  revision bigint NOT NULL,
  FOREIGN KEY (account_id,bucket_id) REFERENCES r2_buckets(account_id,id),
  CHECK ((purpose='bucket_create')=(bucket_id IS NULL)),
  UNIQUE (account_id,revision,purpose,bucket_id)
);
CREATE TABLE r2_route_sets (
  id uuid PRIMARY KEY,
  defaults_revision bigint NOT NULL UNIQUE,
  video_target uuid NOT NULL REFERENCES r2_targets(id),
  cover jsonb NOT NULL,
  shots jsonb NOT NULL
);
ALTER TABLE publish_image_defaults ADD COLUMN route_set_id uuid REFERENCES r2_route_sets(id);
CREATE TABLE r2_operations (
  request_id uuid PRIMARY KEY,
  kind text NOT NULL CHECK (kind IN ('create','check')),
  account_id uuid NOT NULL REFERENCES r2_accounts(id),
  name text NOT NULL,
  revision bigint NOT NULL,
  payload jsonb NOT NULL,
  status text NOT NULL CHECK (status IN ('pending','created','verified','empty','disabled','denied','unknown','failed')),
  code text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX r2_open_creation ON r2_operations(account_id,name)
  WHERE kind='create' AND status IN ('pending','unknown');
CREATE INDEX r2_recent_checks ON r2_operations(account_id,name,created_at DESC) WHERE kind='check';
REVOKE ALL ON r2_accounts,r2_buckets,r2_targets,r2_credential_bindings,r2_route_sets,r2_operations FROM PUBLIC;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_api') THEN
    GRANT SELECT,INSERT ON r2_accounts,r2_buckets,r2_targets,r2_credential_bindings,r2_route_sets,r2_operations TO wvb_api;
    GRANT UPDATE (label) ON r2_accounts TO wvb_api;
    GRANT UPDATE (route_set_id) ON publish_image_defaults TO wvb_api;
    GRANT UPDATE (status,code,updated_at) ON r2_operations TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_publish') THEN
    GRANT SELECT ON r2_accounts,r2_buckets,r2_targets,r2_credential_bindings,r2_route_sets TO wvb_publish;
    GRANT REFERENCES ON r2_operations TO wvb_publish;
  END IF;
END $$;
