#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/compose.sh"

compose config --quiet
services=$(compose config --services)
publish_enabled=$(compose config --environment | awk -F= '$1 == "WVB_PUBLISH_ENABLED" {print $2}')
if [[ $'\n'"$services"$'\n' == *$'\npublish\n'* ]]; then
  if [[ "$publish_enabled" != 1 ]]; then
    printf '发布开关关闭，请先移除 publish profile。\n' >&2
    exit 2
  fi
else
  running_publish=$(docker ps -q --filter label=com.docker.compose.project=tvw-test --filter label=com.docker.compose.service=publish)
  if [[ "${publish_enabled:-0}" != 0 || -n "$running_publish" ]]; then
    printf '当前部署未包含 publish，请先核对发布开关及仍在运行的发布进程。\n' >&2
    exit 2
  fi
fi
compose pull --policy missing postgres
compose build api web
# migrate 在 PostgreSQL 就绪后执行。Compose 在迁移和授权成功后启动 API 与工作进程。
compose up -d --wait --wait-timeout 120 --no-build --pull never
compose logs --no-log-prefix migrate
bash "$bundle_dir/verify.sh" "$env_file" "${2:-}"

test_domain=$(compose config --environment | awk -F= '$1 == "TVW_TEST_DOMAIN" {print substr($0, index($0, "=") + 1)}')
if [[ -n "$test_domain" ]]; then
  printf '测试 HTTPS 入口 https://%s\n' "$test_domain"
fi
