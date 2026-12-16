-- 0005: per-asset field values with manual locks and a revision counter.
-- Append-only: 0001–0003 are untouched. 0004 is reserved for the publish queue and is deliberately absent here.
--
-- The rules engine (app.field_rules) only computes a patch. Saving happens under one row lock on
-- asset_field_sets: the client's base revision must equal the stored one, the patch is recomputed from
-- the stored values and locks, and the revision moves forward once. An old trial run therefore cannot
-- overwrite a later manual edit or a manual clear (stored as value NULL, locked true).

CREATE TABLE asset_field_sets (
  asset_id   uuid        PRIMARY KEY REFERENCES intake_assets (id) ON DELETE CASCADE,
  revision   integer     NOT NULL DEFAULT 0 CHECK (revision >= 0),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE asset_fields (
  asset_id  uuid    NOT NULL REFERENCES asset_field_sets (asset_id) ON DELETE CASCADE,
  field_key text    NOT NULL CHECK (field_key ~ '^[a-z][a-z0-9_]{0,63}$'),
  -- NULL is a deliberate empty value (a manual clear keeps locked = true)
  value     jsonb   CHECK (value IS NULL OR jsonb_typeof(value) IN ('string', 'array')),
  locked    boolean NOT NULL DEFAULT false,
  evidence  jsonb   NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(evidence) = 'array'),
  -- the field-set revision that last wrote this field
  revision  integer NOT NULL CHECK (revision >= 1),
  PRIMARY KEY (asset_id, field_key)
);
