#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/compose.sh"

failures=0
check() {
  local label=$1
  shift
  if "$@"; then
    printf '通过  %s\n' "$label"
  else
    printf '失败  %s\n' "$label" >&2
    failures=$((failures + 1))
  fi
}

state() {
  local container
  container=$(compose ps --all --quiet "$1") || return 1
  [[ -n "$container" ]] || return 1
  docker inspect --format '{{.State.Status}} {{.State.ExitCode}}{{with index .State "Health"}} {{.Status}}{{end}}' "$container"
}

expect_limit() {
  local container current limit=$(( $2 * 1024 * 1024 ))
  container=$(compose ps --all --quiet "$1") || return 1
  [[ -n "$container" ]] || return 1
  current=$(docker inspect --format '{{.HostConfig.Memory}} {{.HostConfig.MemorySwap}} {{.State.OOMKilled}} {{.RestartCount}}' "$container") || return 1
  printf '%s mem_limit/memswap_limit/OOMKilled/restarts %s\n' "$1" "$current"
  [[ "$current" == "$limit $limit false 0" ]]
}

expect_state() {
  local current
  current=$(state "$1") || return 1
  printf '%s %s\n' "$1" "$current"
  [[ "$current" == "$2" ]]
}

db_schema() {
  compose exec -T api python -c '
import os

from app.db import connect
from app.migrate import discover, validate_schema

with connect(os.environ["WVB_DATABASE_URL"]) as conn:
    identity = conn.execute("SELECT current_database() AS db, current_user AS role, inet_server_addr() AS address, current_setting(%s) AS version", ("server_version",)).fetchone()
    actual = [tuple(row.values()) for row in conn.execute("SELECT version, checksum FROM schema_migrations ORDER BY version")]
    expected = [(version, checksum) for version, checksum, _ in discover()]
    if identity["db"] != "workbench" or identity["role"] != "wvb_api" or not identity["address"]:
        raise SystemExit(f"PostgreSQL 连接身份异常：{identity}")
    if actual != expected:
        raise SystemExit("迁移版本或校验值与镜像不一致")
    tables = validate_schema(conn)
    conn.execute("SELECT asset_id FROM original_recovery_evidence LIMIT 0")
    conn.execute("SELECT opaque_id FROM r2_active_image_ids LIMIT 0")
    for role, view in (("wvb_api", "r2_credential_refs"), ("wvb_publish", "r2_writer_credentials")):
        if not conn.execute("SELECT has_table_privilege(%s,%s,%s) AS ok", (role, view, "SELECT")).fetchone()["ok"]:
            raise SystemExit(f"{role} 缺少 {view} 读取权限")
        restricted_views = ("r2_writer_credentials",) if role == "wvb_api" else ("r2_credential_refs",)
        for restricted in ("r2_sealed_credentials", "r2_reader_credentials", "r2_creator_credentials", "r2_readable_images", *restricted_views):
            if conn.execute("SELECT has_any_column_privilege(%s,%s,%s) AS readable", (role, restricted, "SELECT")).fetchone()["readable"]:
                raise SystemExit(f"{role} 不应能读取 {restricted}")
    version, db, role = (identity[key] for key in ("version", "db", "role"))
    print(f"PostgreSQL {version} / {db} / {role}，{len(tables)} 张表，{len(actual)} 项迁移，最新 {actual[-1][0]}")
'
}

http_response() {
  local response
  response=$(curl --silent --show-error --max-time 12 --write-out $'\n%{http_code}' "${@:2}" "$1") || return 1
  printf 'HTTP %s %s\n' "${response##*$'\n'}" "$1" >&2
  [[ "${response##*$'\n'}" == 200 ]] || return 1
  printf '%s' "${response%$'\n'*}"
}

api_http() {
  local body
  body=$(http_response "$1/healthz" "${@:2}") || return 1
  printf '%s\n' "$body"
  [[ "$body" == *'"database":"ok"'* && "$body" == *'"expectedSchema":'* ]]
}

web_http() {
  local body size
  body=$(http_response "$1/" "${@:2}") || return 1
  size=$(printf '%s' "$body" | wc -c)
  printf '页面大小 %s 字节（去除末尾换行）\n' "$size"
  [[ "$body" == *'id="root"'* && "$body" == *'<script type="module"'* && "$body" != *'src="/src/main.tsx"'* ]]
}

