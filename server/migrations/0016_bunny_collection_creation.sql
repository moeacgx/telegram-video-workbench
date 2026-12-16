CREATE TABLE bunny_collection_creations (
  library text NOT NULL,
  person_id text NOT NULL,
  name text NOT NULL CHECK (btrim(name) <> ''),
  previous_ids jsonb NOT NULL CHECK (jsonb_typeof(previous_ids) = 'array'),
  collection_id text,
  PRIMARY KEY (library, person_id)
);

CREATE UNIQUE INDEX bunny_collection_pending_name ON bunny_collection_creations (library, name)
  WHERE collection_id IS NULL;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT, INSERT ON bunny_collection_creations TO wvb_api;
    GRANT UPDATE (name, previous_ids, collection_id) ON bunny_collection_creations TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON bunny_collection_creations TO wvb_publish;
  END IF;
END $$;
