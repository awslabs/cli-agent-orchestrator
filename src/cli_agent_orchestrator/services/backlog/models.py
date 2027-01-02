"""Backlog wire and projection types."""

import re
from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

from cli_agent_orchestrator.services.done_checks import (
    MAX_BRANCH_NAME,
    MAX_GITHUB_NUMBER,
    MAX_REPO_PATH,
    valid_branch,
    valid_github_repo,
    valid_repo_path,
)

Slug = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z0-9-]+$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:/-]{1,128}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Weight = Literal["light", "heavy"]
SliceOneState = Literal["waiting", "unknown", "queued", "ready", "done", "cancelled"]
# Only attempt rules produce "working". Slice 1's adapter stays the attempts-off state filter.
State = Literal["waiting", "unknown", "queued", "ready", "done", "cancelled", "working"]
AttemptRule = Literal[
    "attempt_conflict",
    "attempt_unverified",
    "attempt_stale",
    "attempt_delivered",
    "attempt_reserved",
    "attempt_active",
    "attempt_external",
]
Rule = Literal[
    "approval_required",
    "invalid_check",
    "source_unavailable",
    "dependency_pending",
    "parked",
    "active_hold",
    "ci_repo_wide",
    "github_pending",
    "eligible",
    "check_passed",
    "cancelled",
    AttemptRule,
]
Result = Literal["pass", "fail", "unknown"]
Health = Literal["healthy", "degraded"]
Reason = Literal[
    "invalid_intent",
    "item_exists",
    "unknown_item",
    "item_final",
    "group_empty",
    "already_approved",
    "invalid_check",
    "check_frozen",
    "check_changed",
    "acceptance_unavailable",
    "unknown_dependency",
    "dependency_cycle",
    "unknown_hold",
    "hold_refused",
    "invalid_hold_target",
    "stale_generation",
    "attempt_live",
    "source_degraded",
    "unknown_attempt",
    "attempt_active",
    "attempt_closed",
    "item_not_ready",
    "heavy_capacity",
    "conductor_changed",
    "task_refused",
    "no_worker_check",
    "launch_not_live",
    "not_own_item",
]
AttemptKind = Literal["task", "external"]
AttemptStatus = Literal["reserved", "active", "unverified", "stale", "delivered", "closed"]
OpenedBy = Literal["start", "late_assignment", "external"]
CloseReason = Literal[
    "external_closed",
    "operator_closed",
    "item_final",
    "reservation_expired",
    "task_released",
    "launch_ended",
    "task_held",
    "task_cancelled",
    "conductor_changed",
    "task_refused",
]
StatusReason = Literal[
    "ttl_expired",
    "source_unavailable",
    "unsupported_kind",
    "launch_null",
    "launch_missing",
    "launch_mismatch",
    "launch_stale",
    "launch_ended_row_kept",
    "task_held",
    "task_cancelled",
    "task_missing",
    "task_done",
]
Observed = Literal["live", "ended", "missing"]
# Slice 3 (3a-1): why a wake pass wrote no wake. The last three are the message path's (3b).
SkipReason = Literal[
    "pass_error",
    "db_busy",
    "projection_moved",
    "conductor_unbound",
    "conductor_spacing",
    "no_wake_ready",
    "outstanding_message",
    "wake_failing",
    "wake_stalled",
]
# Slice 3 (3a-2): why a ready item is late. The first wins when both hold.
LateReason = Literal["woken_not_started", "ready_too_long"]
# Every slice 2 kind name. `start` rows always carry their outcome, so none is ever pending.
SLICE2_KINDS = ("observe_attempt", "close_attempt", "start", "bind_conductor", "clear_conductor")
APPLIED_SLICE2_KINDS = frozenset(
    {"observe_attempt", "close_attempt", "bind_conductor", "clear_conductor"}
)
# 2c's agent kinds (§2.6). Every other kind is the local operator's alone.
CONDUCTOR_KINDS = frozenset(
    {
        "add",
        "propose",
        "set_check",
        "depend",
        "hold",
        "park",
        "release",
        "undepend",
        "unpark",
        "prioritise",
    }
)
WORKER_KINDS = frozenset({"propose", "hold", "release"})
MAX_LINEAGE_HOPS = 8
ITEM_FINAL = frozenset({"done", "cancelled"})
SOURCE_TTL_MS = 600_000
GITHUB_SOURCE_PREFIX = "github:"
GITHUB_TTL_MS = 3_600_000
GITHUB_CLOCK_SKEW_MS = 60_000
EPISODE_GRACE_MS = 600_000
DAY_MS = 86_400_000


