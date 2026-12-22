"""SHA-256 manifest of protected evaluator files, taken from a trusted tree before candidates run."""

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path, PurePath


class IntegrityError(RuntimeError):
    """A protected file is unsafe, missing, or no longer matches its digest."""


class EvaluatorManifest:
    """Digests of protected evaluator files in a trusted tree; :meth:`verify` checks a copy.

    Take the manifest from the source repo before any candidate runs, and verify each
    candidate's checkout against it. Digests taken in a checkout would trust whatever git or
    a candidate wrote there.

    :param trusted_root: tree to hash the protected files in, such as the source repo.
    :param paths: protected files, relative to ``trusted_root``.
    :raises IntegrityError: if ``paths`` is empty, or a path is absolute, holds ``..``,
        passes through a symlink, is missing, or is not a regular file.
    """

    def __init__(self, trusted_root: Path, paths: Iterable[str | Path]) -> None:
        """Hash every protected path now, before candidates run; the class lists the parameters."""
        self.root = Path(trusted_root).resolve()
        self.digests = {str(rel): _digest(self.root, rel) for rel in paths}
        if not self.digests:
            raise IntegrityError("a manifest must protect at least one file")

    def verify(self, root: Path) -> None:
        """Hash every protected file under ``root`` and compare it with its trusted digest.

        :param root: tree to check, such as a candidate checkout or the trusted root itself.
        :raises IntegrityError: if a file differs, is missing, or was replaced by a symlink or
            a non-regular file, or a folder on its path by a symlink.
        """
        for rel, digest in self.digests.items():
            if _digest(Path(root), rel) != digest:
                raise IntegrityError(f"{rel}: differs in {root} from the trusted copy")


def _digest(root: Path, rel: str | Path) -> str:
    """Hash one protected file, reached without following any symlink.

    :param root: tree that holds the file.
    :param rel: path relative to ``root``.
    :returns: the SHA-256 hex digest.
    :raises IntegrityError: if the path is absolute, holds ``..``, passes through a
        symlink (a loop included), or does not end at a regular file.
    """
    parts = PurePath(rel).parts
    if not parts or PurePath(rel).is_absolute() or ".." in parts:
        raise IntegrityError(f"{rel}: not a plain relative path inside {root}")
    nofollow = os.O_RDONLY | os.O_NOFOLLOW
    try:
        # Open one name at a time, relative to the folder opened before it. O_NOFOLLOW
        # refuses a symlinked folder or file in the same call that opens it, so no swap
        # fits between a check and the read; O_NONBLOCK keeps a FIFO from hanging it.
        fd = os.open(root, nofollow | os.O_DIRECTORY)
        for i, part in enumerate(parts, 1):
            flags = nofollow | (os.O_NONBLOCK if i == len(parts) else os.O_DIRECTORY)
            try:
                child = os.open(part, flags, dir_fd=fd)
            finally:
                os.close(fd)
            fd = child
    except OSError as exc:
        raise IntegrityError(f"{rel}: cannot open without a symlink ({exc.strerror})") from exc
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise IntegrityError(f"{rel}: not a regular file")
    with os.fdopen(fd, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()
