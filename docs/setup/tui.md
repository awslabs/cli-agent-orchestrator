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
- An upgrade that builds from source without a staged binary can drop a
  previously working binary.

Each step below ends with a check.

## Before you start

- Use macOS or Linux and a terminal with interactive input. This guide covers CAO
  installed with `uv tool`. If CAO uses a different installer, use its original
  install method and confirm it with the user before changing anything.
- Have the original install source and options. Step 1 finds the installed
  commit for a Git install, including an install from `@main`. For a local
  checkout, confirm its commit and record whether
  `src/cli_agent_orchestrator/cao-tui` already exists there.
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
needed to restore the install. Keep a copy of the original wheel if you have it.
Follow the shared snippet's stop conditions for redacted sources and custom indexes.

For a Git install, the receipt may show `?rev=main`. That records the
requested ref. Use the verified interpreter from the shared check to read
the installed commit from the distribution's VCS metadata. This command
prints only a validated Git commit ID.

```bash
"$CAO_PY" - <<'PY'
import json
import re
from importlib.metadata import PackageNotFoundError, distribution

try:
    metadata = json.loads(distribution("cli-agent-orchestrator").read_text("direct_url.json") or "{}")
    vcs = metadata["vcs_info"]
    commit = vcs["commit_id"]
    if vcs["vcs"] != "git" or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
        raise ValueError
except (KeyError, OSError, PackageNotFoundError, TypeError, ValueError):
    raise SystemExit("Installed Git commit unavailable")
print(commit)
PY
```

Keep the repository URL and receipt local. For the source reinstall, take the
original Git requirement and replace its ref with the full commit from the
probe. For the standard CAO install, that gives
`git+https://github.com/awslabs/cli-agent-orchestrator.git@<commit>`. Keep any
extras and other install options. A reinstall with the commit writes a pinned
receipt. Later runs of [`cao update`](../updating.md) retain that pin. Record the
original moving ref for step 8 and tell the user about the pin before step 5.

```bash
cao --version
```

**What you should see** in the shared checks is the same resolved `cao` path
twice and `uv tool venv: the receipt applies`. For a Git install, expect one
full hexadecimal commit ID from the metadata probe. If it prints
`Installed Git commit unavailable`, or the source or install options are
uncertain, stop before reinstalling. The version command prints
`cao, version <version>`.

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

If the same release has a wheel for your platform, use it to replace a wheel
that lacks the binary and skip to step 5. For a source install, continue to
the toolchain checks below. **Check before use.** If PyPI has no compatible
wheel for the installed version, the user can choose to rebuild from the
source distribution (sdist) using steps 3–5.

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
a Git install, `CAO_SOURCE` is the requirement pinned in step 1.
For a local install, set `CAO_SOURCE` to the absolute path of the checkout at
the confirmed commit. For a PyPI sdist, set `CAO_SOURCE` to
`cli-agent-orchestrator==<installed version>`.

For a wheel install, set `CAO_SOURCE` to the platform wheel from the same
release and run `uv tool install --force --no-cache "$CAO_SOURCE"` with the
original options, then run the installed binary checks below.

The [Hatch build hook](../../scripts/hatch_build_tui_tag.py) reads
`CAO_TUI_AUTOBUILD` when a wheel has no staged binary and the build permits a
platform wheel. An unset value allows the automatic build when Cargo is on
`PATH`. An explicitly false value skips it. A false `CAO_TUI_PLATFORM_WHEEL`
requests a pure wheel and bypasses the Cargo build. The hook packages an
existing stage without invoking Cargo when the platform-wheel setting permits
it. An explicit pure-wheel request conflicts with an existing stage.

If the local checkout already has a staged binary and you need a rebuild, stop
and confirm with the user that you should preserve that file and use a clean
copy of the same commit. Keep that checkout available if it becomes the uv
tool's recorded source.

For a source install, use verbose uv output and keep it locally so you can
inspect the hook's diagnostics. The [build script](../../scripts/build_tui.py)
runs Cargo and stages the binary for packaging.

```bash
CAO_SOURCE='<source requirement or absolute checkout path>'
(
  if ! command -v cargo >/dev/null; then
    export PATH="$HOME/.cargo/bin:$PATH"
  fi
  cargo --version &&
    env -u CAO_TUI_AUTOBUILD -u CAO_TUI_PLATFORM_WHEEL \
    uv -v tool install --force --no-cache "$CAO_SOURCE"
)
```

