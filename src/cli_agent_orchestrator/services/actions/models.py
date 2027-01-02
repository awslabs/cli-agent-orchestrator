"""The shared values of an outward action: what is wanted, and what was measured.

An :class:`ActionIntent` says what someone wants to do. A :class:`Measurement` says what was read
about it. Neither holds policy (rules, grants), and nothing here formats output or sends anything.

A later approval is bound to one action by a fingerprint. That fingerprint is not built here: it
needs a frozen copy of what will be sent. Its inputs are fixed now, so that every caller keeps them
apart. They are encoded with a version and with framed (length-prefixed) fields, and a value that
is absent is encoded differently from an empty one:

* the canonical workplace, as CAO resolves it (``ActionIntent.workplace`` is only a selector);
* the operation (``kind``);
* the stable GitHub ids of the base repository, the push repository and the subject (the pull
  request or issue), not only their names, which can be changed. The read of GitHub fetches the
  id of the repository;
* the base ref and the destination ref;
* the expected old state of the destination: absent, or present at one object id;
* the base object id, where the operation has a base;
* the exact head object id;
* the exact bytes of the title and the body, and every option of the send;
* for an edit, also the text and the state that the person reviewed.

The digest of the rules, grants, action ids and retry counters are never part of it.
"""

from dataclasses import dataclass
from typing import Literal

GITHUB_HOST = "github.com"
MEASURED_KINDS = ("open_pr", "push_branch")
RESERVED_KINDS = ("comment", "edit_pr_text")

RefState = Literal["present", "absent", "unknown"]
Effect = Literal["incomplete", "blocker", "notice"]


@dataclass(frozen=True)
class Reason:
    """One stable ``code``. ``incomplete``: a fact is unknown. ``blocker``: this can't be sent."""

    code: str
    effect: Effect
    detail: str


class Unmeasured(Exception):
    """A fact that could not be read, with the reason to report instead of a guess."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.reason = Reason(code, "incomplete", detail)


@dataclass(frozen=True)
class ActionIntent:
    """``head`` is a local revision selector. ``title`` and ``body`` are exact, None if not given."""

    workplace: str
    kind: str
    host: str
    base_repo: str
    base_ref: str
    push_repo: str
    destination_ref: str
    head: str
    title: str | None = None
    body: str | None = None


BROAD_PATTERNS = ("bearer_token", "secret_assignment")
"""They match a word such as ``token`` and what follows it, so ordinary code matches too. A person
can look at it, so this asks. Every other pattern has the form of a key, and refuses."""


@dataclass(frozen=True)
class RemoteRef:
    state: RefState = "unknown"
    oid: str | None = None

    @property
    def tip(self) -> str | None:
        """The commit, but only of a ref that is there. An id with another state proves nothing."""
        return self.oid if self.state == "present" else None

    @property
    def is_known(self) -> bool:
        """There with a commit, or absent without one."""
        return self.tip is not None or self == RemoteRef("absent")


@dataclass(frozen=True)
class RemoteFacts:
    """What one read of GitHub established. The default is that nothing is known."""

    base: RemoteRef = RemoteRef()
    destination: RemoteRef = RemoteRef()
    pull_request: Literal["open", "none", "unknown"] = "unknown"
    reasons: tuple[Reason, ...] = ()
    repository_id: str | None = None
    """GitHub's own id of the repository. A name can be given to another one."""
    login: str | None = None
    """The account that asked, if the caller wanted to know."""


@dataclass(frozen=True)
class DiffFacts:
    """The change against the merge base. A line count is None if any file has none.

    An estimate of what GitHub will show: the same commits and committed attributes, but local
    git and not GitHub's own diff. ``renames_cut``: too many files to look for all renames.
    """

    files: int
    added: int | None
    deleted: int | None
    uncounted: tuple[str, ...]
    protected: tuple[str, ...]
    renames_cut: bool


@dataclass(frozen=True)
class Finding:
    """Where an outgoing commit or text adds a match. The matched text is never kept."""

    pattern: str
    source: Literal["file", "file_name", "commit", "title", "body", "target"]
    commit: str | None = None
    path: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class HistoryFacts:
    """Everything that would leave: ``commits`` is None when they were too many to count.

    ``before`` counts the matches that were in a file before its first outgoing change.
    ``reasons`` say what was not scanned.
    """

    commits: int | None
    protected: tuple[str, ...]
    findings: tuple[Finding, ...]
    before: int
    reasons: tuple[Reason, ...]


@dataclass(frozen=True)
class Measurement:
    reasons: tuple[Reason, ...]
    remote: RemoteFacts = RemoteFacts()
    head_oid: str | None = None
    base_oid: str | None = None
    base_source: Literal["github", "local"] | None = None
    base_selector: str | None = None
    fast_forward: bool | None = None
    diff: DiffFacts | None = None
    history: HistoryFacts | None = None
    findings: tuple[Finding, ...] = ()
    protected: tuple[str, ...] = ()
    scan_complete: bool = False
    intent: ActionIntent | None = None
    """What these facts were measured for. They say nothing about any other action."""

    @property
    def complete(self) -> bool:
        return not any(reason.effect == "incomplete" for reason in self.reasons)

    @property
    def scan(self) -> Literal["pattern_found", "no_pattern_match", "incomplete"]:
        """``no_pattern_match`` only if everything that would leave was scanned."""
        if self.findings:
            return "pattern_found"
        return "no_pattern_match" if self.scan_complete else "incomplete"
