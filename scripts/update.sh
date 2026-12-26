#!/usr/bin/env bash
set -euo pipefail

# Goldbach CI v4 rolling upgrade script
# Usage:
#   sudo bash /opt/goldbach-ci-v4/scripts/update.sh                        # pull main & restart master + workers
#   sudo bash /opt/goldbach-ci-v4/scripts/update.sh --ref 4.0.0-beta.2     # checkout specific release tag & restart
#   sudo bash /opt/goldbach-ci-v4/scripts/update.sh --role master          # master only (<1s)
#   sudo bash /opt/goldbach-ci-v4/scripts/update.sh --role workers         # workers only (graceful drain)
#   sudo bash /opt/goldbach-ci-v4/scripts/update.sh --worker grh-1         # restart one worker after syncing code

REF="main"
ROLE="all"
WORKER_ID=""
UV_INDEX="${UV_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref)
      REF="${2:?missing --ref value}"
      shift 2
      ;;
    --role)
      ROLE="${2:?missing --role value (all|master|workers)}"
      shift 2
      ;;
    --worker)
      WORKER_ID="${2:?missing --worker value}"
      ROLE="workers"
      shift 2
      ;;
    --index-url)
      UV_INDEX="${2:?missing --index-url value}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--ref <branch-or-tag>] [--role all|master|workers] [--index-url <pypi-url>]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 1
      ;;
  esac
done

if [[ "$ROLE" != "all" && "$ROLE" != "master" && "$ROLE" != "workers" ]]; then
  echo "[update] ERROR: invalid role '${ROLE}' (expected all, master, or workers)" >&2
  exit 1
fi

if [[ -n "$WORKER_ID" && ! "$WORKER_ID" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]*$ ]]; then
  echo "[update] ERROR: invalid worker id '${WORKER_ID}'" >&2
  exit 1
fi

if [[ -n "$WORKER_ID" && "$ROLE" != "workers" ]]; then
  echo "[update] ERROR: --worker can only be used with --role workers" >&2
  exit 1
fi

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"

# 共享安装目录的磁盘变更可能使旧 Worker 自行退出，且不受 --worker/--role 限制。
WORKER_LIST=$(systemctl list-units --type=service --all 'goldbach-ci-worker@*.service' --plain --no-legend --no-pager)
# 已停止的实例可能不再 loaded；模板把已启用实例挂在 multi-user.target 下。
ENABLED_UNITS=$(systemctl list-dependencies --all --plain multi-user.target --no-pager)
WORKER_UNITS=()
declare -A seen=()
while read -r unit _; do
  [[ "$unit" == goldbach-ci-worker@?*.service && -z ${seen[$unit]:-} ]] || continue
  seen[$unit]=1
  if [[ $(systemctl show "$unit" -p ActiveState --value) != inactive ||
        $(systemctl show "$unit" -p MainPID --value) != 0 ]]; then
    echo "[update] ERROR: ${unit} is not stopped; cannot modify the shared installation safely" >&2
    exit 1
  fi
  if [[ "$ROLE" != master && ( -z "$WORKER_ID" || "$unit" == "goldbach-ci-worker@${WORKER_ID}.service" ) ]]; then
    WORKER_UNITS+=("$unit")
  fi
