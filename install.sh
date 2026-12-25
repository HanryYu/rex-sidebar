#!/bin/sh
# One-line installer / updater for Rex Sidebar:
#   curl -fsSL https://raw.githubusercontent.com/HanryYu/rex-sidebar/main/install.sh | sh
set -eu

REPO_URL="${REX_SIDEBAR_REPO_URL:-https://github.com/HanryYu/rex-sidebar.git}"
PREFIX="${REX_SIDEBAR_PREFIX:-$HOME/.local/share/rex-sidebar}"
REPO_DIR="$PREFIX/repo"

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "rex-sidebar: missing required command '$1'" >&2
    exit 1
  fi
}

pick_python() {
  for candidate in /opt/homebrew/bin/python3 /usr/local/bin/python3 "$(command -v python3 2>/dev/null || true)"; do
    [ -n "$candidate" ] && [ -x "$candidate" ] || continue
    if "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  echo "rex-sidebar: Python 3.9+ is required" >&2
  exit 1
}

need_cmd git
PYTHON="$(pick_python)"

mkdir -p "$PREFIX"
if [ -d "$REPO_DIR/.git" ]; then
  echo "Updating rex-sidebar in $REPO_DIR..."
  git -C "$REPO_DIR" pull --ff-only origin main
else
  echo "Cloning rex-sidebar into $REPO_DIR..."
  rm -rf "$REPO_DIR"
  git clone --depth 1 "$REPO_URL" "$REPO_DIR"
fi

echo "Installing rex-sidebar (with hooks enabled)..."
"$PYTHON" "$REPO_DIR/install.py" install --all-hooks "$@"

case ":${PATH:-}:" in
  *":$HOME/.local/bin:"*) ;;
  *)
    echo ""
    echo "Add ~/.local/bin to your PATH to use 'rex-sidebar' directly:"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac
