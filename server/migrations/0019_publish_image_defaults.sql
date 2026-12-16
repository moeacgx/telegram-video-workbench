CREATE TABLE publish_image_defaults (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  revision bigint NOT NULL DEFAULT 0 CHECK (revision BETWEEN 0 AND 9007199254740991),
  cover jsonb NOT NULL CHECK (jsonb_typeof(cover) = 'object'),
  shots jsonb NOT NULL CHECK (jsonb_typeof(shots) = 'object')
);

INSERT INTO publish_image_defaults (cover, shots) VALUES (
  '{"mode":"site","directory":"work","path":"covers/{workId}"}',
  '{"mode":"site","directory":"work","path":"shots/{workId}/{episodeId}"}'
);

REVOKE ALL ON publish_image_defaults FROM PUBLIC;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    REVOKE ALL ON publish_image_defaults FROM wvb_api;
    GRANT SELECT ON publish_image_defaults TO wvb_api;
    GRANT UPDATE (revision, cover, shots) ON publish_image_defaults TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    REVOKE ALL ON publish_image_defaults FROM wvb_publish;
    GRANT REFERENCES ON publish_image_defaults TO wvb_publish;
  END IF;
END $$;
