"""Start git for GitHub: over https, with the user's own ``gh`` as the only login helper.

Git runs in the empty folder of :class:`LocalRepository`. So no setting, hook or ``.netrc`` of the user
counts, nothing asks for a password, and CAO never sees the token.
"""

import shlex
import tempfile
from pathlib import Path

from cli_agent_orchestrator.services.actions.git_facts import LocalRepository
from cli_agent_orchestrator.services.actions.github_facts import QUIET_GH
from cli_agent_orchestrator.services.actions.models import GITHUB_HOST, Unmeasured
from cli_agent_orchestrator.services.actions.text import HIDDEN, find_patterns, quoted
from cli_agent_orchestrator.utils.git import GitFailure

TIMEOUT_SECONDS = 600.0
_REAL_HOME = "CAO_ACT_HOME"
_OPTIONS = (
    *("-c", "http.followRedirects=false"),
    *("-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30"),
    # Git would name every branch of the clone that the objects are borrowed from.
    *("-c", "core.alternateRefsCommand=exit 0 #"),
)


def _environment(home: str) -> dict[str, str]:
    """``home`` is an empty folder: git would use a ``.netrc`` before it asks ``gh``."""
    return {
        "GIT_ALLOW_PROTOCOL": "https",
        "GIT_ASKPASS": "",  # Without it, git starts SSH_ASKPASS.
        "HOME": home,
        _REAL_HOME: str(Path.home()),
        **QUIET_GH,
    }


def fetch_branch(
    repository: LocalRepository, repo: str, branch: str, gh: str, known: str | None
) -> str:
    """Get ``branch`` of ``repo`` into this repository's own folder, and return its commit.

    Only for a private repository. GitHub is told ``known`` and its history, and no other commit that is here.
    """
    helper = f'!HOME="${_REAL_HOME}" {shlex.quote(gh)} auth git-credential'
    address = f"https://{GITHUB_HOST}/{repo}.git"
    if known:
        repository.mark(known)
    with tempfile.TemporaryDirectory(prefix="cao-act-home-") as home:
        outcome = repository.run(
            ("fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance")
            + ("--no-recurse-submodules", address, f"+refs/heads/{branch}:refs/cao/fetched"),
            options=(*_OPTIONS, "-c", f"credential.https://{GITHUB_HOST}.helper={helper}"),
            environment=_environment(home),
            timeout=TIMEOUT_SECONDS,
        )
    if isinstance(outcome, GitFailure):
        raise Unmeasured("fetch_failed", f"git fetch did not finish: {outcome.kind}")
    if outcome.returncode != 0:
        said = outcome.stderr.decode("utf-8", "replace").strip().split("\n")[-1]
        detail = f"git fetch failed with exit code {outcome.returncode}: "
        detail += HIDDEN if find_patterns(said) else quoted(said)
        raise Unmeasured("fetch_failed", detail)
    return repository.fetched()
