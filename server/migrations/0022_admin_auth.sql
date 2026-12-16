-- 单管理员口令：数据库只存 bcrypt 哈希与会话，不存明文。
CREATE TABLE admin_credentials (
    id integer PRIMARY KEY CHECK (id = 1),
    pw_hash text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE admin_sessions (
    sid text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL
);

CREATE INDEX admin_sessions_expires_at ON admin_sessions (expires_at);