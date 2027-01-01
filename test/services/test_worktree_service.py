"""issue #100 Phase 1 -- worktree_service tests.

Covers:
- ``find_repo_root``: resolves from a subdirectory, raises outside a repo.
- ``create_worktree`` / ``remove_worktree``: real ``git worktree add``/
  ``remove``/branch-delete against a real local repo -- no subprocess mocking,
  same posture as ``test_project_identity.py``'s own real-git tests.
- ``remove_worktree`` tolerates uncommitted/untracked content left behind
  (agents commonly leave modified files -- ``--force`` is required for this).
- ``list_worktrees`` reflects real ``git worktree`` state, including entries
  ``create_worktree`` did not itself create.
- ``parse_worktree_path`` round-trips against paths ``worktree_path_for``
  produces, and rejects unrelated paths.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cli_agent_orchestrator.services.worktree_service import (
    WorktreeError,
    branch_for,
    create_worktree,
    find_repo_root,
    list_worktrees,
    parse_worktree_path,
    remove_worktree,
    worktree_path_for,
)


def _git_available() -> bool:
    try:
        subprocess.run(["git", "--version"], capture_output=True, check=True, timeout=2)
        return True
    except (FileNotFoundError, subprocess.SubprocessError):
        return False


pytestmark = pytest.mark.skipif(not _git_available(), reason="git executable required")


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True
    )
    (path / "README.md").write_text("hello\n")
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "initial"], cwd=path, check=True, capture_output=True
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo_path = tmp_path / "repo"
    _init_repo(repo_path)
    return repo_path


class TestFindRepoRoot:
    def test_resolves_from_repo_root_itself(self, repo: Path) -> None:
        assert find_repo_root(str(repo)) == str(repo.resolve())

    def test_resolves_from_a_subdirectory(self, repo: Path) -> None:
        subdir = repo / "src" / "pkg"
        subdir.mkdir(parents=True)
        assert find_repo_root(str(subdir)) == str(repo.resolve())

    def test_raises_outside_any_git_repository(self, tmp_path: Path) -> None:
        non_repo = tmp_path / "not-a-repo"
        non_repo.mkdir()
        with pytest.raises(WorktreeError, match="is not inside a git repository"):
            find_repo_root(str(non_repo))

    def test_raises_worktree_error_not_a_raw_os_error_for_a_nonexistent_path(
        self, tmp_path: Path
    ) -> None:
        """Regression: a nonexistent start_path (e.g. a typo'd
        working_directory) must surface as the same clean WorktreeError as
        'exists but isn't a repo' -- not an uncaught FileNotFoundError from
        subprocess.run's own cwd resolution, which would reach the API
        boundary as an unhandled 500 instead of the intended 400."""
        nonexistent = tmp_path / "does" / "not" / "exist"
        with pytest.raises(WorktreeError):
            find_repo_root(str(nonexistent))


class TestCreateAndRemoveWorktree:
    def test_create_worktree_produces_a_real_checkout_on_its_own_branch(self, repo: Path) -> None:
        terminal_id = "term_abc123"
        path = create_worktree(str(repo), terminal_id)

        assert Path(path) == Path(worktree_path_for(str(repo), terminal_id))
        assert (Path(path) / "README.md").is_file()  # real checkout of HEAD's tree

        branch_result = subprocess.run(
            ["git", "branch", "--show-current"],
            cwd=path,
            capture_output=True,
            text=True,
            check=True,
        )
        assert branch_result.stdout.strip() == branch_for(terminal_id)

        # git itself agrees this is a real worktree of `repo`.
        list_result = subprocess.run(
            ["git", "worktree", "list"], cwd=repo, capture_output=True, text=True, check=True
        )
        assert path in list_result.stdout

    def test_create_worktree_raises_a_clear_error_outside_a_git_repository(
        self, tmp_path: Path
    ) -> None:
        non_repo = tmp_path / "not-a-repo"
        non_repo.mkdir()
        with pytest.raises(WorktreeError):
            create_worktree(str(non_repo), "term_xyz")

    def test_create_worktree_gitignores_the_worktrees_subdir(self, repo: Path) -> None:
        # Without this, every `git status` in the main checkout shows the
        # provisioned worktree as an untracked/embedded-repo gitlink, and
        # `git add -A` there (agents do this constantly) stages it.
        create_worktree(str(repo), "term_first")

        gitignore = repo / ".cao" / "worktrees" / ".gitignore"
        assert gitignore.is_file()
        assert gitignore.read_text() == "*\n"

        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
        )
        assert ".cao" not in status.stdout

    def test_create_worktree_does_not_clobber_an_existing_gitignore(self, repo: Path) -> None:
        create_worktree(str(repo), "term_first")
        gitignore = repo / ".cao" / "worktrees" / ".gitignore"
        gitignore.write_text("custom\n")

        create_worktree(str(repo), "term_second")

        assert gitignore.read_text() == "custom\n"

    def test_remove_worktree_deletes_the_directory_and_the_branch(self, repo: Path) -> None:
        terminal_id = "term_clean01"
        path = create_worktree(str(repo), terminal_id)

        remove_worktree(str(repo), terminal_id)

        assert not Path(path).exists()
        branch_result = subprocess.run(
            ["git", "branch", "--list", branch_for(terminal_id)],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        )
        assert branch_result.stdout.strip() == ""

    def test_remove_worktree_retains_a_branch_with_unmerged_commits(self, repo: Path) -> None:
        """A worker that committed real work to its branch before completing
        must not have that history destroyed just because Phase 1 has no
        merge-back story -- the worktree's working-tree contents are force
        -discarded, but the branch itself is only safe-deleted (``git branch
        -d``), which refuses when there are commits that would be lost."""
        terminal_id = "term_committed01"
        path = create_worktree(str(repo), terminal_id)
        (Path(path) / "result.txt").write_text("important output\n")
        subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "worker output"],
            cwd=path,
            check=True,
            capture_output=True,
        )

        remove_worktree(str(repo), terminal_id)  # must not raise

        assert not Path(path).exists()  # worktree checkout itself is gone
        branch_result = subprocess.run(
            ["git", "branch", "--list", branch_for(terminal_id)],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        )
        # Branch survives -- a leak for Phase 3 to sweep, not data loss.
        assert branch_for(terminal_id) in branch_result.stdout

    def test_remove_worktree_force_removes_uncommitted_and_untracked_content(
        self, repo: Path
    ) -> None:
        """Agents commonly leave modified/untracked files behind -- a plain
        (non-force) ``git worktree remove`` refuses in that case; this must
        not surface as a failure to the caller (teardown paths call this
        best-effort and must never raise)."""
        terminal_id = "term_dirty01"
        path = create_worktree(str(repo), terminal_id)
        (Path(path) / "scratch.txt").write_text("uncommitted work\n")
        (Path(path) / "README.md").write_text("modified\n")

        remove_worktree(str(repo), terminal_id)  # must not raise

        assert not Path(path).exists()

    def test_remove_worktree_on_an_already_removed_worktree_does_not_raise(
        self, repo: Path
    ) -> None:
        terminal_id = "term_gone01"
        create_worktree(str(repo), terminal_id)
        remove_worktree(str(repo), terminal_id)

        remove_worktree(str(repo), terminal_id)  # second call: must not raise

    def test_remove_worktree_on_a_nonexistent_repo_root_does_not_raise(self) -> None:
        """Regression: this function's own docstring promises 'never raises'
        (both terminal_service.delete_terminal's teardown path and
        create_terminal's own failure-cleanup path call it with no
        try/except, relying on that contract). A repo_root that no longer
        exists on disk (e.g. the parent clone was itself deleted between
        worktree creation and teardown) previously raised an uncaught
        FileNotFoundError from subprocess.run's own cwd resolution."""
        remove_worktree("/definitely/not/a/real/repo/root/anywhere", "term_x")  # must not raise


