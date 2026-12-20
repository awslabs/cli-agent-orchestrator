"""SHA-256 manifest of protected evaluator files, taken before candidates change anything."""

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path


class IntegrityError(RuntimeError):
    """A protected file is unsafe, missing, or no longer matches its digest."""


class EvaluatorManifest:
    """Digests of protected evaluator files; :meth:`verify` fails closed on any change.

    :param project_root: root that every protected path must stay inside.
    :param paths: protected files, relative to ``project_root``.
    :raises IntegrityError: if ``paths`` is empty, or a path escapes the root, is
        missing, is a symlink, or is not a regular file.
    """

    def __init__(self, project_root: Path, paths: Iterable[str | Path]) -> None:
        """Hash every protected path now, before candidates run; the class lists the parameters."""
        self.root = Path(project_root).resolve()
        self.digests = {str(rel): self._digest(rel) for rel in paths}
        if not self.digests:
            raise IntegrityError("a manifest must protect at least one file")

    def verify(self) -> None:
        """Hash every protected file again and compare it with its digest.

        :raises IntegrityError: if a file was modified, deleted, or replaced by a
            symlink or a non-regular file.
        """
        for rel, digest in self.digests.items():
            if self._digest(rel) != digest:
                raise IntegrityError(f"{rel}: modified since the manifest was taken")

    def _digest(self, rel: str | Path) -> str:
        """Hash one protected file without following a symlink.

        :param rel: path relative to the root.
        :returns: the SHA-256 hex digest.
        :raises IntegrityError: if the path escapes the root or is not a regular file.
        """
        path = self.root / rel
        if not path.resolve().is_relative_to(self.root):
            raise IntegrityError(f"{rel}: escapes the project root {self.root}")
        try:
            # O_NOFOLLOW refuses a symlink in the same call that opens the file, so no swap
            # fits between a check and the read; O_NONBLOCK keeps a FIFO from hanging it.
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise IntegrityError(f"{rel}: cannot open as a regular file ({exc.strerror})") from exc
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise IntegrityError(f"{rel}: not a regular file")
        with os.fdopen(fd, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").hexdigest()
