-- 截图时间以毫秒保存，是否有画面由截帧时的原片决定。
ALTER TABLE frames ALTER COLUMN ms TYPE bigint;
ALTER TABLE frame_origins
    DROP CONSTRAINT frame_origins_ms_check,
    ALTER COLUMN ms TYPE bigint,
    ADD CONSTRAINT frame_origins_ms_check CHECK (ms >= 0);
