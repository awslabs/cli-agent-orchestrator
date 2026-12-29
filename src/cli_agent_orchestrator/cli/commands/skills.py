"""Skill management commands for CLI Agent Orchestrator."""

import contextlib
import errno
import os
import shutil
import stat
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

import click
import psutil

from cli_agent_orchestrator.agent_plugins import installer
from cli_agent_orchestrator.agent_plugins.projection import (
    MARKER_FILENAME,
    ProjectionClaimError,
    _staging_root,
    projection_owner,
    release_projection_claim,
)
from cli_agent_orchestrator.agent_plugins.store import InstalledPluginStore
from cli_agent_orchestrator.constants import SKILLS_DIR
from cli_agent_orchestrator.utils.skill_injection import refresh_all_cao_managed_agents
from cli_agent_orchestrator.utils.skills import (
    list_skills,
    validate_skill_folder,
    validate_skill_name,
)

#: How long an operator waits behind an in-flight plugin or skill operation before being
#: told to retry. Named rather than inlined so the timeout the guard uses is the
#: one thing a test can shorten without replacing the real ``flock``.
_LIFECYCLE_LOCK_TIMEOUT_SECONDS = 60.0


@contextlib.contextmanager
def _lifecycle_guard():
    """Hold the agent-plugin lifecycle lock, or fail with a retryable message.

    Routed through ``installer._lifecycle`` rather than ``store.lifecycle_lock``,
    which is the whole of R6: the store raises its OWN ``PluginBusyError``, and the
    installer's class of the same name is that error's *sibling* (one subclasses
    ``PluginInstallError``, the other ``RuntimeError``) rather than its parent.
    Catching the installer's class around a direct store call therefore never
    matched, and the operator got the store's bare "operation in progress" through
    the command's catch-all instead of being told the skill was left untouched.
    ``_lifecycle`` exists for exactly this translation.

    ``InstalledPluginStore()`` with no arguments deliberately: this is the CLI, so
    the real store IS the target and the lock must be the same file the installer
    takes.
    """
    store = InstalledPluginStore()
    acquired = False
    try:
        with installer._lifecycle(store, _LIFECYCLE_LOCK_TIMEOUT_SECONDS):
            acquired = True
            yield
    except installer.PluginBusyError as exc:
        # Only a failure to ACQUIRE means nothing was changed. Once the guard is
        # held the body has begun changing bytes, so re-labelling a busy error
        # raised in there as "Nothing was changed" would be a false claim -- and now
        # that the copy runs inside the guard, a half-written destination is exactly
        # what it would be lying about.
        if acquired:
            raise
        raise RuntimeError(
            "Refusing to change the skill store: another plugin or skill operation is in "
            "progress. Nothing was changed; retry when it finishes."
        ) from exc


def _copy_skill_folder(source_dir: Path, target_dir: Path) -> None:
    """Copy a skill folder without a plugin projection's marker file.

    A user may well point `cao skills add` at a copied plugin projection. Its
    `.cao-projection.json` would still verify against the copied bytes, so carrying it
    over would make the user's own skill look like a CAO projection and therefore
    sweepable. Excluded so what they add is unambiguously theirs.
    """
    shutil.copytree(source_dir, target_dir, ignore=shutil.ignore_patterns(MARKER_FILENAME))


@contextlib.contextmanager
def _staging_folder(parent: Path):
    """Yield a new folder in ``parent``; a failure to remove it later is only a warning."""
    # The name of the skill is not in the prefix: a valid name can fill a whole path component.
    staging = TemporaryDirectory(prefix="skill.", dir=parent)
    try:
        yield Path(staging.name)
    finally:
        try:
            staging.cleanup()
        except OSError as exc:
            click.echo(f"Warning: could not remove {staging.name}: {exc}", err=True)


@contextlib.contextmanager
def _replaced_skill_path(parent: Path, skill_name: str):
    """Yield the path where the old skill waits, in a new folder that only the owner can open.

    ``parent`` can be readable by more users than the skill store is, so the old skill must
    not lie in it directly. The folder is removed again, unless the old skill is still in it.
    """
    folder = Path(mkdtemp(prefix=".skill.", suffix=".replaced", dir=parent))
    replaced = folder / skill_name
    try:
        yield replaced
    finally:
        if not os.path.lexists(replaced):
            try:
                folder.rmdir()
            except OSError as exc:
                click.echo(f"Warning: could not remove {folder}: {exc}", err=True)


