#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND_HOST="${LDP_BACKEND_HOST:-127.0.0.1}"
BACKEND_PORT="${LDP_BACKEND_PORT:-8000}"
CORE_CONFIG="${LDP_CORE_CONFIG:-core_agent.json}"
CORE_LOG_DIR="${LDP_CORE_LOG_DIR:-}"
START_CORE="${LDP_START_CORE:-0}"
CORE_TEST_MODE="${LDP_CORE_TEST_MODE:-0}"
DRY_RUN="${LDP_DRY_RUN:-0}"

CHILD_PIDS=()
CHILD_LABELS=()

usage() {
  cat <<'USAGE'
Usage: bash scripts/start_all_macos.sh [options]

Starts the LDPlayer2 backend and frontend dev server on macOS.
The core agent is skipped by default on macOS; pass --with-core only when
this machine is intentionally configured as a core machine.

Options:
  --with-core             Also start run_core_agent.py.
  --no-core               Skip the core agent.
  --core-config PATH      Core agent config path. Default: core_agent.json.
  --core-test-mode        Start the core agent with --test-mode.
  --core-log-dir PATH     Core agent log directory. Default: run_core_agent.py default.
  --backend-host HOST     Backend host. Default: 127.0.0.1.
  --backend-port PORT     Backend port. Default: 8000.
  --dry-run               Print commands without starting services.
  -h, --help              Show this help.

Environment overrides:
  PYTHON_BIN, NPM_BIN, LDP_BACKEND_HOST, LDP_BACKEND_PORT,
  LDP_CORE_CONFIG, LDP_CORE_LOG_DIR, LDP_START_CORE, LDP_CORE_TEST_MODE, LDP_DRY_RUN.
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-core)
      START_CORE="1"
      ;;
    --no-core)
      START_CORE="0"
      ;;
    --core-config)
      shift
      CORE_CONFIG="${1:-}"
      if [[ -z "$CORE_CONFIG" ]]; then
        echo "--core-config requires a path" >&2
        exit 2
      fi
      ;;
    --core-test-mode)
      CORE_TEST_MODE="1"
      START_CORE="1"
      ;;
    --core-log-dir)
      shift
      CORE_LOG_DIR="${1:-}"
      if [[ -z "$CORE_LOG_DIR" ]]; then
        echo "--core-log-dir requires a path" >&2
        exit 2
      fi
      ;;
    --backend-host)
      shift
      BACKEND_HOST="${1:-}"
      if [[ -z "$BACKEND_HOST" ]]; then
        echo "--backend-host requires a value" >&2
        exit 2
      fi
      ;;
    --backend-port)
      shift
      BACKEND_PORT="${1:-}"
      if [[ -z "$BACKEND_PORT" ]]; then
        echo "--backend-port requires a value" >&2
        exit 2
      fi
      ;;
    --dry-run)
      DRY_RUN="1"
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
  shift
done

cd "$ROOT_DIR"

find_python() {
  if [[ -n "${PYTHON_BIN:-}" ]]; then
    if [[ -x "$PYTHON_BIN" ]]; then
      printf '%s\n' "$PYTHON_BIN"
      return 0
    fi
    echo "PYTHON_BIN is set but not executable: $PYTHON_BIN" >&2
    exit 1
  fi

  if [[ -x "$ROOT_DIR/.venv/bin/python" ]]; then
    printf '%s\n' "$ROOT_DIR/.venv/bin/python"
    return 0
  fi

  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi

  if command -v python >/dev/null 2>&1; then
    command -v python
    return 0
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    printf '%s\n' "python"
    return 0
  fi

  echo "Python not found. Run scripts/setup_macos_sandbox.sh first or set PYTHON_BIN." >&2
  exit 1
}

find_npm() {
  if [[ -n "${NPM_BIN:-}" ]]; then
    if [[ -x "$NPM_BIN" ]]; then
      printf '%s\n' "$NPM_BIN"
      return 0
    fi
    echo "NPM_BIN is set but not executable: $NPM_BIN" >&2
    exit 1
  fi

  if command -v npm >/dev/null 2>&1; then
    command -v npm
    return 0
  fi

  if [[ "$DRY_RUN" == "1" ]]; then
    printf '%s\n' "npm"
    return 0
  fi

  echo "npm not found. Run scripts/setup_macos_sandbox.sh first or set NPM_BIN." >&2
  exit 1
}

print_command() {
  printf '%q ' "$@"
  printf '\n'
}

