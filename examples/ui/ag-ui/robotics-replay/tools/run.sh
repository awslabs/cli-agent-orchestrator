#!/usr/bin/env bash
# Record the robotics replay trace against a private cao-server. Never touches port 9889,
# a running fleet or any real seat. Usage: run.sh <out-dir> [port]
#
# Needs: tmux, uv, perl (for the 420 s alarm below), and a checkout synced with
# `uv sync --extra agui` (the recorder refuses a CAO that is not imported from this checkout).
# The cleanup also uses python3 and ps to verify a pid before it signals it; without them it
# says so and signals nothing. Pulls mujoco and pyyaml for the run only (`uv run --with`), at
# the versions examples/showcases/robotics/hierarchical-factory/pyproject.toml pins (the test checks
# that the two agree).
# Use a throwaway HOME if you do not want uv or mise to look at yours.
#
# The cleanup trap runs when the recorder (the foreground child) exits. A SIGTERM sent to
# run.sh alone therefore waits for `uv run` to finish, at most until the 420 s alarm below;
# to stop a run now, signal the recorder's python process, and the trap then cleans up.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="${ROBOTICS_REPLAY_CHECKOUT:-$(cd "$HERE/../../../../.." && pwd)}"
OUT="${1:?out dir}"; PORT="${2:-19931}"
TX="$(mktemp -d /tmp/robotics-replay.XXXX)"
cleanup() {
  local rc=$?
  # The recorder's server keeps its tmux socket at
  # $TMPDIR/cao-dojo-trace.*/tmux/tmux-$UID/default and removes that directory itself after
  # a successful run. After a failed or killed run it is left behind: stop only that private
  # tmux server, by its socket, while the socket still exists, and the private cao-server,
  # by the pid in its own lock file after the checks below, then remove the scratch dir.
  # A recorder killed by a signal (exit above 128: SIGKILL, SIGTERM, the alarm) never ran its
  # own cleanup, and may have left a cao-server that is still starting and has not yet
  # written its lock. Only then give each server directory time to get one, so that server
  # is found and stopped rather than left running (and recreating files under $TX). The wait
  # is up to 60 s: on a loaded machine cao-server can take tens of seconds to import and
  # lock. A recorder that exited by itself has already stopped its server, so no lock can
  # appear and there is nothing to wait for. Exit 130 (Ctrl-C, SIGINT) is also such a case:
  # Python raises KeyboardInterrupt, the recorder's finally stops its server, even one that is
  # still starting, and that server never writes a lock.
  if [ "$rc" -gt 128 ] && [ "$rc" -ne 130 ]; then
    for home in "$TX"/cao-dojo-trace.*/cao; do
      [ -d "$home" ] || continue
      [ -f "$home/server.lock" ] && continue
      echo "run.sh: the recorder ended by a signal (exit $rc); waiting up to 60 s for the private cao-server behind ${home#"$TX"/} to write its lock" >&2
      for _ in $(seq 1 120); do [ -f "$home/server.lock" ] && break; sleep 0.5; done
    done
  fi
  for lock in "$TX"/cao-dojo-trace.*/cao/server.lock; do
    [ -f "$lock" ] || continue
    # Prints a pid only when all three hold: the lock names an integer pid above 1 (so never
    # 0, which would signal this script's own process group); the lock is still HELD (the
    # server keeps an exclusive flock on it for its lifetime and never unlinks the file, so a
    # lock we can take means the server is gone and the pid may belong to something else);
    # and that pid's command line is a cao-server.
    # The helper prints "kill <pid>", "skip <reason>" or "unverified <reason>".
    verdict="unverified python3 is not on PATH"
    if command -v python3 >/dev/null 2>&1; then
      verdict="$(python3 - "$lock" <<'PY' 2>&1 || true
import fcntl, json, subprocess, sys
path = sys.argv[1]
try:
    pid = json.load(open(path)).get("pid")
except (OSError, ValueError) as e:
    sys.exit(print(f"unverified the lock file is unreadable ({e})"))
if type(pid) is not int or pid <= 1:
    sys.exit(print(f"skip the lock names no usable pid ({pid!r})"))
try:
    with open(path) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass  # held: the server is alive
        else:
            sys.exit(print("skip the lock is not held, so the server is gone"))
except OSError as e:
    sys.exit(print(f"unverified could not check the lock ({e})"))
try:
    cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
except OSError as e:
    sys.exit(print(f"unverified ps cannot run ({e})"))
if "cao-server" not in cmd.stdout:
    sys.exit(print(f"skip pid {pid} is not a cao-server"))
print(f"kill {pid}")
PY
)"
    fi
    where="${lock#"$TX"/}"
    case "$verdict" in
      "kill "*)
        pid="${verdict#kill }"
        if kill "$pid" 2>/dev/null; then
          echo "run.sh: stopped the private cao-server (pid $pid)" >&2
        else
          echo "run.sh: could not signal the private cao-server (pid $pid) behind $where; stop it yourself" >&2
        fi ;;
      "skip "*)
        echo "run.sh: no live private cao-server behind $where (${verdict#skip }); nothing signalled" >&2 ;;
      *)
        echo "run.sh: could not verify the cao-server behind $where (${verdict#unverified }); nothing signalled" >&2 ;;
    esac
  done
  for s in "$TX"/cao-dojo-trace.*/tmux/tmux-*/default; do
    if [ -S "$s" ]; then
      if env -u TMUX -u TMUX_PANE tmux -S "$s" kill-server 2>/dev/null; then
        # The server removes its socket as it exits; wait for that (up to 5 s) so the rm
        # below does not race it.
        for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$s" ] || break; sleep 0.5; done
      fi
      if [ -S "$s" ]; then
        echo "run.sh: could not confirm the private tmux server at ${s#"$TX"/} stopped; it may still be running" >&2
      else
        echo "run.sh: stopped the private tmux server at ${s#"$TX"/}" >&2
      fi
    fi
  done
  # The recorder prints "kept <dir> for inspection" on a failed run, but that dir is under
  # $TX, which is removed below. Keep the part worth inspecting: copy each server log to
  # $OUT before the removal, and say where it went.
  if [ "$rc" -ne 0 ]; then
    for log in "$TX"/cao-dojo-trace.*/server.log; do
      [ -f "$log" ] || continue
      d="${log%/server.log}"; dest="$OUT/${d##*/}.server.log"
      if mkdir -p "$OUT" && cp "$log" "$dest"; then
        echo "run.sh: exit $rc; the scratch dir ${d#"$TX"/} is removed, its server log is kept at $dest" >&2
      else
        echo "run.sh: exit $rc; could not copy ${log#"$TX"/} to $OUT before removing it" >&2
      fi
    done
  fi
  rm -rf "$TX" 2>/dev/null || { sleep 1; rm -rf "$TX"; } || true
}
trap cleanup EXIT INT TERM
mkdir -p "$OUT"
env -u TMUX -u TMUX_PANE -u CAO_TERMINAL_ID -u CAO_HOME_DIR \
  TMPDIR="$TX" ROBOTICS_REPLAY_CHECKOUT="$REPO" PATH="$REPO/.venv/bin:$PATH" \
  perl -e 'alarm 420; exec @ARGV' \
  uv run --project "$REPO" --extra agui --with mujoco==4.1.0 --with pyyaml==6.0.4 \
  python "$HERE/record_robotics_trace.py" --port "$PORT" \
    --out "$OUT/robotics-mock-trace.ndjson" --cmdlog "$OUT/factory-command-log.json" \
    --raw-out "$TX/raw.ndjson"
