---
feature: tui
title: Set up the Rust TUI
applies_to: cao --help lists tui, cao tui --version runs the bundled binary, and GET /health returns status and terminal_backend
user_steps: [3, 4]
consent_before: [3, 4, 5, 6, 8]
touches: [system C toolchain, user Rust toolchain, uv tool environment, source build artifacts, cao-server process]
undo: false
---

# Set up the Rust TUI, a runbook an agent can follow

Ask your agent to "set up `cao tui` for me" and read along. For the screens and keyboard
controls, see the [TUI user guide](../tui.md).

**Why a runbook.** The install can succeed while the TUI is unavailable.

- A source install can omit the binary if Cargo is absent from `PATH`, the
  automatic build is disabled, or the Rust build fails.
- An upgrade that builds from source can drop a previously working binary.

Each step below ends with a check.

## Before you start

- Use macOS or Linux and a terminal with interactive input. This guide covers CAO
  installed with `uv tool`. If CAO uses a different installer, use its original
  install method and confirm it with the user before changing anything.
- Have the exact source used for the current install, including the pinned commit
  for a Git install, and the original install options. For a local checkout,
  identify its commit and confirm the checkout is at that commit. The build can
  stage `src/cli_agent_orchestrator/cao-tui` there. Before reinstalling, record
  whether that file already exists.
- Use the server and account that the user intends to use. The TUI sends
  unauthenticated API requests. Use the regular CLI for an authenticated server.
  For first launch of CAO itself, see the [install guide](install.md).

### Rules for the agent

1. **Stop at the first failed check** and report what you saw. The missing-binary
   output in step 2 is an expected result that leads to step 3.
2. **Get the user's explicit OK** before installing the C toolchain or Rust,
   reinstalling CAO, starting or restarting the server, or making undo changes
   (steps 3, 4, 5, 6 and 8).
3. **Hand the commands in steps 3 and 4 to the user** if a toolchain is missing.
   Wait for them to confirm before proceeding. The user handles prompts, sign-ins
   and credentials.
4. **Report variable names only.** Avoid bare `env`, `printenv`, `cao env list` and
   reading key files. Keep source and receipt information local.
5. **Use exact paths and sources** from the checks or the user. Ask one question at
   a time and reuse answers already given.

A **User step** is for the user to run in their own terminal. **Check before use**
marks instructions that depend on the current vendor download or the user's OS.

## The steps at a glance

1. Identify the install and keep the details for undo.
2. Probe this build and check for the binary.
3. Check the C toolchain and hand off installation if needed.
4. Check Cargo and hand off Rust installation if needed.
5. Reinstall CAO from the same source and check the binary.
6. Check the running server, starting or restarting it if needed.
7. Open and quit the TUI, and repeat the binary check after upgrades.
8. Undo, if needed.

## 1. Identify the install

