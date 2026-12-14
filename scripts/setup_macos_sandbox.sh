#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SANDBOX_DIR="${LDP_SANDBOX_DIR:-"$ROOT_DIR/.sandbox"}"
VENV_DIR="${LDP_VENV_DIR:-"$ROOT_DIR/.venv"}"
NPM_VERSION="${NPM_VERSION:-}"

cd "$ROOT_DIR"
mkdir -p "$SANDBOX_DIR"

find_python() {
  if [[ -n "${PYTHON_BIN:-}" && -x "$PYTHON_BIN" ]]; then
    printf '%s\n' "$PYTHON_BIN"
    return 0
  fi

  if command -v python3.12 >/dev/null 2>&1; then
    command -v python3.12
    return 0
  fi

  command -v python3
}

find_node() {
  if [[ -n "${NODE_BIN:-}" && -x "$NODE_BIN" ]]; then
    printf '%s\n' "$NODE_BIN"
    return 0
  fi

  command -v node
}

latest_npm_version() {
  "$PYTHON" - <<'PY'
import json
from urllib.request import urlopen

with urlopen("https://registry.npmjs.org/npm/latest", timeout=30) as response:
    print(json.load(response)["version"])
PY
}

bootstrap_npm_cli() {
  local version="$NPM_VERSION"
  if [[ -z "$version" ]]; then
    version="$(latest_npm_version)"
  fi

  local npm_root="$SANDBOX_DIR/npm/npm-$version"
  local npm_cli="$npm_root/package/bin/npm-cli.js"
  if [[ ! -f "$npm_cli" ]]; then
    local tgz="$SANDBOX_DIR/npm/npm-$version.tgz"
    mkdir -p "$npm_root" "$(dirname "$tgz")"
    "$PYTHON" - "$version" "$tgz" <<'PY'
from pathlib import Path
from urllib.request import urlretrieve
import sys

version, tgz = sys.argv[1], Path(sys.argv[2])
urlretrieve(f"https://registry.npmjs.org/npm/-/npm-{version}.tgz", tgz)
PY
    tar -xzf "$tgz" -C "$npm_root"
  fi

  printf '%s\n' "$npm_cli"
}

PYTHON="$(find_python)"
NODE="$(find_node)"
PYTHON_VERSION="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$PYTHON_VERSION" != "3.11" && "$PYTHON_VERSION" != "3.12" && "$PYTHON_VERSION" != "3.13" ]]; then
  echo "Unsupported Python $PYTHON_VERSION. Use Python 3.11, 3.12, or 3.13." >&2
  exit 1
fi
if ! "$NODE" -e 'const [major, minor] = process.versions.node.split(".").map(Number); process.exit((major === 20 && minor >= 19) || (major === 22 && minor >= 12) || major > 22 ? 0 : 1)'; then
  echo "Unsupported Node.js $($NODE --version). Use Node.js 20.19+ or 22.12+." >&2
  exit 1
fi

echo "Using Python: $PYTHON"
"$PYTHON" -m venv "$VENV_DIR"
VENV_PYTHON="$VENV_DIR/bin/python"
export PIP_CACHE_DIR="$SANDBOX_DIR/pip-cache"
"$VENV_PYTHON" -m pip install --require-hashes -r requirements.txt

echo "Using Node: $NODE"
if [[ -n "${NPM_CLI:-}" ]]; then
  NPM_RUN=("$NODE" "$NPM_CLI")
elif command -v npm >/dev/null 2>&1; then
  NPM_RUN=("$(command -v npm)")
else
  NPM_CLI_PATH="$(bootstrap_npm_cli)"
  NPM_RUN=("$NODE" "$NPM_CLI_PATH")
fi

export npm_config_cache="$SANDBOX_DIR/npm-cache"
export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD="${PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD:-1}"

echo "Installing frontend dependencies..."
(cd frontend && "${NPM_RUN[@]}" ci)

if [[ "${LDP_INSTALL_ROOT_NPM:-0}" == "1" ]]; then
  echo "Installing optional root Node dependencies..."
  "${NPM_RUN[@]}" ci
else
  echo "Skipping optional root Node dependencies. Set LDP_INSTALL_ROOT_NPM=1 to install Playwright deps."
fi

cat <<EOF

macOS sandbox ready:
  Python venv: $VENV_DIR
  Sandbox cache: $SANDBOX_DIR
  Frontend deps: $ROOT_DIR/frontend/node_modules

Use:
  source "$VENV_DIR/bin/activate"
  bash scripts/verify_macos_sandbox.sh
EOF
