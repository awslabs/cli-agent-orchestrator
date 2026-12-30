#!/usr/bin/env bash
# Install the CAO Shelf plugin into Hermes, or remove it.
#
#   ./install.sh [--cao-url URL] [--replace] [--dry-run]
#   ./install.sh --uninstall [--purge-data] [--dry-run]
#
# Install:
#   1. Find `hermes` on PATH.
#   2. Check the CAO address given with --cao-url.
#   3. Save that address in the plugin's settings, link this folder into <home>/plugins/cao-shelf
#      (the Python routes), and run `hermes plugins enable cao-shelf`.
#   4. Link desktop/ into <home>/desktop-plugins/cao-shelf (the page). Hermes reads the page through
#      a linked folder, not a linked plugin.js. The folder of an older install is moved, never
#      deleted, to <home>/cao-shelf-desktop-backup-<time>: outside desktop-plugins, where Hermes
#      would load it as a second page. If an earlier step fails, the old folder stays in place.
#
# One rule for every link it meets (the plugin link, the desktop link and an older per-file
# plugin.js link): a link into another checkout's CAO Shelf plugin folder (one that holds
# dashboard/plugin_api.py) belongs to that install. Install stops and names both paths; --replace
# points it here (that install then stops working), and --purge-data refuses. Any other link that
# is not ours is stale: its target is gone (a moved checkout) or is not a CAO Shelf plugin (the old
# examples/ path). Install replaces it and uninstall removes it, each with a note.
#
# <home> is $HERMES_HOME (with ~ and $VARS expanded, as Hermes does), or ~/.hermes (with
# $HERMES_DATA_DIR_SUFFIX added, as Hermes adds it: ~/.hermes-dev for "-dev"). It must be
# the root home Hermes uses: not a profile under profiles/, and not a folder inside ~/.hermes.
# Remote control (a relay profile) is not in this version.
#
# One install.sh at a time per Hermes home: a second one refuses while the first runs (a lock on the
# home folder, which the OS drops when the first ends, also when it is killed).
#
# --cao-url and --purge-data hold the plugin's own lock (<home>/plugin-data/cao-shelf/owner.lock)
# while they write or empty that folder, so no Hermes process can start running this CAO Shelf in
# between. While a Hermes process runs it (it holds the lock), both refuse: quit Hermes first
# (`hermes --profile default gateway stop`, and any standalone dashboard or serve), or set the
# address in Settings. --purge-data removes everything in the folder but owner.lock, which stays
# (empty) so that every Hermes process locks that same file. Hermes reads an exported
# CAO_SHELF_CAO_URL before config.json. Both refuse while CAO_SHELF_DATA_DIR is set: the plugin then
# keeps its settings in that folder, not in plugin-data/cao-shelf. --purge-data also refuses while
# a link belongs to another checkout, and when plugin-data/cao-shelf is itself a link.
#
# The page with several machines calls the plugin's RPC methods, which the gateway registers only
# when it loads its plugins: run `hermes --profile default gateway restart` if no gateway was
# running, and after an update restart every Hermes process that loads the plugin.
#
# Exit codes: 0 done; 1 a file step failed (mkdir, ln, mv, rm or the settings write); 2 usage, and
# nothing was changed (hermes or python3 missing, shelf-core missing, bad CAO address, a home or path
# that is not ours, another checkout's link, a held or untestable owner.lock, a linked data
# folder, CAO_SHELF_DATA_DIR set, another install.sh running); 5 a hermes command failed.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SHELF_CORE="$(cd "$HERE/.." && pwd -P)/shelf-core"
NAME=cao-shelf

DRY_RUN=0
UNINSTALL=0
PURGE=0
REPLACE=0
ENV_CAO_URL="${CAO_SHELF_CAO_URL:-}"
CAO_URL=""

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