A fresh source build should show
`staged src/cli_agent_orchestrator/cao-tui (<bytes> bytes)` in the verbose
output. For a Git requirement or PyPI sdist, use the staging line in the log.
For a local checkout, also run this check with the absolute path to the
checkout you built.

```bash
CAO_CHECKOUT='<absolute path to the checkout used in step 5>'
test -x "$CAO_CHECKOUT/src/cli_agent_orchestrator/cao-tui"
```

A Cargo failure can still leave uv reporting a successful install. If the
staging line is missing or the local check fails, stop and inspect the build
output. The hook prints this when it cannot find Cargo.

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

If the log has no build attempt and no staged binary, check whether
`CAO_TUI_PLATFORM_WHEEL` forced a pure wheel in the build shell.

For either source or wheel, check that the verified uv tool Python sees the
packaged binary as executable, then run it.

```bash
"$CAO_PY" - <<'PY' && cao tui --version
import os
from importlib.resources import files

binary = files("cli_agent_orchestrator").joinpath("cao-tui")
if not binary.is_file() or not os.access(str(binary), os.X_OK):
    raise SystemExit("Bundled cao-tui is missing or not executable")
print("Bundled cao-tui is executable")
PY
```

**What you should see** is the Cargo version and staging line for a fresh
source build, followed by `Bundled cao-tui is executable` and then
`cao-tui <version>` with exit 0. Stop if an expected check fails.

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
restart, the shared check also prints `server answers`. That proves a healthy CAO
server answers on the port and that its one listener is an executable `cao-server`
entry point. It does not prove that the listener belongs to the install you just
rebuilt, so check that next.

1. Make sure that `$CAO_PY` and `$PID` are set and current.
   [Find the server's Python](snippets.md#find-the-servers-python) sets `$CAO_PY`,
   the server's verified Python, and `$PID`, the listener's PID. The restart check
   also sets `$PID`. If either is empty (a fresh shell, or you started at this
   step), or if step 5 changed the install, rerun that section first.
2. Read the listener's command line. Keep the line local.

   ```bash
   ps -o args= -p "$PID"
   ```

3. Take the `cao-server` path from that line (behind a `python` wrapper, the
   argument after the interpreter) and print it with this install's copy, both resolved.

   ```bash
   LISTENER_SERVER='<cao-server path from the command line>'
   python3 -c 'import os,sys; print(*map(os.path.realpath, sys.argv[1:]), sep="\n")' \
     "$LISTENER_SERVER" "$(dirname "$CAO_PY")/cao-server"
   ```

4. The two printed paths must be the same. If they differ, rerun
   [Find the server's Python](snippets.md#find-the-servers-python) and repeat
   steps 2 and 3. If they still differ, stop and report it.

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

Make sure `cargo` is on `PATH` for each source upgrade or reinstall. You can
add `~/.cargo/bin` to your shell profile. A source build with no staged binary
omits the TUI when Cargo is missing. Run the binary check after each upgrade.

```bash
cao tui --version
```

**What you should see** is `cao-tui <version>` and exit 0. The step 2 error means
the binary is missing again. Repeat step 5 using the upgraded source and its
install options if you still want the TUI.

## 8. Undo

Quit the TUI. With the user's OK, reinstall the original CAO build if step 5
changed it. Use the original wheel and options from step 1 if available. For
an original source install without the TUI, use the original clean source. If
it is a local checkout, remove the staged `src/cli_agent_orchestrator/cao-tui`
before rebuilding, and only if step 1 recorded it as absent and this guide
generated it. Rebuild with the original options from step 1 and Cargo absent
from the install shell's `PATH`.

For an original moving Git ref, use the saved commit to restore the exact
build. If the user wants to resume tracking the ref, first check its current
commit. For `@main`, run this with the original repository URL, omitting
the `git+` prefix and revision suffix.

```bash
git ls-remote --exit-code '<original repository URL>' refs/heads/main
```

Expect the full commit ID and `refs/heads/main`. If the ref still points to
the original commit, you can use the original requirement to resume tracking it.
If the ref has advanced, the pinned requirement restores the old build. Get the
user's OK to install the newer commit if they want to resume tracking the moving
ref. After reinstalling from a Git ref, repeat the metadata probe from step 1
to verify which commit uv installed.

These commands show the basic case without extra options.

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
If step 5 pinned a Git install, report the commit and explain that `cao update`
keeps the pin. To resume tracking the original ref, follow the ref check in
step 8 and reinstall the original Git requirement with Cargo on `PATH` and the
original install options.
