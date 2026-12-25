# Remote CLI reference

`cao remote` stores local registrations for experimental Remote CAO boxes,
checks laptop and remote prerequisites, and offers consent-gated `connect` setup.
It never creates cloud resources or changes a registered box during a check.
The SSH stage uses the user's SSH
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
cao remote connect box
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

`--yes` accepts setup prompts, but never a host-key replacement: with
`--rekey`, connect asks in a terminal even with `--yes`, and without a terminal
it stops with exit 1 and says how to replace the pin by hand. Every
replacement first reads the box's key and shows its fingerprint, plus the old
one where it can be read, before it asks. `--no-attach` stops after setup and
prints the attach and dashboard commands. Before setup, malformed markers fail closed
without modifying the config. If an existing SSH entry resolves to a different
user from the registration, connect stops before writing the config or pin:
register with the matching `--user`, fix the registration, or fix the
`Host cao-<box>` entry in `~/.ssh/config`.

1. `cao remote connect <box>` prints the same checks as `check`.
2. If AWS SSO login is needed, it asks before logging in.
3. If the SSH key is missing, it asks before creating one.
4. It asks before writing CAO-owned SSH config blocks, and before it reads the
   box's host key as root through SSM Run Command to pin it. It skips the
   config prompt when the managed blocks are already current, and the host-key
   prompt when a pin exists and `--rekey` is not set. Managed blocks precede the
   user's `Host` and `Match` entries; the shared dashboard host inherits the
   pinned key, CAO known-hosts file and `ForwardAgent no` setting. Connect
   changes no text outside its marked blocks and does not alter the user's
   normal `known_hosts`.
5. If every check passed and this run changed nothing, it goes straight to
   step 6. Otherwise it probes SSH. If the box rejects the key, it prints the
   exact `box-settings.env` line for manual setup, then offers to install that
   public key through SSM. The remote script runs as the box user and appends
   only an absent key. It checks remote version and health after SSH succeeds.
6. It attaches, or prints the attach and dashboard commands with `--no-attach`.

If it fails:

- A changed, invalid (a trailing comment included) or duplicate pinned host key
  stops setup: verify the key and use `--rekey` to replace it.
- If the SSH probe or key installation fails, or installation is declined after
  writing, connect restores only the config and pin it wrote unless another
  process changed them. A key already installed on the box stays in
  `authorized_keys`.
- If SSH works but the final remote health or version check fails, connect
  keeps the working SSH config and pin.

`connect` exits zero when `--no-attach` setup finishes, one when a check needs
fixing, a prompt is declined or a setup step fails, and two for invalid input
or an unavailable/corrupt registration. When it attaches, it exits with the
status of the attach command (`herdr` or `ssh`).

The first connect, an explicit `--rekey`, and the public-key install use SSM
Run Command with the registered AWS profile, which is also the profile every
managed SSH `ProxyCommand` uses. That profile needs `ssm:SendCommand`,
`ssm:GetCommandInvocation`, and `ssm:CancelCommand` for those actions; scope
`ssm:SendCommand` to the box instance. When a valid pin already exists,
connect uses it without running a root host-key read unless `--rekey` is set.

Of the cao commands, only `connect` uses Run Command; everyday SSH goes through
Session Manager (`aws ssm start-session`). So once a connect has pinned the host key and
installed the public key, you may take `ssm:SendCommand` off the registered
profile, along with `ssm:GetCommandInvocation` and `ssm:CancelCommand`. A later
connect with a valid pin and no `--rekey` reads no host key. Without the
permission, these stop at their Run Command and connect exits one: `--rekey`, a
connect with no pin yet, and the public-key install, which connect offers when
SSH refuses the key (for example after connect creates a new SSH key on the
laptop). To run one of them, add the permission back for that connect. To keep
`ssm:SendCommand` off the registered profile from the start, set the box up by
hand instead: install the public key as in
[step 3 of the guide](remote.md#3-set-up-the-box) ("Your SSH key"), and read the
host key as in [step 4](remote.md#4-connect-ssh-inside-ssm) with a profile that
has the permission. That is a full manual setup that you then use without
`cao remote connect`: it accepts the host key into
ssh's normal known_hosts, not as a `cao-<box>` pin in `~/.ssh/cao_known_hosts`,
so a later connect still runs Run Command. The guide's admin steps run through
Run Command when Session Manager Run As is on (step 3, the step 5 service
check, and Day 2 "Upgrade CAO"), so they still need `ssm:SendCommand` on some
profile.

Managed SSH hosts disable `UpdateHostKeys` so OpenSSH cannot add other keys
under the single pinned host-key alias.

The key files are `~/.ssh/cao-<box>_ed25519` and
`~/.ssh/cao-<box>_ed25519.pub`. Whenever CAO changes a non-empty SSH config,
`config.cao-backup` holds its previous contents next to that config file
(next to the resolved target if `~/.ssh/config` is a symlink).

`cao remote remove <box>` unregisters the box. If its managed SSH blocks or
CAO host-key entry exist, it first offers to remove only those entries; `--yes`
accepts that cleanup. A corrupt registration can still be removed by its valid
name. Removal of a corrupt registration warns that SSH cleanup was skipped.
Inspect the marker lines in `~/.ssh/config`, `~/.ssh/cao_known_hosts`, the CAO
key files and `config.cao-backup` next to the config file or its symlink target
manually. Declining SSH cleanup leaves the registration in place.
If the SSH config cannot be read, removal still unregisters the box and warns
you to inspect those SSH artifacts manually. `remove` exits zero after
unregistering, one when SSH cleanup is declined or fails (the registration
stays), and two for an invalid or unregistered name or when the registration
file cannot be removed. That last exit two can come after the managed SSH
entries were already removed.