# Outside Kiro Crew the plugin keeps its settings and history in $CAO_SHELF_DATA_DIR when it is set
# (dashboard/plugin_api.py _data_dir). This installer writes and empties only the default folder.
if [ -n "${CAO_SHELF_DATA_DIR:-}" ] && [ -z "${KIROCREW_SPAWNED+set}" ]; then
  [ -z "$CAO_URL" ] ||
    die 2 "--cao-url refused: CAO_SHELF_DATA_DIR is set ($CAO_SHELF_DATA_DIR), so a Hermes process started with it reads its settings there, not in $DATA_DIR. Unset it and run this again, or set the address in Settings on the page. Nothing was changed."
  [ "$PURGE" = 0 ] ||
    die 2 "--purge-data refused: CAO_SHELF_DATA_DIR is set ($CAO_SHELF_DATA_DIR), so a Hermes process started with it keeps its settings and history there, not in $DATA_DIR. This installer empties only $DATA_DIR: unset the variable and run this again. Nothing was changed."
fi

run() { # print the command; run it unless --dry-run
  printf '+'
  printf ' %q' "$@"
  printf '\n'
  [ "$DRY_RUN" = 1 ] || "$@"
}

# One installer at a time in a Hermes home: two would each check the links, then each change them
# (one checkout's plugin link beside another's page). The lock is a flock on the home folder,
# opened on fd 9 of this shell: the python3 that takes it exits, and the lock stays with the open
# folder until this shell ends. The OS drops it then, also on kill -9; no lock file is left. The
# commands this shell runs inherit fd 9, so a hermes enable or disable that outlives a killed
# installer keeps the lock until it ends. Hermes starts its detached children with close_fds, so
# none of them keeps it.
installer_lock() {
  local code=0 why
  [ "$DRY_RUN" = 0 ] || return 0
  if [ ! -d "$HOME_DIR" ]; then
    mkdir -p "$HOME_DIR" || die 1 "could not create $HOME_DIR. Nothing else was changed."
  fi
  exec 9<"$HOME_DIR" || die 2 "cannot open $HOME_DIR to lock it against a second install.sh. Nothing was changed."
  why="$(python3 -I -c '
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(3)
except OSError as exc:
    print(exc)
    sys.exit(4)
')" || code=$?
  case "$code" in
    0) ;;
    3) die 2 "another install.sh is installing or removing CAO Shelf in $HOME_DIR. Wait until it ends, then run this again. Nothing was changed." ;;
    *) die 2 "cannot lock $HOME_DIR against a second install.sh (${why:-python3 failed}). Nothing was changed." ;;
  esac
}

hermes_cmd() { # a hermes command on the root profile; exit 5 when it fails
  # --profile default: with HERMES_HOME on the root, Hermes still follows a saved active_profile.
  if ! run hermes --profile default "$@" </dev/null; then
    die 5 "hermes $* failed"
  fi
}

# Where a path resolves to after all links (it need not exist).
real_path() {
  python3 -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

# One rule for every link: "ours" resolves to OURS; "other" points to something that exists in
# another CAO Shelf plugin folder (one with dashboard/plugin_api.py), so that install still works;
# "gone" and "foreign" are stale: the target is gone (a moved checkout), or it is not in a CAO Shelf
# plugin folder (the old examples/ path). UP is how far the plugin folder is above the target:
# 0 for the plugin link, 1 for the desktop link, 2 for an older per-file plugin.js link.
link_kind() { # link_kind LINK OURS UP
  local dir i=0
  dir="$(real_path "$1")"
  if [ "$dir" = "$2" ]; then
    echo ours
  elif [ ! -e "$1" ]; then
    echo gone
  else
    while [ "$i" -lt "$3" ]; do
      dir="$(dirname "$dir")"
      i=$((i + 1))
    done
    if [ -f "$dir/dashboard/plugin_api.py" ]; then echo other; else echo foreign; fi
  fi
}

stale_why() { # stale_why KIND
  if [ "$1" = gone ]; then echo "which is gone"; else echo "which is not a CAO Shelf plugin folder"; fi
}

# Install: another checkout's link stops it unless --replace; a stale link is replaced.
check_link() { # check_link LINK OURS UP
  local kind target
  [ -L "$1" ] || return 0
  kind="$(link_kind "$1" "$2" "$3")"
  target="$(readlink "$1")"
  case "$kind" in
    ours) ;;
    other)
      [ "$REPLACE" = 1 ] ||
        die 2 "$1 links to $target, not to this checkout ($2). That install would stop working. Run its install.sh --uninstall first, or run this again with --replace. Nothing was changed."
      echo "install.sh: $1 linked to $target (another install): --replace takes it over." >&2
      ;;
    *) echo "install.sh: $1 linked to $target, $(stale_why "$kind"): this install replaces it." >&2 ;;
  esac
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

