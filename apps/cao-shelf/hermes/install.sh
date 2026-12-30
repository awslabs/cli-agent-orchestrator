#!/usr/bin/env bash
# Install the CAO Shelf plugin into Hermes, or remove it.
#
#   ./install.sh [--cao-url URL] [--replace] [--dry-run]
#   ./install.sh --uninstall [--purge-data] [--dry-run]
#
# Install:
#   1. Find `hermes` on PATH.
#   2. Check the CAO address (with --cao-url, or CAO_SHELF_CAO_URL).
#   3. Link this folder into <home>/plugins/cao-shelf (the Python routes), save the CAO address in
#      the plugin's settings, and run `hermes plugins enable cao-shelf`.
#   4. Link desktop/ into <home>/desktop-plugins/cao-shelf (the page). Hermes reads the page through
#      a linked folder, not a linked plugin.js. The folder of an older install is moved, never
#      deleted, to <home>/cao-shelf-desktop-backup-<time>: outside desktop-plugins, where Hermes
#      would load it as a second page. If an earlier step fails, the old folder stays in place.
#
# A link that points to another checkout is not replaced: install.sh stops and names both paths.
# --replace points it here (that checkout's install then stops working). A link to a folder that
# is gone (a moved checkout) is replaced.
#
# <home> is $HERMES_HOME (with ~ and $VARS expanded, as Hermes does), or ~/.hermes (with
# $HERMES_DATA_DIR_SUFFIX added, as Hermes adds it: ~/.hermes-dev for "-dev"). It must be
# the root home Hermes uses: not a profile under profiles/, and not a folder inside ~/.hermes.
# Remote control (a relay profile) is not in this version.
#
# If Hermes is running, restart it after --cao-url: a loaded plugin keeps its settings in memory.
# The page with several machines calls the plugin's RPC methods, which the gateway registers only
# when it loads its plugins: run `hermes gateway restart` if no gateway was running, and after an
# update restart every Hermes process that loads the plugin.
#
# --purge-data removes <home>/plugin-data/cao-shelf. Quit Hermes first: it refuses while a process
# holds the folder's owner.lock, and while a link belongs to another checkout.
#
# Exit codes: 0 done; 1 a file step failed (mkdir, ln, mv, rm or the settings write); 2 usage, and
# nothing was changed (hermes or python3 missing, shelf-core missing, bad CAO address, a home or path
# that is not ours, another checkout's link, a held owner.lock); 5 a hermes command failed.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SHELF_CORE="$(cd "$HERE/.." && pwd -P)/shelf-core"
NAME=cao-shelf

DRY_RUN=0
UNINSTALL=0
PURGE=0
REPLACE=0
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
      [ $# -ge 2 ] && [ -n "$2" ] || die 2 "--cao-url needs a value"
      CAO_URL="$2"
      shift 2
      ;;
    --cao-url=*)
      CAO_URL="${1#--cao-url=}"
      [ -n "$CAO_URL" ] || die 2 "--cao-url needs a value"
      shift
      ;;
    --replace) REPLACE=1; shift ;;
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
[ "$REPLACE" = 0 ] || [ "$UNINSTALL" = 0 ] || die 2 "--replace is for install, not --uninstall"

command -v python3 >/dev/null 2>&1 || die 2 "python3 is not on PATH."
# The home as Hermes reads HERMES_HOME (hermes_constants: strip, expand $VARS and ~). The OS applies
# ".." after links, so the home is the real path, not a text-collapsed one. Exit 3: a profile
# (<root>/profiles/<name>). Exit 4: a folder inside ~/.hermes, which Hermes reads as ~/.hermes.
set +e
HOME_DIR="$(python3 -I - <<'PY'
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
  [ "$(python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1")" = "$2" ]
}

# A link that is not ours stops the install unless --replace: it is another checkout's install,
# which would stop working. A link to a folder that is gone (a moved checkout) is replaced.
check_link() { # check_link PATH OURS
  local target
  [ -L "$1" ] && ! is_our_link "$1" "$2" || return 0
  target="$(readlink "$1")"
  if [ ! -e "$1" ]; then
    echo "install.sh: $1 linked to $target, which is gone: this install replaces it." >&2
  elif [ "$REPLACE" = 1 ]; then
    echo "install.sh: $1 linked to $target (another install): --replace points it to $2." >&2
  else
    die 2 "$1 links to $target, not to this checkout ($2). That install would stop working. Run its install.sh --uninstall first, or run this again with --replace. Nothing was changed."
  fi
}

