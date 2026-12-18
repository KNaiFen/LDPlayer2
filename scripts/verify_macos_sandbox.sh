#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_DIR="${LDP_VENV_DIR:-"$ROOT_DIR/.venv"}"
PYTHON="${PYTHON_BIN:-"$VENV_DIR/bin/python"}"
NODE="${NODE_BIN:-}"
TEST_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/ldplayer2-verify.XXXXXX")"

cleanup() {
  rm -rf -- "$TEST_ROOT"
}
trap cleanup EXIT
export LDP_TEST_ROOT="$TEST_ROOT"

cd "$ROOT_DIR"

if [[ ! -x "$PYTHON" ]]; then
  echo "Python venv not found at $PYTHON"
  echo "Run: bash scripts/setup_macos_sandbox.sh"
  exit 1
fi

check_protected_diffs() {
  if ! git diff --quiet -- LDPlayer2.py ldplayer2_core/command_api.py; then
    echo "Protected files have unstaged changes:" >&2
    git diff --name-only -- LDPlayer2.py ldplayer2_core/command_api.py >&2
    return 1
  fi
  if ! git diff --cached --quiet -- LDPlayer2.py ldplayer2_core/command_api.py; then
    echo "Protected files have staged changes:" >&2
    git diff --cached --name-only -- LDPlayer2.py ldplayer2_core/command_api.py >&2
    return 1
  fi
}

check_protected_diffs

if [[ -z "$NODE" ]]; then
  NODE="$(command -v node)"
fi

echo "Python compile check..."
"$PYTHON" -m compileall -q backend ldplayer2_core scripts tests ss2socks5 run_core_agent.py run_proxy_gateway.py

echo "Full isolated Python test suite..."
"$PYTHON" -m tests.run_isolated_suite

echo "Frontend checks, tests and build..."
if [[ ! -f frontend/node_modules/typescript/bin/tsc || ! -f frontend/node_modules/vite/bin/vite.js ]]; then
  echo "Frontend dependencies not found. Run: bash scripts/setup_macos_sandbox.sh"
  exit 1
fi
(
  cd frontend
  "$NODE" scripts/check-icon-buttons.cjs
  "$NODE" scripts/check-no-native-confirm.cjs
  "$NODE" --test tests/all.cjs
  "$NODE" node_modules/typescript/bin/tsc -p tsconfig.json
  "$NODE" node_modules/typescript/bin/tsc -p tsconfig.node.json
  "$NODE" node_modules/vite/bin/vite.js build --config vite.config.ts
)

echo "Protected file diff check..."
check_protected_diffs

echo "macOS sandbox verification ok"