def _renamed(source: Path, target: Path) -> bool:
    """Rename a skill. Return False if only a copy can bring it to ``target``.

    That is so for a store that is its own mount, and for a folder that comes from a
    lower layer of an overlay file system.
    """
    try:
        source.rename(target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        return False
    return True


def _copy_installed(source: Path, target: Path) -> None:
    """Copy a skill as it is: a symlink-mode projection stays a link."""
    if source.is_symlink():
        target.symlink_to(os.readlink(source))
    else:
        shutil.copytree(source, target, symlinks=True)


def _require_writable(*folders: str) -> None:
    for folder in folders:
        if not os.access(folder, os.W_OK):
            raise PermissionError(errno.EACCES, "Cannot remove from a read-only folder", folder)


def _require_no_mount(skill_dir: Path) -> None:
    """Raise if something is mounted on a skill or below it. A removal would empty the mount."""
    if skill_dir.is_symlink():  # Only the link is removed.
        return
    skill_dir = skill_dir.resolve()
    mount_points = [Path(partition.mountpoint) for partition in psutil.disk_partitions(all=True)]
    mounted = [str(path) for path in mount_points if path.is_relative_to(skill_dir)]
    # `ismount` misses a bind mount of a folder on the same file system, and the list has the
    # name on the disk, which can differ from ``skill_dir`` in case on macOS.
    mounted += [folder for folder, _, _ in os.walk(skill_dir) if os.path.ismount(folder)]
    if mounted:
        raise OSError(errno.EBUSY, "Cannot remove a skill with a mount in it", mounted[0])


def _require_not_sticky(folder: str, names: list[str]) -> None:
    """Raise if the sticky bit of ``folder`` keeps this user from removing one of its entries."""
    info = os.stat(folder)
    if info.st_mode & stat.S_ISVTX and os.geteuid() not in (0, info.st_uid):
        for path in (os.path.join(folder, name) for name in names):
            if os.lstat(path).st_uid != os.geteuid():
                raise PermissionError(
                    errno.EPERM, "Cannot remove what another user owns in a sticky folder", path
                )


def _require_unprotected(path: Path, walked: list) -> None:
    """Raise if a sticky folder keeps this user from removing a part of the skill at ``path``."""
    _require_not_sticky(str(path.parent), [path.name])
    for folder, subfolders, files in walked:
        _require_not_sticky(folder, subfolders + files)


def _prepare_removal(path: Path) -> None:
    """Make the folders of a skill writable. Raise if a part of the skill cannot be removed."""
    walked = [] if path.is_symlink() else list(os.walk(path))
    folders = [folder for folder, _, _ in walked]
    # The store and the skill's own folder come first, so a refusal there changes no mode.
    _require_writable(str(path.parent), *folders[:1])
    _require_unprotected(path, walked)
    for folder in folders:
        # A folder of another user refuses this, and can still be writable for the group.
        with contextlib.suppress(OSError):
            os.chmod(folder, os.stat(folder).st_mode | stat.S_IRWXU)
    _require_writable(*folders)


def _remove_installed(path: Path) -> None:
    """Remove a skill, or the part of it that is there, also if a folder in it is read-only."""
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        _prepare_removal(path)
        shutil.rmtree(path)


def _discard_replaced(replaced: Path, staging_dir: Path) -> None:
    """Let the staging directory take the old skill along when it is deleted."""
    try:
        replaced.rename(staging_dir / "old")
    except OSError as exc:
        click.echo(f"Warning: could not remove {replaced}: {exc}", err=True)


def _restore_projection_claim(plugin_name: str, skill_name: str) -> None:
    """Give a released name back to its plugin. Call it with the lifecycle lock held."""
    try:
        store = InstalledPluginStore()
        record = store.get(plugin_name)
        if record is not None:
            names = {*record.projected_skill_names, skill_name}
            store.update_projected_names(plugin_name, sorted(names))
    except OSError as exc:
        click.echo(
            f"Warning: agent plugin '{plugin_name}' no longer owns skill '{skill_name}': {exc}",
            err=True,
        )


def _install_skill_folder(source_dir: Path, force: bool = False) -> Path:
    """Validate and copy a skill folder into the local skill store."""
    metadata = validate_skill_folder(source_dir)
    skill_name = validate_skill_name(metadata.name)

    destination_dir = SKILLS_DIR / skill_name

    # Every install takes the guard, and takes it before it looks at the name. A first
    # install without it could land while a replacement has the old skill out of the
    # store, and a concurrent `cao plugin remove` could sweep the name mid-copy.
    with _lifecycle_guard(), contextlib.ExitStack() as stack:
        SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        if destination_dir.exists() or destination_dir.is_symlink():
            if not force:
                raise FileExistsError(
                    f"Skill '{skill_name}' already exists. Use --force to overwrite it."
                )

            # The guard serializes this against install/uninstall (review 4 item 1 on #584).
            # This span reads which plugin claims the name, rewrites that record, then
            # replaces the projection on disk -- the same read-then-write shape
            # whose staleness the reviewer's interleaving exploits. A concurrent
            # `cao plugin remove` of the claiming plugin between the release and
            # the swap would otherwise sweep the name while the user's own
            # bytes were landing on it.
            _require_no_mount(destination_dir)

            # Copied before anything is released or removed: `source_dir` can be the
            # installed folder itself, and a copy that fails must leave the installed
            # skill as it was. Staged beside the skill store, not in it, for the reason
            # `_staging_root` gives: an agent's glob would match a half-copied skill.
            # Resolved, because a store that is a link can be on another file system.
            staging_root = _staging_root(SKILLS_DIR.resolve())
            if not os.access(staging_root.parent, os.W_OK) or (
                staging_root.exists() and not os.access(staging_root, os.W_OK)
            ):
                # Read-only, or another user of a shared store made the staging root.
                # The CAO home, where the link is, serves too: the swap can copy.
                staging_root = _staging_root(SKILLS_DIR)
            staging_root.mkdir(mode=0o700, exist_ok=True)
            staging_dir = stack.enter_context(_staging_folder(staging_root))
            staged_dir = staging_dir / "new"
            _copy_skill_folder(source_dir, staged_dir)
            # The copy has the mode of its source, and a read-only folder cannot be moved.
            staged_dir.chmod(staged_dir.stat().st_mode | stat.S_IWUSR)
            # The old skill waits beside the staging root, not in it: the next projection
            # rebuild empties the staging root of a store that is not a link.
            replaced = stack.enter_context(_replaced_skill_path(staging_root.parent, skill_name))

            # A user install that replaces a plugin's projected skill takes
            # ownership of the name. Without this the install record kept claiming
            # it, so a later `cao plugin remove` deleted the user's directory and
            # any projection rebuild overwrote it with the plugin's copy.
            #
            # Ordering is load-bearing: the transfer must be *committed* before
            # anything on disk is touched. A release that failed used to be
            # indistinguishable from "no plugin held this name", so the install
            # went ahead, unlinked the projection and copied the user's folder into
            # place while the record still claimed the name — and the next
            # rebuild's sweep deleted that folder. `ProjectionClaimError` is the
            # third state; on it the install aborts with nothing changed.
            try:
                released = release_projection_claim(skill_name)
            except ProjectionClaimError as exc:
                raise RuntimeError(
                    f"Refusing to install skill '{skill_name}': it is currently provided by "
                    f"an agent plugin, and that plugin's install record could not be updated "
                    f"to give up its claim ({exc}). Nothing was changed. Fix the underlying "
                    f"problem — most often an unwritable or full agent-plugin state directory "
                    f"— and retry."
                ) from exc

            # A rename moves a symlink-mode projection as the link it is, like a real folder.
            # Where a rename is impossible, a copy takes its place, and nothing is removed
            # before its copy is complete.
            touched = False  # True while this run may have left a part of a skill in the store
            try:
                if not _renamed(destination_dir, replaced):
                    # `replaced` must never be half a skill, so it gets its name last.
                    copied_dir = staging_dir / "copied"
                    _copy_installed(destination_dir, copied_dir)
                    # Before `replaced` exists, so a refusal here has nothing to restore.
                    _prepare_removal(destination_dir)
                    touched = True
                    copied_dir.rename(replaced)
                    _remove_installed(destination_dir)
                    touched = False
                if not _renamed(staged_dir, destination_dir):
                    # Fails if somebody has made the folder since the removal. The guard is
                    # one lock per CAO home, and users with their own homes can share a store.
                    destination_dir.mkdir()
                    touched = True
                    shutil.copytree(staged_dir, destination_dir, symlinks=True, dirs_exist_ok=True)
            except BaseException as exc:  # Ctrl+C too: `replaced` is the only installed copy
                if staged_dir.exists():
                    if os.path.lexists(replaced):
                        if not touched and not isinstance(exc, FileExistsError):
                            # Ctrl+C right after the `mkdir` leaves this run's empty folder. A
                            # second one here must not stop the way back of the old skill.
                            with contextlib.suppress(OSError, KeyboardInterrupt):
                                destination_dir.rmdir()
                        if not touched and os.path.lexists(destination_dir):
                            raise RuntimeError(
                                f"Skill '{skill_name}' could not be replaced, because "
                                f"{destination_dir} was created in the meantime. That folder was "
                                f"not changed. The version from before is intact at {replaced}."
                            ) from exc
                        try:
                            # What a copy or a removal that stopped halfway left there.
                            if touched:
                                _remove_installed(destination_dir)
                            if not _renamed(replaced, destination_dir):
                                _copy_installed(replaced, destination_dir)
                        except BaseException as restore_exc:  # a second Ctrl+C too
                            if not os.path.lexists(replaced):
                                raise
                            reason = str(restore_exc) or repr(restore_exc)
                            raise RuntimeError(
                                f"Skill '{skill_name}' could not be replaced, and the installed "
                                f"version could not be restored ({reason}). Its files are "
                                f"intact at {replaced}; delete {destination_dir} if it exists, and "
                                f"move that folder there to recover."
                            ) from restore_exc
                        if os.path.lexists(replaced):
                            _discard_replaced(replaced, staging_dir)
                    if released:
                        _restore_projection_claim(released, skill_name)
                raise
            # Deleted together with the staging directory. The new skill is in place, so
            # an error from here on must not stop the refresh of the installed agents.
            _discard_replaced(replaced, staging_dir)
            # Said only now, because the swap above can still fail.
            if released:
                click.echo(
                    f"Skill '{skill_name}' was provided by agent plugin '{released}'; "
                    f"it is now user-owned and will win future collisions."
                )
        else:
            _copy_skill_folder(source_dir, destination_dir)
    return destination_dir


def _refresh_installed_agents() -> None:
    """Refresh baked prompts for installed CAO-managed Q/Copilot agents."""
    try:
        refreshed = refresh_all_cao_managed_agents()
    except Exception as exc:
        click.echo(f"Warning: failed to refresh installed agent prompts: {exc}", err=True)
        return

    if refreshed:
        click.echo(f"Refreshed {len(refreshed)} installed agent(s)")


@click.group()
def skills():
    """Manage installed skills."""


@skills.command("add")
@click.argument("folder_path", type=click.Path(exists=True, path_type=Path))
@click.option("--force", is_flag=True, help="Overwrite an existing installed skill.")
def add(folder_path: Path, force: bool) -> None:
    """Install a skill from a local folder path."""
    try:
        destination_dir = _install_skill_folder(folder_path, force=force)
        click.echo(f"Skill '{destination_dir.name}' installed successfully")
        _refresh_installed_agents()
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc


@skills.command("remove")
@click.argument("name")
def remove(name: str) -> None:
    """Remove an installed skill.

    Acts immediately; there is no confirmation prompt.
    """
    try:
        skill_name = validate_skill_name(name)
        skill_dir = SKILLS_DIR / skill_name

        # Not between the steps of an install, which can have the skill out of the store.
        with _lifecycle_guard():
            # `exists()` follows symlinks, so a projection whose target is gone read as
            # absent and the operator was told the skill did not exist while the link
            # sat right there. `is_symlink()` is the lstat question, and it has to come
            # first for the same reason it does below.
            if not skill_dir.is_symlink() and not skill_dir.exists():
                raise FileNotFoundError(f"Skill '{skill_name}' does not exist.")

            # Refuse rather than unlink (design.md §3.2). The skill belongs to a plugin,
            # so deleting it here is the category confusion the projection-ownership
            # work exists to prevent: in symlink mode it silently drops content the
            # plugin still claims, and in copy mode the next `rebuild_projection` puts
            # it straight back, which is a removal the operator was told succeeded and
            # which then quietly undid itself.
            owner = projection_owner(skill_name, skills_dir=SKILLS_DIR)
            if owner is not None:
                raise RuntimeError(
                    f"Skill '{skill_name}' is provided by agent plugin '{owner}', so it is not "
                    f"yours to remove. Nothing was changed. Run `cao plugin remove {owner}` to "
                    f"uninstall the plugin, or `cao skills add <folder> --force` to replace the "
                    f"skill with your own copy and take ownership of the name."
                )

            # `is_symlink()` before `is_dir()`, because `is_dir()` follows the link and
            # reports True for a projection -- which then reached `shutil.rmtree`, whose
            # refusal to act on a symbolic link surfaced as a bare
            # `[Errno None] None: <path>` with the explanation stripped off.
            if skill_dir.is_symlink():
                skill_dir.unlink()
            elif not skill_dir.is_dir():
                raise ValueError(f"Skill path is not a directory: {skill_dir}")
            else:
                _require_no_mount(skill_dir)
                _require_unprotected(skill_dir, list(os.walk(skill_dir)))
                shutil.rmtree(skill_dir)

        click.echo(f"Skill '{skill_name}' removed successfully")
        _refresh_installed_agents()
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc


@skills.command("list")
def list_command() -> None:
    """List installed skills."""
    try:
        installed_skills = list_skills()
        if not installed_skills:
            click.echo("No skills found")
            return

        click.echo(f"{'Name':<32} {'Description'}")
        click.echo("-" * 100)
        for skill in installed_skills:
            click.echo(f"{skill.name:<32} {skill.description}")
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