class TestWorktreeRequestedFromAWorktree:
    """A worktree-backed worker (A) that gives its own worker (B) a worktree."""

    @staticmethod
    def _commit(checkout: str, name: str) -> str:
        (Path(checkout) / name).write_text("committed\n")
        subprocess.run(["git", "add", name], cwd=checkout, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", name], cwd=checkout, check=True, capture_output=True
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=checkout, check=True, capture_output=True, text=True
        )
        return head.stdout.strip()

    @staticmethod
    def _cao_branches(repo: Path) -> dict[str, str]:
        listed = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/cao/"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        )
        return dict(line.split() for line in listed.stdout.splitlines())

    def test_removing_the_parent_keeps_the_childs_uncommitted_work(self, repo: Path) -> None:
        # A can end first: `assign` does not block, so A's turn finishes (and a
        # handoff tears A down) while B is still working.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        (Path(child) / "in_progress.txt").write_text("not committed yet\n")

        remove_worktree(*parse_worktree_path(parent))

        assert not Path(parent).exists()
        assert (Path(child) / "in_progress.txt").read_text() == "not committed yet\n"
        # Still a working checkout, not only leftover files.
        assert find_repo_root(child) == child

    def test_child_worktree_starts_from_the_parents_commit(self, repo: Path) -> None:
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        parent_head = self._commit(parent, "from_parent.txt")

        child = create_worktree(find_repo_root(parent), "term_b")

        assert (Path(child) / "from_parent.txt").exists()
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=child, check=True, capture_output=True, text=True
        )
        assert head.stdout.strip() == parent_head

    def test_child_is_torn_down_after_its_parent_is_gone(self, repo: Path) -> None:
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        remove_worktree(*parse_worktree_path(parent))

        remove_worktree(*parse_worktree_path(child))

        assert not Path(child).exists()
        assert [e["worktree"] for e in list_worktrees(str(repo))] == [str(repo.resolve())]
        assert self._cao_branches(repo) == {}

    def test_every_generation_shares_one_worktrees_directory(self, repo: Path) -> None:
        root = find_repo_root(str(repo))
        parent = create_worktree(root, "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        grandchild = create_worktree(find_repo_root(child), "term_c")

        assert child == worktree_path_for(root, "term_b")
        assert grandchild == worktree_path_for(root, "term_c")

    def test_rollback_finds_the_child_from_the_root_it_was_requested_from(self, repo: Path) -> None:
        # A failed create rolls back with the root it resolved: the parent's.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")

        remove_worktree(find_repo_root(parent), "term_b")

        assert not Path(child).exists()
        assert Path(parent).exists()

    def test_removes_a_worktree_that_an_older_version_nested(self, repo: Path) -> None:
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        nested = worktree_path_for(parent, "term_b")
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", branch_for("term_b"), nested],
            cwd=parent,
            check=True,
            capture_output=True,
        )

        remove_worktree(*parse_worktree_path(nested))

        assert not Path(nested).exists()
        assert Path(parent).exists()

    def test_branch_that_the_caller_has_merged_is_deleted(self, repo: Path) -> None:
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        child_head = self._commit(child, "from_child.txt")
        subprocess.run(["git", "merge", "-q", child_head], cwd=parent, check=True)

        remove_worktree(*parse_worktree_path(child), "term_a")

        assert self._cao_branches(repo) == {branch_for("term_a"): child_head}

    def test_branch_without_commits_of_its_own_is_deleted(self, repo: Path) -> None:
        # The branch starts at the caller's commit, which the main branch lacks.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        parent_head = self._commit(parent, "from_parent.txt")
        child = create_worktree(find_repo_root(parent), "term_b")

        remove_worktree(*parse_worktree_path(child), "term_a")

        assert self._cao_branches(repo) == {branch_for("term_a"): parent_head}

    def test_branch_that_nobody_merged_is_kept(self, repo: Path) -> None:
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        child_head = self._commit(child, "from_child.txt")

        remove_worktree(*parse_worktree_path(child), "term_a")

        assert self._cao_branches(repo)[branch_for("term_b")] == child_head

    def test_branch_merged_only_into_a_detached_head_is_kept(self, repo: Path) -> None:
        # Ending the caller drops its detached HEAD, and the merge with it.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        child = create_worktree(find_repo_root(parent), "term_b")
        child_head = self._commit(child, "from_child.txt")
        subprocess.run(["git", "checkout", "-q", "--detach", child_head], cwd=parent, check=True)

        remove_worktree(*parse_worktree_path(child), "term_a")

        assert self._cao_branches(repo)[branch_for("term_b")] == child_head

    def test_child_of_a_worktree_that_the_parent_made_survives(self, repo: Path) -> None:
        # The parent ran `git worktree add` itself, below its own checkout.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        own = Path(parent) / "own"
        subprocess.run(
            ["git", "worktree", "add", "-q", "--detach", str(own)], cwd=parent, check=True
        )
        child = create_worktree(find_repo_root(str(own)), "term_b")

        remove_worktree(*parse_worktree_path(parent))

        assert find_repo_root(child) == child

    def test_a_clone_in_the_worktrees_directory_is_its_own_repository(self, tmp_path: Path) -> None:
        clone = tmp_path / ".cao" / "worktrees" / "clone"
        _init_repo(clone)

        created = create_worktree(find_repo_root(str(clone)), "term_b")
        assert created == worktree_path_for(find_repo_root(str(clone)), "term_b")

        remove_worktree(*parse_worktree_path(created))
        assert not Path(created).exists()
        assert self._cao_branches(clone) == {}

    def test_a_clone_inside_a_worktree_keeps_its_own_directory(self, repo: Path) -> None:
        # A clone (or submodule) below a CAO worktree is a different repository.
        parent = create_worktree(find_repo_root(str(repo)), "term_a")
        clone = Path(parent) / "vendor" / "lib"
        _init_repo(clone)

        created = create_worktree(find_repo_root(str(clone)), "term_b")

        assert created == worktree_path_for(find_repo_root(str(clone)), "term_b")


