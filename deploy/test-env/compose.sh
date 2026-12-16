# 由同目录的部署和验证脚本载入。
bundle_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
env_file=${1:-"$bundle_dir/.env"}
if [[ ! -r "$env_file" ]]; then
  printf '无法读取环境文件 %s\n' "$env_file" >&2
  exit 2
fi

compose() {
  local -a files=(-f "$bundle_dir/docker-compose.test.yml")
  if [[ "${TVW_R2_OVERLAY:-0}" == 1 ]]; then
    files+=(-f "$bundle_dir/compose.r2.yml")
  fi
  if [[ -n "${TVW_COMPOSE_BIN:-}" ]]; then
    "$TVW_COMPOSE_BIN" --project-name tvw-test --env-file "$env_file" "${files[@]}" "$@"
  else
    docker compose --project-name tvw-test --env-file "$env_file" "${files[@]}" "$@"
  fi
}