def _segments(value: str) -> str:
    if "\x00" in value or any(part in ("", ".", "..") for part in value.split("/")):
        raise ValueError("invalid path segments")
    return value


Key = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:/-]+$"),
    AfterValidator(_segments),
]
ArtifactPath = Annotated[
    str, StringConstraints(min_length=1, max_length=1024), AfterValidator(_segments)
]


def _repo_path(value: str) -> str:
    if not valid_repo_path(value):
        raise ValueError("invalid repo path")
    return value


def _branch(value: str) -> str:
    if not valid_branch(value):
        raise ValueError("invalid branch name")
    return value


RepoPath = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_REPO_PATH), AfterValidator(_repo_path)
]
BranchName = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_BRANCH_NAME), AfterValidator(_branch)
]
CommitSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ArtifactCheck(Body):
    kind: Literal["artifact_present@1"]
    path: ArtifactPath
    sha256: Digest | None = None
    min_bytes: Annotated[int, Field(ge=0, le=2**63 - 1)] | None = None


class PersonCheck(Body):
    kind: Literal["person_accepted@1"]
    who: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    ask: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class GitCheck(Body):
    kind: Literal["git_contains@1"]
    repo: RepoPath
    commit: CommitSha
    # Absent means main. Bodies are dumped without None, so an absent ref stays absent.
    ref: BranchName | None = None


def _github_repo(value: str) -> str:
    if not valid_github_repo(value):
        raise ValueError("invalid GitHub repository")
    return value


GitHubNumber = Annotated[int, Field(ge=1, le=MAX_GITHUB_NUMBER)]


class GitHubCheck(Body):
    repo: Annotated[str, AfterValidator(_github_repo)]
    pr: GitHubNumber


class PRMergedCheck(GitHubCheck):
    kind: Literal["pr_merged@1"]
    base: BranchName | None = None

    def model_post_init(self, __context: object) -> None:
        if "base" in self.model_fields_set and self.base is None:
            raise ValueError("omit the base to use main")


class CIGreenCheck(GitHubCheck):
    kind: Literal["ci_green@1"]


class AllCheck(Body):
    all: Annotated[list["Check"], Field(min_length=1, max_length=16)]


class AnyCheck(Body):
    any: Annotated[list["Check"], Field(min_length=1, max_length=16)]


Check = ArtifactCheck | PersonCheck | GitCheck | PRMergedCheck | CIGreenCheck | AllCheck | AnyCheck
AllCheck.model_rebuild()
AnyCheck.model_rebuild()


class RegisterWorkplace(Body):
    slug: Slug
    root: Annotated[str, StringConstraints(min_length=1, max_length=4096)]


class Add(Body):
    kind: Literal["add", "propose"]
    key: Key
    title: Title
    group: Label | None = None
    priority: Annotated[int, Field(ge=-100, le=100)] = 0
    weight: Weight = "light"
    check: Check | None = None
    source_key: Key | None = None


class Approve(Body):
    kind: Literal["approve"]
    key: Key | None = None
    group: Label | None = None

    def model_post_init(self, __context: object) -> None:
        if (self.key is None) == (self.group is None):
            raise ValueError("one approval target required")


class ChangeCheck(Body):
    kind: Literal["set_check"]
    key: Key
    check: Check


class Cancel(Body):
    kind: Literal["cancel"]
    key: Key


class Dependency(Body):
    kind: Literal["depend", "undepend"]
    key: Key
    dependency_key: Key


class Priority(Body):
    kind: Literal["prioritise"]
    key: Key
    priority: Annotated[int, Field(ge=-100, le=100)]


class Park(Body):
    kind: Literal["park"]
    key: Key
    reason: Title


