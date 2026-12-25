#!/usr/bin/env bash
set -Eeuo pipefail

SERVICE_NAME="ss2socks5-ddns-receiver"
CONFIG_PATH="${SS2SOCKS5_DDNS_RECEIVER_CONFIG:-}"
EGRESS_NAME=""
EGRESS_INDEX=""
LOG_LEVEL="INFO"

usage() {
  cat <<'EOF'
Install or update a systemd service for ss2socks5 DDNS receiver.

Run this from the project directory on Debian 12 or 13:

  bash scripts/install_ddns_receiver_service.sh -c /path/to/receiver.json

If there is exactly one Socks*.json file in the project directory, -c can be omitted.

Options:
  -c, --config PATH          Receiver config path, relative to project dir if needed.
      --service-name NAME    systemd service name. Default: ss2socks5-ddns-receiver
      --egress-name NAME     Forwarded to ddns_receiver when full config has multiple nodes.
      --egress-index INDEX   Forwarded to ddns_receiver when full config has multiple nodes.
      --log-level LEVEL      DEBUG, INFO, WARNING, or ERROR. Default: INFO
  -h, --help                 Show this help.
EOF
}

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

info() {
  echo "==> $*"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -c|--config)
      [[ $# -ge 2 ]] || fail "$1 requires a value"
      CONFIG_PATH="$2"
      shift 2
      ;;
    --service-name)
      [[ $# -ge 2 ]] || fail "$1 requires a value"
      SERVICE_NAME="$2"
      shift 2
      ;;
    --egress-name)
      [[ $# -ge 2 ]] || fail "$1 requires a value"
      EGRESS_NAME="$2"
      shift 2
      ;;
    --egress-index)
      [[ $# -ge 2 ]] || fail "$1 requires a value"
      EGRESS_INDEX="$2"
      shift 2
      ;;
    --log-level)
      [[ $# -ge 2 ]] || fail "$1 requires a value"
      LOG_LEVEL="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "unknown option: $1"
      ;;
  esac
done

case "$LOG_LEVEL" in
  DEBUG|INFO|WARNING|ERROR) ;;
  *) fail "--log-level must be one of DEBUG, INFO, WARNING, ERROR" ;;
esac

if [[ -n "$EGRESS_NAME" && -n "$EGRESS_INDEX" ]]; then
  fail "use only one of --egress-name or --egress-index"
fi
if [[ -n "$EGRESS_INDEX" && ! "$EGRESS_INDEX" =~ ^[0-9]+$ ]]; then
  fail "--egress-index must be an integer"
fi
if [[ ! "$SERVICE_NAME" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
  fail "--service-name contains invalid characters"
fi

detect_project_dir() {
  local cwd
  cwd="$(pwd -P)"
  if [[ -f "$cwd/ss2socks5/ddns_receiver.py" ]]; then
    printf '%s\n' "$cwd"
    return
  fi

  local script_parent
  script_parent="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
  if [[ -f "$script_parent/ss2socks5/ddns_receiver.py" ]]; then
    printf '%s\n' "$script_parent"
    return
  fi

  fail "cannot find project directory; run this script from the ss2socks5 project root"
}

PROJECT_DIR="$(detect_project_dir)"

abspath_no_symlink() {
  local path="$1"
  local dir base
  dir="$(dirname -- "$path")"
  base="$(basename -- "$path")"
  dir="$(cd -- "$dir" && pwd -P)"
  printf '%s/%s\n' "$dir" "$base"
}

detect_python() {
  local candidate
  for candidate in \
    "$PROJECT_DIR/.venv/bin/python3" \
    "$PROJECT_DIR/.venv/bin/python" \
    "$PROJECT_DIR/venv/bin/python3" \
    "$PROJECT_DIR/venv/bin/python"; do
    if [[ -x "$candidate" ]]; then
      abspath_no_symlink "$candidate"
      return
    fi
  done

  if [[ -n "${VIRTUAL_ENV:-}" ]]; then
    for candidate in "$VIRTUAL_ENV/bin/python3" "$VIRTUAL_ENV/bin/python"; do
      if [[ -x "$candidate" ]]; then
        abspath_no_symlink "$candidate"
        return
      fi
    done
    fail "activated VIRTUAL_ENV exists but has no python executable: $VIRTUAL_ENV"
  fi

  candidate="$(command -v python3 || true)"
  [[ -n "$candidate" ]] || fail "cannot find python3"
  abspath_no_symlink "$candidate"
}

PYTHON_BIN="$(detect_python)"
VENV_BIN_DIR="$(cd -- "$(dirname -- "$PYTHON_BIN")" && pwd -P)"
VENV_DIR="$(cd -- "$VENV_BIN_DIR/.." && pwd -P)"
PYTHON_IS_VENV=0
for candidate in "$PROJECT_DIR/.venv" "$PROJECT_DIR/venv" "${VIRTUAL_ENV:-}"; do
  [[ -n "$candidate" && -d "$candidate" ]] || continue
  candidate="$(cd -- "$candidate" && pwd -P)"
  if [[ "$PYTHON_BIN" == "$candidate/bin/"* ]]; then
    PYTHON_IS_VENV=1
    break
  fi
done

print_candidates_and_fail() {
  local message="$1"
  shift
  echo "ERROR: $message" >&2
  for item in "$@"; do
    echo "  - $item" >&2
  done
  exit 1
}

discover_config() {
  local path base
  local preferred=()
  local all=()
  shopt -s nullglob

  for path in "$PROJECT_DIR"/Socks*.json "$PROJECT_DIR"/ddns_receiver_configs/*.json; do
    base="${path##*/}"
    [[ "$base" == *.example.json ]] && continue
    preferred+=("$path")
  done

  if [[ ${#preferred[@]} -eq 1 ]]; then
    realpath "${preferred[0]}"
    return
  fi
  if [[ ${#preferred[@]} -gt 1 ]]; then
    print_candidates_and_fail "multiple receiver config candidates found; pass -c explicitly" "${preferred[@]}"
  fi

  for path in "$PROJECT_DIR"/*.json; do
    base="${path##*/}"
    [[ "$base" == "config.example.json" || "$base" == *.example.json ]] && continue
    all+=("$path")
  done

  if [[ ${#all[@]} -eq 1 ]]; then
    realpath "${all[0]}"
    return
  fi
  if [[ ${#all[@]} -gt 1 ]]; then
    print_candidates_and_fail "multiple JSON configs found; pass -c explicitly" "${all[@]}"
  fi

  fail "no receiver config found; pass -c Socks5_2_S2.json"
}

if [[ -z "$CONFIG_PATH" ]]; then
  CONFIG_PATH="$(discover_config)"
else
  if [[ "$CONFIG_PATH" != /* ]]; then
    CONFIG_PATH="$PROJECT_DIR/$CONFIG_PATH"
  fi
  [[ -f "$CONFIG_PATH" ]] || fail "config file does not exist: $CONFIG_PATH"
  CONFIG_PATH="$(realpath "$CONFIG_PATH")"
fi

check_systemd() {
  command -v systemctl >/dev/null 2>&1 || fail "systemctl is not available"
  if [[ ! -d /run/systemd/system ]]; then
    fail "systemd is not running on this system"
  fi
}

check_os() {
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    if [[ "${ID:-}" != "debian" || ( "${VERSION_ID:-}" != "12" && "${VERSION_ID:-}" != "13" ) ]]; then
      info "detected ${PRETTY_NAME:-unknown OS}; supported targets are Debian 12 and 13"
    fi
  fi
}

validate_config() {
  local output
  if ! output="$(
    cd "$PROJECT_DIR"
    "$PYTHON_BIN" - "$CONFIG_PATH" "$EGRESS_NAME" "$EGRESS_INDEX" <<'PY' 2>&1
import sys

config_path = sys.argv[1]
egress_name = sys.argv[2] or None
egress_index = int(sys.argv[3]) if sys.argv[3] else None

try:
    if sys.version_info < (3, 11):
        raise SystemExit("Python 3.11 or newer is required")
    from ss2socks5.config import load_ddns_receiver_config
    from ss2socks5.ddns_receiver import ensure_receiver_config
    from ss2socks5.ddns_receiver import select_receiver_api_port
except (ImportError, RuntimeError, ValueError) as exc:
    raise SystemExit(f"import failed: {type(exc).__name__}: {exc}")

try:
    config = load_ddns_receiver_config(config_path)
    ensure_receiver_config(config)
    port = select_receiver_api_port(
        config,
        egress_name=egress_name,
        egress_index=egress_index,
    )
    if config.ddns.transport == "http":
        try:
            import fastapi  # noqa: F401
            import uvicorn  # noqa: F401
        except ImportError as exc:
            raise SystemExit(
                "HTTP Receiver requires fastapi and uvicorn; create a venv or switch ddns.transport to 'tcp'"
            ) from exc
except (RuntimeError, ValueError, OSError) as exc:
    raise SystemExit(f"config invalid: {type(exc).__name__}: {exc}")

print(f"receiver_port={port} transport={config.ddns.transport}")
PY
  )"; then
    fail "receiver validation failed: $output"
  fi
  printf '%s\n' "$output"
}

unit_quote() {
  local value="$1"
  value="${value//%/%%}"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  value="${value//\$/\\$}"
  printf '"%s"' "$value"
}

unit_value() {
  local value="$1"
  value="${value//%/%%}"
  printf '%s' "$value"
}

build_exec_start() {
  local command
  command="$(unit_quote "$PYTHON_BIN") -m ss2socks5.ddns_receiver -c $(unit_quote "$CONFIG_PATH")"
  if [[ -n "$EGRESS_NAME" ]]; then
    command="$command --egress-name $(unit_quote "$EGRESS_NAME")"
  fi
  if [[ -n "$EGRESS_INDEX" ]]; then
    command="$command --egress-index $(unit_quote "$EGRESS_INDEX")"
  fi
  command="$command --log-level $(unit_quote "$LOG_LEVEL")"
  printf '%s\n' "$command"
}

write_unit() {
  local exec_start="$1"
  cat <<EOF
[Unit]
Description=ss2socks5 DDNS receiver
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
WorkingDirectory=$(unit_value "$PROJECT_DIR")
Environment=PATH=$(unit_value "$VENV_BIN_DIR:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
$(if [[ "$PYTHON_IS_VENV" -eq 1 ]]; then printf 'Environment=VIRTUAL_ENV=%s\n' "$(unit_value "$VENV_DIR")"; fi)
Environment=PYTHONUNBUFFERED=1
ExecStart=$exec_start
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

run_as_root() {
  if [[ "$EUID" -eq 0 ]]; then
    "$@"
    return
  fi
  command -v sudo >/dev/null 2>&1 || fail "sudo is required when not running as root"
  sudo "$@"
}

check_systemd
check_os

info "project dir: $PROJECT_DIR"
info "venv: $VENV_DIR"
info "venv python: $PYTHON_BIN"
info "config: $CONFIG_PATH"
VALIDATION_OUTPUT="$(validate_config)"
info "config ok: $VALIDATION_OUTPUT"

EXEC_START="$(build_exec_start)"
UNIT_TMP="$(mktemp)"
trap 'rm -f "$UNIT_TMP"' EXIT
write_unit "$EXEC_START" > "$UNIT_TMP"

UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
info "writing service: $UNIT_PATH"
run_as_root install -m 0644 "$UNIT_TMP" "$UNIT_PATH"

info "reloading systemd"
run_as_root systemctl daemon-reload

info "enabling service"
run_as_root systemctl enable "${SERVICE_NAME}.service"

info "starting service"
if ! run_as_root systemctl restart "${SERVICE_NAME}.service"; then
  run_as_root systemctl status --no-pager --lines=30 "${SERVICE_NAME}.service" || true
  fail "service failed to start; inspect logs with: journalctl -u ${SERVICE_NAME}.service -e"
fi

info "installed and running"
run_as_root systemctl status --no-pager --lines=12 "${SERVICE_NAME}.service" || true

cat <<EOF

Useful commands:
  systemctl status ${SERVICE_NAME}.service
  journalctl -u ${SERVICE_NAME}.service -f
  systemctl restart ${SERVICE_NAME}.service
EOF
