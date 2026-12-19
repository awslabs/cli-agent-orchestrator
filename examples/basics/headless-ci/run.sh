#!/usr/bin/env bash
#
# Headless CI runner for a single CAO agent.
#
# Spawns one agent in async mode, polls its terminal status and those of any
# workers it delegated to until they settle, prints the captured output, and
# exits with a code that CI can act on:
#
#   0 — agent reached idle/completed with no delegated worker still running,
#       on SETTLED_POLLS_REQUIRED consecutive polls
#   1 — agent or a delegated worker reached error/waiting_user_answer, or
#       cao session status failed three consecutive polls (server down,
#       auth refusal, or deleted session)
# 124 — timed out (CAO_CI_TIMEOUT seconds, default 600)
#
# Usage:
#   ./run.sh "Your prompt here"
#   CAO_CI_TIMEOUT=120 ./run.sh "Quick task"
#
# Requires: cao-server already running, ci_developer profile installed.

set -euo pipefail
export LC_ALL=C

PROMPT="${1:-Print the current date and exit.}"
SESSION_NAME="ci-$$"
PREFIXED="cao-${SESSION_NAME}"
TIMEOUT="${CAO_CI_TIMEOUT:-600}"
POLL_INTERVAL="${CAO_CI_POLL_INTERVAL:-5}"
# Tolerate a one-off status-poll failure (for example a restarting server), but
# do not poll a dead server or a deleted session until the timeout.
MAX_FAILED_POLLS=3
# A worker's status stays latched at idle/completed until it shows work on a
# new task, and a conductor can read idle while a worker's result is still
# being forwarded to it. One settled poll is not proof the work is done, so
# require this many settled polls in a row, one poll interval apart.
SETTLED_POLLS_REQUIRED=2

cleanup() {
    local code=$?
    cao shutdown --session "${PREFIXED}" >/dev/null 2>&1 || true
    exit "${code}"
}
trap cleanup EXIT INT TERM

echo "[ci] launching ci_developer in session ${PREFIXED} (timeout=${TIMEOUT}s)" >&2
cao launch --agents ci_developer \
    --headless --async --yolo \
    --session-name "${SESSION_NAME}" \
    --working-directory "${PWD}" \
    "${PROMPT}"

START=$(date +%s)
FAILED_POLLS=0
SETTLED_POLLS=0
while true; do
    if STATUS_JSON=$(cao session status "${PREFIXED}" --workers --json 2>/dev/null); then
        FAILED_POLLS=0
    else
        FAILED_POLLS=$((FAILED_POLLS + 1))
        STATUS_JSON=""
        if [ "${FAILED_POLLS}" -ge "${MAX_FAILED_POLLS}" ]; then
            echo "[ci] cao session status failed ${FAILED_POLLS} consecutive polls — failing" >&2
            cao session status "${PREFIXED}" --workers || true
            exit 1
        fi
    fi
    STATUS=$(echo "${STATUS_JSON}" | grep -oE '"status":[[:space:]]*"[a-zA-Z_]+"' | head -1 | sed -E 's/.*"([a-zA-Z_]+)"/\1/' || true)
    # The JSON puts the conductor first and then "workers". Collapse the
    # pretty-printed document to one line and drop everything through the
    # "workers" key so status-like text in an agent's own output cannot be
    # mistaken for a worker's state.
    STATUS_ONE_LINE="${STATUS_JSON//$'\n'/}"
    WORKER_STATUSES=$(printf '%s' "${STATUS_ONE_LINE}" | sed -n 's/.*"workers":[[:space:]]*\[//p' | grep -oE '"status":[[:space:]]*"[a-zA-Z_]+"' | sed -E 's/.*"([a-zA-Z_]+)"/\1/' || true)

    WORKER_BUSY=""
    WORKER_FAILED=""
    while IFS= read -r worker_status; do
        [ -n "${worker_status}" ] || continue
        case "${worker_status}" in
            error|waiting_user_answer) WORKER_FAILED="${worker_status}" ;;
            idle|completed) ;;
            *) WORKER_BUSY=1 ;;
        esac
    done <<< "${WORKER_STATUSES}"

    if [ -n "${WORKER_FAILED}" ]; then
        echo "[ci] delegated worker reached ${WORKER_FAILED} — failing" >&2
        cao session status "${PREFIXED}" --workers || true
        exit 1
    fi

    case "${STATUS}" in
        idle|completed)
            if [ -n "${WORKER_BUSY}" ]; then
                SETTLED_POLLS=0
                echo "[ci] conductor reached ${STATUS}; waiting for delegated worker(s)" >&2
            else
                SETTLED_POLLS=$((SETTLED_POLLS + 1))
                if [ "${SETTLED_POLLS}" -ge "${SETTLED_POLLS_REQUIRED}" ]; then
                    echo "[ci] agent reached ${STATUS}" >&2
                    cao session status "${PREFIXED}" --workers
                    exit 0
                fi
            fi
            ;;
        error)
            echo "[ci] agent reached error" >&2
            cao session status "${PREFIXED}" --workers
            exit 1
            ;;
        waiting_user_answer)
            echo "[ci] agent is waiting for input — fail fast (CI cannot answer)" >&2
            cao session status "${PREFIXED}" --workers
            exit 1
            ;;
        *) SETTLED_POLLS=0 ;;
    esac

    NOW=$(date +%s)
    ELAPSED=$((NOW - START))
    if [ "${ELAPSED}" -ge "${TIMEOUT}" ]; then
        echo "[ci] timeout after ${TIMEOUT}s (last status: ${STATUS:-unknown})" >&2
        cao session status "${PREFIXED}" --workers || true
        exit 124
    fi

    sleep "${POLL_INTERVAL}"
done