class Unpark(Body):
    kind: Literal["unpark"]
    key: Key


class ChangeWeight(Body):
    kind: Literal["set_weight"]
    key: Key
    weight: Weight


_GITHUB_WAIT = re.compile(r"(pr|issue):([^:]+):([1-9][0-9]{0,6}):([a-z]+)")
_GITHUB_WAIT_EVENTS = {"pr": {"merged", "review", "comment"}, "issue": {"closed", "comment"}}


def parse_github_wait(value: object) -> tuple[str, str, int, str] | None:
    match = _GITHUB_WAIT.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        return None
    kind, repo, number, event = match.groups()
    if event in _GITHUB_WAIT_EVENTS[kind] and valid_github_repo(repo):
        return kind, repo, int(number), event
    return None


class HoldIntent(Body):
    kind: Literal["hold"]
    key: Key
    who: Label
    on: Annotated[str, StringConstraints(min_length=1, max_length=133)]
    ask: Title
    return_days: Annotated[int, Field(ge=1, le=365)] | None = None

    def model_post_init(self, __context: object) -> None:
        if self.on == "none":
            return
        wait = parse_github_wait(self.on)
        if wait is not None and (self.who != "user" or wait[3] not in {"comment", "review"}):
            return
        if not self.on.startswith("item:") or self.return_days is not None:
            raise ValueError("invalid hold reference")
        KEY_ADAPTER.validate_python(self.on.removeprefix("item:"))


class Release(Body):
    kind: Literal["release"]
    key: Key
    hold_id: Digest


EpochMs = Annotated[int, Field(ge=0, le=2**63 - 1)]
Generation = Annotated[int, Field(ge=1, le=2**63 - 1)]


# The fields that 2.8.0 doesn't know. It refuses stored facts that have one, so they are kept apart.
NEWER_PR_FIELDS = frozenset({"changes_requested_at", "ours"})


class GitHubPullRequest(Body):
    pr: GitHubNumber
    state: Literal["open", "closed", "merged"]
    base: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
    head: CommitSha
    ci: Literal["green", "red", "red_shared", "pending", "incomplete"] | None = None
    review_at: EpochMs | None = None
    comment_at: EpochMs | None = None
    # The newest request for changes that still stands on ``head``. None says there is none, or
    # that the reader can't tell.
    changes_requested_at: EpochMs | None = None
    # False when somebody else has to fix it. None when the reader doesn't say.
    ours: bool | None = None

    def model_post_init(self, __context: object) -> None:
        if "ci" in self.model_fields_set and self.ci is None:
            raise ValueError("omit unknown CI")


class GitHubIssue(Body):
    issue: GitHubNumber
    state: Literal["open", "closed"]
    comment_at: EpochMs | None = None


class GitHubFacts(Body):
    prs: Annotated[list[GitHubPullRequest], Field(max_length=80)] = Field(default_factory=list)
    issues: Annotated[list[GitHubIssue], Field(max_length=40)] = Field(default_factory=list)

    def model_post_init(self, __context: object) -> None:
        if len({pr.pr for pr in self.prs}) != len(self.prs):
            raise ValueError("duplicate GitHub pull request")
        if len({issue.issue for issue in self.issues}) != len(self.issues):
            raise ValueError("duplicate GitHub issue")


class ObserveSource(Body):
    kind: Literal["observe_source"]
    source_key: Key
    source_generation: Generation
    source_health: Health
    facts: GitHubFacts | None = None
    unchanged_since: Generation | None = None

    @property
    def confirms_github(self) -> bool:
        return self.facts is not None or self.unchanged_since is not None

    def model_post_init(self, __context: object) -> None:
        for field_name in {"facts", "unchanged_since"} & self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError("GitHub observation fields cannot be null")
        if not self.confirms_github:
            return
        if not self.source_key.startswith(GITHUB_SOURCE_PREFIX) or not valid_github_repo(
            self.source_key.removeprefix(GITHUB_SOURCE_PREFIX)
        ):
            raise ValueError("invalid GitHub source")
        if self.facts is not None and (
            self.unchanged_since is not None or self.source_health != "healthy"
        ):
            raise ValueError("conflicting GitHub observation fields")


