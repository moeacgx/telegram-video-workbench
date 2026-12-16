-- Only the server operator can approve a browser. No credentials are stored here.
CREATE TABLE admin_pairing (
    id integer PRIMARY KEY CHECK (id = 1),
    pairing_id text NOT NULL CHECK (pairing_id ~ '^[a-f0-9]{24}$'),
    expires_at timestamptz NOT NULL
);

CREATE FUNCTION initialize_admin(browser_id text, digest text) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    DELETE FROM admin_pairing
    WHERE id = 1 AND pairing_id = browser_id AND expires_at > clock_timestamp();
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    INSERT INTO admin_credentials(id, pw_hash) VALUES (1, digest)
        ON CONFLICT (id) DO NOTHING;
    RETURN FOUND;
END;
$$;
REVOKE ALL ON FUNCTION initialize_admin(text, text) FROM PUBLIC;
DO $$
BEGIN
    EXECUTE format('ALTER FUNCTION %I.initialize_admin(text, text) SET search_path TO pg_catalog, %I, pg_temp',
                   current_schema(), current_schema());
END;
$$;
