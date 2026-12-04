# Remote CLI reference

`cao remote` stores local registrations for experimental Remote CAO boxes and
checks laptop and remote prerequisites. It never creates cloud resources or
changes a registered box during a check. The SSH stage uses the user's SSH
configuration, which can open SSM sessions (up to three during a full check).
`check` always uses the SSH host `cao-<box>`; with the guide's `Host cao-box`
configuration, register the box as `box`.

```bash
cao remote add box \
  --instance-id i-0123456789abcdef \
  --region us-east-1 \
  --profile work
cao remote list
cao remote check box
cao remote check box --json
cao remote remove box
```

`add` records the instance, AWS region and profile in CAO's configuration
directory with owner-only permissions. `--mode herdr` is the default; use
`--mode tmux` for a tmux-backed box.
Profile names may contain letters, digits, `_`, `.`, `@`, `+`, `:`, `/`, and `-`
(up to 256 characters); a leading `-`, `:` or `/`, and `..` are not accepted.
`--user` sets the box's Linux user (default `cao-herdr` or `cao-tmux` for the
selected mode). `connect` logs in as this user and installs the SSH key in
that user's `authorized_keys`; it must match `BOX_USER` on the box.

`check` returns zero when every applicable check succeeds, one when something
needs fixing, and two for invalid input or an unavailable/corrupt registration.
It checks only: installed command versions; the selected AWS profile and
identity; EC2 and SSM status; local SSH key/config presence; and, after those
prerequisites pass, SSH connectivity and the box's version/health endpoint.
Its AWS and SSH calls are read-only. It does not run `aws sso login`,
`ssh-keygen`, or any remote setup command directly.

## Connect (experimental)

A marker is a `# >>> cao remote:` / `# <<< cao remote:` pair delimiting CAO's
entries in `~/.ssh/config`. A pin is the box's trusted host key in
`~/.ssh/cao_known_hosts`. Fail closed means malformed markers stop setup rather
than risking edits to unrelated SSH entries.

`cao remote connect <box>` first prints the same checks as `check`, then asks
before it runs AWS SSO login, creates a missing SSH key, writes CAO-owned SSH
config blocks, or pins a host key obtained through SSM. The shared dashboard host
inherits the same pinned key, CAO known-hosts file and `ForwardAgent no` setting;
managed blocks precede the user's `Host` and `Match` entries. Malformed markers
fail closed without modifying the config. `--yes` accepts those
prompts; `--no-attach` stops after setup and prints the attach and dashboard
commands. A changed pinned host key stops safely; verify it and use `--rekey`
to replace it. `connect` never changes text outside its marked SSH blocks and
does not alter the user's normal `known_hosts`. If an existing box rejects the
key, it prints the exact `box-settings.env` line needed for manual setup,
then can install that public key through SSM after confirmation. The remote
script runs as the box user and appends an absent key only.
If an existing SSH entry resolves to a different user from the registration,
connect stops before writing the config or pin. Register with the matching
`--user`, fix the registration, or fix the `Host cao-<box>` entry in
`~/.ssh/config`. If the SSH probe or key installation fails or you decline
installation after writing, connect restores only the config and pin it wrote,
unless another process has changed them. A public key already installed on the
box stays in `authorized_keys`. If SSH works but a final remote health or
version check fails, connect keeps the working SSH config and pin.

The first connect and an explicit `--rekey` read the box's host key through SSM
Run Command; the AWS profile needs `ssm:SendCommand`,
`ssm:GetCommandInvocation`, and `ssm:CancelCommand` for those actions. When a
valid pin already exists, connect uses it without running a root host-key read
unless `--rekey` is set.
Managed SSH hosts disable `UpdateHostKeys` so OpenSSH cannot add other keys
under the single pinned host-key alias.

The key files are `~/.ssh/cao-<box>_ed25519` and
`~/.ssh/cao-<box>_ed25519.pub`. Whenever CAO changes a non-empty SSH config,
`config.cao-backup` holds its previous contents next to that config file
(next to the resolved target if `~/.ssh/config` is a symlink).

`cao remote remove <box>` unregisters the box. If its managed SSH blocks or
CAO host-key entry exist, it first offers to remove only those entries; `--yes`
accepts that cleanup. A corrupt registration can still be removed by its valid
name. SSH cleanup is skipped for corrupt registrations without a warning.
Inspect the marker lines in `~/.ssh/config`, `~/.ssh/cao_known_hosts`, the CAO
key files and `config.cao-backup` next to the config file or its symlink target
manually. Declining SSH cleanup leaves the registration in place.
If the SSH config cannot be read, removal still unregisters the box and warns
you to inspect those SSH artifacts manually.