class ObserveAttempt(Body):
    kind: Literal["observe_attempt"]
    key: Key
    source_key: Key
    source_generation: Annotated[int, Field(ge=1, le=2**63 - 1)]
    external_ref: Key
    observation: Literal["open", "closed"]


class CloseAttempt(Body):
    kind: Literal["close_attempt"]
    key: Key
    attempt_id: Digest


class BindConductor(Body):
    # Internal intent. The conductor route resolves the launch; a client never supplies one.
    kind: Literal["bind_conductor"] = "bind_conductor"
    terminal_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}$")]
    launch_id: Annotated[int, Field(ge=1, le=2**63 - 1)]
    selector: Literal["session", "terminal_id"]


class ClearConductor(Body):
    kind: Literal["clear_conductor"] = "clear_conductor"


class StartBody(Body):
    expected_output: Annotated[str, StringConstraints(min_length=1, max_length=2000)]


class ConductorBody(Body):
    session: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,128}$")] | None = None
    terminal_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{8}$")] | None = None

    def model_post_init(self, __context: object) -> None:
        if (self.session is None) == (self.terminal_id is None):
            raise ValueError("one conductor selector required")


class Start(Body):
    # Internal intent. Only a digest of the brief is kept, never its text.
    kind: Literal["start"] = "start"
    item_id: str
    expected_output_sha256: Digest


class AcceptBody(Body):
    check_hash: Digest


class Accept(AcceptBody):
    # Internal intent. Only the dedicated operator route can construct it.
    kind: Literal["accept"] = "accept"
    item_id: str


PublicIntent = Annotated[
    Add
    | Approve
    | ChangeCheck
    | Cancel
    | Dependency
    | Priority
    | Park
    | Unpark
    | ChangeWeight
    | HoldIntent
    | Release
    | ObserveSource,
    Field(discriminator="kind"),
]
AttemptIntent = ObserveAttempt | CloseAttempt
AnyPublicIntent = Annotated[
    Add
    | Approve
    | ChangeCheck
    | Cancel
    | Dependency
    | Priority
    | Park
    | Unpark
    | ChangeWeight
    | HoldIntent
    | Release
    | ObserveSource
    | ObserveAttempt
    | CloseAttempt,
    Field(discriminator="kind"),
]
Intent = PublicIntent | AttemptIntent | Accept | BindConductor | ClearConductor | Start
INTENT_ADAPTER = TypeAdapter(PublicIntent)
ATTEMPT_INTENT_ADAPTER = TypeAdapter(AnyPublicIntent)
KEY_ADAPTER = TypeAdapter(Key)
SLUG_ADAPTER = TypeAdapter(Slug)
DIGEST_ADAPTER = TypeAdapter(Digest)
IDEMPOTENCY_ADAPTER = TypeAdapter(IdempotencyKey)
STATE_ADAPTER = TypeAdapter(SliceOneState)
ATTEMPT_STATE_ADAPTER = TypeAdapter(State)


def parse_intent(raw: object) -> PublicIntent:
    return INTENT_ADAPTER.validate_python(raw)


def parse_any_intent(raw: object) -> PublicIntent | AttemptIntent:
    """Parse with the attempt kinds. Used only while attempts are active."""
    return ATTEMPT_INTENT_ADAPTER.validate_python(raw)


@dataclass(frozen=True)
class Principal:
    identity: str
    trust: Literal["advisory", "authenticated", "system"]
    channel: Literal["http", "system"]


LOCAL_OPERATOR = Principal("local-operator", "advisory", "http")
AGENT_PREFIX = "launch:"


def agent_principal(launch_id: int) -> Principal:
    """An agent's advisory principal, named by its launch: terminal ids are reused."""
    return Principal(f"{AGENT_PREFIX}{launch_id}", "advisory", "http")


def agent_launch(principal: Principal) -> int | None:
    """The launch an agent principal names, or None for the operator and IdP callers."""
    if principal.channel != "http" or not principal.identity.startswith(AGENT_PREFIX):
        return None
    text = principal.identity.removeprefix(AGENT_PREFIX)
    return int(text) if text.isascii() and text.isdecimal() else None