class TestWorktreeRequestedFromALinkedCheckout:
    """A worker started from a checkout that the user made with ``git worktree add``."""

    @staticmethod
    def _git(cwd: Path | str, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    @pytest.fixture
    def linked(self, repo: Path, tmp_path: Path) -> Path:
        """The user's worktree, one commit ahead of the main checkout."""
        path = tmp_path / "feature"
        self._git(repo, "worktree", "add", "-q", "-b", "feature", str(path))
        self._git(path, "commit", "-q", "--allow-empty", "-m", "on feature")
        return path

    def _cao_branches(self, repo: Path) -> list[str]:
        return self._git(
            repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/cao/"
        ).splitlines()

    def test_removing_the_linked_checkout_keeps_the_workers_files(
        self, repo: Path, linked: Path
    ) -> None:
        worker = create_worktree(find_repo_root(str(linked)), "term_a")
        (Path(worker) / "in_progress.txt").write_text("not committed yet\n")

        self._git(repo, "worktree", "remove", str(linked))  # no --force

        assert (Path(worker) / "in_progress.txt").read_text() == "not committed yet\n"
        # Still a working checkout, not only leftover files.
        assert find_repo_root(worker) == worker

    def test_worker_goes_below_the_main_checkout_and_starts_from_the_linked_head(
        self, repo: Path, linked: Path
    ) -> None:
        worker = create_worktree(find_repo_root(str(linked)), "term_a")

        assert worker == worktree_path_for(find_repo_root(str(repo)), "term_a")
        assert self._git(worker, "rev-parse", "HEAD") == self._git(linked, "rev-parse", "HEAD")
        assert self._git(repo, "status", "--porcelain") == ""

    def test_worker_of_a_worker_starts_from_its_head_below_the_main_checkout(
        self, repo: Path, linked: Path
    ) -> None:
        # Older versions put this first worker inside the linked checkout.
        older = worktree_path_for(str(linked), "term_a")
        self._git(linked, "worktree", "add", "-q", "-b", branch_for("term_a"), older)
        self._git(older, "commit", "-q", "--allow-empty", "-m", "by the worker")

        worker = create_worktree(find_repo_root(older), "term_b")

        assert worker == worktree_path_for(find_repo_root(str(repo)), "term_b")
        assert self._git(worker, "rev-parse", "HEAD") == self._git(older, "rev-parse", "HEAD")

    def test_branch_ahead_of_main_is_kept(self, repo: Path, linked: Path) -> None:
        # It starts at the commit of `feature`, which the main checkout's branch lacks.
        worker = create_worktree(find_repo_root(str(linked)), "term_a")

        remove_worktree(*parse_worktree_path(worker))

        assert not Path(worker).exists()
        assert self._cao_branches(repo) == [branch_for("term_a")]

    def test_rollback_finds_the_worker_from_the_linked_checkout(
        self, repo: Path, linked: Path
    ) -> None:
        # A failed create rolls back with the root it resolved: the linked checkout.
        worker = create_worktree(find_repo_root(str(linked)), "term_a")

        remove_worktree(find_repo_root(str(linked)), "term_a")

        assert not Path(worker).exists()
        assert self._cao_branches(repo) == []

    def test_removes_a_worker_that_an_older_version_put_in_the_linked_checkout(
        self, repo: Path, linked: Path
    ) -> None:
        older = worktree_path_for(str(linked), "term_a")
        self._git(linked, "worktree", "add", "-q", "-b", branch_for("term_a"), older)

        remove_worktree(*parse_worktree_path(older))

        assert not Path(older).exists()
        assert linked.exists()
        assert self._cao_branches(repo) == []

    def test_linked_checkout_of_a_clone_below_the_worktrees_directory(
        self, repo: Path, tmp_path: Path
    ) -> None:
        # The clone is its own repository, so its main checkout is the clone.
        clone = repo / ".cao" / "worktrees" / "clone"
        _init_repo(clone)
        linked = tmp_path / "clone-feature"
        self._git(clone, "worktree", "add", "-q", "-b", "feature", str(linked))

        worker = create_worktree(find_repo_root(str(linked)), "term_a")

        assert worker == worktree_path_for(find_repo_root(str(clone)), "term_a")


class TestRepositoryWithoutAMainCheckoutToUse:
    """Linked checkouts without a main checkout cannot host isolated workers."""

    _git = staticmethod(TestWorktreeRequestedFromALinkedCheckout._git)

    def _assert_keeps_its_own_directory(self, checkout: Path) -> None:
        root = find_repo_root(str(checkout))
        worker = create_worktree(root, "term_a")
        assert worker == worktree_path_for(root, "term_a")
        nested = create_worktree(find_repo_root(worker), "term_b")
        assert nested == worktree_path_for(root, "term_b")

        remove_worktree(*parse_worktree_path(nested))
        remove_worktree(*parse_worktree_path(worker))

        assert not Path(worker).exists()
        assert self._git(checkout, "branch", "--list", "cao/*") == ""

    def _assert_rejected(self, checkout: Path) -> None:
        with pytest.raises(WorktreeError, match="outside the requesting linked worktree"):
            create_worktree(find_repo_root(str(checkout)), "term_a")

        assert not (checkout / ".cao" / "worktrees").exists()
        assert self._git(checkout, "branch", "--list", "cao/*") == ""

    @pytest.mark.parametrize("git_dir", ["project.git", "project/.git"])
    def test_linked_checkout_of_a_bare_repository(
        self, repo: Path, tmp_path: Path, git_dir: str
    ) -> None:
        bare = tmp_path / git_dir
        self._git(repo, "clone", "-q", "--bare", str(repo), str(bare))
        linked = tmp_path / "project" / "feature"
        self._git(bare, "worktree", "add", "-q", "-b", "feature", str(linked))

        self._assert_rejected(linked)

    @pytest.mark.parametrize("linked", [False, True])
    def test_submodule(self, repo: Path, tmp_path: Path, linked: bool) -> None:
        library = tmp_path / "library"
        _init_repo(library)
        self._git(
            repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib"
        )
        checkout = repo / "lib"
        if linked:
            checkout = tmp_path / "lib-feature"
            self._git(repo / "lib", "worktree", "add", "-q", "-b", "feature", str(checkout))
            self._assert_rejected(checkout)
        else:
            self._assert_keeps_its_own_directory(checkout)

    # git takes the directory above a git directory named ".git" for the main
    # checkout, although no checkout was made there.
    @pytest.mark.parametrize("git_dir", ["store", "store/.git"])
    def test_separate_git_dir(self, tmp_path: Path, git_dir: str) -> None:
        (tmp_path / "store").mkdir()
        checkout = tmp_path / "checkout"
        self._git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / git_dir}", str(checkout))
        _init_repo(checkout)

        self._assert_keeps_its_own_directory(checkout)

    def test_main_checkout_is_missing(self, tmp_path: Path) -> None:
        # Its git directory is elsewhere, so the linked checkout still works.
        main = tmp_path / "main"
        self._git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / 'store.git'}", str(main))
        _init_repo(main)
        linked = tmp_path / "feature"
        self._git(main, "worktree", "add", "-q", "-b", "feature", str(linked))
        shutil.rmtree(main)

        self._assert_rejected(linked)


