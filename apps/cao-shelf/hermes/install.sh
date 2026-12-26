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
# <home> is $HERMES_HOME (with ~ and $VARS expanded, as Hermes does), or ~/.hermes (with
# $HERMES_DATA_DIR_SUFFIX added, as Hermes adds it: ~/.hermes-dev for "-dev"). It must be
# the root home Hermes uses: not a profile under profiles/, and not a folder inside ~/.hermes.
# Remote control (a relay profile) is not in this version.
#
# If Hermes is running, restart it after --cao-url: a loaded plugin keeps its settings in memory.
#
# Exit codes: 0 done; 1 a file step failed (mkdir, ln, rm or the settings write); 2 usage (hermes
# or python3 missing, shelf-core missing, bad CAO address, a home or path that is not ours);
# 5 a hermes command failed.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SHELF_CORE="$(cd "$HERE/.." && pwd -P)/shelf-core"
NAME=cao-shelf

DRY_RUN=0
UNINSTALL=0
PURGE=0
CAO_URL="${CAO_SHELF_CAO_URL:-}"

usage() {
  sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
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

command -v python3 >/dev/null 2>&1 || die 2 "python3 is not on PATH."
# The home as Hermes reads HERMES_HOME (hermes_constants: strip, expand $VARS and ~). The OS applies
# ".." after links, so the home is the real path, not a text-collapsed one. Exit 3: a profile
# (<root>/profiles/<name>). Exit 4: a folder inside ~/.hermes, which Hermes reads as ~/.hermes.
set +e
HOME_DIR="$(python3 - <<'PY'
import os, sys
from pathlib import Path
native = Path(os.path.expanduser("~")) / (".hermes" + os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))
raw = os.environ.get("HERMES_HOME", "").strip()
if not raw:
    print(native)
    sys.exit(0)
given = os.path.join(os.getcwd(), os.path.expanduser(os.path.expandvars(raw)))
real, root = Path(os.path.realpath(given)), native.resolve()
# a profile by its spelling or by the folder it is
if Path(os.path.normpath(given)).parent.name == "profiles" or real.parent.name == "profiles":
    print(given)
    sys.exit(3)
if real != root and root in real.parents:
    print(given)
    sys.exit(4)
print(real)
PY
)"
HOME_CODE=$?
set -e
case "$HOME_CODE" in
  0) ;;
  3) die 2 "HERMES_HOME is a profile ($HOME_DIR). Run with the root home (unset HERMES_HOME, or set it to the folder that holds profiles/)." ;;
  4) die 2 "HERMES_HOME is a folder inside the default home ($HOME_DIR). Hermes reads it as the default home, so unset HERMES_HOME." ;;
  *) die 2 "python3 could not read HERMES_HOME." ;;