done <<< "$WORKER_LIST"$'\n'"$ENABLED_UNITS"
if [[ "$ROLE" == workers && ${#WORKER_UNITS[@]} -eq 0 ]]; then
  echo "[update] ERROR: no selected Worker units are loaded or enabled" >&2
  exit 1
fi

# Load optional proxy env (e.g. HTTP_PROXY/HTTPS_PROXY=http://127.0.0.1:3128) for git fetch
if [[ -f /etc/goldbach-ci-v4/master.env ]]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/goldbach-ci-v4/master.env
  set +a
fi

echo "[update] Fetching origin (target ref: ${REF})..."
git fetch origin --tags --force --prune

if git show-ref --verify --quiet "refs/tags/${REF}"; then
  echo "[update] Checking out release tag ${REF}..."
  git checkout --detach "refs/tags/${REF}"
elif git show-ref --verify --quiet "refs/remotes/origin/${REF}"; then
  echo "[update] Fast-forwarding branch ${REF}..."
  git checkout "${REF}"
  git pull --ff-only origin "${REF}"
else
  echo "[update] ERROR: ref '${REF}' not found in origin tags or branches" >&2
  exit 1
fi

echo "[update] Syncing uv environment (direct to mirror ${UV_INDEX})..."
(
  unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy
  uv sync --frozen --index-url "${UV_INDEX}"
)

if [[ ${#WORKER_UNITS[@]} -gt 0 ]]; then
  for unit in "${WORKER_UNITS[@]}"; do
    fragment=$(systemctl show "$unit" -p FragmentPath --value)
    if ! cmp -s "$fragment" "$APP_DIR/deploy/systemd/goldbach-ci-worker@.service"; then
      echo "[update] ERROR: ${unit} service differs from the repository template" >&2
      exit 1
    fi
    drop_ins=$(systemctl show "$unit" -p DropInPaths --value)
    if [[ -n "$drop_ins" && "$drop_ins" != /etc/systemd/system/goldbach-ci-worker@.service.d/10-slice.conf ]]; then
      echo "[update] ERROR: ${unit} has unsupported drop-ins; cannot reproduce its startup environment" >&2
      exit 1
    fi
    if [[ -n "$drop_ins" ]] && ! cmp -s "$drop_ins" "$APP_DIR/deploy/systemd/goldbach-ci-worker@.service.d/10-slice.conf"; then
      echo "[update] ERROR: ${unit} accounting drop-in differs from the repository template" >&2
      exit 1
    fi
    echo "[update] Checking ${unit} before restart..."
    if [[ $(systemctl show "$unit" -p NeedDaemonReload --value) != no ]]; then
      echo "[update] ERROR: reload systemd before checking ${unit}" >&2
      exit 1
    fi
    exec_start=$(systemctl show "$unit" -p ExecStart --value)
    work_dir=$(systemctl show "$unit" -p WorkingDirectory --value)
    expected="argv[]=${APP_DIR}/.venv/bin/goldbach-ci worker run --config /etc/goldbach-ci-v4/worker.toml ;"
    overrides=$(systemctl show "$unit" --value -p Environment -p PassEnvironment -p UnsetEnvironment \
                  -p ExecSearchPath -p User -p Group -p RootDirectory -p RootImage -p ExecStartPre)
    if [[ "$exec_start" != *"$expected"* || "$work_dir" != "$APP_DIR" || -n "$overrides" ]] ||
       [[ $(systemctl show "$unit" -p DynamicUser --value) != no ]]; then
      echo "[update] ERROR: ${unit} differs from the supported Worker service template; cannot verify its startup environment" >&2
      exit 1
    fi
    env_files=$(systemctl show "$unit" -p EnvironmentFiles --value)
    env_file_re='^(/[^[:space:]]+)[[:space:]]+\(ignore_errors=(yes|no)\)$'
    env_args=()
    while IFS= read -r entry; do
      if [[ ! "$entry" =~ $env_file_re ]]; then
        echo "[update] ERROR: cannot verify EnvironmentFile for ${unit}" >&2
        exit 1
      fi
      prefix=''
      [[ ${BASH_REMATCH[2]} == yes ]] && prefix='-'
      env_args+=("--property=EnvironmentFile=${prefix}${BASH_REMATCH[1]}")
    done <<< "$env_files"
    if ! sudo systemd-run --wait --pipe --quiet --collect --working-directory="$work_dir" \
        "${env_args[@]}" "$APP_DIR/.venv/bin/goldbach-ci" worker check \
        --config /etc/goldbach-ci-v4/worker.toml; then
      echo "[update] ERROR: preflight failed for ${unit}; no services restarted by update.sh" >&2
      exit 1
    fi
  done
fi

if [[ "$ROLE" == "all" || "$ROLE" == "master" ]]; then
  if [[ -n "$(systemctl list-unit-files 'goldbach-ci-master.service' --no-legend --no-pager 2>/dev/null || true)" ]]; then
    echo "[update] Checking Master config..."
    .venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml
    echo "[update] Restarting Master (<1s, active workers unaffected)..."
    sudo systemctl restart goldbach-ci-master
  fi
fi

if [[ ${#WORKER_UNITS[@]} -gt 0 ]]; then
  echo "[update] Gracefully restarting checked Workers (in-flight jobs finish before restart)..."
  sudo systemctl restart "${WORKER_UNITS[@]}"
fi

echo "[update] Complete ($(git rev-parse --short HEAD) / ref=${REF})."
