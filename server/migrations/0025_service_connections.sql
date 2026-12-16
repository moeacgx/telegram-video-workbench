CREATE TABLE service_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK(singleton),
    revision bigint NOT NULL DEFAULT 0,
    targets jsonb NOT NULL DEFAULT '{}',
    checks jsonb NOT NULL DEFAULT '{}'
);
INSERT INTO service_config DEFAULT VALUES;
CREATE TABLE service_secrets (
    field text PRIMARY KEY,
    sealed text
);
CREATE VIEW service_directory AS SELECT field, sealed IS NOT NULL AS configured,
    CASE WHEN field IN ('site_metadata_token','bunny_directory_access_key') THEN sealed END AS sealed
    FROM service_secrets;
CREATE VIEW service_publication AS SELECT field, sealed IS NOT NULL AS configured, sealed
    FROM service_secrets WHERE field NOT IN ('site_metadata_token','bunny_directory_access_key');
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_api') THEN
        GRANT SELECT,UPDATE ON service_config TO wvb_api;
        GRANT SELECT ON service_directory TO wvb_api;
        GRANT INSERT, UPDATE(sealed), SELECT(field) ON service_secrets TO wvb_api;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='wvb_publish') THEN
        GRANT SELECT,UPDATE(checks) ON service_config TO wvb_publish;
        GRANT SELECT ON service_publication TO wvb_publish;
    END IF;
END $$;
