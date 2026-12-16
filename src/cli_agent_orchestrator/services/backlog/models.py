"""Backlog wire and projection types."""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

Slug = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z0-9-]+$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
IdempotencyKey = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:/-]{1,128}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Weight = Literal["light", "heavy"]
State = Literal["waiting", "unknown", "queued", "ready", "done", "cancelled"]
Rule = Literal[
    "approval_required",
    "invalid_check",
    "source_unavailable",
    "dependency_pending",
    "parked",
    "active_hold",
    "eligible",
    "check_passed",
    "cancelled",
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
]
ITEM_FINAL = frozenset({"done", "cancelled"})
SOURCE_TTL_MS = 600_000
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


class AllCheck(Body):
    all: Annotated[list["Check"], Field(min_length=1, max_length=16)]


class AnyCheck(Body):
    any: Annotated[list["Check"], Field(min_length=1, max_length=16)]


Check = ArtifactCheck | PersonCheck | AllCheck | AnyCheck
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
        if not self.on.startswith("item:") or self.return_days is not None:
            raise ValueError("invalid hold reference")
        KEY_ADAPTER.validate_python(self.on.removeprefix("item:"))


class Release(Body):
    kind: Literal["release"]
    key: Key
    hold_id: Digest


class ObserveSource(Body):
    kind: Literal["observe_source"]
    source_key: Key
    source_generation: Annotated[int, Field(ge=1, le=2**63 - 1)]
    source_health: Health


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
Intent = PublicIntent | Accept
INTENT_ADAPTER = TypeAdapter(PublicIntent)
KEY_ADAPTER = TypeAdapter(Key)
SLUG_ADAPTER = TypeAdapter(Slug)
DIGEST_ADAPTER = TypeAdapter(Digest)
IDEMPOTENCY_ADAPTER = TypeAdapter(IdempotencyKey)
STATE_ADAPTER = TypeAdapter(State)


def parse_intent(raw: object) -> PublicIntent:
    return INTENT_ADAPTER.validate_python(raw)


@dataclass(frozen=True)
class Principal:
    identity: str
    trust: Literal["advisory", "authenticated", "system"]
    channel: Literal["http", "system"]


LOCAL_OPERATOR = Principal("local-operator", "advisory", "http")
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
class Source:
    generation: int
    health: Health
    observed_at: int

    def available(self, now: int) -> bool:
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
