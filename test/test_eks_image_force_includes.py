"""The EKS wheel builder must receive every source Hatchling force-includes."""

import re
import shlex
import tomllib
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]


def _builder_copies(root: Path) -> list[tuple[PurePosixPath, PurePosixPath]]:
    """Resolve the builder stage's shell-form COPY sources and wheel-relative targets."""
    dockerfile = (root / "examples/deploy/eks/Dockerfile").read_text()
    stages = re.split(r"^FROM[ \t]+", dockerfile, flags=re.MULTILINE | re.IGNORECASE)
    builder = next(stage for stage in stages[1:] if stage.splitlines()[0].endswith(" AS builder"))

    copies = []
    for instruction in re.findall(r"^COPY[ \t]+(.+)$", builder, re.MULTILINE | re.IGNORECASE):
        *sources, target = shlex.split(instruction)
        for name in sources:
            source = PurePosixPath(name)
            destination = PurePosixPath(target)
            if target.endswith("/") and (root / source).is_file():
                destination /= source.name
            copies.append((source, destination))
    return copies


def _matches_pattern(path: PurePosixPath, pattern: str) -> bool:
    """Match the root-relative patterns and leading/trailing globstars in this context."""
    if pattern.startswith("**/"):
        return path.match(pattern.removeprefix("**/"))
    if pattern.endswith("/**"):
        return PurePosixPath(pattern.removesuffix("/**")) in path.parents
    return len(path.parts) == len(PurePosixPath(pattern).parts) and path.match(pattern)


def _included_in_context(path: PurePosixPath, dockerignore: str) -> bool:
    """Apply rules in order to the path and its parents. The last match wins."""
    included = True
    for line in dockerignore.splitlines():
        rule = line.strip()
        if not rule or rule.startswith("#"):
            continue
        pattern = rule.removeprefix("!").strip("/")
        if any(_matches_pattern(candidate, pattern) for candidate in (path, *path.parents)):
            included = rule.startswith("!")
    return included


def test_eks_builder_copies_wheel_force_includes():
    with (ROOT / "pyproject.toml").open("rb") as config_file:
        wheel = tomllib.load(config_file)["tool"]["hatch"]["build"]["targets"]["wheel"]
    copies = _builder_copies(ROOT)
    dockerignore = (ROOT / ".dockerignore").read_text()

    for name in wheel.get("force-include", {}):
        path = PurePosixPath(name)
        assert any(
            path.is_relative_to(source) and target / path.relative_to(source) == path
            for source, target in copies
        ), f"EKS builder must COPY wheel force-include source {name} to the same relative path"
        assert _included_in_context(
            path, dockerignore
        ), f".dockerignore excludes wheel force-include source {name} from the EKS build context"
