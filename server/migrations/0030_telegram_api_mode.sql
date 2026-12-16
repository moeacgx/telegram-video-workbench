-- NULL preserves the effective selection of existing 0029 deployments.
-- Default credentials are owned by this deployment, never bundled in source.
ALTER TABLE telegram_application ADD COLUMN api_mode text
    CHECK (api_mode IS NULL OR api_mode IN ('default', 'custom'));