SYSTEM = Principal("system", "system", "system")


@dataclass(frozen=True)
class Workplace:
    slug: str
    root: str
    root_device: int
    root_inode: int
    input_revision: int
    refresh_id: str | None
    computed_at: int | None
    duration_ms: int | None
    heartbeat_at: int | None


@dataclass(frozen=True)
class Item:
    item_id: str
    key: str
    title: str
    group: str | None
    priority: int
    weight: Weight
    check: dict | None
    source_key: str | None
    created_by: str
    created_at: int
    version: int = 1
    check_hash: str | None = None
    approved_at: int | None = None
    approved_by: str | None = None
    approval_trust: str | None = None
    park_reason: str | None = None


@dataclass(frozen=True)
class GitHubRecord:
    facts_generation: int
    confirmed_generation: int | None
    facts: GitHubFacts


@dataclass(frozen=True)
class Source:
    generation: int
    health: Health
    observed_at: int
    github: GitHubRecord | None = None

    @property
    def github_confirmed(self) -> bool:
        return self.github is not None and self.github.confirmed_generation == self.generation

    def available(self, now: int) -> bool:
        if self.github_confirmed:
            return self.health == "healthy" and (
                now - GITHUB_TTL_MS < self.observed_at <= now + GITHUB_CLOCK_SKEW_MS
            )
        return self.health == "healthy" and now < self.observed_at + SOURCE_TTL_MS


@dataclass(frozen=True)
class Hold:
    hold_id: str
    item_id: str
    who: str
    ask: str
    referenced_item_id: str | None
    created_by: str
    created_at: int
    returns_at: int | None
    closed_at: int | None = None
    ref: str | None = None
    filed_at: int | None = None


@dataclass(frozen=True)
class Projection:
    state: State
    rule: Rule
    ready_since: int | None = None
    episode_id: str | None = None
    suspended_at: int | None = None
    done_at: int | None = None
    cancelled_at: int | None = None
    check_result: Result | None = None
    check_event_id: str | None = None
    dependency_ids: tuple[str, ...] = ()
    hold_ids: tuple[str, ...] = ()
    recheck_hold_id: str | None = None


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    item_id: str
    kind: AttemptKind
    status: AttemptStatus
    opened_by: OpenedBy
    weight: Weight
    actor: str
    trust: str
    opened_at: int
    version: int = 1
    task_id: str | None = None
    request_id: str | None = None
    task_check_hash: str | None = None
    assignment_id: str | None = None
    assigned_at: int | None = None
    worker_launch_id: int | None = None
    conductor_launch_id: int | None = None
    reserved_until: int | None = None
    activated_at: int | None = None
    verified_launch: bool = False
    source_key: str | None = None
    external_ref: str | None = None
    source_generation: int | None = None
    observed_at: int | None = None
    expires_at: int | None = None
    closed_at: int | None = None
    status_reason: str | None = None
    close_reason: str | None = None
    ready_since_at_open: int | None = None
    episode_id_at_open: str | None = None

    @property
    def live(self) -> bool:
        return self.closed_at is None


@dataclass(frozen=True)
class Pending:
    request_id: str
    intent: Intent | None
    principal: Principal
    received_at: int


@dataclass
class Snapshot:
    workplace: Workplace
    items: dict[str, Item] = field(default_factory=dict)
    projections: dict[str, Projection] = field(default_factory=dict)
    dependencies: dict[str, set[str]] = field(default_factory=dict)
    holds: dict[str, Hold] = field(default_factory=dict)
    sources: dict[str, Source] = field(default_factory=dict)
    pending: list[Pending] = field(default_factory=list)
    # None while attempts are off. Otherwise live attempts plus rows named by pending closes.
    attempts: dict[str, Attempt] | None = None
    external_ttl_ms: int = 0
    # 2c, read only with agent principals on: group receipts (actor, trust) by group, and the
    # live bound conductor launch. Inheritance and worker holds read them at application.
    group_approvals: dict[str, tuple[str, str]] = field(default_factory=dict)
    conductor_launch: int | None = None
