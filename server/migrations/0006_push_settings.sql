ALTER TABLE drafts ADD COLUMN site_metadata jsonb;
ALTER TABLE drafts ADD COLUMN bunny_person_id text;

CREATE TABLE bunny_person_collections (
  library text NOT NULL,
  person_id text NOT NULL,
  collection_id text NOT NULL CHECK (btrim(collection_id) <> ''),
  PRIMARY KEY (library, person_id),
  UNIQUE (library, collection_id)
);
