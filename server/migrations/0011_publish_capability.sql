-- 发布进程独占写入，API 仅读取。期限统一使用数据库时钟。
CREATE TABLE publish_capability (
  singleton boolean PRIMARY KEY CHECK (singleton),
  instance_id uuid NOT NULL,
  payload jsonb NOT NULL,
  expires_at timestamptz NOT NULL
);