# The plugin's own lock on <data>/owner.lock: the same non-blocking flock its runtime takes before
# it reads or writes the folder (the OS drops it when that process exits; a link there is not
# followed). MODE probe: only test it (the file is not created). MODE config URL: hold it while the
# CAO address is saved. MODE purge: hold it while everything else in the folder is removed. Exit 0
# done; 3 a live process holds it (its record on stdout); 4 cannot tell (the error on stdout);
# 5 the step failed (the error on stdout); 6 (config) the config.json there does not load, so the
# save would replace it with the defaults (the reason on stdout).
owner_lock() { # owner_lock MODE [URL]
  python3 -I - "$1" "$DATA_DIR" "$SHELF_CORE" "${2:-}" <<'PY'
import errno, fcntl, json, os, shutil, sys, time
mode, data, core, url = sys.argv[1:5]
lock = os.path.join(data, "owner.lock")


def error(exc):
    return f"{errno.errorcode.get(exc.errno or 0, 'error')}: {exc.strerror}"


nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
try:
    if mode == "config":
        os.makedirs(data, mode=0o700, exist_ok=True)
except OSError as exc:
    print(error(exc))
    sys.exit(5)
try:
    if mode == "probe":
        fd = os.open(lock, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0))
    else:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
except FileNotFoundError:
    sys.exit(0)
except OSError as exc:
    print(error(exc))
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
    print(error(exc))
    sys.exit(4)
# held from here until this process exits
try:
    if mode == "config":
        from pathlib import Path

        sys.path.insert(0, core)
        from cao_shelf.cao import validate_cao_url
        from cao_shelf.config import DEFAULTS, SPEC, ConfigStore
        from cao_shelf.errors import ShelfError
        from cao_shelf.validation import validate_object

        path = Path(data) / "config.json"
        # ConfigStore loads a file it cannot read or check as the defaults, and the save would then
        # write them over it: the same checks as its load, and the file is left as it is
        if os.path.lexists(path):
            try:
                stored = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(stored, dict):
                    raise ValueError("it is not a JSON object")
                checked = validate_object({k: v for k, v in stored.items() if k in SPEC}, SPEC, "config file")
                validate_cao_url(checked.get("cao_url", DEFAULTS["cao_url"]))
                merged = {**DEFAULTS, **checked}
                if merged["warm_hours"] >= merged["stale_hours"]:
                    raise ValueError("warm_hours is not below stale_hours")
            except OSError as exc:
                print(error(exc))
                sys.exit(6)
            except ShelfError as exc:
                print(exc.message)
                sys.exit(6)
            except ValueError as exc:
                print(exc)
                sys.exit(6)
        ConfigStore(path).update({"cao_url": url})
    elif mode == "purge":
        # owner.lock stays: a process that opened it before this lock locks this same file after
        # it, as every later one does. Removed, it would let one lock the old file and one a new.
        for entry in os.scandir(data):
            if entry.name == "owner.lock":
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        os.ftruncate(fd, 0)  # the record of the last owner
except OSError as exc:
    print(error(exc))
    sys.exit(5)
PY
}

QUIT_HERMES="Quit Hermes first: hermes --profile default gateway stop, and stop any standalone hermes dashboard or hermes serve."

