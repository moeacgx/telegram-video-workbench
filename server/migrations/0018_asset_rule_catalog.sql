-- 字段、选项与来源规则作为同一版本提交。素材字段值仍由 0005 管理。
CREATE TABLE asset_rule_catalog (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  revision integer NOT NULL DEFAULT 0 CHECK (revision >= 0),
  configuration jsonb NOT NULL CHECK (jsonb_typeof(configuration) = 'object')
);

INSERT INTO asset_rule_catalog (configuration) VALUES ('{"fields": {}, "rules": []}');

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    GRANT SELECT ON asset_rule_catalog TO wvb_api;
    GRANT UPDATE (revision, configuration) ON asset_rule_catalog TO wvb_api;
  END IF;
  -- 发布进程启动时检查全部迁移表结构，只授予查看表结构所需的权限。
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    GRANT REFERENCES ON asset_rule_catalog TO wvb_publish;
  END IF;
END $$;
