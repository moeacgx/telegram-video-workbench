-- 基础权限同步自 docs/deploy.md 的 PostgreSQL 角色与权限小节。
BEGIN;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE UPDATE ON admin_credentials FROM wvb_api;
GRANT SELECT, INSERT ON admin_credentials TO wvb_api;
GRANT UPDATE (pw_hash, updated_at) ON admin_credentials TO wvb_api;
GRANT SELECT, INSERT, DELETE ON admin_sessions TO wvb_api;
GRANT REFERENCES ON admin_credentials, admin_sessions TO wvb_publish;

GRANT SELECT ON schema_migrations, account_sessions,
  attachments, drafts, episodes, frames, asset_field_sets, asset_fields,
  bunny_person_collections, bunny_mock_collections, intake_assets,
  intake_receipts, telegram_intake_jobs, telegram_original_jobs,
  telegram_intake_events, telegram_bot_private_gaps, telegram_relay_progress,
  telegram_agent_accounts, publish_jobs, publish_steps TO wvb_api;
GRANT SELECT, INSERT ON photo_origins TO wvb_api;
GRANT SELECT, INSERT, DELETE ON draft_photos TO wvb_api;
GRANT UPDATE (attachment_id) ON draft_photos TO wvb_api;
REVOKE ALL ON publish_capability FROM wvb_api, wvb_agent, wvb_bot;
GRANT SELECT ON publish_capability TO wvb_api;
GRANT SELECT, INSERT ON frame_origins TO wvb_api;
GRANT SELECT, INSERT ON editor_image_uploads TO wvb_api;
GRANT SELECT, INSERT, DELETE ON asset_photo_previews TO wvb_api;
GRANT UPDATE(media_key, session_key, document_id, document_size, digest, jpeg) ON asset_photo_previews TO wvb_api;
GRANT REFERENCES ON asset_photo_previews TO wvb_publish;
GRANT SELECT ON publish_original_pins TO wvb_api;
REVOKE ALL ON original_recovery_evidence FROM wvb_api, wvb_agent, wvb_bot, wvb_publish;
GRANT SELECT ON original_recovery_evidence TO wvb_api, wvb_agent, wvb_publish;
GRANT REFERENCES ON intake_bot_messages, telegram_bot_progress,
  publish_attachment_pins, publish_original_pins TO wvb_api;
GRANT INSERT ON account_sessions, attachments, drafts, episodes, frames,
  asset_field_sets, asset_fields, bunny_person_collections, bunny_mock_collections,
  telegram_intake_jobs, telegram_original_jobs, telegram_relay_progress,
  publish_jobs, publish_steps, publish_attachment_pins, publish_original_pins,
  draft_photos TO wvb_api;
GRANT UPDATE ON drafts, asset_field_sets, asset_fields TO wvb_api;
GRANT UPDATE (trashed_at, cleanup_revision, submitted_at) ON intake_assets TO wvb_api;
GRANT UPDATE (account_key, key_version, nonce, ciphertext, updated_at) ON account_sessions TO wvb_api;
GRANT UPDATE (sha256) ON attachments TO wvb_api;
GRANT UPDATE (collection_id) ON bunny_person_collections TO wvb_api;
GRANT UPDATE (state, lease_token, lease_until, results, error, available_at, source_snapshot) ON telegram_intake_jobs TO wvb_api;
GRANT UPDATE (state, attempts, available_at, error) ON telegram_original_jobs TO wvb_api;
GRANT UPDATE (next_check_at) ON telegram_relay_progress TO wvb_api;
GRANT UPDATE (acknowledged_at) ON telegram_bot_private_gaps TO wvb_api;
GRANT UPDATE (status, retry_at, updated_at, checkpoint) ON publish_steps TO wvb_api;
GRANT SELECT ON publish_approvals TO wvb_api;
GRANT INSERT (site, work_id, version) ON publish_approvals TO wvb_api;
GRANT SELECT ON asset_rule_catalog, publish_image_defaults TO wvb_api;
GRANT SELECT,INSERT ON r2_accounts,r2_buckets,r2_targets,r2_credential_bindings,r2_route_sets,r2_operations TO wvb_api;
GRANT UPDATE (label, registered) ON r2_buckets TO wvb_api;
GRANT UPDATE (label) ON r2_accounts TO wvb_api;
GRANT UPDATE (route_set_id) ON publish_image_defaults TO wvb_api;
GRANT UPDATE (status,code,updated_at) ON r2_operations TO wvb_api;
GRANT SELECT ON r2_accounts,r2_buckets,r2_targets,r2_credential_bindings,r2_route_sets TO wvb_publish;
GRANT REFERENCES ON r2_operations TO wvb_publish;
GRANT SELECT,INSERT ON r2_legacy TO wvb_api;
GRANT SELECT ON r2_active_image_ids TO wvb_api,wvb_publish;
GRANT REFERENCES ON r2_image_grants TO wvb_api;
GRANT INSERT,REFERENCES ON r2_sealed_credentials TO wvb_api;
GRANT SELECT ON r2_credential_refs TO wvb_api;
GRANT SELECT ON r2_legacy,publish_attachment_pins,r2_writer_credentials TO wvb_publish;
GRANT INSERT,SELECT ON r2_image_grants TO wvb_publish;
GRANT SELECT,UPDATE(status,code,updated_at,dispatched) ON r2_operations TO wvb_publish;
GRANT REFERENCES ON r2_sealed_credentials TO wvb_publish;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_image_reader') THEN
    GRANT SELECT ON r2_readable_images,r2_reader_credentials TO wvb_image_reader;
  END IF;
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='wvb_r2_creator') THEN
    GRANT SELECT ON r2_creator_credentials,r2_accounts,r2_buckets,r2_credential_bindings TO wvb_r2_creator;
    GRANT UPDATE (label,registered) ON r2_buckets TO wvb_r2_creator;
    GRANT SELECT(revision,singleton),UPDATE(revision,checks) ON service_config TO wvb_r2_creator;
    GRANT INSERT ON r2_buckets,r2_targets TO wvb_r2_creator;
    GRANT SELECT,UPDATE(status,code,updated_at,dispatched) ON r2_operations TO wvb_r2_creator;
  END IF;