# Whether a stale per-file plugin.js link names a CAO Shelf page path (a moved checkout's, or the
# old examples/ path): only such a link is an older install's. Install and uninstall both use it.
legacy_page_path() { # legacy_page_path LINK
  case "$(readlink "$1")" in
    */cao-shelf/hermes/desktop/plugin.js) return 0 ;;
    *) return 1 ;;
  esac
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
    # the older per-file install linked a checkout's desktop/plugin.js. By where it resolves: this
    # checkout (also through another path to it), or another checkout's CAO Shelf plugin folder,
    # which check_link then names (--replace). A stale link (gone, or not into a CAO Shelf plugin
    # folder) is ours only by its path: a moved checkout or the old examples/ path.
    case "$(link_kind "$DESKTOP_DIR/plugin.js" "$HERE/desktop/plugin.js" 2)" in
      ours | other) ;;
      *) legacy_page_path "$DESKTOP_DIR/plugin.js" || return 1 ;;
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

# What a path in the Hermes home is: ours, other, gone, foreign (see link_kind), "legacy-KIND" for an
# older per-file install (a folder whose plugin.js is a link of that KIND; "legacy-user" when a
# stale one names a page that is not CAO Shelf's), "real" for anything else that is there, or "none".
path_kind() { # path_kind PATH OURS UP
  local kind
  if [ -L "$1" ]; then
    link_kind "$1" "$2" "$3"
  elif [ "$3" = 1 ] && [ -d "$1" ] && [ -L "$1/plugin.js" ]; then
    kind="$(link_kind "$1/plugin.js" "$2/plugin.js" 2)"
    case "$kind" in
      gone | foreign) legacy_page_path "$1/plugin.js" || kind=user ;;
    esac
    echo "legacy-$kind"
  elif [ -e "$1" ]; then
    echo real
  else
    echo none
  fi
}