Follow [Find the server's Python](snippets.md#find-the-servers-python) and
[Check an add-on is in uv's receipt](snippets.md#check-an-add-on-is-in-uvs-receipt)
to match the CLI to the environment and identify the original source and install
options. Record the current version, original install command and any add-ons
needed to restore the install. Before changing CAO, keep a copy of the original
wheel if you have it, or confirm how to rebuild the original pinned source.
Follow the shared snippet's stop conditions for redacted sources and custom indexes.

```bash
cao --version
```

**What you should see** in the shared checks is the same resolved `cao` path
twice and `uv tool venv: the receipt applies`. The version command prints
`cao, version <version>`. If the source or install options are uncertain, stop
before reinstalling.

## 2. Probe this build

```bash
cao --help
cao tui --version
```

The `tui` command in the top-level help only shows that the Python launcher is
registered. Run the binary itself to check the install.

**What you should see** is `tui` in the command list. The second command should
exit 0 and print `cao-tui <version>`. If it does, skip steps 3–5. If it exits 1
with exactly the message below, with the actual package path in place of
`<path>`, continue to step 3. Stop and report any other result.

```text
Error: the TUI binary 'cao-tui' is not present in this installation (expected at: <path>).
This usually means one of two things:
  1. You installed from source without a Rust toolchain, so the binary could not
     be compiled. Install Rust (https://rustup.rs), then reinstall CAO — the
     build compiles and bundles the TUI automatically when cargo is present.
     From a source checkout you can also build it directly:
         python scripts/build_tui.py build
  2. The installed wheel was built without the Rust binary, or for a different
     platform. Reinstall a wheel built for this platform.
Everything else in CAO works without it — only `cao tui` needs this binary.
```

For a wheel install that lacks the binary, find the wheel for your platform
from the same release and skip to step 5. For a source install, continue to
the toolchain checks below.

## 3. Check the C toolchain

Use the compiler check below first. If it fails, get the user's OK and hand off
the command for their OS. **Check before use** on other Linux distributions by
asking for their package manager and equivalent C compiler and linker package.

> **User step.** On Debian or Ubuntu, run this in your terminal if the compiler is missing.
>
> ```bash
> sudo apt-get install build-essential
> ```
>
> On macOS, request the Command Line Tools and finish the system installation prompt.
>
> ```bash
> xcode-select --install
> ```

```bash
cc --version
```

**What you should see** is exit 0 and a compiler version line, such as one beginning
with `cc` on Ubuntu or `Apple clang version` on macOS.

## 4. Check Cargo

Try the checks below from the install shell. If Cargo is already usable there,
keep that shell for the reinstall. Otherwise, check the standard user install
location as shown. Hand off the user step if both checks fail.

> **User step.** Install Rust under the same user account that runs `uv tool`.
> **Check before use.** Follow the official Rust installation page and download
> the `rustup-init` executable for your OS and architecture and its published SHA-256.
> Verify the download against the published digest, then run these commands in
> the download directory as your own user. [Rust installation page](https://rustup.rs/)
>
> ```bash
> shasum -a 256 -c rustup-init.sha256 &&
>   chmod +x ./rustup-init &&
>   ./rustup-init -y --profile minimal --no-modify-path
> ```
>
> The checksum check should print `rustup-init: OK`. If the checksum file contains
> only the digest, compare it to the digest from `shasum -a 256 ./rustup-init`
> before running the installer.

```bash
cargo --version || "$HOME/.cargo/bin/cargo" --version
```

**What you should see** is exit 0 and a line beginning with `cargo <version>`.
If the fallback command passes, step 5 adds Cargo's directory for the reinstall.

## 5. Reinstall CAO from the same source

With the user's OK, keep the original extras and tool install options. For
a Git install, `CAO_SOURCE` is the original Git URL with its original commit.
For a local install, use the same checkout at the same commit. For a wheel
install, set `CAO_SOURCE` to the platform wheel from the same release and run
`uv tool install --force --no-cache "$CAO_SOURCE"` with the original options,
then run `cao tui --version`.

The [Hatch build hook](../../scripts/hatch_build_tui_tag.py) reads
`CAO_TUI_AUTOBUILD` when a wheel has no staged binary. An unset value
allows the automatic build when Cargo is on `PATH`. An explicitly false value
skips it. The hook calls [the build script](../../scripts/build_tui.py), which
runs Cargo and stages the binary for packaging. Use a fresh build so a cached
wheel cannot hide the result. If Cargo is already usable in this shell, the
same commands also work with its directory already on `PATH`.

```bash
CAO_SOURCE='<original source requirement from step 1>'
(
  if ! command -v cargo >/dev/null; then
    export PATH="$HOME/.cargo/bin:$PATH"
  fi
  cargo --version &&
    env -u CAO_TUI_AUTOBUILD uv tool install --force --no-cache "$CAO_SOURCE" &&
    cao tui --version
)
```

If the missing-binary message returns, stop and inspect the build output before
retrying. The hook prints this when it cannot find Cargo.

```text
cargo not found — building without the bundled TUI binary. Everything except `cao tui` works; install the Rust toolchain (https://rustup.rs) and reinstall to enable it.
```

This message means an explicit build setting disabled the automatic build.
Check that the setting is unset in the build shell.

```text
CAO_TUI_AUTOBUILD is falsey — not building the TUI binary automatically
```

If the hook reports a build failure, report the preceding build diagnostic.
The failure line contains the numeric exit code in place of `<code>`.

```text
build_tui.py build failed (exit <code>) — building without the bundled TUI binary. `cao tui` will report it is unavailable.
```

**What you should see** is the Cargo version for a source install, a successful
install, and then `cao-tui <version>` with exit 0.

## 6. Check the running server

Use the server from step 1. If you reinstalled the running server's CAO
environment or no server was running, get the user's OK and follow
[Restart the server and wait for health](snippets.md#restart-the-server-and-wait-for-health).
If the binary already worked and the server is healthy, keep using that server.

```bash
curl -fsS "http://${CAO_API_HOST:-127.0.0.1}:${CAO_API_PORT:-9889}/health"
```

**What you should see** is HTTP 200 and JSON with `"status":"ok"`,
`"service":"cli-agent-orchestrator"` and the expected `terminal_backend`. After a
restart, the shared check also prints `server answers` and verifies the server
process belongs to the same install.

## 7. Smoke test and repeat after upgrades

In an interactive terminal with the server address from step 6, run the TUI.
Use the existing `CAO_API_HOST` and `CAO_API_PORT` settings for a non-default
loopback address.

```bash
cao tui
```

Press `Enter` once in the command list to select the highlighted command and
check the server indicator. Press `Left` to return to the command list, then
`q` to quit. On an agent-led run, use a terminal you own.

**What you should see** is the `cao-tui <version>` header with
`server: not checked yet` at launch. After selecting the command, expect
`server: ok (backend tmux)` for tmux, or the same line with your backend
name. Check that the status and backend match the step 6 health JSON.
After `q`, the shell prompt returns and the command exits 0.

After each upgrade, run the binary check again. A source build with no Cargo
on `PATH` can replace a working bundled binary with a wheel lacking it.

```bash
cao tui --version
```

**What you should see** is `cao-tui <version>` and exit 0. The step 2 error means
the binary is missing again. Repeat step 5 using the upgraded source and its
install options if you still want the TUI.

## 8. Undo

Quit the TUI. With the user's OK, reinstall the original CAO build if step 5
changed it. Use the original wheel and options from step 1 if available. For
an original source install without the TUI, rebuild from the original clean
source with Cargo absent from the install shell's `PATH`. For a local checkout,
remove the staged `src/cli_agent_orchestrator/cao-tui` only if step 1 recorded
that it was absent and this guide generated it. Use the original options from
step 1. These commands show the basic case without extra options.

```bash
CAO_SOURCE='<original wheel or clean source requirement from step 1>'
uv tool install --force --no-cache "$CAO_SOURCE"
cao --version
cao tui --version
```

If the server was restarted in step 6, restart it using the
[shared restart checks](snippets.md#restart-the-server-and-wait-for-health) once
the original CAO build is back. If step 6 started a server for this guide,
stop that process as the user normally would.

Toolchain removal belongs to the user. If step 4 created a new Rustup installation
solely for this setup, the user can run `rustup self uninstall` from that installation.
For system tooling installed in step 3, review the package manager's proposed removal
with the user before removing packages that other software may use.

**What you should see** is the original `cao, version <version>` and the original
binary check result from step 2. Any server that was running before the guide
should again return `"status":"ok"` from `/health`.

## Symptom → fix

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `tui` is listed in CLI help and the version probe prints the step 2 error | The installed wheel lacks the binary | Check Cargo and the build hook settings in steps 3–5 |
| The step 2 error returns after an upgrade | The new source build omitted the binary | Rebuild from the upgraded source as in step 5 |
| The TUI opens and the header reports a connection failure | The server is down or the shell points at the wrong address | Check the server and address in step 6 |

## FAQ

**Can the agent do the whole thing?** The user handles toolchain installs and gives
the OK for the changes listed above. The agent can do the probes and smoke test.

**What leaves this machine?** The install and build can download CAO, Python
dependencies and Rust crates. The TUI sends requests to the configured CAO server.

## Report to the user

Report the source and version, which checks passed, the user steps taken and
how to undo any changes. Remind the user to repeat the binary check after upgrades.