END $$;
GRANT UPDATE (revision, configuration) ON asset_rule_catalog TO wvb_api;
GRANT UPDATE (revision, cover, shots) ON publish_image_defaults TO wvb_api;
GRANT DELETE ON drafts, episodes, draft_photos TO wvb_api;
GRANT DELETE ON account_sessions,telegram_agent_accounts TO wvb_api;
GRANT SELECT(session_status,session_checked_at),UPDATE(session_status,session_checked_at) ON account_sessions TO wvb_api;
GRANT UPDATE(session_status,session_checked_at) ON account_sessions TO wvb_agent;
GRANT SELECT(updated_at) ON account_sessions TO wvb_agent;

-- API 读取和保存本地素材标题，或将当前修订重新入队。
GRANT SELECT ON asset_titles TO wvb_api;
GRANT INSERT (asset_id, title, revision, state, queued) ON asset_titles TO wvb_api;
GRANT UPDATE (title, revision, state, queued, error, updated_at) ON asset_titles TO wvb_api;

-- 用户会话只读，Agent 负责处理来源任务、原片和中转历史。
GRANT SELECT (account_key, kind, key_version, nonce, ciphertext) ON account_sessions TO wvb_agent;
GRANT SELECT ON telegram_intake_jobs, telegram_agent_accounts, telegram_original_jobs, telegram_relay_progress TO wvb_agent;
GRANT INSERT ON telegram_agent_accounts, telegram_relay_progress TO wvb_agent;
GRANT UPDATE (claimable_until) ON telegram_agent_accounts TO wvb_agent;
GRANT UPDATE (state, lease_token, lease_until, error, results, source_snapshot) ON telegram_intake_jobs TO wvb_agent;
GRANT UPDATE (state, lease_token, lease_until, attempts, verified, error, available_at) ON telegram_original_jobs TO wvb_agent;
GRANT UPDATE (last_message_id, checked_at, next_check_at, error) ON telegram_relay_progress TO wvb_agent;
-- Agent 从中转历史核实替换副本，重新排队等待 Bot 写入标题。
GRANT SELECT ON asset_titles TO wvb_agent;
GRANT UPDATE (state, queued, attempt, error, updated_at) ON asset_titles TO wvb_agent;

-- Bot 保存自己的会话，记录私聊缺口并投递私聊消息。
GRANT SELECT (kind, telegram_id, account_key, key_version, nonce, ciphertext) ON account_sessions TO wvb_bot;
GRANT INSERT ON account_sessions TO wvb_bot;
GRANT SELECT, INSERT ON telegram_bot_progress TO wvb_bot;
GRANT UPDATE (account_key, key_version, nonce, ciphertext, updated_at) ON account_sessions TO wvb_bot;
GRANT UPDATE (last_seen_at) ON telegram_bot_progress TO wvb_bot;
GRANT INSERT ON telegram_bot_private_gaps TO wvb_bot;
-- Bot 处理同步尝试并确认已同步修订。
GRANT SELECT ON asset_titles TO wvb_bot;
GRANT UPDATE (synced_revision, state, queued, attempt, error, updated_at) ON asset_titles TO wvb_bot;

