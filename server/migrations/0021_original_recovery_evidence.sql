-- 只向原片读取方公开固定素材的身份和已核验来源元数据。
CREATE INDEX publish_original_pins_asset ON publish_original_pins (asset_id);

CREATE VIEW original_recovery_evidence AS
SELECT p.asset_id, p.source_version, p.original_ref, episode.value -> 'original' AS original,
       s.receipt -> 'source_version' AS receipt_version, s.receipt -> 'size' AS receipt_size,
       s.receipt -> 'checksum' AS receipt_checksum, s.receipt -> 'duration_ms' AS receipt_duration_ms
FROM publish_original_pins AS p
JOIN publish_jobs AS j USING (site, work_id, version)
LEFT JOIN LATERAL jsonb_array_elements(j.snapshot -> 'episodes') AS episode(value)
  ON episode.value ->> 'episode_id' = p.episode_id::text
 AND episode.value ->> 'asset_id' = p.asset_id
LEFT JOIN publish_steps AS s
  ON (s.site, s.work_id, s.version) = (p.site, p.work_id, p.version)
 AND s.kind = 'source' AND s.subject = p.episode_id::text AND s.status = 'succeeded';

REVOKE ALL ON original_recovery_evidence FROM PUBLIC;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_api') THEN
    REVOKE ALL ON original_recovery_evidence FROM wvb_api;
    GRANT SELECT ON original_recovery_evidence TO wvb_api;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_agent') THEN
    REVOKE ALL ON original_recovery_evidence FROM wvb_agent;
    GRANT SELECT ON original_recovery_evidence TO wvb_agent;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_publish') THEN
    REVOKE ALL ON original_recovery_evidence FROM wvb_publish;
    GRANT SELECT ON original_recovery_evidence TO wvb_publish;
    GRANT SELECT (asset_id, verified) ON telegram_original_jobs TO wvb_publish;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'wvb_bot') THEN
    REVOKE ALL ON original_recovery_evidence FROM wvb_bot;
  END IF;
END $$;
