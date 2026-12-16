ALTER TABLE drafts DROP CONSTRAINT drafts_slot_check;
ALTER TABLE drafts ADD CONSTRAINT drafts_slot_check CHECK (
    slot = 'collection' OR slot = 'collection:' || id::text OR slot ~ '^single:[A-Za-z0-9_-]{1,64}$'
);
