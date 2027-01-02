#!/usr/bin/env bash
# Run ONE command with RELEASE_DEPLOY_KEY available to git, and remove the key when it ends.
#
#   DEPLOY_KEY=... RUNNER_TEMP=... bash scripts/with_deploy_key.sh \
#     python3 scripts/push_repin.py --commit "$COMMIT" --base "$GITHUB_SHA" --remote "$REMOTE"
#
# Pushes that land go only through release_commit.py push and push_repin.py, which use
# --atomic and --force-with-lease at the base; a plain push would accept a reset main.
# The proof's push is a --dry-run.
#
# The key can push to `main` past review. release.yml, repin-agent-plugin.yml and
# release-key-proof.yml all use it through this script, in the one step that pushes, so the
# proof uses the key the way a release does (docs/RELEASING.md, "How a push with
# the key is made"). Tests: test/scripts/test_with_deploy_key.py.
#
# - The key is in a 0600 file for as long as the command runs. The trap is set before the file
#   exists and runs on success, on failure and on SIGINT, SIGTERM or SIGHUP. Nothing can
#   catch SIGKILL; the runner is discarded after the job.
# - The command gets the file through GIT_SSH_COMMAND and does not inherit DEPLOY_KEY.
# - Host keys come only from scripts/github_known_hosts, never from the network, and ssh
#   reads no config file, so nothing in ~/.ssh changes where or how it connects.
set -euo pipefail

if [ "$#" -eq 0 ]; then
  echo "usage: with_deploy_key.sh COMMAND [ARGUMENT...]" >&2
  exit 2
fi
if [ -z "${DEPLOY_KEY:-}" ]; then
  echo "::error::DEPLOY_KEY is empty: the release-deploy environment gave no RELEASE_DEPLOY_KEY"
  exit 1
fi
: "${RUNNER_TEMP:?RUNNER_TEMP is not set}"

known_hosts="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/github_known_hosts"

key_file=""
trap 'rm -f -- "$key_file"' EXIT
key_file="$(mktemp "$RUNNER_TEMP/deploy-key.XXXXXX")"
chmod 600 "$key_file"
# ssh refuses a key file that does not end in a newline, and a pasted secret may not.
printf '%s\n' "$DEPLOY_KEY" > "$key_file"
unset DEPLOY_KEY

export GIT_SSH_COMMAND="ssh -F /dev/null -i '$key_file' -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile='$known_hosts' -o GlobalKnownHostsFile=/dev/null"

# Not `exec`: that would replace this shell, and the trap would never run.
"$@"