esac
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
# older per-file install (plugin.js links to a CAO Shelf checkout's page) or a copy Hermes made of
# this package (its .hermes-package.json names cao-shelf), with no other files.
desktop_is_replaceable() {
  local f entries
  [ -d "$DESKTOP_DIR" ] || return 1
  shopt -s dotglob nullglob
  entries=("$DESKTOP_DIR"/*)
  shopt -u dotglob nullglob
  [ "${#entries[@]}" -gt 0 ] || return 0
  for f in "${entries[@]}"; do
    # a real folder is never ours, whatever its name
    if [ -d "$f" ] && [ ! -L "$f" ]; then
      return 1
    fi
    case "$(basename "$f")" in
      plugin.js | .hermes-package.json | .inputs-sha256) ;;
      *) return 1 ;;
    esac
  done
  if [ -L "$DESKTOP_DIR/plugin.js" ]; then
    # the older per-file install linked a checkout's apps/cao-shelf/hermes/desktop/plugin.js (this
    # checkout or a moved one); a link to any other page is not ours
    case "$(readlink "$DESKTOP_DIR/plugin.js")" in
      */cao-shelf/hermes/desktop/plugin.js) ;;
      *) return 1 ;;
    esac
    # a marker beside it must name this package too
    [ -e "$DESKTOP_DIR/.hermes-package.json" ] || [ -L "$DESKTOP_DIR/.hermes-package.json" ] || return 0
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
  local have_hermes=1 removed=0
  # the settings and history belong to the install that is linked: another checkout's stay
  if [ "$PURGE" = 1 ] && { [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; } &&
    ! is_our_link "$PLUGIN_LINK" "$HERE"; then
    die 2 "--purge-data refused: $PLUGIN_LINK is not a link to $HERE, so $DATA_DIR belongs to that install. Nothing was changed."
  fi
  # without Hermes there is nothing to disable, but the links and the data can still go
  if ! command -v hermes >/dev/null 2>&1; then
    have_hermes=0
    echo "install.sh: hermes is not on PATH, so the plugin is not disabled. The links are still removed." >&2
  fi
  if is_our_link "$PLUGIN_LINK" "$HERE"; then
    [ "$have_hermes" = 0 ] || hermes_cmd plugins disable "$NAME"
    run rm "$PLUGIN_LINK"
    removed=1
  elif [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; then
    echo "install.sh: left $PLUGIN_LINK: it is not a link to $HERE" >&2
  fi
  if is_our_link "$DESKTOP_DIR" "$HERE/desktop"; then
    run rm "$DESKTOP_DIR"
    removed=1
  elif [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ -L "$DESKTOP_DIR/plugin.js" ] &&
    resolves_to "$DESKTOP_DIR/plugin.js" "$HERE/desktop/plugin.js"; then
    # the older per-file install: remove our link, and the folder when nothing else is in it
    run rm "$DESKTOP_DIR/plugin.js"
    [ "$DRY_RUN" = 1 ] || rmdir "$DESKTOP_DIR" 2>/dev/null || true
    removed=1
  elif [ -e "$DESKTOP_DIR" ] || [ -L "$DESKTOP_DIR" ]; then
    echo "install.sh: left $DESKTOP_DIR: it is not a link to $HERE/desktop" >&2
  fi
  local purged=0
  if [ "$PURGE" = 1 ] && [ -d "$DATA_DIR" ]; then
    run rm -rf "$DATA_DIR"
    purged=1
  fi
  # say only what happened: nothing to remove, a dry run, or a removal
  if [ "$removed" = 0 ]; then
    echo "No CAO Shelf install from this checkout was found in $HOME_DIR."
    [ "$purged" = 0 ] || echo "$( [ "$DRY_RUN" = 1 ] && echo "Dry run: would remove" || echo "Removed") settings and history in $DATA_DIR."
  elif [ "$DRY_RUN" = 1 ]; then
    echo "Dry run: nothing was changed. The commands above would remove CAO Shelf from Hermes."
  else
    echo "CAO Shelf is removed from Hermes. Run Reload desktop plugins in the Hermes app."
  fi
  if [ "$PURGE" = 0 ] && [ -d "$DATA_DIR" ]; then
    echo "Settings and history stay in $DATA_DIR (remove them with --uninstall --purge-data)."
  fi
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
try:
    from cao_shelf.cao import validate_cao_url
    from cao_shelf.errors import ShelfError
except Exception as err:  # an old python3, or a broken shelf-core
    print(f"cannot import shelf-core: {err}", file=sys.stderr)
    sys.exit(3)
try:
    print(validate_cao_url(sys.argv[2]))
except ShelfError as err:
    print(err.message, file=sys.stderr)
    sys.exit(1)
PY
)" || {
      code=$?
      [ "$code" != 3 ] || die 2 "python3 cannot import shelf-core from $SHELF_CORE. Check the python3 on PATH and the checkout."
      die 2 "the CAO address is refused: it must be http on 127.0.0.1, localhost or ::1."
    }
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
  if [ -n "$CAO_URL" ]; then
    echo "CAO address: $CAO_URL"
    echo "If Hermes is running, restart it: a loaded plugin keeps its old settings in memory."
  fi
}

if [ "$UNINSTALL" = 1 ]; then
  uninstall
else
  install
fi