-- 两种工作进程都登记收片并归并回执。0009 的触发器以写回执者身份加入原片队列。
GRANT SELECT, INSERT ON intake_assets, intake_receipts, telegram_intake_events TO wvb_agent, wvb_bot;
GRANT INSERT ON telegram_intake_jobs TO wvb_agent;
GRANT SELECT, INSERT, UPDATE ON telegram_listen_progress TO wvb_api, wvb_agent;
GRANT SELECT, INSERT, UPDATE ON telegram_flood_waits TO wvb_api, wvb_agent;
GRANT REFERENCES ON telegram_listen_progress TO wvb_publish;
GRANT REFERENCES ON telegram_flood_waits TO wvb_publish;
GRANT UPDATE (source_topic_id, album_group_id, album_index, album_size) ON intake_assets TO wvb_agent, wvb_bot;
GRANT UPDATE (source_account) ON intake_assets TO wvb_agent;
GRANT UPDATE (status, relay_chat_id, relay_message_id, error, ticket, updated_at, attempt_started)
  ON intake_receipts TO wvb_agent, wvb_bot;
GRANT DELETE ON intake_receipts TO wvb_agent, wvb_bot;
GRANT UPDATE (payload, document_id, media_ref, state, next_attempt_at, error)
  ON telegram_intake_events TO wvb_agent, wvb_bot;
GRANT SELECT, INSERT ON intake_bot_messages TO wvb_bot;
GRANT SELECT (asset_id) ON telegram_original_jobs TO wvb_bot;
GRANT INSERT (asset_id) ON telegram_original_jobs TO wvb_agent, wvb_bot;

-- 结构检查通过 information_schema.columns 查看列。REFERENCES 允许看到列，且不授予读取数据的权利。
-- 运行角色禁止创建或更改表，因而不能用这个权限添加外键。
GRANT SELECT ON attachments, publish_jobs, publish_steps, photo_origins, draft_photos TO wvb_publish;
GRANT SELECT ON publish_approvals TO wvb_publish;
GRANT SELECT (asset_id, verified) ON telegram_original_jobs TO wvb_publish;
GRANT REFERENCES ON asset_rule_catalog, publish_image_defaults TO wvb_publish;
GRANT SELECT, INSERT, UPDATE ON publish_capability TO wvb_publish;
GRANT REFERENCES ON asset_titles TO wvb_publish;
GRANT REFERENCES ON frame_origins TO wvb_publish;
GRANT REFERENCES ON editor_image_uploads TO wvb_publish;
GRANT REFERENCES ON service_secrets, console_sources TO wvb_publish;
GRANT REFERENCES ON telegram_application TO wvb_publish;
GRANT SELECT,UPDATE ON telegram_application TO wvb_api;
GRANT SELECT ON telegram_application TO wvb_agent,wvb_bot;
GRANT INSERT(source_snapshot),SELECT(source_snapshot) ON telegram_intake_jobs TO wvb_api;
GRANT SELECT(source_snapshot) ON telegram_intake_jobs TO wvb_agent;
GRANT SELECT ON telegram_bot_settings_status TO wvb_api;
GRANT SELECT(singleton,revision),UPDATE(revision,sealed_token) ON telegram_bot_settings TO wvb_api;
GRANT SELECT ON telegram_bot_settings TO wvb_bot;
GRANT REFERENCES ON telegram_bot_settings TO wvb_publish;
GRANT SELECT(config_revision),UPDATE(config_revision) ON telegram_worker_presence TO wvb_api;
GRANT SELECT, UPDATE(checks) ON service_config TO wvb_publish;
GRANT SELECT ON service_publication TO wvb_publish;
GRANT REFERENCES ON schema_migrations, account_sessions,
  drafts, episodes, frames, asset_field_sets, asset_fields,
  bunny_person_collections, bunny_mock_collections, intake_assets,
  intake_bot_messages, intake_receipts, telegram_intake_jobs, telegram_original_jobs,
  telegram_intake_events, telegram_bot_progress, telegram_bot_private_gaps,
  telegram_relay_progress, telegram_agent_accounts, publish_attachment_pins, publish_original_pins TO wvb_publish;
GRANT UPDATE (status, token, claim_action, leased_until, updated_at, attempts,
  retry_at, checkpoint, receipt, reason) ON publish_steps TO wvb_publish;

ALTER TABLE account_sessions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS wvb_user_sessions ON account_sessions;
CREATE POLICY wvb_user_sessions ON account_sessions TO wvb_api, wvb_agent
  USING (kind = 'user') WITH CHECK (kind = 'user');
DROP POLICY IF EXISTS wvb_bot_sessions ON account_sessions;
CREATE POLICY wvb_bot_sessions ON account_sessions TO wvb_bot
  USING (kind = 'bot') WITH CHECK (kind = 'bot');

COMMIT;