# Whether the data folder holds anything but owner.lock: an earlier purge left only that file.
data_holds_more() {
  local f
  for f in "$DATA_DIR"/* "$DATA_DIR"/.[!.]* "$DATA_DIR"/..?*; do
    [ -e "$f" ] || [ -L "$f" ] || continue # a pattern that matched nothing
    [ "$(basename "$f")" = owner.lock ] || return 0
  done
  return 1
}

# What the uninstall did about plugins.enabled, for its messages.
disable_note() {
  if [ "$disabled" = 1 ]; then
    echo "The plugin is disabled"
  else
    echo "The plugin is not disabled (plugins.enabled may still name it)"
  fi
}

uninstall() {
  local have_hermes=1 disabled=0 removed=() left=() item lock code pkind dkind
  # no Hermes home: nothing of this install can be there, and nothing is changed
  if [ ! -d "$HOME_DIR" ]; then
    echo "No CAO Shelf install was found: $HOME_DIR does not exist. Nothing to remove."
    exit 0
  fi
  installer_lock
  pkind="$(path_kind "$PLUGIN_LINK" "$HERE" 0)"
  dkind="$(path_kind "$DESKTOP_DIR" "$HERE/desktop" 1)"
  if [ "$PURGE" = 1 ]; then
    # the settings and history belong to the install that is linked: another checkout's stay
    case "$pkind" in
      other | real) die 2 "--purge-data refused: $PLUGIN_LINK is not a link to $HERE, so $DATA_DIR belongs to that install. Nothing was changed." ;;
    esac
    case "$dkind" in
      other) die 2 "--purge-data refused: $DESKTOP_DIR links to $(readlink "$DESKTOP_DIR"), not to $HERE/desktop, so $DATA_DIR belongs to that install. Nothing was changed." ;;
      legacy-other) die 2 "--purge-data refused: $DESKTOP_DIR/plugin.js links to $(readlink "$DESKTOP_DIR/plugin.js"), another checkout's page, so $DATA_DIR belongs to that install. Nothing was changed." ;;
    esac
    # rm -rf on a link removes only the link: the settings and history would stay at its target
    if [ -L "$DATA_DIR" ]; then
      die 2 "--purge-data refused: $DATA_DIR is a link to $(readlink "$DATA_DIR"). $QUIT_HERMES Then remove the settings and history there by hand, and the link with rm $DATA_DIR. Nothing was changed."
    fi
    # a process that runs the plugin keeps writing the folder
    if [ -d "$DATA_DIR" ]; then
      code=0
      lock="$(owner_lock probe)" || code=$?
      case "$code" in
        0) ;;
        3) die 2 "--purge-data refused: a Hermes process holds $DATA_DIR/owner.lock$lock, so it still runs this CAO Shelf and writes that folder. $QUIT_HERMES Then run this again. Nothing was changed." ;;
        *) die 2 "--purge-data refused: cannot tell whether a Hermes process holds $DATA_DIR/owner.lock (${lock:-python3 failed}). Quit Hermes, then remove the folder by hand: rm -r $DATA_DIR. Nothing was changed." ;;
      esac
    fi
  fi
  # without Hermes there is nothing to disable, but the links and the data can still go
  if ! command -v hermes >/dev/null 2>&1; then
    have_hermes=0
    echo "install.sh: hermes is not on PATH, so the plugin is not disabled. The links are still removed." >&2
  fi
  case "$pkind" in
    ours)
      if [ "$have_hermes" = 1 ]; then
        hermes_cmd plugins disable "$NAME"
        disabled=1
      fi
      run rm "$PLUGIN_LINK" || die 1 "could not remove $PLUGIN_LINK. $(disable_note); the links are still in place."
      removed+=("$PLUGIN_LINK")
      ;;
    gone | foreign)
      echo "install.sh: $PLUGIN_LINK linked to $(readlink "$PLUGIN_LINK"), $(stale_why "$pkind"): it is removed." >&2
      # Hermes finds no plugin behind a stale link, so its disable can fail: that is not fatal
      if [ "$have_hermes" = 1 ]; then
        if run hermes --profile default plugins disable "$NAME" </dev/null; then
          disabled=1
        else
          echo "install.sh: hermes could not disable $NAME behind the stale link; plugins.enabled may still name it, and it loads nothing." >&2
        fi
      fi
      run rm "$PLUGIN_LINK" || die 1 "could not remove $PLUGIN_LINK. $(disable_note); the links are still in place."
      removed+=("$PLUGIN_LINK")
      ;;
    other | real)
      echo "install.sh: left $PLUGIN_LINK: it is not a link to $HERE" >&2
      item="$PLUGIN_LINK (it is not a link)"
      [ ! -L "$PLUGIN_LINK" ] || item="$PLUGIN_LINK (it links to $(readlink "$PLUGIN_LINK"))"
      left+=("$item: not disabled, so the plugin is still enabled for that install")
      ;;
  esac
  case "$dkind" in
    ours | gone | foreign)
      [ "$dkind" = ours ] ||
        echo "install.sh: $DESKTOP_DIR linked to $(readlink "$DESKTOP_DIR"), $(stale_why "$dkind"): it is removed." >&2
      run rm "$DESKTOP_DIR" || die 1 "could not remove $DESKTOP_DIR.$( [ "${#removed[@]}" = 0 ] || echo " $PLUGIN_LINK is removed.")"
      removed+=("$DESKTOP_DIR")
      ;;
    legacy-ours | legacy-gone | legacy-foreign)
      # the older per-file install: remove the link, and the folder when nothing else is in it
      run rm "$DESKTOP_DIR/plugin.js" || die 1 "could not remove $DESKTOP_DIR/plugin.js.$( [ "${#removed[@]}" = 0 ] || echo " $PLUGIN_LINK is removed.")"
      [ "$DRY_RUN" = 1 ] || rmdir "$DESKTOP_DIR" 2>/dev/null || true
      removed+=("$DESKTOP_DIR/plugin.js")
      ;;
    legacy-user)
      # install leaves it too ("holds other files"): a page of the user's own
      echo "install.sh: left $DESKTOP_DIR: its plugin.js links to $(readlink "$DESKTOP_DIR/plugin.js"), a page that is not CAO Shelf's" >&2
      left+=("$DESKTOP_DIR (its plugin.js links to another page)")
      ;;
    none) ;;
    *)
      echo "install.sh: left $DESKTOP_DIR: it is not a link to $HERE/desktop" >&2
      item="$DESKTOP_DIR (it is not a link)"
      [ ! -L "$DESKTOP_DIR" ] || item="$DESKTOP_DIR (it links to $(readlink "$DESKTOP_DIR"))"
      left+=("$item")
      ;;
  esac
  local purged=0
  if [ "$PURGE" = 1 ] && [ -d "$DATA_DIR" ]; then
    if [ "$DRY_RUN" = 1 ]; then
      echo "+ remove everything in $DATA_DIR but owner.lock (holding that lock)"
    else
      code=0
      lock="$(owner_lock purge)" || code=$?
      local done_so_far
      done_so_far="$(disable_note); its links are removed"
      [ "${#removed[@]}" -gt 0 ] || done_so_far="No link of this checkout was there"
      case "$code" in
        0) ;;
        3) die 1 "a Hermes process took owner.lock$lock after the first check, so $DATA_DIR stays. $done_so_far. $QUIT_HERMES Then run --uninstall --purge-data again." ;;
        4) die 1 "cannot tell whether a Hermes process holds $DATA_DIR/owner.lock ($lock), so the folder stays. $done_so_far." ;;
        *) die 1 "could not remove $DATA_DIR (${lock:-python3 failed}); part of it may be gone. $done_so_far." ;;
      esac
    fi
    purged=1
  fi
  # say only what happened: nothing to remove, a dry run, or a removal
  if [ "${#removed[@]}" = 0 ]; then
    echo "No CAO Shelf install from this checkout was found in $HOME_DIR."
    [ "$purged" = 0 ] || echo "$( [ "$DRY_RUN" = 1 ] && echo "Dry run: would remove" || echo "Removed") settings and history in $DATA_DIR (its owner.lock stays)."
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
  if [ "$PURGE" = 0 ] && data_holds_more; then
    echo "Settings and history stay in $DATA_DIR (remove them with --uninstall --purge-data)."
  fi
}

# The CAO address as the backend checks and saves it (http, loopback only), on stdout; exit 1 when it
# is refused (the reason on stderr), 3 when python3 cannot import shelf-core.
normal_cao_url() { # normal_cao_url URL
  python3 -I - "$SHELF_CORE" "$1" <<'PY'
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
}

install() {
  [ -f "$SHELF_CORE/cao_shelf/__init__.py" ] || die 2 "shelf-core not found at $SHELF_CORE. Run this script from the repository checkout."
  [ -f "$HERE/desktop/plugin.js" ] || die 2 "the page is not built: $HERE/desktop/plugin.js is missing."
  check_tools

  if [ -n "$CAO_URL" ]; then
    # the normalised address is saved
    CAO_URL="$(normal_cao_url "$CAO_URL")" || {
      code=$?
      [ "$code" != 3 ] || die 2 "python3 cannot import shelf-core from $SHELF_CORE. Check the python3 on PATH and the checkout."
      die 2 "the CAO address is refused: it must be http on 127.0.0.1, localhost or ::1."
    }
  fi

  installer_lock
  if [ -e "$PLUGIN_LINK" ] && [ ! -L "$PLUGIN_LINK" ]; then
    die 2 "$PLUGIN_LINK exists and is not a link. Move it away, then run this again."
  fi
  if [ -e "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ ! -d "$DESKTOP_DIR" ]; then
    die 2 "$DESKTOP_DIR exists and is not a folder or a link. Move it away, then run this again."
  fi
  if [ -e "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && ! desktop_is_replaceable; then
    die 2 "$DESKTOP_DIR holds other files. Move it away, then run this again."
  fi
  check_link "$PLUGIN_LINK" "$HERE" 0
  check_link "$DESKTOP_DIR" "$HERE/desktop" 1
  if [ -d "$DESKTOP_DIR" ] && [ ! -L "$DESKTOP_DIR" ] && [ -L "$DESKTOP_DIR/plugin.js" ]; then
    check_link "$DESKTOP_DIR/plugin.js" "$HERE/desktop/plugin.js" 2
  fi

  # The settings come first, under the plugin's lock: refused while Hermes runs this CAO Shelf.
  local saved="" code lock env_url
  if [ -n "$CAO_URL" ]; then
    code=0
    if [ "$DRY_RUN" = 1 ]; then
      [ ! -d "$DATA_DIR" ] || lock="$(owner_lock probe)" || code=$?
    else
      lock="$(owner_lock config "$CAO_URL")" || code=$?
    fi
    case "$code" in
      0) ;;
      3) die 2 "--cao-url refused: a Hermes process holds $DATA_DIR/owner.lock$lock, so it runs this CAO Shelf and would keep its own settings. $QUIT_HERMES Then run this again, or set the address in Settings on the page. Nothing was changed." ;;
      4) die 2 "--cao-url refused: cannot tell whether a Hermes process holds $DATA_DIR/owner.lock ($lock). Set the address in Settings on the page instead. Nothing was changed." ;;
      6) die 2 "--cao-url refused: $DATA_DIR/config.json could not be read: $lock. Saving the address would replace your settings with the defaults. Nothing was changed: fix or remove that file, then run this again." ;;
      *) die 1 "could not save the CAO address in $DATA_DIR/config.json (${lock:-python3 failed}). Nothing else was changed." ;;
    esac
    echo "+ save cao_url=$CAO_URL in $DATA_DIR/config.json (holding its owner.lock)"
    saved=" The CAO address is saved in $DATA_DIR/config.json."
    # compared as the backend reads it; Hermes ignores a value the check refuses
    env_url=""
    [ -z "$ENV_CAO_URL" ] || env_url="$(normal_cao_url "$ENV_CAO_URL" 2>/dev/null)" || env_url=""
    if [ -n "$env_url" ] && [ "$env_url" != "$CAO_URL" ]; then
      echo "install.sh: CAO_SHELF_CAO_URL is set here ($ENV_CAO_URL). Hermes reads that variable before config.json: a Hermes process started with it uses $ENV_CAO_URL, not $CAO_URL. Unset it, or set it to $CAO_URL, where Hermes starts." >&2
    fi
  fi

  # The plugin link and enable come next: if one fails, the old page folder is in place.
  run mkdir -p "$HOME_DIR/plugins" "$HOME_DIR/desktop-plugins" ||
    die 1 "could not create $HOME_DIR/plugins and $HOME_DIR/desktop-plugins. Nothing else was changed.$saved"
  run ln -sfn "$HERE" "$PLUGIN_LINK" || die 1 "could not link $PLUGIN_LINK. Nothing else was changed.$saved"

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
  # A running Hermes reconcile can make the folder again between the move and the link (it copies
  # the page of the enabled plugin); ln then makes a desktop link inside that folder.
  if [ "$DRY_RUN" = 0 ] && { [ ! -L "$DESKTOP_DIR" ] || [ "$(real_path "$DESKTOP_DIR")" != "$HERE/desktop" ]; }; then
    if [ ! -L "$DESKTOP_DIR" ] && [ -L "$DESKTOP_DIR/desktop" ] && [ "$(readlink "$DESKTOP_DIR/desktop")" = "$HERE/desktop" ]; then
      rm "$DESKTOP_DIR/desktop" || true # the link this run made inside it
    fi
    die 1 "$DESKTOP_DIR is not the page link: a running Hermes made that folder again after the old one was moved, so the page is not linked. The plugin is linked and enabled.${backup:+ The old page folder is at $backup.} $QUIT_HERMES Quit the Hermes desktop app too, then run this again."
  fi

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
only when it loads its plugins: if no Hermes gateway was running, run
\`hermes --profile default gateway restart\` once. If this updated an install that was already
enabled, restart every Hermes process that loads it: \`hermes --profile default gateway restart\`,
and stop and start again any standalone \`hermes dashboard\` or \`hermes serve\`.
EOF
  if [ -n "$CAO_URL" ]; then
    echo "CAO address: $CAO_URL"
    echo "If Hermes ran a CAO Shelf from before its owner.lock, restart it: that plugin keeps its old settings in memory."
  fi
}

if [ "$UNINSTALL" = 1 ]; then
  uninstall
else
  install
fi
