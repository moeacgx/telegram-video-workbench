CREATE TABLE bunny_mock_collections (
  library text NOT NULL,
  collection_id text NOT NULL,
  name text NOT NULL CHECK (btrim(name) <> ''),
  PRIMARY KEY (library, collection_id)
);