# A new, unused path for the old desktop folder. It is beside desktop-plugins, not in it: Hermes
# loads a page from every folder there.
backup_path() {
  local base path n=1
  base="$HOME_DIR/$NAME-desktop-backup-$(date -u +%Y%m%dT%H%M%SZ)"
  path="$base"
  while [ -e "$path" ] || [ -L "$path" ]; do
    n=$((n + 1))
    path="$base-$n"
  done
  printf '%s\n' "$path"
}

# Whether a live process holds <data>/owner.lock (the plugin takes it with flock, and the OS drops
# it when that process exits). Exit 0: none; 3: one does (its record on stdout); 4: cannot tell
# (the error on stdout). The file is never created, and a link there is not followed.
owner_lock_state() {
  python3 -I - "$DATA_DIR/owner.lock" <<'PY'
import errno, fcntl, json, os, sys, time
try:
    fd = os.open(sys.argv[1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
except FileNotFoundError:
    sys.exit(0)
except OSError as exc:
    print(f"{errno.errorcode.get(exc.errno or 0, 'error')}: {exc.strerror}")
    sys.exit(4)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    try:
        record = json.loads(os.read(fd, 4096)[1:].decode("utf-8"))
        kind = str(record.get("kind") or "")[:40]
        since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(record["since"])))
        print(f" (pid {int(record['pid'])}{', ' + kind if kind else ''}, since {since})")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        pass
    sys.exit(3)
except OSError as exc:
    print(f"{errno.errorcode.get(exc.errno or 0, 'error')}: {exc.strerror}")
    sys.exit(4)
finally:
    os.close(fd)
PY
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
    python3 -I - "$DESKTOP_DIR/.hermes-package.json" <<'PY'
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
  local have_hermes=1 removed=() left=() item lock code
  # the settings and history belong to the install that is linked: another checkout's stay
  if [ "$PURGE" = 1 ] && { [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; } &&
    ! is_our_link "$PLUGIN_LINK" "$HERE"; then
    die 2 "--purge-data refused: $PLUGIN_LINK is not a link to $HERE, so $DATA_DIR belongs to that install. Nothing was changed."
  fi
  if [ "$PURGE" = 1 ] && [ -L "$DESKTOP_DIR" ] && ! is_our_link "$DESKTOP_DIR" "$HERE/desktop"; then
    die 2 "--purge-data refused: $DESKTOP_DIR links to $(readlink "$DESKTOP_DIR"), not to $HERE/desktop, so $DATA_DIR belongs to that install. Nothing was changed."
  fi
  # a process that runs the plugin keeps writing the folder, and another could lock a new one beside it
  if [ "$PURGE" = 1 ] && [ -d "$DATA_DIR" ]; then
    code=0
    lock="$(owner_lock_state)" || code=$?
    case "$code" in
      0) ;;
      3) die 2 "--purge-data refused: a Hermes process holds $DATA_DIR/owner.lock$lock, so it still runs this CAO Shelf and writes that folder. Quit Hermes first: hermes gateway stop, and stop any standalone hermes dashboard or hermes serve. Then run this again. Nothing was changed." ;;
      *) die 2 "--purge-data refused: cannot tell whether a Hermes process holds $DATA_DIR/owner.lock (${lock:-python3 failed}). Quit Hermes, then remove the folder by hand: rm -r $DATA_DIR. Nothing was changed." ;;
    esac
  fi
  # without Hermes there is nothing to disable, but the links and the data can still go
  if ! command -v hermes >/dev/null 2>&1; then
    have_hermes=0
    echo "install.sh: hermes is not on PATH, so the plugin is not disabled. The links are still removed." >&2
  fi
  if is_our_link "$PLUGIN_LINK" "$HERE"; then
    [ "$have_hermes" = 0 ] || hermes_cmd plugins disable "$NAME"
    run rm "$PLUGIN_LINK"
    removed+=("$PLUGIN_LINK")
  elif [ -e "$PLUGIN_LINK" ] || [ -L "$PLUGIN_LINK" ]; then
    echo "install.sh: left $PLUGIN_LINK: it is not a link to $HERE" >&2
    item="$PLUGIN_LINK (it is not a link)"
    [ ! -L "$PLUGIN_LINK" ] || item="$PLUGIN_LINK (it links to $(readlink "$PLUGIN_LINK"))"
    left+=("$item: not disabled, so the plugin is still enabled for that install")
  fi
  if is_our_link "$DESKTOP_DIR" "$HERE/desktop"; then
    run rm "$DESKTOP_DIR"
    removed+=("$DESKTOP_DIR")
  elif [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ -L "$DESKTOP_DIR/plugin.js" ] &&
    resolves_to "$DESKTOP_DIR/plugin.js" "$HERE/desktop/plugin.js"; then
    # the older per-file install: remove our link, and the folder when nothing else is in it
    run rm "$DESKTOP_DIR/plugin.js"
    [ "$DRY_RUN" = 1 ] || rmdir "$DESKTOP_DIR" 2>/dev/null || true
    removed+=("$DESKTOP_DIR/plugin.js")
  elif [ -e "$DESKTOP_DIR" ] || [ -L "$DESKTOP_DIR" ]; then
    echo "install.sh: left $DESKTOP_DIR: it is not a link to $HERE/desktop" >&2
    item="$DESKTOP_DIR (it is not a link)"
    [ ! -L "$DESKTOP_DIR" ] || item="$DESKTOP_DIR (it links to $(readlink "$DESKTOP_DIR"))"
    left+=("$item")
  fi
  local purged=0
  if [ "$PURGE" = 1 ] && [ -d "$DATA_DIR" ]; then
    run rm -rf "$DATA_DIR"
    purged=1
  fi
  # say only what happened: nothing to remove, a dry run, or a removal
  if [ "${#removed[@]}" = 0 ]; then
    echo "No CAO Shelf install from this checkout was found in $HOME_DIR."
    [ "$purged" = 0 ] || echo "$( [ "$DRY_RUN" = 1 ] && echo "Dry run: would remove" || echo "Removed") settings and history in $DATA_DIR."
  elif [ "$DRY_RUN" = 1 ]; then
    echo "Dry run: nothing was changed. The commands above would remove CAO Shelf from Hermes."
  elif [ "${#left[@]}" = 0 ]; then
    echo "CAO Shelf is removed from Hermes. Run Reload desktop plugins in the Hermes app."
  else
    # a part belongs to another install: say what went and what stays
    for item in "${removed[@]}"; do echo "Removed $item."; done
    for item in "${left[@]}"; do echo "Left $item."; done
    echo "Run Reload desktop plugins in the Hermes app."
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
    CAO_URL="$(python3 -I - "$SHELF_CORE" "$CAO_URL" <<'PY'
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
  check_link "$PLUGIN_LINK" "$HERE"
  check_link "$DESKTOP_DIR" "$HERE/desktop"

  # The plugin link, the settings and enable come first: if one fails, the old page folder is in place.
  run mkdir -p "$HOME_DIR/plugins" "$HOME_DIR/desktop-plugins"
  run ln -sfn "$HERE" "$PLUGIN_LINK"

  if [ -n "$CAO_URL" ]; then
    run python3 -I - "$SHELF_CORE" "$DATA_DIR" "$CAO_URL" <<'PY'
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
    die 5 "hermes plugins enable $NAME failed. The plugin link is in place; $DESKTOP_DIR is not changed. Run this script again, or run hermes --profile default plugins enable $NAME and then this script."
  fi

  # The old page folder (an older install) is moved, never deleted: it may hold a page someone edited.
  local backup=""
  if [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ]; then
    if [ -z "$(ls -A "$DESKTOP_DIR")" ]; then
      run rmdir "$DESKTOP_DIR" || die 1 "could not remove the empty folder $DESKTOP_DIR. The plugin is linked and enabled; the page is not linked yet."
    else
      backup="$(backup_path)"
      run mv "$DESKTOP_DIR" "$backup" || die 1 "could not move $DESKTOP_DIR to $backup. The plugin is linked and enabled; the old page folder is in place."
    fi
  fi
  run ln -sfn "$HERE/desktop" "$DESKTOP_DIR" ||
    die 1 "could not link $DESKTOP_DIR. The plugin is linked and enabled.${backup:+ The old page folder is at $backup (move it back to $DESKTOP_DIR to use it).}"

  echo
  if [ "$DRY_RUN" = 1 ]; then
    echo "Dry run: nothing was changed. The commands above would install CAO Shelf in Hermes ($HOME_DIR)."
    [ -z "$backup" ] || echo "They would move the old page folder to $backup."
  else
    echo "CAO Shelf is installed in Hermes ($HOME_DIR)."
    [ -z "$backup" ] || echo "The old page folder is kept at $backup. Remove it when you no longer need it."
  fi
  cat <<EOF
Next: in the Hermes app, open the command palette (Cmd+K on macOS, Ctrl+K on Linux) and run
"Reload desktop plugins". Then open CAO Shelf in the sidebar.
The page with several machines also calls the plugin's RPC methods. The gateway registers them
only when it loads its plugins: if no Hermes gateway was running, run \`hermes gateway restart\`
once. If this updated an install that was already enabled, restart every Hermes process that loads
it: \`hermes gateway restart\`, and stop and start again any standalone \`hermes dashboard\` or
\`hermes serve\`.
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