class TestListWorktrees:
    def test_lists_the_main_checkout_and_every_created_worktree(self, repo: Path) -> None:
        create_worktree(str(repo), "term_one")
        create_worktree(str(repo), "term_two")

        entries = list_worktrees(str(repo))

        paths = {e["worktree"] for e in entries if "worktree" in e}
        assert str(repo.resolve()) in paths
        assert worktree_path_for(str(repo), "term_one") in paths
        assert worktree_path_for(str(repo), "term_two") in paths

    def test_raises_outside_a_git_repository(self, tmp_path: Path) -> None:
        non_repo = tmp_path / "not-a-repo"
        non_repo.mkdir()
        with pytest.raises(WorktreeError):
            list_worktrees(str(non_repo))


class TestParseWorktreePath:
    def test_round_trips_against_worktree_path_for(self) -> None:
        repo_root = "/home/user/myrepo"
        terminal_id = "term_9f8e7d"
        path = worktree_path_for(repo_root, terminal_id)

        parsed = parse_worktree_path(path)

        assert parsed == (repo_root, terminal_id)

    def test_returns_none_for_a_path_outside_any_worktree_subdir(self) -> None:
        assert parse_worktree_path("/home/user/myrepo/src/pkg") is None

    def test_returns_none_for_none(self) -> None:
        assert parse_worktree_path(None) is None

    def test_returns_none_for_the_worktrees_dir_itself_with_no_terminal_segment(self) -> None:
        assert parse_worktree_path("/home/user/myrepo/.cao/worktrees/") is None

    def test_accepts_a_subdirectory_of_the_worktree(self) -> None:
        # tmux reports the pane's CURRENT directory (pane_current_path); a
        # worker that `cd`s into a subdirectory of its own worktree (very
        # likely) must still be recognized as worktree-backed at teardown,
        # or the worktree/branch leaks silently.
        assert parse_worktree_path("/home/user/myrepo/.cao/worktrees/term_x/extra") == (
            "/home/user/myrepo",
            "term_x",
        )
        assert parse_worktree_path("/home/user/myrepo/.cao/worktrees/term_x/deeply/nested/dir") == (
            "/home/user/myrepo",
            "term_x",
        )

    def test_resolves_the_innermost_worktree_under_nesting(self) -> None:
        # Older versions nested the worktree of a worker (terminal B) under
        # that of the worktree-backed supervisor that started it (terminal A):
        # <repo_root>/.cao/worktrees/A/.cao/worktrees/B. `rfind` (last
        # marker occurrence) must resolve to B's own (repo_root, terminal_id)
        # -- repo_root being A's worktree root -- not fail to parse (`find`,
        # first occurrence, would yield terminal_id "A/.cao/worktrees/B",
        # rejected for containing a path separator, leaking B).
        nested = "/home/user/myrepo/.cao/worktrees/term_a/.cao/worktrees/term_b"
        assert parse_worktree_path(nested) == (
            "/home/user/myrepo/.cao/worktrees/term_a",
            "term_b",
        )
