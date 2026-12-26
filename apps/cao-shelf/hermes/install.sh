#!/usr/bin/env bash
# Install the CAO Shelf plugin into Hermes, or remove it.
#
#   ./install.sh [--cao-url URL] [--dry-run]
#   ./install.sh --uninstall [--purge-data] [--dry-run]
#
# Install:
#   1. Find `hermes` on PATH.
#   2. Check the CAO address (with --cao-url, or CAO_SHELF_CAO_URL) and save it in the plugin's settings.
#   3. Link this folder into <home>/plugins/cao-shelf (the Python routes).
#   4. Link desktop/ into <home>/desktop-plugins/cao-shelf (the page). Hermes reads the page through
#      a linked folder, not a linked plugin.js, so an older per-file link is replaced.
#   5. `hermes plugins enable cao-shelf`.
#
# <home> is $HERMES_HOME, or ~/.hermes. It must be the root home, not a profile under profiles/.
# Remote control (a relay profile) is not in this version.
#
# Exit codes: 0 done; 2 usage (hermes missing, shelf-core missing, bad CAO address, a path that is
# not ours); 5 a hermes command failed.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SHELF_CORE="$(cd "$HERE/.." && pwd -P)/shelf-core"
NAME=cao-shelf

DRY_RUN=0
UNINSTALL=0
PURGE=0
CAO_URL="${CAO_SHELF_CAO_URL:-}"

usage() {
  sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() { # die CODE MESSAGE
  echo "install.sh: $2" >&2
  exit "$1"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --cao-url)
      [ $# -ge 2 ] || die 2 "--cao-url needs a value"
      CAO_URL="$2"
      shift 2
      ;;
    --cao-url=*)
      CAO_URL="${1#--cao-url=}"
      shift
      ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --purge-data) PURGE=1; shift ;;
    --accept-relay-risk)
      die 2 "remote control is not in this version of the Hermes plugin, so there is no relay risk to accept. Nothing was changed."
      ;;
    -h | --help) usage; exit 0 ;;
    *) die 2 "unknown option: $1 (see --help)" ;;
  esac
done

[ "$PURGE" = 0 ] || [ "$UNINSTALL" = 1 ] || die 2 "--purge-data needs --uninstall"

HOME_DIR="${HERMES_HOME:-$HOME/.hermes}"
HOME_DIR="${HOME_DIR%/}"
# A profile is <root>/profiles/<name>: only the folder above the home is checked, not every path part.
if [ -n "${HERMES_HOME:-}" ] && [ "$(basename "$(dirname "$HOME_DIR")")" = profiles ]; then
  die 2 "HERMES_HOME is a profile ($HOME_DIR). Run with the root home (unset HERMES_HOME, or set it to the folder that holds profiles/)."
fi
PLUGIN_LINK="$HOME_DIR/plugins/$NAME"
DESKTOP_DIR="$HOME_DIR/desktop-plugins/$NAME"
DATA_DIR="$HOME_DIR/plugin-data/$NAME"

run() { # print the command; run it unless --dry-run
  printf '+'
  printf ' %q' "$@"
  printf '\n'
  [ "$DRY_RUN" = 1 ] || "$@"
}

hermes_cmd() { # a hermes command on the root profile; exit 5 when it fails
  # --profile default: with HERMES_HOME on the root, Hermes still follows a saved active_profile.
  if ! run hermes --profile default "$@" </dev/null; then
    die 5 "hermes $* failed"
  fi
}

# A link we made: a symlink whose target is this checkout's folder.
is_our_link() { # is_our_link PATH TARGET
  [ -L "$1" ] && [ "$(cd "$1" 2>/dev/null && pwd -P)" = "$2" ]
}

# A file path that resolves to TARGET (after all links).
resolves_to() { # resolves_to PATH TARGET
  [ "$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1")" = "$2" ]
}