web_static() {
  local headers
  headers=$(curl --silent --show-error --max-time 12 --head "$1/winter-poster.jpg") || return 1
  headers=${headers//$'\r'/}
  [[ "$headers" =~ ^HTTP/[^[:space:]]+[[:space:]]401[[:space:]] ]] || return 1
  printf 'HTTP 401 %s/winter-poster.jpg（未登录）\n' "$1"
}

worker_mode() {
  local mode
  mode=$(compose exec -T "$1" python -c '
import os
from app.db import connect
with connect(os.environ["WVB_DATABASE_URL"]) as conn:
    row = conn.execute("SELECT enabled FROM telegram_application WHERE singleton").fetchone()
    enabled = row["enabled"] if row["enabled"] is not None else os.getenv("WVB_TELEGRAM_ENABLED") == "1"
    print(int(enabled))
') || return 1
  if [[ "$mode" == 1 ]]; then
    printf '%s 的 Telegram 开关已启用，连接与收片需另行验收。\n' "$1"
  else
    [[ "$mode" == 0 ]] || return 1
    printf '%s 的 Telegram 开关已关闭。\n' "$1"
  fi
}

published_http() {
  local service=$1 port=$2 verifier=$3 address
  address=$(compose port "$service" "$port") || return 1
  [[ "$address" =~ ^127\.0\.0\.1:[0-9]+$ ]] || return 1
  "$verifier" "http://$address"
}

loopback_tls() {
  local address port ca status bootstrap
  address=$(compose port caddy 8443) || return 1
  [[ "$address" =~ ^127\.0\.0\.1:([0-9]+)$ ]] || return 1
  port=${BASH_REMATCH[1]}
  ca=$(compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt) || return 1
  local url="https://localhost:$port"
  local -a resolve=(--resolve "localhost:$port:127.0.0.1" --noproxy localhost)
  web_http "$url" "${resolve[@]}" --cacert <(printf '%s\n' "$ca") || return 1
  api_http "$url" "${resolve[@]}" --cacert <(printf '%s\n' "$ca") || return 1
  bootstrap=$(http_response "$url/api/auth/bootstrap" "${resolve[@]}" --cacert <(printf '%s\n' "$ca")) || return 1
  [[ "$bootstrap" == *'"authenticated":false'* ]] || return 1
  status=$(curl --silent --show-error --max-time 12 --cacert <(printf '%s\n' "$ca") "${resolve[@]}" \
    --output /dev/null --write-out '%{http_code}' "$url/api/drafts") || return 1
  [[ "$status" == 401 ]]
}

for service in postgres api agent bot web caddy; do
  check "$service 容器健康" expect_state "$service" 'running 0 healthy'
done
check '迁移容器成功结束' expect_state migrate 'exited 0'
for entry in postgres:512 migrate:384 api:384 agent:256 bot:256 web:64 caddy:64; do
  check "${entry%:*} 内存、交换区和退出状态" expect_limit "${entry%:*}" "${entry#*:}"
done
check 'PostgreSQL 连接、迁移版本和校验值、表与恢复视图' db_schema
check 'API 回环 HTTP' published_http api 8787 api_http
check 'Web 回环 SPA' published_http web 8080 web_http
check 'Web 构建静态资源' published_http web 8080 web_static
check '经 Nginx 的 API 代理' published_http web 8080 api_http
check 'Agent 运行模式' worker_mode agent
check 'Bot 运行模式' worker_mode bot
check 'Caddy 回环 TLS、证书与未登录访问限制' loopback_tls

services=$(compose config --services)
if [[ $'\n'"$services"$'\n' == *$'\npublish\n'* ]]; then
  check '发布容器与数据库连接' expect_state publish 'running 0 healthy'
fi
if [[ -n "${2:-}" ]]; then
  https_url=${2%/}
  if [[ ! "$https_url" =~ ^https://[a-zA-Z0-9.-]+$ ]]; then
    printf 'HTTPS 地址须只包含协议和测试域名。\n' >&2
    exit 2
  fi
  check '公开 HTTPS SPA' web_http "$https_url"
  check '公开 HTTPS API 代理' api_http "$https_url"
fi

printf '检查结束，失败 %d 项。\n' "$failures"
((failures == 0))
