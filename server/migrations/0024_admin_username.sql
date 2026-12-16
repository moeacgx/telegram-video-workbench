-- Do not assign a username to an existing administrator. The migrator runs this in one transaction.
LOCK TABLE admin_credentials IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM admin_credentials) THEN
        RAISE EXCEPTION 'Administrator already exists; migration stopped';
    END IF;
END;
$$;

ALTER TABLE admin_credentials ADD COLUMN username text NOT NULL
    CHECK (char_length(username) BETWEEN 1 AND 64 AND btrim(username) <> '');
DROP FUNCTION initialize_admin(text, text);
DROP TABLE admin_pairing;
