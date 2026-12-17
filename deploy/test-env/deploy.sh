#!/usr/bin/env bash
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/compose.sh"

compose config --quiet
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