# The desktop folder is safe to replace when it holds nothing of the user's: an empty folder, an
# older per-file install (plugin.js is a link) or a copy Hermes made of this package (its
# .hermes-package.json names cao-shelf), with no other files.
desktop_is_replaceable() {
  local f entries
  [ -d "$DESKTOP_DIR" ] || return 1
  shopt -s dotglob nullglob
  entries=("$DESKTOP_DIR"/*)
  shopt -u dotglob nullglob
  [ "${#entries[@]}" -gt 0 ] || return 0
  for f in "${entries[@]}"; do
    case "$(basename "$f")" in
      plugin.js | .hermes-package.json | .inputs-sha256) ;;
      *) return 1 ;;
    esac
  done
  if [ -L "$DESKTOP_DIR/plugin.js" ]; then
    return 0
  fi
  [ -f "$DESKTOP_DIR/.hermes-package.json" ] &&
    python3 - "$DESKTOP_DIR/.hermes-package.json" <<'PY'
import json, sys
try:
    marker = json.load(open(sys.argv[1], encoding="utf-8"))
except (OSError, ValueError):
    sys.exit(1)
sys.exit(0 if isinstance(marker, dict) and marker.get("package") == "cao-shelf" else 1)
PY
}

check_tools() {
  command -v hermes >/dev/null 2>&1 || die 2 "hermes is not on PATH. Install Hermes Agent first."
  hermes --version >/dev/null 2>&1 </dev/null || die 2 "hermes --version failed. Check the Hermes install."
  command -v python3 >/dev/null 2>&1 || die 2 "python3 is not on PATH."
}

uninstall() {
  check_tools
  if is_our_link "$PLUGIN_LINK" "$HERE"; then
    hermes_cmd plugins disable "$NAME"
    run rm "$PLUGIN_LINK"
  elif [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; then
    echo "install.sh: left $PLUGIN_LINK: it is not a link to $HERE" >&2
  fi
  if is_our_link "$DESKTOP_DIR" "$HERE/desktop"; then
    run rm "$DESKTOP_DIR"
  elif [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ -L "$DESKTOP_DIR/plugin.js" ] &&
    resolves_to "$DESKTOP_DIR/plugin.js" "$HERE/desktop/plugin.js"; then
    # the older per-file install: remove our link, and the folder when nothing else is in it
    run rm "$DESKTOP_DIR/plugin.js"
    [ "$DRY_RUN" = 1 ] || rmdir "$DESKTOP_DIR" 2>/dev/null || true
  elif [ -e "$DESKTOP_DIR" ] || [ -L "$DESKTOP_DIR" ]; then
    echo "install.sh: left $DESKTOP_DIR: it is not a link to $HERE/desktop" >&2
  fi
  if [ "$PURGE" = 1 ] && [ -d "$DATA_DIR" ]; then
    run rm -rf "$DATA_DIR"
  fi
  echo "CAO Shelf is removed from Hermes. Run Reload desktop plugins in the Hermes app."
  [ "$PURGE" = 1 ] || echo "Settings and history stay in $DATA_DIR (remove them with --uninstall --purge-data)."
}

install() {
  [ -f "$SHELF_CORE/cao_shelf/__init__.py" ] || die 2 "shelf-core not found at $SHELF_CORE. Run this script from the repository checkout."
  [ -f "$HERE/desktop/plugin.js" ] || die 2 "the page is not built: $HERE/desktop/plugin.js is missing."
  check_tools

  if [ -n "$CAO_URL" ]; then
    # The same check the backend makes (http, loopback only); the normalised address is saved.
    CAO_URL="$(python3 - "$SHELF_CORE" "$CAO_URL" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from cao_shelf.cao import validate_cao_url
from cao_shelf.errors import ShelfError
try:
    print(validate_cao_url(sys.argv[2]))
except ShelfError as err:
    print(err.message, file=sys.stderr)
    sys.exit(1)
PY
)" || die 2 "the CAO address is refused: it must be http on 127.0.0.1, localhost or ::1."
  fi

  if [ -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    die 2 "$PLUGIN_LINK exists and is not a link. Move it away, then run this again."
  fi
  if [ -e "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ ! -d "$DESKTOP_DIR" ]; then
    die 2 "$DESKTOP_DIR exists and is not a folder or a link. Move it away, then run this again."
  fi
  if [ -e "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && ! desktop_is_replaceable; then
    die 2 "$DESKTOP_DIR holds other files. Move it away, then run this again."
  fi

  run mkdir -p "$HOME_DIR/plugins" "$HOME_DIR/desktop-plugins"
  run ln -sfn "$HERE" "$PLUGIN_LINK"
  if [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ]; then
    run rm -rf "$DESKTOP_DIR"
  fi
  run ln -sfn "$HERE/desktop" "$DESKTOP_DIR"

  if [ -n "$CAO_URL" ]; then
    run python3 - "$SHELF_CORE" "$DATA_DIR" "$CAO_URL" <<'PY'
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from cao_shelf.config import ConfigStore
data = Path(sys.argv[2])
data.mkdir(mode=0o700, parents=True, exist_ok=True)
ConfigStore(data / "config.json").update({"cao_url": sys.argv[3]})
PY
  fi

  if ! run hermes --profile default plugins enable "$NAME" </dev/null; then
    die 5 "hermes plugins enable $NAME failed. The links are in place: run this script again, or run hermes --profile default plugins enable $NAME."
  fi

  cat <<EOF

CAO Shelf is installed in Hermes ($HOME_DIR).
Next: in the Hermes app, open the command palette (Cmd+K on macOS, Ctrl+K on Linux) and run
"Reload desktop plugins". Then open CAO Shelf in the sidebar.
EOF
  [ -z "$CAO_URL" ] || echo "CAO address: $CAO_URL"
}

if [ "$UNINSTALL" = 1 ]; then
  uninstall
else
  install
fi