start_process() {
  local label="$1"
  shift

  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[dry-run] %s: ' "$label"
    print_command "$@"
    return 0
  fi

  "$@" &
  local pid="$!"
  CHILD_PIDS+=("$pid")
  CHILD_LABELS+=("$label")
  printf '%s started (pid %s)\n' "$label" "$pid"
}

port_in_use() {
  local port="$1"

  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
    return "$?"
  fi

  if command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "$port" >/dev/null 2>&1
    return "$?"
  fi

  return 1
}

require_free_port() {
  local label="$1"
  local port="$2"

  if port_in_use "$port"; then
    echo "$label port $port is already in use." >&2
    echo "Stop the old LDPlayer2 process first, then run this script again." >&2
    if command -v lsof >/dev/null 2>&1; then
      lsof -nP -iTCP:"$port" -sTCP:LISTEN >&2 || true
    fi
    exit 1
  fi
}

cleanup() {
  local status="$?"
  trap - INT TERM EXIT

  if [[ ${#CHILD_PIDS[@]} -gt 0 ]]; then
    echo
    echo "Stopping LDPlayer2 services..."
    local pid
    for pid in "${CHILD_PIDS[@]}"; do
      stop_tree "$pid"
    done
    wait >/dev/null 2>&1 || true
  fi

  exit "$status"
}

stop_tree() {
  local pid="$1"
  local child

  if command -v pgrep >/dev/null 2>&1; then
    while IFS= read -r child; do
      if [[ -n "$child" ]]; then
        stop_tree "$child"
      fi
    done < <(pgrep -P "$pid" 2>/dev/null || true)
  fi

  if kill -0 "$pid" >/dev/null 2>&1; then
    kill "$pid" >/dev/null 2>&1 || true
  fi
}

is_job_running() {
  local target="$1"
  local pid

  while IFS= read -r pid; do
    if [[ "$pid" == "$target" ]]; then
      return 0
    fi
  done < <(jobs -r -p)

  return 1
}

wait_for_children() {
  while true; do
    local index
    for index in "${!CHILD_PIDS[@]}"; do
      local pid="${CHILD_PIDS[$index]}"
      local label="${CHILD_LABELS[$index]}"
      if ! is_job_running "$pid"; then
        local status=0
        wait "$pid" || status="$?"
        echo "$label exited (pid $pid, status $status)."
        exit "$status"
      fi
    done
    sleep 2
  done
}

PYTHON="$(find_python)"
NPM="$(find_npm)"

if [[ "$START_CORE" == "1" && "$DRY_RUN" != "1" && ! -f "$CORE_CONFIG" ]]; then
  echo "Core config not found: $CORE_CONFIG" >&2
  echo "Create core_agent.json from core_agent.example.json or pass --no-core." >&2
  exit 1
fi

if [[ "$DRY_RUN" != "1" ]]; then
  require_free_port "Backend" "$BACKEND_PORT"
  require_free_port "Frontend" "5173"
fi

echo "LDPlayer2 startup (macOS)"
echo "  Project: $ROOT_DIR"
echo "  Backend: http://$BACKEND_HOST:$BACKEND_PORT"
echo "  Frontend: http://127.0.0.1:5173"

trap cleanup INT TERM EXIT

start_process "Backend" env "LDP_BACKEND_BIND_HOST=$BACKEND_HOST" "$PYTHON" scripts/supervise_process.py --role backend --settings config.json -- "$PYTHON" -m uvicorn backend.api:app --host "$BACKEND_HOST" --port "$BACKEND_PORT" --workers 1 --no-access-log
start_process "Frontend" "$NPM" --prefix frontend run dev

if [[ "$START_CORE" == "1" ]]; then
  core_command=("$PYTHON" scripts/supervise_process.py --role core --settings "$CORE_CONFIG" -- "$PYTHON" run_core_agent.py --config "$CORE_CONFIG")
  if [[ "$CORE_TEST_MODE" == "1" ]]; then
    core_command+=(--test-mode)
  fi
  if [[ -n "$CORE_LOG_DIR" ]]; then
    core_command+=(--log-dir "$CORE_LOG_DIR")
  fi
  start_process "Core agent" "${core_command[@]}"
else
  echo "Core agent: skipped (macOS safety default; pass --with-core or set LDP_START_CORE=1 to enable)."
fi

if [[ "$DRY_RUN" == "1" ]]; then
  exit 0
fi

echo
echo "Open http://127.0.0.1:5173 for the frontend dev console."
echo "Press Ctrl-C to stop all started services."

wait_for_children
