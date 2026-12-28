//! The static run-policy table: what the TUI offers, and how (issue #321).
//!
//! One row per leaf command of the CAO Click tree — **162 of them** — each classified `InApp`,
//! `Handoff`, or `Hidden`. Three infallible lookups read that table and nothing else.
//!
//! # No I/O, and that is the security property (SR-1)
//!
//! No HTTP, no subprocess, no file reads, at build time or run time. There is no injection
//! surface because there is no input channel: the table is a compile-time constant. Stated as a
//! requirement rather than an observation, so a later change that reads the classification from
//! disk or the network is visibly a *security* change and not a refactor.
//!
//! # Why the table exists at all (FR-1.3)
//!
//! The superseded TUI built its catalog by **scraping `cao ... --help`**. That is design defect
//! #1 of the three motivating this rewrite: Click renders `--agents` and `--provider` as bare
//! `TEXT`, not `Choice`, so scraped help yields `choices=None` and a picker becomes structurally
//! impossible to build. The rows below were produced by walking `cli_agent_orchestrator.cli.main:cli`
//! programmatically — the enumeration is of the command *tree*, never of its help output.
//!
//! # Why [`CommandId`] is an enum and not a map key (FR-4.2)
//!
//! This is the load-bearing decision in the module, and it is about a failure mode rather than
//! about ergonomics.
//!
//! `project.md` affirms that an unclassified CAO command **defaults to HIDE**, so an unvetted
//! command cannot appear half-working in the front door. There are two ways to implement that
//! default:
//!
//! - A `HashMap<String, Policy>` plus `unwrap_or(Policy::Hidden)`. A new command then hides
//!   itself **silently**, at run time, and nobody is told. The affirmed rule survives as a
//!   convention that happens to hold.
//! - An enum with one variant per command, and an exhaustive `match`. A new command **fails to
//!   compile** until a human classifies it.
//!
//! The second is what is implemented. [`entry`] carries no `_` arm, deliberately: a fallback arm
//! would restore exactly the silence the enum exists to remove. `HIDE-by-default` is therefore a
//! property the compiler enforces, not a branch that chooses it.
//!
//! # What that mechanism does NOT catch
//!
//! An exhaustive match catches a **missing** classification and never a **wrong** one, and that
//! is not hypothetical here: `memory compact` and `memory heal` were classified HANDOFF during
//! design, compiled perfectly, and were wrong — only human review caught them. Both are HIDE
//! below.
//!
//! Two things follow, and both are in the code rather than in this comment:
//!
//! - Every `Handoff` row carries a **required reason** ([`Command::handoff_reason`], BR-4/VR-1),
//!   so the justification sits where a reviewer reads it.
//! - Every `Hidden` row carries its reason as a trailing comment, for the same purpose. There is
//!   no field for it because the design gives `Command` a *handoff* reason specifically; a
//!   general-purpose reason field would blur what BR-4 makes mandatory.
//!
//! # Infallible, and defining no error type (INV-3)
//!
//! All three public functions are infallible. `team.md` affirms `thiserror` for crate-internal
//! error types and `anyhow` at integration boundaries; **neither applies here** — this module is
//! not a boundary and has no fallible operation. Adding a variant to [`crate::error::TuiError`]
//! for it would be dead code, and a fallible signature would force six consumers to handle a
//! case that cannot occur. `unwrap`/`expect` do not appear either: there is nothing to unwrap.

use std::vec::Vec;

/// The number of leaf commands in the CAO Click tree.
///
/// **162 as of this merged branch.** Successive changes brought relationship, workflow, approval,
/// agent-orchestration, vault-maintenance, fleet, and worker leaves that this table did not know
/// about. They were caught by `test/test_command_catalog_matches_click.py` rather than by review,
/// several only in CI,
/// because CI tests the PR MERGED against `main` while a local run only sees the branch. That is
/// the guard doing exactly what it exists for repeatedly.
///
/// The third was `cao workflow approve`, added to `main` by PR #650 (issue #583 Bolt 2, commit
/// `8852d26`) while this branch was open. It is HIDE, per the same unclassified-command default:
/// approving a plan identifier authorises later runs, which is not something the TUI's front door
/// should offer. Note that this one arrived as a *single* leaf rather than a group of four, which
/// is worth recording because it is the case a reviewer eyeballing a diff is least likely to
/// notice — the count moves by one and every other number in the file stays plausible.
///
/// `cao workflow step` (issue #640) is another command this guard caught before review did. It is
/// HIDE. PR #699 adds `workflow create` and `workflow update`; both are also HIDE.
///
/// The four `cao workflow *` leaves — `runs`, `wait`, `result`, `events` — arrived with PR #525
/// (issue #505, commit `e2e6318`). The four `cao memory relationships *` leaves were added by
/// PR #524 (issue #511, commit `8e8695a`, 2026-08-03) and landed on `main` before this branch
/// merged it — and this table was never updated, so the TUI simply did not know they existed. That
/// is the exact silence `CommandId`'s docs claim the closed enum eliminated: the enum makes an
/// *unclassified variant* a compile error, but nothing made a *missing* variant anything at all.
/// `test/test_command_catalog_matches_click.py` now walks the live Click tree and fails on the
/// difference, which is the check that was absent. (Reported by review on PR #547.)
///
/// Six more arrived the same way with issue **#616**: `cao agent {assign, cancel, handoff,
/// result, send-message, status}`, a CLI escape hatch for in-session orchestration for when a
/// terminal's `cao-mcp-server` connection dies. All six are HIDE, per the same mandated default —
/// none has been deliberately reviewed for IN-APP or HANDOFF yet, and `handoff` in particular
/// blocks for up to an hour, which a reviewer will want to weigh before offering it in-pane. That
/// takes the merged catalog from 75 to 81, and the distribution from 24/18/33 to 24/18/39.
///
/// Nine more arrived with **CAO on EKS v2**: `cao fleet {status, shutdown}` and `cao worker
/// {list, status, send, sessions, attach, logs, release}`. All nine are HIDE, and here the default
/// is doing real work rather than deferring a decision. Every one of them talks to a **remote**
/// cluster's worker broker over HTTP, addressed by two environment variables the TUI does not set
/// and cannot see the value of; a pane that offered them would offer commands that fail with "No
/// fleet configured" on every machine that has not exported them. `cao fleet shutdown` also
/// deletes other people's running agent sessions, and `cao worker attach` is an interactive
/// read/send loop with no terminal semantics — two more things a reviewer should weigh before any
/// of this reaches navigation. In the merged catalog that moves the count from 81 to 90 and the
/// distribution from 24/18/39 to 24/18/48. With `cao workflow step` on top, the merged branch is
/// 24/18/49 = **91**.
///
/// The count below the four additions was **61, not the 60 the design records** — and the discrepancy is a prediction coming true
/// rather than a defect. `business-logic-model.md` wrote that `cao tui` was "absent from the
/// table … `skeleton-wheel-bundle` adds the subcommand"; Bolt 1 then added it. The affirmed
/// distribution of 33/5/22 no longer summed, so `cao tui` was classified — HIDE, because the TUI
/// must not offer itself — giving **33 IN-APP / 5 HANDOFF / 23 HIDE = 61**. Recorded here
/// because a reader comparing the design's 60 against this 61 would otherwise suspect drift.
/// (#321)
// Local launch-decision controls add fifteen hidden commands.
const COMMAND_COUNT: usize = 162;

/// What the TUI does with a command.
///
/// A **closed** three-variant enum. A fourth state — "offer with a warning", say — would have to
/// be handled at every match site in `renderer`, `guided-flow`, and `results-pane`, and the
/// run-policy decision was made per command by the operator rather than deferred to run time.
/// (#321)
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Policy {
    /// Run captured; render the output in the results pane.
    InApp,
    /// Drive the terminal backend so the command runs on real stdio in a **new** window.
    ///
    /// The new window is not a detail: `project.md` mandates that a hand-off must leave the TUI
    /// running, and both Python backends violate that by construction today
    /// (`tmux_backend.attach_session` blocks, `herdr_backend.attach_session` calls `os.execvp`).
    /// (#321)
    Handoff,
    /// Not offered in the TUI at all.
    ///
    /// FR-4.3 requires hidden commands be **absent from navigation**, not greyed out — which is
    /// why [`commands`] filters them rather than marking them.
    Hidden,
}

/// The shape of a parameter's value.
///
/// Two variants because the Click tree yields exactly these two shapes. **A `Choice` variant is
/// deliberately absent.** Enumerated choices for `--agents` and `--provider` come from
/// `GET /agents/profiles` and `GET /agents/providers` at run time (ADR-02), never from this
/// static table. A `Choice` here would invite precisely the baked-in-choices pattern that
/// produced `choices=None` in the predecessor. (#321)
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ParamKind {
    /// Takes a value.
    Text,
    /// Boolean presence.
    Flag,
}

/// One parameter, mirroring the CLI's own declaration.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Param {
    /// **The CLI's exact spelling** — `--agents`, not "Agents" and not "agents" (BR-8).
    ///
    /// A display label may be prettified; the value that reaches `SessionParams` may not. A
    /// renamed parameter is a request the CLI rejects.
    ///
    /// A name with **no `--` prefix is a positional argument**, which is how `cao launch`'s
    /// trailing `message` appears (BR-9). Callers building an argv must place those by position
    /// and must not invent a flag for them.
    pub name: &'static str,
    /// Whether the CLI requires it. For `cao launch` this is true for `--agents` and nothing
    /// else — marking a second parameter required would block runs the CLI accepts (FR-2.2).
    pub required: bool,
    /// Value shape.
    pub kind: ParamKind,
}

/// A catalog row as callers see it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Command {
    /// The generated variant naming this row.
    pub id: CommandId,
    /// The Click group, e.g. `session`. `None` for a top-level leaf such as `cao launch`.
    pub parent: Option<&'static str>,
    /// The leaf token, e.g. `list`.
    pub leaf_name: &'static str,
    /// The command's own one-line help, for display.
    pub summary: &'static str,
    /// The classification.
    pub policy: Policy,
    /// The parameter set, in the order the CLI declares it. Empty for many commands.
    pub params: &'static [Param],
    /// **Mandatory when `policy == Policy::Handoff`** (BR-4, VR-1); `None` otherwise.
    ///
    /// `Option` in the type rather than `Handoff { reason: &'static str }`, which *would* have
    /// been compiler-enforced. The trade-off is deliberate and recorded rather than accidental:
    /// a payload-carrying variant stops [`Policy`] being a plain comparable enum, and the many
    /// call sites that only test *which* variant it is would all have to destructure. The cost
    /// is that BR-4 is a review rule (VR-1, guarded by a test) instead of a compile rule. (#321)
    pub handoff_reason: Option<&'static str>,
}

/// Every leaf command, in display order.
///
/// **Order is by parent group, then leaf name** — the eight top-level leaves first, then each
/// Click group contiguously. Not alphabetical across the flattened set, which would scatter
/// `session list` away from `session status`; an operator scanning for session commands expects
/// them adjacent.
///
/// The length lives in the **type**, so a list that has drifted from [`COMMAND_COUNT`] is a
/// compile error at this item rather than a short navigation list at run time. (#321)
///
/// `pub(crate)` since Bolt 3: `server-client`'s route-table tests walk it to assert that every
/// IN-APP command has a route and that no HANDOFF or HIDE command does. Deriving that set any
/// other way would mean re-listing 162 commands in a second place, which is a worse trade than
/// widening the visibility of a compile-time constant. Still crate-private — no consumer outside
/// this crate exists, and the table is not a public API. (#321)
pub(crate) const DISPLAY_ORDER: [CommandId; COMMAND_COUNT] = [
    CommandId::Info,
    CommandId::Init,
    CommandId::Install,
    CommandId::Launch,
    CommandId::McpServer,
    CommandId::Shutdown,
    CommandId::Tui,
    CommandId::Update,
    CommandId::ActCheck,
    CommandId::ActRules,
    CommandId::AgentAssign,
    CommandId::AgentCancel,
    CommandId::AgentHandoff,
    CommandId::AgentResult,
    CommandId::AgentSendMessage,
    CommandId::AgentStatus,
    CommandId::ConfigGet,
    CommandId::ConfigList,
    CommandId::ConfigPath,
    CommandId::ConfigSet,
    CommandId::DecisionsDisable,
    CommandId::DecisionsEnable,
    CommandId::DecisionsExclude,
    CommandId::DecisionsList,
    CommandId::DecisionsMatchCheck,
    CommandId::DecisionsMatchExplain,
    CommandId::DecisionsMatchShow,
    CommandId::DecisionsOff,
    CommandId::DecisionsPurge,
    CommandId::DecisionsSet,
    CommandId::DecisionsShow,
    CommandId::DecisionsStatus,
    CommandId::DecisionsTable,
    CommandId::DecisionsTier,
    CommandId::DecisionsTune,
    CommandId::EnvGet,
    CommandId::EnvList,
    CommandId::EnvSet,
    CommandId::EnvUnset,
    CommandId::FleetShutdown,
    CommandId::FleetStatus,
    CommandId::FlowAdd,
    CommandId::FlowDisable,
    CommandId::FlowEnable,
    CommandId::FlowList,
    CommandId::FlowRemove,
    CommandId::FlowRun,
    CommandId::MemoryClear,
    CommandId::MemoryCompact,
    CommandId::MemoryDelete,
    CommandId::MemoryDoctor,
    CommandId::MemoryDream,
    CommandId::MemoryExport,
    CommandId::MemoryHeal,
    CommandId::MemoryImport,
    CommandId::MemoryLint,
    CommandId::MemoryList,
    CommandId::MemoryPromote,
    CommandId::MemoryRelationshipsInspect,
    CommandId::MemoryRelationshipsList,
    CommandId::MemoryRelationshipsPromote,
    CommandId::MemoryRelationshipsReject,
    CommandId::MemoryRepair,
    CommandId::MemoryShow,
    CommandId::MemoryStore,
    CommandId::MemoryVaultInit,
    CommandId::MemoryVaultMigrate,
    CommandId::MemoryVaultRebuild,
    CommandId::MemoryVaultReconcile,
    CommandId::MemoryVaultScan,
    CommandId::MemoryVaultStatus,
    CommandId::PluginAdd,
    CommandId::PluginList,
    CommandId::PluginRemove,
    CommandId::PluginValidate,
    CommandId::ProfileCreate,
    CommandId::ProfileFind,
    CommandId::ProfileList,
    CommandId::ProfilePreview,
    CommandId::ProfileRemove,
    CommandId::ProfileShow,
    CommandId::ProfileTemplates,
    CommandId::ProfileValidate,
    CommandId::RemoteAdd,
    CommandId::RemoteCheck,
    CommandId::RemoteConnect,
    CommandId::RemoteList,
    CommandId::RemoteRemove,
    CommandId::ScheduleAdd,
    CommandId::ScheduleDisable,
    CommandId::ScheduleEnable,
    CommandId::ScheduleList,
    CommandId::ScheduleRemove,
    CommandId::ScheduleRun,
    CommandId::SessionList,
    CommandId::SessionSend,
    CommandId::SessionStatus,
    CommandId::SetupList,
    CommandId::SetupShow,
    CommandId::SkillsAdd,
    CommandId::SkillsList,
    CommandId::SkillsRemove,
    CommandId::TaskAccept,
    CommandId::TaskApprove,
    CommandId::TaskCancel,
    CommandId::TaskHold,
    CommandId::TaskList,
    CommandId::TaskShow,
    CommandId::BacklogAccept,
    CommandId::BacklogAdd,
    CommandId::BacklogApprove,
    CommandId::BacklogCancel,
    CommandId::BacklogDepend,
    CommandId::BacklogHistory,
    CommandId::BacklogHold,
    CommandId::BacklogList,
    CommandId::BacklogPark,
    CommandId::BacklogPrioritise,
    CommandId::BacklogPropose,
    CommandId::BacklogRefresh,
    CommandId::BacklogRelease,
    CommandId::BacklogRequest,
    CommandId::BacklogSetCheck,
    CommandId::BacklogShow,
    CommandId::BacklogStatus,
    CommandId::BacklogUndepend,
    CommandId::BacklogUnpark,
    CommandId::BacklogWeight,
    CommandId::BacklogWorkplaceAdd,
    CommandId::BacklogWorkplaceShow,
    CommandId::BacklogAttempts,
    CommandId::BacklogCloseAttempt,
    CommandId::BacklogWakes,
    CommandId::BacklogNeedsYou,
    CommandId::ConductorBacklogSet,
    CommandId::ConductorBacklogClear,
    CommandId::TerminalRestore,
    CommandId::WorkerAttach,
    CommandId::WorkerList,
    CommandId::WorkerLogs,
    CommandId::WorkerRelease,
    CommandId::WorkerSend,
    CommandId::WorkerSessions,
    CommandId::WorkerStatus,
    CommandId::WorkflowApprove,
    CommandId::WorkflowCancel,
    CommandId::WorkflowCreate,
    CommandId::WorkflowDelete,
    CommandId::WorkflowEvents,
    CommandId::WorkflowGet,
    CommandId::WorkflowList,
    CommandId::WorkflowResult,
    CommandId::WorkflowResume,
    CommandId::WorkflowRun,
    CommandId::WorkflowRuns,
    CommandId::WorkflowStatus,
    CommandId::WorkflowStep,
    CommandId::WorkflowUpdate,
    CommandId::WorkflowUpgrade,
    CommandId::WorkflowWait,
    CommandId::WorkflowValidate,
    CommandId::WorkplaceInit,
];

/// One variant per leaf command — **all 162**, the same figure [`COMMAND_COUNT`] pins.
///
/// Why an enum rather than a `String` key is the subject of this module's own docs: it is what
/// makes an unclassified command a **compile error** instead of a runtime `None` (FR-4.2).
///
/// Variants are named by concatenating the command path, so `cao mcp-server` is `McpServer` and
/// `cao workflow run` is `WorkflowRun`. Lifecycle: **compile time only** — the set is fixed when
/// the crate is built. (#321)
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum CommandId {
    DecisionsOff,
    DecisionsEnable,
    DecisionsDisable,
    DecisionsShow,
    DecisionsStatus,
    DecisionsSet,
    DecisionsTier,
    DecisionsTable,
    DecisionsExclude,
    DecisionsTune,
    DecisionsList,
    DecisionsPurge,
    /// `cao decisions match check` (#1199)
    DecisionsMatchCheck,
    /// `cao decisions match explain` (#1199)
    DecisionsMatchExplain,
    /// `cao decisions match show` (#1199)
    DecisionsMatchShow,

    // Top-level leaves.
    /// `cao info`
    Info,
    /// `cao init`
    Init,
    /// `cao install`
    Install,
    /// `cao launch`
    Launch,
    /// `cao mcp-server`
    McpServer,
    /// `cao shutdown`
    Shutdown,
    /// `cao tui`
    Tui,
    /// `cao update`
    Update,

    // cao act *
    /// `cao act check` (#2056)
    ActCheck,
    /// `cao act rules` (#2056)
    ActRules,

    // `cao agent *`
    /// `cao agent assign`
    AgentAssign,
    /// `cao agent cancel`
    AgentCancel,
    /// `cao agent handoff`
    AgentHandoff,
    /// `cao agent result`
    AgentResult,
    /// `cao agent send-message`
    AgentSendMessage,
    /// `cao agent status`
    AgentStatus,

    // `cao config *`
    /// `cao config get`
    ConfigGet,
    /// `cao config list`
    ConfigList,
    /// `cao config path`
    ConfigPath,
    /// `cao config set`
    ConfigSet,

    // `cao env *`
    /// `cao env get`
    EnvGet,
    /// `cao env list`
    EnvList,
    /// `cao env set`
    EnvSet,
    /// `cao env unset`
    EnvUnset,

    // `cao fleet *`
    /// `cao fleet shutdown`
    FleetShutdown,
    /// `cao fleet status`
    FleetStatus,

    // `cao flow *`
    /// `cao flow add`
    FlowAdd,
    /// `cao flow disable`
    FlowDisable,
    /// `cao flow enable`
    FlowEnable,
    /// `cao flow list`
    FlowList,
    /// `cao flow remove`
    FlowRemove,
    /// `cao flow run`
    FlowRun,

    // `cao memory *`
    /// `cao memory clear`
    MemoryClear,
    /// `cao memory compact`
    MemoryCompact,
    /// `cao memory delete`
    MemoryDelete,
    /// `cao memory doctor`
    MemoryDoctor,
    /// `cao memory dream`
    MemoryDream,
    /// `cao memory export`
    MemoryExport,
    /// `cao memory heal`
    MemoryHeal,
    /// `cao memory import`
    MemoryImport,
    /// `cao memory lint`
    MemoryLint,
    /// `cao memory list`
    MemoryList,
    /// `cao memory promote`
    MemoryPromote,
    /// `cao memory relationships inspect`
    MemoryRelationshipsInspect,
    /// `cao memory relationships list`
    MemoryRelationshipsList,
    /// `cao memory relationships promote`
    MemoryRelationshipsPromote,
    /// `cao memory relationships reject`
    MemoryRelationshipsReject,
    /// `cao memory repair`
    MemoryRepair,
    /// `cao memory show`
    MemoryShow,
    /// `cao memory store`
    MemoryStore,
    /// `cao memory vault init`
    MemoryVaultInit,
    /// `cao memory vault migrate`
    MemoryVaultMigrate,
    /// `cao memory vault rebuild`
    MemoryVaultRebuild,
    /// `cao memory vault reconcile`
    MemoryVaultReconcile,
    /// `cao memory vault scan`
    MemoryVaultScan,
    /// `cao memory vault status`
    MemoryVaultStatus,

    // `cao plugin *` — Agent Plugins 1.0.0, NOT the event-plugin system in plugins/
    /// `cao plugin add`
    PluginAdd,
    /// `cao plugin list`
    PluginList,
    /// `cao plugin remove`
    PluginRemove,
    /// `cao plugin validate`
    PluginValidate,

    // `cao profile *`
    /// `cao profile create`
    ProfileCreate,
    /// `cao profile find`
    ProfileFind,
    /// `cao profile list`
    ProfileList,
    /// `cao profile preview`
    ProfilePreview,
    /// `cao profile remove`
    ProfileRemove,
    /// `cao profile show`
    ProfileShow,
    /// `cao profile templates`
    ProfileTemplates,
    /// `cao profile validate`
    ProfileValidate,

    // `cao remote *` (experimental Remote CAO)
    /// `cao remote add`
    RemoteAdd,
    /// `cao remote check`
    RemoteCheck,
    /// `cao remote connect`
    RemoteConnect,
    /// `cao remote list`
    RemoteList,
    /// `cao remote remove`
    RemoteRemove,

    // `cao schedule *`
    /// `cao schedule add`
    ScheduleAdd,
    /// `cao schedule disable`
    ScheduleDisable,
    /// `cao schedule enable`
    ScheduleEnable,
    /// `cao schedule list`
    ScheduleList,
    /// `cao schedule remove`
    ScheduleRemove,
    /// `cao schedule run`
    ScheduleRun,

    // `cao session *`
    /// `cao session list`
    SessionList,
    /// `cao session send`
    SessionSend,
    /// `cao session status`
    SessionStatus,

    // cao setup *
    /// cao setup list
    SetupList,
    /// cao setup show
    SetupShow,

    // `cao skills *`
    /// `cao skills add`
    SkillsAdd,
    /// `cao skills list`
    SkillsList,
    /// `cao skills remove`
    SkillsRemove,

    // `cao task *` (opt-in)
    /// `cao task accept`
    TaskAccept,
    /// `cao task approve`
    TaskApprove,
    /// `cao task cancel`
    TaskCancel,
    /// `cao task hold`
    TaskHold,
    /// `cao task list`
    TaskList,
    /// `cao task show`
    TaskShow,
    BacklogAccept,
    BacklogAdd,
    BacklogApprove,
    BacklogCancel,
    BacklogDepend,
    BacklogHistory,
    BacklogHold,
    BacklogList,
    BacklogPark,
    BacklogPrioritise,
    BacklogPropose,
    BacklogRefresh,
    BacklogRelease,
    BacklogRequest,
    BacklogSetCheck,
    BacklogShow,
    BacklogStatus,
    BacklogUndepend,
    BacklogUnpark,
    BacklogWeight,
    BacklogWorkplaceAdd,
    BacklogWorkplaceShow,
    BacklogAttempts,
    BacklogCloseAttempt,
    BacklogWakes,
    BacklogNeedsYou,
    ConductorBacklogSet,
    ConductorBacklogClear,

    // `cao terminal *`
    /// `cao terminal restore`
    TerminalRestore,

    // `cao worker *`
    /// `cao worker attach`
    WorkerAttach,
    /// `cao worker list`
    WorkerList,
    /// `cao worker logs`
    WorkerLogs,
    /// `cao worker release`
    WorkerRelease,
    /// `cao worker send`
    WorkerSend,
    /// `cao worker sessions`
    WorkerSessions,
    /// `cao worker status`
    WorkerStatus,

    // `cao workflow *`
    /// `cao workflow approve`
    WorkflowApprove,
    /// `cao workflow cancel`
    WorkflowCancel,
    /// `cao workflow create`
    WorkflowCreate,
    /// `cao workflow delete`
    WorkflowDelete,
    /// `cao workflow events`
    WorkflowEvents,
    /// `cao workflow get`
    WorkflowGet,
    /// `cao workflow list`
    WorkflowList,
    /// `cao workflow result`
    WorkflowResult,
    /// `cao workflow resume`
    WorkflowResume,
    /// `cao workflow run`
    WorkflowRun,
    /// `cao workflow runs`
    WorkflowRuns,
    /// `cao workflow status`
    WorkflowStatus,
    /// `cao workflow step`
    WorkflowStep,
    /// `cao workflow update`
    WorkflowUpdate,
    /// `cao workflow upgrade`
    WorkflowUpgrade,
    /// `cao workflow wait`
    WorkflowWait,
    /// `cao workflow validate`
    WorkflowValidate,
    /// `cao workplace init`
    WorkplaceInit,
}

/// The one place a command's row is written.
///
/// **Exhaustive, with no `_` arm — that is the whole mechanism** (FR-4.2, BR-5, SR-2). Adding a
/// variant to [`CommandId`] without adding an arm here does not compile, so a new CAO command
/// cannot reach the front door until a human has classified it. A `_ => Policy::Hidden` fallback
/// would compile, hide the command silently, and tell nobody; deleting the fallback is what
/// turns `project.md`'s affirmed HIDE-by-default rule from a convention into a mechanism.
///
/// Returns by value: [`Command`] is `Copy` and every field is `&'static` or a scalar, so nothing
/// is owned, cloned, or allocated here. The `Hidden` rows carry their reason as a trailing
/// comment — see the module docs for why that is a comment and not a field. (#321)
fn entry(id: CommandId) -> Command {
    match id {

        CommandId::Info => Command {
            id: CommandId::Info,
            parent: None,
            leaf_name: "info",
            summary: "Display information about the current session.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: no HTTP route exists; ADR-02 forbids subprocess execution
        },
        CommandId::Init => Command {
            id: CommandId::Init,
            parent: None,
            leaf_name: "init",
            summary: "Initialize CLI Agent Orchestrator database.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: one-time bootstrap; already done by the time the TUI runs
        },
        CommandId::Install => Command {
            id: CommandId::Install,
            parent: None,
            leaf_name: "install",
            summary: "Install an agent from local store, built-in store, URL, or file path.",
            policy: Policy::Handoff,
            params: &[Param { name: "agent_source", required: true, kind: ParamKind::Text }, Param { name: "--provider", required: false, kind: ParamKind::Text }, Param { name: "--env", required: false, kind: ParamKind::Text }],
            handoff_reason: Some("may prompt and fetch from network/URL"),
        },
        CommandId::Launch => Command {
            id: CommandId::Launch,
            parent: None,
            leaf_name: "launch",
            summary: "Launch cao session with specified agent profile.",
            policy: Policy::Handoff,
            params: &[Param { name: "message", required: false, kind: ParamKind::Text }, Param { name: "--agents", required: true, kind: ParamKind::Text }, Param { name: "--session-name", required: false, kind: ParamKind::Text }, Param { name: "--headless", required: false, kind: ParamKind::Flag }, Param { name: "--provider", required: false, kind: ParamKind::Text }, Param { name: "--allowed-tools", required: false, kind: ParamKind::Text }, Param { name: "--async", required: false, kind: ParamKind::Flag }, Param { name: "--auto-approve", required: false, kind: ParamKind::Flag }, Param { name: "--yolo", required: false, kind: ParamKind::Flag }, Param { name: "--working-directory", required: false, kind: ParamKind::Text }, Param { name: "--memory", required: false, kind: ParamKind::Flag }, Param { name: "--env", required: false, kind: ParamKind::Text }],
            handoff_reason: Some("interactive agent session — the stated hand-off case; MUST open a NEW tab/window and leave the TUI alive"),
        },
        CommandId::McpServer => Command {
            id: CommandId::McpServer,
            parent: None,
            leaf_name: "mcp-server",
            summary: "Start the CAO MCP server.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: long-running foreground server; nothing to render, never exits
        },
        CommandId::Shutdown => Command {
            id: CommandId::Shutdown,
            parent: None,
            leaf_name: "shutdown",
            summary: "Shutdown tmux sessions and cleanup terminal records.",
            policy: Policy::Hidden,
            params: &[Param { name: "--all", required: false, kind: ParamKind::Flag }, Param { name: "--session", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: kills tmux sessions — can kill the session hosting the TUI
        },
        CommandId::Tui => Command {
            id: CommandId::Tui,
            parent: None,
            leaf_name: "tui",
            summary: "Launch the terminal UI (bundled Rust binary).",
            policy: Policy::Hidden,
            params: &[Param { name: "tui_args", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: the TUI must not offer itself; nesting is a no-op or a mess
        },
        CommandId::Update => Command {
            id: CommandId::Update,
            parent: None,
            leaf_name: "update",
            summary: "Update CAO to the latest version.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: self-update may replace the binary under a running TUI
        },

        // ── `cao agent *` — all six HIDE ────────────────────────────────────────────────
        //
        // Added to the CLI by issue #616: a CLI escape hatch for in-session orchestration
        // (assign/handoff/send-message/status/result/cancel) for use when a terminal's
        // cao-mcp-server connection is unavailable. HIDE is not a shrug: project.md's mandated
        // rule is that a new or unclassified CAO command defaults to HIDE in the TUI until it
        // is deliberately classified, so that an unvetted command cannot surface half-working.
        // Classifying any of these IN-APP or HANDOFF is a separate, reviewable decision — in
        // particular `handoff` blocks for up to an hour (--timeout, default 600s) driving a
        // worker terminal, exactly the unbounded-duration shape this crate's HANDOFF rows exist
        // for, which a future reviewer will want to weigh before offering it captured in-pane.
        CommandId::ActCheck => Command {
            id: CommandId::ActCheck,
            parent: Some("act"),
            leaf_name: "check",
            summary: "Measure an action and send nothing.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "kind", required: true, kind: ParamKind::Text },
                Param { name: "--workplace", required: true, kind: ParamKind::Text },
                Param { name: "--repo", required: true, kind: ParamKind::Text },
                Param { name: "--base", required: false, kind: ParamKind::Text },
                Param { name: "--local-base", required: false, kind: ParamKind::Text },
                Param { name: "--head", required: false, kind: ParamKind::Text },
                Param { name: "--branch", required: false, kind: ParamKind::Text },
                Param { name: "--title-file", required: false, kind: ParamKind::Text },
                Param { name: "--body-file", required: false, kind: ParamKind::Text },
                Param { name: "--online", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::ActRules => Command {
            id: CommandId::ActRules,
            parent: Some("act"),
            leaf_name: "rules",
            summary: "Show your rules for a workplace, or confirm them.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "action", required: false, kind: ParamKind::Text },
                Param { name: "--workplace", required: true, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::AgentAssign => Command {
            id: CommandId::AgentAssign,
            parent: Some("agent"),
            leaf_name: "assign",
            summary: "Assign a task to a new worker terminal without blocking.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "agent_profile", required: true, kind: ParamKind::Text },
                Param { name: "message", required: true, kind: ParamKind::Text },
                Param { name: "--working-directory", required: false, kind: ParamKind::Text },
                Param { name: "--engine", required: false, kind: ParamKind::Text },
                Param { name: "--model", required: false, kind: ParamKind::Text },
                Param { name: "--use-worktree", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::AgentCancel => Command {
            id: CommandId::AgentCancel,
            parent: Some("agent"),
            leaf_name: "cancel",
            summary: "Stop a worker terminal's current turn.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "terminal_id", required: true, kind: ParamKind::Text },
                Param { name: "--delete", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::AgentHandoff => Command {
            id: CommandId::AgentHandoff,
            parent: Some("agent"),
            leaf_name: "handoff",
            summary: "Hand off a task to a worker terminal and BLOCK until it completes.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "agent_profile", required: true, kind: ParamKind::Text },
                Param { name: "message", required: true, kind: ParamKind::Text },
                Param { name: "--timeout", required: false, kind: ParamKind::Text },
                Param { name: "--working-directory", required: false, kind: ParamKind::Text },
                Param { name: "--engine", required: false, kind: ParamKind::Text },
                Param { name: "--model", required: false, kind: ParamKind::Text },
                Param { name: "--use-worktree", required: false, kind: ParamKind::Flag },
                Param { name: "--no-wait", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::AgentResult => Command {
            id: CommandId::AgentResult,
            parent: Some("agent"),
            leaf_name: "result",
            summary: "Show a worker terminal's last response.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "terminal_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::AgentSendMessage => Command {
            id: CommandId::AgentSendMessage,
            parent: Some("agent"),
            leaf_name: "send-message",
            summary: "Send a message to another terminal's inbox.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "message", required: true, kind: ParamKind::Text },
                Param { name: "--to", required: false, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::AgentStatus => Command {
            id: CommandId::AgentStatus,
            parent: Some("agent"),
            leaf_name: "status",
            summary: "Show a worker terminal's current status (idle, processing, ...).",
            policy: Policy::Hidden,
            params: &[
                Param { name: "terminal_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },

        CommandId::ConfigGet => Command {
            id: CommandId::ConfigGet,
            parent: Some("config"),
            leaf_name: "get",
            summary: "Get the resolved value for a dotted config KEY, e.g.",
            policy: Policy::Hidden,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: human ruled: wrong CLI surface to drive from a TUI
        },
        CommandId::ConfigList => Command {
            id: CommandId::ConfigList,
            parent: Some("config"),
            leaf_name: "list",
            summary: "List every known config key with its resolved value.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: human ruled: wrong CLI surface to drive from a TUI
        },
        CommandId::ConfigPath => Command {
            id: CommandId::ConfigPath,
            parent: Some("config"),
            leaf_name: "path",
            summary: "Print the absolute path to the unified settings.json file.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: human ruled: wrong CLI surface to drive from a TUI
        },
        CommandId::ConfigSet => Command {
            id: CommandId::ConfigSet,
            parent: Some("config"),
            leaf_name: "set",
            summary: "Set config KEY to VALUE, persisting it to settings.json.",
            policy: Policy::Hidden,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }, Param { name: "value", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: human ruled: wrong CLI surface to drive from a TUI
        },

        CommandId::EnvGet => Command {
            id: CommandId::EnvGet,
            parent: Some("env"),
            leaf_name: "get",
            summary: "Get a managed environment variable.",
            policy: Policy::Hidden,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: no HTTP route exists; ADR-02 forbids subprocess execution
        },
        CommandId::EnvList => Command {
            id: CommandId::EnvList,
            parent: Some("env"),
            leaf_name: "list",
            summary: "List managed environment variables.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: no HTTP route exists; ADR-02 forbids subprocess execution
        },
        CommandId::EnvSet => Command {
            id: CommandId::EnvSet,
            parent: Some("env"),
            leaf_name: "set",
            summary: "Set a managed environment variable.",
            policy: Policy::Hidden,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }, Param { name: "value", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: no HTTP route exists; ADR-02 forbids subprocess execution
        },
        CommandId::EnvUnset => Command {
            id: CommandId::EnvUnset,
            parent: Some("env"),
            leaf_name: "unset",
            summary: "Unset a managed environment variable.",
            policy: Policy::Hidden,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: no HTTP route exists; ADR-02 forbids subprocess execution
        },

        // ── `cao fleet *` — both HIDE (CAO on EKS v2) ─────────────────────────────────
        //
        // These do not talk to the cao-server on this machine. They talk to a REMOTE cluster's
        // worker broker over HTTP, addressed by CAO_ELASTIC_BROKER_URL and
        // CAO_ELASTIC_BROKER_TOKEN — two environment variables the TUI neither sets nor can read
        // the value of. Offering them in-pane would offer commands that fail with "No cluster
        // configured" on every machine that has not exported them, which is worse than not
        // offering them at all. `shutdown` additionally deletes running agent sessions belonging
        // to whoever is using that cluster. HIDE per project.md's mandated default, and both are
        // a deliberate review away from anything else.
        CommandId::FleetShutdown => Command {
            id: CommandId::FleetShutdown,
            parent: Some("fleet"),
            leaf_name: "shutdown",
            summary: "Release every live worker in the fleet.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "--yes", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::FleetStatus => Command {
            id: CommandId::FleetStatus,
            parent: Some("fleet"),
            leaf_name: "status",
            summary: "Summarise the fleet: is the broker there, and what is it holding.",
            policy: Policy::Hidden,
            params: &[Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },

        CommandId::FlowAdd => Command {
            id: CommandId::FlowAdd,
            parent: Some("flow"),
            leaf_name: "add",
            summary: "Add a flow from file.",
            policy: Policy::Hidden,
            params: &[Param { name: "file_path", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },
        CommandId::FlowDisable => Command {
            id: CommandId::FlowDisable,
            parent: Some("flow"),
            leaf_name: "disable",
            summary: "Disable a flow.",
            policy: Policy::Hidden,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },
        CommandId::FlowEnable => Command {
            id: CommandId::FlowEnable,
            parent: Some("flow"),
            leaf_name: "enable",
            summary: "Enable a flow.",
            policy: Policy::Hidden,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },
        CommandId::FlowList => Command {
            id: CommandId::FlowList,
            parent: Some("flow"),
            leaf_name: "list",
            summary: "List all flows.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },
        CommandId::FlowRemove => Command {
            id: CommandId::FlowRemove,
            parent: Some("flow"),
            leaf_name: "remove",
            summary: "Remove a flow.",
            policy: Policy::Hidden,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },
        CommandId::FlowRun => Command {
            id: CommandId::FlowRun,
            parent: Some("flow"),
            leaf_name: "run",
            summary: "Manually run a flow.",
            policy: Policy::Hidden,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: Click marks the group `hidden=True` at cli/commands/schedule.py:133; deprecated alias
            // for `schedule`, registered at cli/main.py:44 (issue #378). FR-4.4 — the TUI must not
            // resurrect a command the CLI itself conceals
        },

        CommandId::MemoryClear => Command {
            id: CommandId::MemoryClear,
            parent: Some("memory"),
            leaf_name: "clear",
            summary: "Clear all memories for a given scope.",
            policy: Policy::InApp,
            params: &[Param { name: "--scope", required: true, kind: ParamKind::Text }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryCompact => Command {
            id: CommandId::MemoryCompact,
            parent: Some("memory"),
            leaf_name: "compact",
            summary: "Compact wiki topics with the LLM compiler (repair sweep).",
            policy: Policy::Hidden,
            params: &[Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--key", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: maintenance operation; no HTTP route; not an interactive session
        },
        CommandId::MemoryDelete => Command {
            id: CommandId::MemoryDelete,
            parent: Some("memory"),
            leaf_name: "delete",
            summary: "Delete a memory by key.",
            policy: Policy::InApp,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }, Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryDoctor => Command {
            id: CommandId::MemoryDoctor,
            parent: Some("memory"),
            leaf_name: "doctor",
            summary: "Inspect memory hygiene and quarantine known test fixtures.",
            policy: Policy::Hidden,
            params: &[Param { name: "--fixtures", required: false, kind: ParamKind::Flag }, Param { name: "--apply", required: false, kind: ParamKind::Flag }, Param { name: "--backup", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: local maintenance operation with no HTTP route.
        },
        CommandId::MemoryDream => Command {
            id: CommandId::MemoryDream,
            parent: Some("memory"),
            leaf_name: "dream",
            summary: "Consolidate a memory snapshot without changing its source.",
            policy: Policy::Hidden,
            params: &[Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--dry-run", required: true, kind: ParamKind::Flag }, Param { name: "--staging-root", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::MemoryExport => Command {
            id: CommandId::MemoryExport,
            parent: Some("memory"),
            leaf_name: "export",
            summary: "Export a memory scope as an archive bundle (OKF directory by default).",
            policy: Policy::InApp,
            params: &[Param { name: "--format", required: false, kind: ParamKind::Text }, Param { name: "--scope", required: true, kind: ParamKind::Text }, Param { name: "--output", required: true, kind: ParamKind::Text }, Param { name: "--include-private", required: false, kind: ParamKind::Flag }, Param { name: "--include-history", required: false, kind: ParamKind::Flag }, Param { name: "--redact", required: false, kind: ParamKind::Flag }, Param { name: "--prune", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryHeal => Command {
            id: CommandId::MemoryHeal,
            parent: Some("memory"),
            leaf_name: "heal",
            summary: "Repair wiki lint findings (orphan pages, contradictions, stale claims).",
            policy: Policy::Hidden,
            params: &[Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--apply", required: false, kind: ParamKind::Flag }, Param { name: "--aggressive", required: false, kind: ParamKind::Flag }, Param { name: "--issue-type", required: false, kind: ParamKind::Text }, Param { name: "--format", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: maintenance operation; no HTTP route; not an interactive session
        },
        CommandId::MemoryImport => Command {
            id: CommandId::MemoryImport,
            parent: Some("memory"),
            leaf_name: "import",
            summary: "Import an archive bundle directory into a memory scope.",
            policy: Policy::Handoff,
            params: &[Param { name: "path", required: true, kind: ParamKind::Text }, Param { name: "--format", required: false, kind: ParamKind::Text }, Param { name: "--scope", required: true, kind: ParamKind::Text }, Param { name: "--conflict", required: false, kind: ParamKind::Text }, Param { name: "--dry-run", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some(
                "no HTTP route: svc.import_memories is in-process (memory.py:703); OQ-6",
            ),
        },
        CommandId::MemoryLint => Command {
            id: CommandId::MemoryLint,
            parent: Some("memory"),
            leaf_name: "lint",
            summary: "Run wiki lint detectors and print findings.",
            policy: Policy::Handoff,
            params: &[Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--format", required: false, kind: ParamKind::Text }],
            handoff_reason: Some(
                "no HTTP route: wiki_lint.run_lint is in-process (memory.py:286); OQ-6",
            ),
        },
        CommandId::DecisionsOff => Command {
            id: CommandId::DecisionsOff,
            parent: Some("decisions"),
            leaf_name: "off",
            summary: "Halt all points and wait for external requests to finish.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsEnable => Command {
            id: CommandId::DecisionsEnable,
            parent: Some("decisions"),
            leaf_name: "enable",
            summary: "Run an installed decider's consent command.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsDisable => Command {
            id: CommandId::DecisionsDisable,
            parent: Some("decisions"),
            leaf_name: "disable",
            summary: "Run an installed decider's revoke command.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsShow => Command {
            id: CommandId::DecisionsShow,
            parent: Some("decisions"),
            leaf_name: "show",
            summary: "Run an installed decider's status command.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsStatus => Command {
            id: CommandId::DecisionsStatus,
            parent: Some("decisions"),
            leaf_name: "status",
            summary: "Show effective local settings.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsSet => Command {
            id: CommandId::DecisionsSet,
            parent: Some("decisions"),
            leaf_name: "set",
            summary: "Set a point's state and optionally its installed decider name.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsTier => Command {
            id: CommandId::DecisionsTier,
            parent: Some("decisions"),
            leaf_name: "tier",
            summary: "Map a provider tier to a model, or remove its mapping.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsTable => Command {
            id: CommandId::DecisionsTable,
            parent: Some("decisions"),
            leaf_name: "table",
            summary: "Set the fixed table's profile or role answer.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsExclude => Command {
            id: CommandId::DecisionsExclude,
            parent: Some("decisions"),
            leaf_name: "exclude",
            summary: "Pin an installed profile to its existing model resolution.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsTune => Command {
            id: CommandId::DecisionsTune,
            parent: Some("decisions"),
            leaf_name: "tune",
            summary: "Change timeout, confidence threshold or retention.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsList => Command {
            id: CommandId::DecisionsList,
            parent: Some("decisions"),
            leaf_name: "list",
            summary: "List content-free records, newest first.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsPurge => Command {
            id: CommandId::DecisionsPurge,
            parent: Some("decisions"),
            leaf_name: "purge",
            summary: "Purge records and optionally invalidate the message hash key.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsMatchShow => Command {
            id: CommandId::DecisionsMatchShow,
            parent: Some("decisions match"),
            leaf_name: "show",
            summary: "Show the validated catalog, its warnings and its hash.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsMatchCheck => Command {
            id: CommandId::DecisionsMatchCheck,
            parent: Some("decisions match"),
            leaf_name: "check",
            summary: "Check the catalog against model_tiers.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::DecisionsMatchExplain => Command {
            id: CommandId::DecisionsMatchExplain,
            parent: Some("decisions match"),
            leaf_name: "explain",
            summary: "Show the candidates and the pick, asking no one.",
            policy: Policy::Hidden, // Local operator controls have no HTTP route.
            params: &[],
            handoff_reason: None,
        },
        CommandId::MemoryList => Command {
            id: CommandId::MemoryList,
            parent: Some("memory"),
            leaf_name: "list",
            summary: "List stored memories.",
            policy: Policy::InApp,
            params: &[Param { name: "--scope", required: false, kind: ParamKind::Text }, Param { name: "--type", required: false, kind: ParamKind::Text }, Param { name: "--all", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryStore => Command {
            id: CommandId::MemoryStore,
            parent: Some("memory"),
            leaf_name: "store",
            summary: "Store a local operator note.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::MemoryPromote => Command {
            id: CommandId::MemoryPromote,
            parent: Some("memory"),
            leaf_name: "promote",
            summary: "Promote reinforced agent-scope lessons into AGENT_NAME's profile file.",
            policy: Policy::Handoff,
            params: &[Param { name: "agent_name", required: true, kind: ParamKind::Text }, Param { name: "--apply", required: false, kind: ParamKind::Flag }, Param { name: "--min-recalls", required: false, kind: ParamKind::Text }, Param { name: "--profile-path", required: false, kind: ParamKind::Text }],
            handoff_reason: Some(
                "no HTTP route: PromotionService is in-process (memory.py:815); OQ-6",
            ),
        },
        // ── `cao memory relationships *` — all four HIDE ────────────────────────────────
        //
        // Added to the CLI by PR #524 (issue #511) and MISSING from this table until review on
        // PR #547 caught it. HIDE is not a shrug: `project.md`'s mandated rule is that a new or
        // unclassified CAO command **defaults to HIDE in the TUI** until it is deliberately
        // classified, so that an unvetted command cannot surface half-working. Classifying them
        // IN-APP is a separate, reviewable decision.
        //
        // Routes DO exist (`GET /memory/relationships` at `api/main.py:3770`, `POST` at `:3801`,
        // `PATCH /{relationship_id}` at `:3829`, `POST /{relationship_id}/promote` at `:3854`),
        // and `promote`/`reject` are curation actions that MUTATE stored memory — which is
        // exactly the kind of command that must not become reachable by accident. `reject` maps
        // to the PATCH route, and `Method` here has no `Patch` variant, so wiring it would widen
        // the transport enum too.
        CommandId::MemoryRelationshipsInspect => Command {
            id: CommandId::MemoryRelationshipsInspect,
            parent: Some("memory relationships"),
            leaf_name: "inspect",
            summary: "Show one relationship's endpoints, provenance, status, and timestamps.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "relationship_id", required: true, kind: ParamKind::Text },
                Param { name: "--format", required: false, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::MemoryRelationshipsList => Command {
            id: CommandId::MemoryRelationshipsList,
            parent: Some("memory relationships"),
            leaf_name: "list",
            summary: "List relationships (default: active).",
            policy: Policy::Hidden,
            params: &[
                Param { name: "--scope", required: false, kind: ParamKind::Text },
                Param { name: "--scope-id", required: false, kind: ParamKind::Text },
                Param { name: "--source-key", required: false, kind: ParamKind::Text },
                Param { name: "--status", required: false, kind: ParamKind::Text },
                Param { name: "--stale", required: false, kind: ParamKind::Flag },
                Param { name: "--format", required: false, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::MemoryRelationshipsPromote => Command {
            id: CommandId::MemoryRelationshipsPromote,
            parent: Some("memory relationships"),
            leaf_name: "promote",
            summary: "Promote a proposal to active.",
            policy: Policy::Hidden,
            params: &[Param { name: "relationship_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::MemoryRelationshipsReject => Command {
            id: CommandId::MemoryRelationshipsReject,
            parent: Some("memory relationships"),
            leaf_name: "reject",
            summary: "Reject a proposal.",
            policy: Policy::Hidden,
            params: &[Param { name: "relationship_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::MemoryRepair => Command {
            id: CommandId::MemoryRepair,
            parent: Some("memory"),
            leaf_name: "repair",
            summary: "Reconcile surviving canonical topics into SQLite and index.md.",
            policy: Policy::Handoff,
            params: &[Param { name: "--apply", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some(
                "no HTTP route: reconcile runs only at server startup (main.py:514); OQ-6",
            ),
        },
        CommandId::MemoryShow => Command {
            id: CommandId::MemoryShow,
            parent: Some("memory"),
            leaf_name: "show",
            summary: "Display full content of a memory.",
            policy: Policy::InApp,
            params: &[Param { name: "key", required: true, kind: ParamKind::Text }, Param { name: "--scope", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        // ── `cao memory vault *` — all six HIDE ─────────────────────────────────────────
        //
        // These commands read and maintain local vault files. U11 deliberately ships no MCP
        // tool for them: an agent must not be able to schedule vault reads without the operator
        // choosing the CLI invocation. U11-B may add a read-only status HTTP endpoint, but no
        // mutating route exists in this unit, so none belong in the TUI.
        CommandId::MemoryVaultInit => Command {
            id: CommandId::MemoryVaultInit,
            parent: Some("memory vault"),
            leaf_name: "init",
            summary: "Configure an Obsidian vault from folder-to-scope mappings.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "root", required: true, kind: ParamKind::Text },
                Param { name: "--map", required: true, kind: ParamKind::Text },
                Param { name: "--managed", required: true, kind: ParamKind::Text },
                Param { name: "--id", required: false, kind: ParamKind::Text },
                Param { name: "--project-dir", required: false, kind: ParamKind::Text },
                Param { name: "--force", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::MemoryVaultMigrate => Command {
            id: CommandId::MemoryVaultMigrate,
            parent: Some("memory vault"),
            leaf_name: "migrate",
            summary: "Migrate native memories into the managed vault folder.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "--scope", required: true, kind: ParamKind::Text },
                Param { name: "--scope-id", required: false, kind: ParamKind::Text },
                Param { name: "--apply", required: false, kind: ParamKind::Flag },
                Param { name: "--delete-source", required: false, kind: ParamKind::Flag },
                Param { name: "--confirm-delete-source", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::MemoryVaultRebuild => Command {
            id: CommandId::MemoryVaultRebuild,
            parent: Some("memory vault"),
            leaf_name: "rebuild",
            summary: "Delete and re-derive vault state.",
            policy: Policy::Hidden,
            params: &[Param { name: "--apply", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryVaultReconcile => Command {
            id: CommandId::MemoryVaultReconcile,
            parent: Some("memory vault"),
            leaf_name: "reconcile",
            summary: "Reconcile scanned vault notes into derived state.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "--apply", required: false, kind: ParamKind::Flag },
                Param { name: "--format", required: false, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::MemoryVaultScan => Command {
            id: CommandId::MemoryVaultScan,
            parent: Some("memory vault"),
            leaf_name: "scan",
            summary: "Scan configured vault notes without changing files or rows.",
            policy: Policy::Hidden,
            params: &[Param { name: "--dry-run", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::MemoryVaultStatus => Command {
            id: CommandId::MemoryVaultStatus,
            parent: Some("memory vault"),
            leaf_name: "status",
            summary: "Show vault projection status and configuration warnings.",
            policy: Policy::Hidden,
            params: &[Param { name: "--format", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
        },

        // ── `cao plugin *` — Agent Plugins 1.0.0 ──────────────────────────────────────────
        // HIDE for the whole group, deliberately. The surface does not ship to end users
        // until it graduates (#1393); the verb is decision M1, recorded by the issue author
        // in #573. A TUI entry is exactly such a surface. `Handoff` would not
        // satisfy that: per `Policy`'s own contract a HANDOFF row *is* offered in the TUI and
        // drives the terminal, so it ships the surface just as much as IN-APP does. Only
        // `Hidden` is "not offered at all", and FR-4.3 requires hidden commands be absent from
        // navigation rather than greyed out, which is the gate 16.5 actually asks for. This
        // mirrors `hidden=True` on the Click group.
        //
        // Two further reasons keep these rows off IN-APP once it graduates, so the reclassification
        // then is HIDE → HANDOFF and not HIDE → IN-APP: `remove` must warn about live sessions
        // and wait for confirmation before it deletes anything, which a single captured
        // request/response cannot express; and `POST /plugins` runs untrusted content, whose
        // warning belongs on real stdio.
        CommandId::PluginAdd => Command {
            id: CommandId::PluginAdd,
            parent: Some("plugin"),
            leaf_name: "add",
            summary: "Install an agent plugin from a local path or a git URL.",
            policy: Policy::Hidden,
            params: &[Param { name: "source", required: true, kind: ParamKind::Text }, Param { name: "--ref", required: false, kind: ParamKind::Text }, Param { name: "--subdir", required: false, kind: ParamKind::Text }, Param { name: "--force", required: false, kind: ParamKind::Flag }, Param { name: "--dry-run", required: false, kind: ParamKind::Flag }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::PluginList => Command {
            id: CommandId::PluginList,
            parent: Some("plugin"),
            leaf_name: "list",
            summary: "List installed agent plugins.",
            policy: Policy::Hidden,
            params: &[Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::PluginRemove => Command {
            id: CommandId::PluginRemove,
            parent: Some("plugin"),
            leaf_name: "remove",
            summary: "Remove an installed agent plugin.",
            policy: Policy::Hidden,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }, Param { name: "--purge-data", required: false, kind: ParamKind::Flag }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::PluginValidate => Command {
            id: CommandId::PluginValidate,
            parent: Some("plugin"),
            leaf_name: "validate",
            summary: "Validate a candidate plugin directory.",
            policy: Policy::Hidden,
            params: &[Param { name: "path", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },

        CommandId::ProfileCreate => Command {
            id: CommandId::ProfileCreate,
            parent: Some("profile"),
            leaf_name: "create",
            summary: "Generate an agent profile from a template.",
            policy: Policy::Handoff,
            params: &[Param { name: "--template", required: true, kind: ParamKind::Text }, Param { name: "--config", required: true, kind: ParamKind::Text }, Param { name: "--output-dir", required: false, kind: ParamKind::Text }],
            handoff_reason: Some(
                "no HTTP route: agent_scaffold.render_template is in-process (profile.py:409); OQ-6",
            ),
        },
        CommandId::ProfileFind => Command {
            id: CommandId::ProfileFind,
            parent: Some("profile"),
            leaf_name: "find",
            summary: "Find agent profiles by keyword (searches name, description, tags, capabilities).",
            policy: Policy::InApp,
            params: &[Param { name: "query", required: true, kind: ParamKind::Text }, Param { name: "--limit", required: false, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::ProfileList => Command {
            id: CommandId::ProfileList,
            parent: Some("profile"),
            leaf_name: "list",
            summary: "List all available agent profiles.",
            policy: Policy::InApp,
            params: &[],
            handoff_reason: None,
        },
        CommandId::ProfilePreview => Command {
            id: CommandId::ProfilePreview,
            parent: Some("profile"),
            leaf_name: "preview",
            summary: "Preview worker grants and workflow step arguments.",
            // Searches the CLI's configured stores. Keep CLI-only until the TUI can
            // distinguish the server's installation and home from its own.
            policy: Policy::Hidden,
            params: &[
                Param { name: "--provider", required: true, kind: ParamKind::Text },
                Param { name: "--step-tools-json", required: false, kind: ParamKind::Text },
                Param { name: "name", required: true, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::ProfileRemove => Command {
            id: CommandId::ProfileRemove,
            parent: Some("profile"),
            leaf_name: "remove",
            summary: "Remove an agent profile from the local store.",
            policy: Policy::Handoff,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some(
                "no HTTP route: unlink() locally; no DELETE on /agents/* (profile.py:336); OQ-6",
            ),
        },
        CommandId::ProfileShow => Command {
            id: CommandId::ProfileShow,
            parent: Some("profile"),
            leaf_name: "show",
            summary: "Show details of an agent profile.",
            policy: Policy::InApp,
            params: &[Param { name: "name_or_path", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::ProfileTemplates => Command {
            id: CommandId::ProfileTemplates,
            parent: Some("profile"),
            leaf_name: "templates",
            summary: "List available agent templates for scaffolding.",
            policy: Policy::Handoff,
            params: &[],
            handoff_reason: Some(
                "no HTTP route: agent_scaffold.list_templates (profile.py:347); OQ-6",
            ),
        },
        CommandId::ProfileValidate => Command {
            id: CommandId::ProfileValidate,
            parent: Some("profile"),
            leaf_name: "validate",
            summary: "Validate an agent profile against the CAO schema.",
            policy: Policy::Handoff,
            params: &[Param { name: "name_or_path", required: true, kind: ParamKind::Text }],
            handoff_reason: Some(
                "no HTTP route: schema validation is local (profile.py:298); OQ-6",
            ),
        },

        // Experimental Remote CAO commands shell out to laptop tools and are hidden pending
        // a dedicated reviewed interaction.
        CommandId::RemoteAdd => Command {
            id: CommandId::RemoteAdd,
            parent: Some("remote"),
            leaf_name: "add",
            summary: "Register a Remote CAO box locally.",
            policy: Policy::Hidden,
            params: &[Param { name: "box", required: true, kind: ParamKind::Text }, Param { name: "--instance-id", required: true, kind: ParamKind::Text }, Param { name: "--region", required: true, kind: ParamKind::Text }, Param { name: "--profile", required: true, kind: ParamKind::Text }, Param { name: "--mode", required: false, kind: ParamKind::Text }, Param { name: "--user", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::RemoteCheck => Command {
            id: CommandId::RemoteCheck,
            parent: Some("remote"),
            leaf_name: "check",
            summary: "Read-only prerequisite checks; never modifies the laptop or box.",
            policy: Policy::Hidden,
            params: &[Param { name: "box", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::RemoteConnect => Command {
            id: CommandId::RemoteConnect,
            parent: Some("remote"),
            leaf_name: "connect",
            summary: "Set up an experimental Remote CAO connection after confirmation.",
            policy: Policy::Hidden,
            params: &[Param { name: "box", required: true, kind: ParamKind::Text }, Param { name: "--no-attach", required: false, kind: ParamKind::Flag }, Param { name: "--yes", required: false, kind: ParamKind::Flag }, Param { name: "--rekey", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::RemoteList => Command {
            id: CommandId::RemoteList,
            parent: Some("remote"),
            leaf_name: "list",
            summary: "List locally registered Remote CAO boxes.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::RemoteRemove => Command {
            id: CommandId::RemoteRemove,
            parent: Some("remote"),
            leaf_name: "remove",
            summary: "Remove a local Remote CAO box registration.",
            policy: Policy::Hidden,
            params: &[Param { name: "box", required: true, kind: ParamKind::Text }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },

        CommandId::ScheduleAdd => Command {
            id: CommandId::ScheduleAdd,
            parent: Some("schedule"),
            leaf_name: "add",
            summary: "Add a flow from file.",
            policy: Policy::InApp,
            params: &[Param { name: "file_path", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::ScheduleDisable => Command {
            id: CommandId::ScheduleDisable,
            parent: Some("schedule"),
            leaf_name: "disable",
            summary: "Disable a flow.",
            policy: Policy::InApp,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::ScheduleEnable => Command {
            id: CommandId::ScheduleEnable,
            parent: Some("schedule"),
            leaf_name: "enable",
            summary: "Enable a flow.",
            policy: Policy::InApp,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::ScheduleList => Command {
            id: CommandId::ScheduleList,
            parent: Some("schedule"),
            leaf_name: "list",
            summary: "List all flows.",
            policy: Policy::InApp,
            params: &[],
            handoff_reason: None,
        },
        CommandId::ScheduleRemove => Command {
            id: CommandId::ScheduleRemove,
            parent: Some("schedule"),
            leaf_name: "remove",
            summary: "Remove a flow.",
            policy: Policy::InApp,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::ScheduleRun => Command {
            id: CommandId::ScheduleRun,
            parent: Some("schedule"),
            leaf_name: "run",
            summary: "Manually run a flow.",
            policy: Policy::Handoff,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: Some("runs a flow; duration unbounded"),
        },

        CommandId::SessionList => Command {
            id: CommandId::SessionList,
            parent: Some("session"),
            leaf_name: "list",
            summary: "List all active CAO sessions.",
            policy: Policy::InApp,
            params: &[Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::SessionSend => Command {
            id: CommandId::SessionSend,
            parent: Some("session"),
            leaf_name: "send",
            summary: "Send a message to a session's conductor (or specific terminal).",
            policy: Policy::InApp,
            params: &[Param { name: "session_name", required: true, kind: ParamKind::Text }, Param { name: "message", required: true, kind: ParamKind::Text }, Param { name: "--terminal", required: false, kind: ParamKind::Text }, Param { name: "--async", required: false, kind: ParamKind::Flag }, Param { name: "--timeout", required: false, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::SessionStatus => Command {
            id: CommandId::SessionStatus,
            parent: Some("session"),
            leaf_name: "status",
            summary: "Show status of a session's conductor (or specific terminal).",
            policy: Policy::InApp,
            params: &[Param { name: "session_name", required: true, kind: ParamKind::Text }, Param { name: "--terminal", required: false, kind: ParamKind::Text }, Param { name: "--workers", required: false, kind: ParamKind::Flag }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },

        CommandId::SetupList => Command {
            id: CommandId::SetupList,
            parent: Some("setup"),
            leaf_name: "list",
            summary: "List setup features, titles, and their status.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::SetupShow => Command {
            id: CommandId::SetupShow,
            parent: Some("setup"),
            leaf_name: "show",
            summary: "Print a shipped setup guide by feature ID.",
            policy: Policy::Hidden,
            params: &[Param { name: "feature", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },

        CommandId::SkillsAdd => Command {
            id: CommandId::SkillsAdd,
            parent: Some("skills"),
            leaf_name: "add",
            summary: "Install a skill from a local folder path.",
            policy: Policy::Handoff,
            params: &[Param { name: "folder_path", required: true, kind: ParamKind::Text }, Param { name: "--force", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some(
                "no HTTP route: shutil.copytree into the global store (skills.py:32); OQ-6",
            ),
        },
        CommandId::SkillsList => Command {
            id: CommandId::SkillsList,
            parent: Some("skills"),
            leaf_name: "list",
            summary: "List installed skills.",
            policy: Policy::Handoff,
            params: &[],
            handoff_reason: Some(
                "no HTTP route: list_skills never imported server-side (skills.py:86); OQ-6",
            ),
        },
        CommandId::SkillsRemove => Command {
            id: CommandId::SkillsRemove,
            parent: Some("skills"),
            leaf_name: "remove",
            summary: "Remove an installed skill.",
            policy: Policy::Handoff,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }],
            handoff_reason: Some(
                "no HTTP route: shutil.rmtree (skills.py:78); OQ-6",
            ),
        },

        CommandId::TerminalRestore => Command {
            id: CommandId::TerminalRestore,
            parent: Some("terminal"),
            leaf_name: "restore",
            summary: "Restore a deleted terminal from its snapshot.",
            policy: Policy::Hidden,
            params: &[Param { name: "terminal_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
            // HIDE: human ruled out; recovery-by-terminal-ID tooling, not a launcher action
        },

        // ── `cao worker *` — all seven HIDE (CAO on EKS v2) ─────────────────────────────
        //
        // The remote counterpart of `cao session`, and hidden for the same reason as
        // `cao fleet *` above: a broker URL and token this process cannot see. `attach` is worth
        // singling out — it is a prompt/read loop over two HTTP routes, NOT a pty, so a TUI pane
        // that treated it as a terminal would misrepresent what the user is holding.
        CommandId::WorkerAttach => Command {
            id: CommandId::WorkerAttach,
            parent: Some("worker"),
            leaf_name: "attach",
            summary: "Talk to a worker's agent turn by turn until you exit.",
            policy: Policy::Hidden,
            params: &[Param { name: "worker_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::WorkerList => Command {
            id: CommandId::WorkerList,
            parent: Some("worker"),
            leaf_name: "list",
            summary: "List workers in the cluster.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "--all", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkerLogs => Command {
            id: CommandId::WorkerLogs,
            parent: Some("worker"),
            leaf_name: "logs",
            summary: "Print a worker's container log.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "worker_id", required: true, kind: ParamKind::Text },
                Param { name: "--tail", required: false, kind: ParamKind::Text },
                Param { name: "--follow", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkerRelease => Command {
            id: CommandId::WorkerRelease,
            parent: Some("worker"),
            leaf_name: "release",
            summary: "Release one worker, deleting it and the session it was running.",
            policy: Policy::Hidden,
            params: &[Param { name: "worker_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::WorkerSend => Command {
            id: CommandId::WorkerSend,
            parent: Some("worker"),
            leaf_name: "send",
            summary: "Send a message to a worker's agent and print its reply.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "worker_id", required: true, kind: ParamKind::Text },
                Param { name: "message", required: true, kind: ParamKind::Text },
                Param { name: "--async", required: false, kind: ParamKind::Flag },
                Param { name: "--timeout", required: false, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::WorkerSessions => Command {
            id: CommandId::WorkerSessions,
            parent: Some("worker"),
            leaf_name: "sessions",
            summary: "List the sessions and terminals inside a worker.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "worker_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkerStatus => Command {
            id: CommandId::WorkerStatus,
            parent: Some("worker"),
            leaf_name: "status",
            summary: "Show a worker's lease and what its agent is doing.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "worker_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },

        CommandId::TaskAccept => Command {
            id: CommandId::TaskAccept,
            parent: Some("task"),
            leaf_name: "accept",
            summary: "Record local advisory acceptance.",
            policy: Policy::Hidden,
            params: &[Param { name: "task_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::TaskApprove => Command {
            id: CommandId::TaskApprove,
            parent: Some("task"),
            leaf_name: "approve",
            summary: "Approve a task check on the host.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "task_id", required: true, kind: ParamKind::Text },
                Param { name: "--check", required: true, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::TaskCancel => Command {
            id: CommandId::TaskCancel,
            parent: Some("task"),
            leaf_name: "cancel",
            summary: "Cancel a task on the host.",
            policy: Policy::Hidden,
            params: &[Param { name: "task_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::TaskHold => Command {
            id: CommandId::TaskHold,
            parent: Some("task"),
            leaf_name: "hold",
            summary: "Hold a task on the host.",
            policy: Policy::Hidden,
            params: &[Param { name: "task_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::TaskList => Command {
            id: CommandId::TaskList,
            parent: Some("task"),
            leaf_name: "list",
            summary: "List local tasks.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::TaskShow => Command {
            id: CommandId::TaskShow,
            parent: Some("task"),
            leaf_name: "show",
            summary: "Show one local task.",
            policy: Policy::Hidden,
            params: &[Param { name: "task_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::BacklogAccept => Command {
            id: CommandId::BacklogAccept,
            parent: Some("backlog"),
            leaf_name: "accept",
            summary: "Record advisory acceptance.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogAdd => Command {
            id: CommandId::BacklogAdd,
            parent: Some("backlog"),
            leaf_name: "add",
            summary: "Add a draft item.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogApprove => Command {
            id: CommandId::BacklogApprove,
            parent: Some("backlog"),
            leaf_name: "approve",
            summary: "Approve and freeze an item check.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogCancel => Command {
            id: CommandId::BacklogCancel,
            parent: Some("backlog"),
            leaf_name: "cancel",
            summary: "Cancel an open item.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogDepend => Command {
            id: CommandId::BacklogDepend,
            parent: Some("backlog"),
            leaf_name: "depend",
            summary: "Add an item dependency.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogHistory => Command {
            id: CommandId::BacklogHistory,
            parent: Some("backlog"),
            leaf_name: "history",
            summary: "Read an item's metadata history.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogHold => Command {
            id: CommandId::BacklogHold,
            parent: Some("backlog"),
            leaf_name: "hold",
            summary: "File a structured hold.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogList => Command {
            id: CommandId::BacklogList,
            parent: Some("backlog"),
            leaf_name: "list",
            summary: "List projected workplace items.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogPark => Command {
            id: CommandId::BacklogPark,
            parent: Some("backlog"),
            leaf_name: "park",
            summary: "Park an item with a short reason.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogPrioritise => Command {
            id: CommandId::BacklogPrioritise,
            parent: Some("backlog"),
            leaf_name: "prioritise",
            summary: "Set an item's priority.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogPropose => Command {
            id: CommandId::BacklogPropose,
            parent: Some("backlog"),
            leaf_name: "propose",
            summary: "Propose a draft item.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogRefresh => Command {
            id: CommandId::BacklogRefresh,
            parent: Some("backlog"),
            leaf_name: "refresh",
            summary: "Refresh a workplace.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogRelease => Command {
            id: CommandId::BacklogRelease,
            parent: Some("backlog"),
            leaf_name: "release",
            summary: "Release a structured hold.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogRequest => Command {
            id: CommandId::BacklogRequest,
            parent: Some("backlog"),
            leaf_name: "request",
            summary: "Inspect a request outcome.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogSetCheck => Command {
            id: CommandId::BacklogSetCheck,
            parent: Some("backlog"),
            leaf_name: "set-check",
            summary: "Set a draft completion check.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogShow => Command {
            id: CommandId::BacklogShow,
            parent: Some("backlog"),
            leaf_name: "show",
            summary: "Show an item and its check receipt.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogStatus => Command {
            id: CommandId::BacklogStatus,
            parent: Some("backlog"),
            leaf_name: "status",
            summary: "Show backlog activation and status.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogUndepend => Command {
            id: CommandId::BacklogUndepend,
            parent: Some("backlog"),
            leaf_name: "undepend",
            summary: "Remove an item dependency.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogUnpark => Command {
            id: CommandId::BacklogUnpark,
            parent: Some("backlog"),
            leaf_name: "unpark",
            summary: "Return a parked item to normal eligibility.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogWeight => Command {
            id: CommandId::BacklogWeight,
            parent: Some("backlog"),
            leaf_name: "weight",
            summary: "Set an item's weight.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogWorkplaceAdd => Command {
            id: CommandId::BacklogWorkplaceAdd,
            parent: Some("backlog workplace"),
            leaf_name: "add",
            summary: "Register a trusted workplace root.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogWorkplaceShow => Command {
            id: CommandId::BacklogWorkplaceShow,
            parent: Some("backlog workplace"),
            leaf_name: "show",
            summary: "Show a registered workplace.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogAttempts => Command {
            id: CommandId::BacklogAttempts,
            parent: Some("backlog"),
            leaf_name: "attempts",
            summary: "List an item's attempts.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogCloseAttempt => Command {
            id: CommandId::BacklogCloseAttempt,
            parent: Some("backlog"),
            leaf_name: "close-attempt",
            summary: "Close an item's attempt.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogWakes => Command {
            id: CommandId::BacklogWakes,
            parent: Some("backlog"),
            leaf_name: "wakes",
            summary: "Show the wake ledger or preview the next wake pass.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::BacklogNeedsYou => Command {
            id: CommandId::BacklogNeedsYou,
            parent: Some("backlog"),
            leaf_name: "needs-you",
            summary: "List what in the workplace is waiting for you.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::ConductorBacklogSet => Command {
            id: CommandId::ConductorBacklogSet,
            parent: Some("conductor backlog"),
            leaf_name: "set",
            summary: "Bind the backlog's conductor to a session or terminal.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::ConductorBacklogClear => Command {
            id: CommandId::ConductorBacklogClear,
            parent: Some("conductor backlog"),
            leaf_name: "clear",
            summary: "Unbind the backlog's conductor.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
        CommandId::WorkflowApprove => Command {
            id: CommandId::WorkflowApprove,
            parent: Some("workflow"),
            leaf_name: "approve",
            summary: "Approve a plan identifier so runs of that plan may start.",
            // Hidden per the mandated default: an unclassified command defaults to HIDE so an
            // unvetted command cannot surface half-working. Not reviewed for in-app use, and there
            // is a reason not to rush that review — approving a plan is a deliberate human
            // authorisation act, and surfacing it as a one-click pane entry is exactly the shape
            // that would make it casual. (#583 Bolt 2, approval-operation)
            policy: Policy::Hidden,
            params: &[Param { name: "plan_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::WorkflowCreate => Command {
            id: CommandId::WorkflowCreate,
            parent: Some("workflow"),
            leaf_name: "create",
            summary: "Create a new Python workflow spec from a source file.",
            // Hidden per the mandated default for an unclassified command. The authoring sequence
            // defines a deliberate describe, author, validate, approve, and run flow; a pane entry
            // offered before that interaction is reviewed would guess at a security-sensitive UI.
            // (#583 Bolt 3, authoring-cli-verbs)
            policy: Policy::Hidden,
            params: &[
                Param { name: "name", required: true, kind: ParamKind::Text },
                Param { name: "from_file", required: true, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::WorkflowUpdate => Command {
            id: CommandId::WorkflowUpdate,
            parent: Some("workflow"),
            leaf_name: "update",
            summary: "Replace an existing workflow spec's source, refusing a stale update.",
            // Hidden for the same reason as `create`, and because update requires an
            // `--expected-hash` obtained before editing. Fetching it automatically at submission
            // time would defeat the stale-update precondition.
            // (#583 Bolt 3, authoring-cli-verbs)
            policy: Policy::Hidden,
            params: &[
                Param { name: "name", required: true, kind: ParamKind::Text },
                Param { name: "from_file", required: true, kind: ParamKind::Text },
                Param { name: "expected_hash", required: true, kind: ParamKind::Text },
            ],
            handoff_reason: None,
        },
        CommandId::WorkflowUpgrade => Command {
            id: CommandId::WorkflowUpgrade,
            parent: Some("workflow"),
            leaf_name: "upgrade",
            summary: "Upgrade a YAML workflow to the current format (or --all for every one).",
            // Hidden per the mandated default for an unclassified command. Upgrading rewrites a
            // spec file on disk after showing a diff and a confirmation; that review-then-write
            // flow is not yet designed as a TUI pane, so it defaults to HIDE until it is.
            policy: Policy::Hidden,
            params: &[
                Param { name: "name", required: false, kind: ParamKind::Text },
                Param { name: "--all", required: false, kind: ParamKind::Flag },
                Param { name: "--yes", required: false, kind: ParamKind::Flag },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkflowCancel => Command {
            id: CommandId::WorkflowCancel,
            parent: Some("workflow"),
            leaf_name: "cancel",
            summary: "Cooperatively cancel a running workflow.",
            policy: Policy::InApp,
            params: &[Param { name: "run_id", required: true, kind: ParamKind::Text }],
            handoff_reason: None,
        },
        CommandId::WorkflowDelete => Command {
            id: CommandId::WorkflowDelete,
            parent: Some("workflow"),
            leaf_name: "delete",
            summary: "Delete a workflow's spec file and its index row.",
            policy: Policy::InApp,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }, Param { name: "--yes", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::WorkflowGet => Command {
            id: CommandId::WorkflowGet,
            parent: Some("workflow"),
            leaf_name: "get",
            summary: "Show the parsed/validated spec for a workflow name or file path.",
            policy: Policy::InApp,
            params: &[Param { name: "name", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::WorkflowList => Command {
            id: CommandId::WorkflowList,
            parent: Some("workflow"),
            leaf_name: "list",
            summary: "List indexed workflows (rebuilt from the spec files on disk).",
            policy: Policy::InApp,
            params: &[Param { name: "--dir", required: false, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        // ── The four `cao workflow *` leaves added by PR #525 (issue #505) ──────────────
        //
        // Missing from this table until CI caught it on PR #547 — CI tests the PR merged against
        // `main`, so it saw four commands a local run could not.
        //
        // `runs` and `result` are ordinary journal reads and are classified IN-APP: their routes
        // (`GET /workflows/runs` at `api/main.py:2630`, `GET /workflows/runs/{run_id}/result` at
        // `:3426`) return buffered JSON and terminate. `wait` and `events` are HANDOFF for the
        // reason `workflow run`/`resume` already are — unbounded duration, which the single-
        // threaded event loop cannot host.
        CommandId::WorkflowEvents => Command {
            id: CommandId::WorkflowEvents,
            parent: Some("workflow"),
            leaf_name: "events",
            summary: "Follow a run's live event stream, rendering per-run ordered progress.",
            policy: Policy::Handoff,
            params: &[
                Param { name: "run_id", required: true, kind: ParamKind::Text },
                Param { name: "--follow", required: false, kind: ParamKind::Flag },
                Param { name: "--after-seq", required: false, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: Some(
                "an SSE stream consumed with `Accept: text/event-stream` and reconnect-on-drop                  (`workflow.py:929-955`): unbounded duration, and `ServerClient::run` is a                  request/response call with a 30s timeout — it cannot follow a live stream",
            ),
        },
        CommandId::WorkflowResult => Command {
            id: CommandId::WorkflowResult,
            parent: Some("workflow"),
            leaf_name: "result",
            summary: "Show the complete retained result for a (finished or in-flight) run.",
            policy: Policy::InApp,
            params: &[
                Param { name: "run_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkflowRuns => Command {
            id: CommandId::WorkflowRuns,
            parent: Some("workflow"),
            leaf_name: "runs",
            summary: "List workflow RUNS newest-first (distinct from `list`, which lists specs).",
            policy: Policy::InApp,
            params: &[
                Param { name: "--state", required: false, kind: ParamKind::Text },
                Param { name: "--limit", required: false, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
        },
        CommandId::WorkflowWait => Command {
            id: CommandId::WorkflowWait,
            parent: Some("workflow"),
            leaf_name: "wait",
            summary: "Follow an existing run by polling its status until it reaches a terminal state.",
            policy: Policy::Handoff,
            params: &[
                Param { name: "run_id", required: true, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: Some(
                "polls until the run reaches a terminal state (`workflow.py:624`), so its duration                  is the run's duration — unbounded, and it would block the single-threaded event                  loop for as long as the workflow takes",
            ),
        },
        CommandId::WorkflowResume => Command {
            id: CommandId::WorkflowResume,
            parent: Some("workflow"),
            leaf_name: "resume",
            summary: "Resume a crashed/failed run from its durable journal (blocks until done).",
            policy: Policy::Handoff,
            params: &[Param { name: "run_id", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some("blocks until done, same as run"),
        },
        CommandId::WorkflowRun => Command {
            id: CommandId::WorkflowRun,
            parent: Some("workflow"),
            leaf_name: "run",
            summary: "Run a workflow to completion (blocks until the run finishes).",
            policy: Policy::Handoff,
            params: &[Param { name: "name_or_path", required: true, kind: ParamKind::Text }, Param { name: "--input", required: false, kind: ParamKind::Text }, Param { name: "--run-id", required: false, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: Some("blocks until the run finishes; unbounded duration"),
        },
        CommandId::WorkflowStatus => Command {
            id: CommandId::WorkflowStatus,
            parent: Some("workflow"),
            leaf_name: "status",
            summary: "Show a point-in-time status snapshot for a run.",
            policy: Policy::InApp,
            params: &[Param { name: "run_id", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        // `cao workflow step` (issue #640), caught by `test/test_command_catalog_matches_click.py`
        // before review — the third time that guard has found a command this table did not know
        // about. HIDE is `project.md`'s mandated default for a command that has not been
        // deliberately reviewed for the TUI, NOT a judgement that it does not belong there.
        //
        // Worth recording what it is NOT classified as, so a later reviewer starts from the facts
        // rather than re-deriving them: it is not IN-APP, because it runs an agent inline on the
        // server (`POST /workflows/runs/{run_id}/steps/{step_id}:replay`) and blocks for up to
        // `WORKFLOW_STEP_TIMEOUT` — well past `ServerClient::run`'s 30s request/response ceiling.
        // That makes HANDOFF the likely outcome of a real review, for the same unbounded-duration
        // reason `run`/`resume`/`wait` are, but HANDOFF is a decision to be MADE and not assumed.
        CommandId::WorkflowStep => Command {
            id: CommandId::WorkflowStep,
            parent: Some("workflow"),
            leaf_name: "step",
            summary: "Re-execute ONE step of a recorded run, leaving the source run untouched.",
            policy: Policy::Hidden,
            params: &[
                Param { name: "run_id", required: true, kind: ParamKind::Text },
                Param { name: "step_id", required: true, kind: ParamKind::Text },
                Param { name: "--prompt-file", required: false, kind: ParamKind::Text },
                Param { name: "--prompt-override", required: false, kind: ParamKind::Text },
                Param { name: "--json", required: false, kind: ParamKind::Flag },
            ],
            handoff_reason: None,
            // HIDE: not yet reviewed for the TUI; a step replay blocks on a live agent run
        },
        CommandId::WorkflowValidate => Command {
            id: CommandId::WorkflowValidate,
            parent: Some("workflow"),
            leaf_name: "validate",
            summary: "Validate a workflow spec file WITHOUT running it.",
            policy: Policy::InApp,
            params: &[Param { name: "file", required: true, kind: ParamKind::Text }, Param { name: "--json", required: false, kind: ParamKind::Flag }],
            handoff_reason: None,
        },
        CommandId::WorkplaceInit => Command {
            id: CommandId::WorkplaceInit,
            parent: Some("workplace"),
            leaf_name: "init",
            summary: "Set up workplace NAME for a project folder.",
            policy: Policy::Hidden,
            params: &[],
            handoff_reason: None,
        },
    }
}

/// Every command the TUI offers, in display order — **`Hidden` rows excluded** (INV-1).
///
/// The exclusion is a correctness property, not a display choice: FR-4.3 requires hidden
/// commands be *absent from navigation*, so a `Hidden` row reaching a caller is a defect. It
/// also means `Hidden` cannot occur downstream of a selection — the operator was never able to
/// pick one.
///
/// Infallible: it filters a compile-time constant. (#321)
#[allow(dead_code)] // consumed by `renderer` (Bolt 5), which does not exist yet. (#321)
pub fn commands() -> Vec<Command> {
    DISPLAY_ORDER
        .iter()
        .copied()
        .map(entry)
        .filter(|command| command.policy != Policy::Hidden)
        .collect()
}

/// How to run `id`. Infallible (INV-3) — see [`entry`] for why there is no `None` case.
///
/// Returns `Hidden` honestly when asked. Reachability through [`commands`] does not imply
/// non-hidden for a *programmatic* caller, so a caller holding a [`CommandId`] from somewhere
/// other than `commands()` must still check. (#321)
#[allow(dead_code)] // consumed by `renderer` and `results-pane` (Bolt 5). (#321)
pub fn policy(id: CommandId) -> Policy {
    entry(id).policy
}

/// `id`'s parameters, in the CLI's own spelling (BR-8). Infallible (INV-3).
///
/// An empty `Vec` for a command that takes none is the honest answer, not an error — many do.
/// (#321)
#[allow(dead_code)] // consumed by `guided-flow` (Bolt 4). (#321)
pub fn params(id: CommandId) -> Vec<Param> {
    entry(id).params.to_vec()
}

#[cfg(test)]
mod tests {
    use super::{
        commands, entry, params, policy, CommandId, ParamKind, Policy, COMMAND_COUNT, DISPLAY_ORDER,
    };
    use std::collections::BTreeSet;

    #[test]
    fn remote_remove_offers_noninteractive_consent() {
        assert!(params(CommandId::RemoteRemove)
            .iter()
            .any(|param| param.name == "--yes" && param.kind == ParamKind::Flag));
    }

    /// A command's full path, e.g. `workflow run` — the *identifying* name.
    ///
    /// Not [`super::Command::leaf_name`] on its own, which is ambiguous in exactly the place it
    /// matters: `flow run`, `schedule run`, and `workflow run` all have `leaf_name == "run"`, and
    /// two of the three are HANDOFF. A failure message reading "`cao run` is HANDOFF with no
    /// reason" would send the reader to the wrong row. Found by reading a mutation's own output
    /// rather than by review. (#321)
    fn full_name(command: &super::Command) -> String {
        match command.parent {
            Some(parent) => format!("{parent} {}", command.leaf_name),
            None => command.leaf_name.to_string(),
        }
    }

    /// Counts each policy across the whole table, by asking production code.
    ///
    /// Returns `(in_app, handoff, hidden)`. The counts are *derived*; every number they are
    /// compared against is a hard-coded literal in the test body. That direction matters — see
    /// [`the_policy_distribution_is_twentyfour_eighteen_onehundredtwenty`].
    fn distribution() -> (usize, usize, usize) {
        let mut counts = (0, 0, 0);
        for id in DISPLAY_ORDER {
            match policy(id) {
                Policy::InApp => counts.0 += 1,
                Policy::Handoff => counts.1 += 1,
                Policy::Hidden => counts.2 += 1,
            }
        }
        counts
    }

    /// Test 1 — **the policy distribution is 24 IN-APP / 18 HANDOFF / 120 HIDE, totalling 162.**
    ///
    /// Every number here is a **hard-coded literal**, and that is the entire design of the test.
    /// Deriving any of them from the table — `assert_eq!(in_app, TABLE.iter().filter(..).count())`
    /// — compares production against itself and can never fail. That vacuous-guard shape is the
    /// dominant failure mode in this project's history, so it is worth naming what this test
    /// would look like if it had it.
    ///
    /// **Four assertions rather than one summed check**, also deliberately: a single
    /// `in_app + handoff + hidden == 162` stays green when a command moves from IN-APP to HIDE,
    /// because the total is conserved. Reclassification is exactly the change most likely to
    /// happen by accident, so each policy is pinned separately and the failure names *which* one
    /// moved.
    ///
    /// The distribution's own history is why the literals are worth this much care: the design
    /// recorded 33/5/22 = 60, Bolt 1 added `cao tui`, and an earlier revision of the
    /// implementation plan "corrected" the total to 61 while leaving the decomposition at
    /// 33/5/24 — which sums to 62. Fixing an instance without re-deriving the count is the same
    /// failure mode twice over. (#321)
    ///
    /// Then **OQ-6 moved 11 more**, from IN-APP to HANDOFF: `api/main.py` has no route that does
    /// their work, and ADR-02 forbids the subprocess execution that would be the only alternative,
    /// so they cannot run captured in-pane at all. `decisions.md:121` had claimed "33 of 38 IN-APP
    /// commands have a route" — the real figure is 21 served plus `profile find` client-side.
    /// The count reached 22/16/23 only after being wrong at 38/7/15, 33/5/22, and 33/5/24. (#321)
    ///
    /// **Then four commands turned up that had been missing entirely.** `cao memory relationships`
    /// {list, inspect, promote, reject} were added to the CLI by PR #524 (issue #511) and never
    /// reached this table, so the figures were 22/16/23 = 61 while the Click tree had 65 leaves.
    /// All four are HIDE, per `project.md`'s mandated default for an unclassified command. A second
    /// merge then brought `cao workflow` {`runs`, `result`, `wait`, `events`} from PR #525 — caught
    /// in CI, which tests the PR merged against `main` and so saw four commands a local run could
    /// not. `runs`/`result` are ordinary journal reads (IN-APP); `wait`/`events` are unbounded
    /// (HANDOFF). That gave **24/18/27 = 69**. U11-A then added five local `memory vault`
    /// maintenance commands, all HIDE because no TUI or MCP path may schedule vault reads,
    /// yielding **24/18/32 = 74**. A third merge from `main` then brought a single leaf,
    /// `cao workflow approve` (PR #650, issue #583 Bolt 2) — HIDE, because authorising a plan
    /// identifier is not a front-door action — giving **24/18/33 = 75**.
    /// Then issue **#616** added six `cao agent *` leaves (assign/cancel/handoff/result/
    /// send-message/status), all HIDE per the same mandated default — none has been deliberately
    /// reviewed for IN-APP or HANDOFF yet. That gives **24/18/39 = 81**.
    ///
    /// Then **CAO on EKS v2** added nine: `cao fleet {status, shutdown}` and `cao worker {list,
    /// status, send, sessions, attach, logs, release}`, all HIDE. Unlike every earlier addition,
    /// these are HIDE for a reason beyond "not yet reviewed" — they address a remote cluster
    /// through two environment variables this process cannot read, so an offered row would be a
    /// row that fails on any machine without them. **24/18/48 = 90**.
    ///
    /// **And it happened again.** `cao workflow step` (issue #640) reached the Click tree with no
    /// row here, and the guard — not review — is what said so. It is HIDE, per `project.md`'s
    /// mandated default for a command not yet deliberately reviewed. With `step` on top of the
    /// EKS v2 nine, the figures are **24/18/49 = 91**. The guard catching a missing row again is
    /// the argument for keeping the cross-language check. The shape of these failures was that
    /// every count here remained internally consistent and every local test stayed green until
    /// `test/test_command_catalog_matches_click.py` compared the table against the CLI.
    ///
    /// **Then `cao plugin` {add, list, remove, validate} landed** with Agent Plugins 1.0.0
    /// support (#573). All four are HIDE: requirements.md 16.5 forbids the surface reaching
    /// end users while the gate is closed. HANDOFF would not have satisfied that — a HANDOFF
    /// row is offered in navigation and drives the terminal, so it ships the surface — and
    /// only HIDE is "not offered at all" (FR-4.3). When the gate opens these become HANDOFF,
    /// not IN-APP, because `remove` needs a warn-then-confirm exchange that a captured
    /// one-shot request cannot carry. The twelve `cao decisions` leaves are also HIDE because
    /// they are local operator controls, and so are the three `cao decisions match` leaves
    /// {show, check, explain} that #1199 added: they read the local model catalog in-process,
    /// with no HTTP route. Experimental `cao remote` adds four local/SSH commands, all HIDE
    /// pending a reviewed TUI interaction, yielding **24/18/75 = 117**. `cao workflow upgrade`
    /// then added one more HIDE (a review-then-write file rewrite with no TUI pane yet), giving
    /// **24/18/76 = 118**. `cao memory dream` added a hidden dry-run command, yielding
    /// **24/18/77 = 119**. The two `cao setup` leaves are hidden pending review,
    /// yielding **24/18/79 = 121**. `cao remote connect` adds another HIDE
    /// (interactive login and SSH setup), giving **24/18/80 = 122** on main. On the backlog
    /// branch, six opt-in `cao task` leaves (all HIDE) had given **24/18/85 = 127** and the 22
    /// opt-in backlog leaves **24/18/107 = 149**; the two lines merged give **24/18/108 = 150**.
    /// The two backlog attempt leaves, shown only while `backlog.attempts.enabled` is on, are
    /// HIDE too, giving **24/18/110 = 152**. The two `cao conductor backlog` leaves, shown
    /// under the same flag, are HIDE as well, giving **24/18/112 = 154**. The backlog `wakes` leaf,
    /// shown only while `backlog.wake.mode` makes wakes active, is HIDE too, giving
    /// **24/18/113 = 155**. Two changes then landed side by side, each adding one more HIDE leaf:
    /// `cao memory vault init` (#722), and the backlog `needs-you` leaf, shown under the same
    /// setting as `wakes`. Together they give **24/18/115 = 157**. `cao workplace init` asks a
    /// person at a terminal two questions, so it is HIDE too, giving **24/18/116 = 158**.
    /// `cao act check` (#2056) is one more HIDE: it reads the repository of the current folder and
    /// has no HTTP route, giving **24/18/117 = 159**.
    /// The local `cao profile preview` command adds one HIDE, giving **24/18/118 = 160** on main.
    /// Adding the hidden `cao memory store` leaf gives **24/18/119 = 161**.
    /// `cao act rules` (#2056) is one more HIDE: its rules file is on this machine and it has no
    /// HTTP route, giving **24/18/120 = 162**.
    #[test]
    fn the_policy_distribution_is_twentyfour_eighteen_onehundredtwenty() {
        let (in_app, handoff, hidden) = distribution();

        assert_eq!(in_app, 24, "expected 24 IN-APP commands, found {in_app}");
        assert_eq!(handoff, 18, "expected 18 HANDOFF commands, found {handoff}");
        assert_eq!(hidden, 120, "expected 120 HIDE commands, found {hidden}");
        assert_eq!(
            in_app + handoff + hidden,
            162,
            "the three policy counts must account for all 162 leaf commands of the Click tree"
        );

        // The three counts summing to 162 does not prove 162 *distinct* commands were counted: a
        // duplicated entry in DISPLAY_ORDER would inflate one policy while a real command went
        // uncounted, and the arithmetic above would still close. DISPLAY_ORDER is generated, so
        // this is a live hazard rather than a theoretical one.
        let distinct: BTreeSet<CommandId> = DISPLAY_ORDER.iter().copied().collect();
        assert_eq!(
            distinct.len(),
            162,
            "DISPLAY_ORDER must list 162 DISTINCT commands; a duplicate would let one command go \
             uncounted while the totals still summed correctly"
        );
    }

    /// Test 1b — **every [`CommandId`] variant is listed in [`DISPLAY_ORDER`]** (FR-4.3).
    ///
    /// # The hole this closes, found by mutation rather than by review
    ///
    /// The exhaustive `match` in [`entry`] proves a variant is **classified**. Nothing proved it
    /// was **reachable**. Measured: adding a `SessionKill` variant, satisfying both `E0004`
    /// errors (a row here and a route arm in `server.rs`), and simply *forgetting*
    /// [`DISPLAY_ORDER`] **compiled cleanly and passed all 151 tests** — leaving a command that
    /// is classified, routed, and absent from navigation forever.
    ///
    /// That is defect #3 of the three motivating this rewrite wearing a new costume: the
    /// superseded TUI's results pane was likewise built, tested, and never reached from
    /// production. "The compiler has my back" is exactly where a contributor stops checking, so
    /// the uncovered case needs a test rather than a caveat in a doc comment.
    ///
    /// Neither existing guard catches it. [`the_policy_distribution_is_twentyfour_eighteen_onehundredtwenty`]
    /// counts what `DISPLAY_ORDER` *contains*, so a variant missing from it is simply never
    /// counted; and its `distinct.len() == 162` assertion detects a **duplicate**, which is the
    /// opposite direction. [`COMMAND_COUNT`] pins the array's *length*, never its membership.
    ///
    /// # Why an exhaustive match and NOT a discriminant trick
    ///
    /// The first version of this test used `CommandId::WorkflowValidate as usize + 1` to count
    /// variants. **It did not work, and the mutation above is what proved it**: `LAST` names a
    /// specific variant, so appending a new one *after* it leaves the constant stale and the
    /// computed total too low — the very edit the test exists to catch is the edit that
    /// invalidates its own yardstick. It passed the replayed mutation cleanly. A guard whose
    /// reference value is maintained by hand fails exactly when the hand forgets, which is
    /// always the same moment the defect arrives.
    ///
    /// So the count comes from the **compiler** instead. Stable Rust cannot iterate an enum's
    /// variants — that needs `strum` or a macro generating the enum and the array from one list
    /// (the real fix, and a larger change than this guard warrants today). What stable Rust
    /// *does* offer is exhaustiveness: the `match` below has no `_` arm, so **adding a variant
    /// makes this test file stop compiling**, and the contributor is sent here to add it to
    /// `EVERY_ID` — at which point the length assertions do the rest.
    ///
    /// That inverts the maintenance burden. `LAST` had to be *remembered*; `EVERY_ID` cannot be
    /// forgotten, because forgetting it is a build failure in this file.
    ///
    /// The two sources stay independent, which is what keeps this from being the vacuous
    /// `assert_eq!(x.len(), x.len())` shape this project keeps rediscovering: `EVERY_ID` is
    /// written against the **enum**, `DISPLAY_ORDER` against the **display sequence**. (#321)
    #[test]
    fn display_order_lists_every_command_id() {
        /// Maps each variant to itself, purely so the `match` is exhaustive over `CommandId`.
        ///
        /// The body is deliberately trivial; the *type check* is the mechanism. No `_` arm — that
        /// is what turns a new variant into a compile error right here.
        fn every_id() -> Vec<CommandId> {
            // A new `CommandId` variant makes this match non-exhaustive and this file stops
            // compiling. Add the variant to this list AND to DISPLAY_ORDER, then bump
            // COMMAND_COUNT.
            //
            // `needless_match` is allowed because the match is NEEDED for its exhaustiveness
            // check, not for its return value — clippy is judging the body while the type check
            // is the whole point. Replacing it with the identity function clippy suggests would
            // delete the mechanism and leave a test that cannot notice a new variant, which is
            // precisely the defect this test was rewritten to fix. (#321)
            #[allow(clippy::needless_match)]
            fn identity(id: CommandId) -> CommandId {
                match id {
                    CommandId::DecisionsOff => CommandId::DecisionsOff,
                    CommandId::DecisionsEnable => CommandId::DecisionsEnable,
                    CommandId::DecisionsDisable => CommandId::DecisionsDisable,
                    CommandId::DecisionsShow => CommandId::DecisionsShow,
                    CommandId::DecisionsStatus => CommandId::DecisionsStatus,
                    CommandId::DecisionsSet => CommandId::DecisionsSet,
                    CommandId::DecisionsTier => CommandId::DecisionsTier,
                    CommandId::DecisionsTable => CommandId::DecisionsTable,
                    CommandId::DecisionsExclude => CommandId::DecisionsExclude,
                    CommandId::DecisionsTune => CommandId::DecisionsTune,
                    CommandId::DecisionsList => CommandId::DecisionsList,
                    CommandId::DecisionsPurge => CommandId::DecisionsPurge,
                    CommandId::DecisionsMatchCheck => CommandId::DecisionsMatchCheck,
                    CommandId::DecisionsMatchExplain => CommandId::DecisionsMatchExplain,
                    CommandId::DecisionsMatchShow => CommandId::DecisionsMatchShow,

                    CommandId::Info => CommandId::Info,
                    CommandId::Init => CommandId::Init,
                    CommandId::Install => CommandId::Install,
                    CommandId::Launch => CommandId::Launch,
                    CommandId::McpServer => CommandId::McpServer,
                    CommandId::Shutdown => CommandId::Shutdown,
                    CommandId::Tui => CommandId::Tui,
                    CommandId::Update => CommandId::Update,
                    CommandId::ActCheck => CommandId::ActCheck,
                    CommandId::ActRules => CommandId::ActRules,
                    CommandId::AgentAssign => CommandId::AgentAssign,
                    CommandId::AgentCancel => CommandId::AgentCancel,
                    CommandId::AgentHandoff => CommandId::AgentHandoff,
                    CommandId::AgentResult => CommandId::AgentResult,
                    CommandId::AgentSendMessage => CommandId::AgentSendMessage,
                    CommandId::AgentStatus => CommandId::AgentStatus,
                    CommandId::ConfigGet => CommandId::ConfigGet,
                    CommandId::ConfigList => CommandId::ConfigList,
                    CommandId::ConfigPath => CommandId::ConfigPath,
                    CommandId::ConfigSet => CommandId::ConfigSet,
                    CommandId::EnvGet => CommandId::EnvGet,
                    CommandId::EnvList => CommandId::EnvList,
                    CommandId::EnvSet => CommandId::EnvSet,
                    CommandId::EnvUnset => CommandId::EnvUnset,
                    CommandId::FleetShutdown => CommandId::FleetShutdown,
                    CommandId::FleetStatus => CommandId::FleetStatus,
                    CommandId::FlowAdd => CommandId::FlowAdd,
                    CommandId::FlowDisable => CommandId::FlowDisable,
                    CommandId::FlowEnable => CommandId::FlowEnable,
                    CommandId::FlowList => CommandId::FlowList,
                    CommandId::FlowRemove => CommandId::FlowRemove,
                    CommandId::FlowRun => CommandId::FlowRun,
                    CommandId::MemoryClear => CommandId::MemoryClear,
                    CommandId::MemoryCompact => CommandId::MemoryCompact,
                    CommandId::MemoryDelete => CommandId::MemoryDelete,
                    CommandId::MemoryDoctor => CommandId::MemoryDoctor,
                    CommandId::MemoryDream => CommandId::MemoryDream,
                    CommandId::MemoryExport => CommandId::MemoryExport,
                    CommandId::MemoryHeal => CommandId::MemoryHeal,
                    CommandId::MemoryImport => CommandId::MemoryImport,
                    CommandId::MemoryLint => CommandId::MemoryLint,
                    CommandId::MemoryList => CommandId::MemoryList,
                    CommandId::MemoryStore => CommandId::MemoryStore,
                    CommandId::MemoryPromote => CommandId::MemoryPromote,
                    CommandId::MemoryRelationshipsInspect => CommandId::MemoryRelationshipsInspect,
                    CommandId::MemoryRelationshipsList => CommandId::MemoryRelationshipsList,
                    CommandId::MemoryRelationshipsPromote => CommandId::MemoryRelationshipsPromote,
                    CommandId::MemoryRelationshipsReject => CommandId::MemoryRelationshipsReject,
                    CommandId::MemoryRepair => CommandId::MemoryRepair,
                    CommandId::MemoryShow => CommandId::MemoryShow,
                    CommandId::MemoryVaultInit => CommandId::MemoryVaultInit,
                    CommandId::MemoryVaultMigrate => CommandId::MemoryVaultMigrate,
                    CommandId::MemoryVaultRebuild => CommandId::MemoryVaultRebuild,
                    CommandId::MemoryVaultReconcile => CommandId::MemoryVaultReconcile,
                    CommandId::MemoryVaultScan => CommandId::MemoryVaultScan,
                    CommandId::MemoryVaultStatus => CommandId::MemoryVaultStatus,
                    CommandId::PluginAdd => CommandId::PluginAdd,
                    CommandId::PluginList => CommandId::PluginList,
                    CommandId::PluginRemove => CommandId::PluginRemove,
                    CommandId::PluginValidate => CommandId::PluginValidate,
                    CommandId::ProfileCreate => CommandId::ProfileCreate,
                    CommandId::ProfileFind => CommandId::ProfileFind,
                    CommandId::ProfileList => CommandId::ProfileList,
                    CommandId::ProfilePreview => CommandId::ProfilePreview,
                    CommandId::ProfileRemove => CommandId::ProfileRemove,
                    CommandId::ProfileShow => CommandId::ProfileShow,
                    CommandId::ProfileTemplates => CommandId::ProfileTemplates,
                    CommandId::ProfileValidate => CommandId::ProfileValidate,
                    CommandId::RemoteAdd => CommandId::RemoteAdd,
                    CommandId::RemoteCheck => CommandId::RemoteCheck,
                    CommandId::RemoteConnect => CommandId::RemoteConnect,
                    CommandId::RemoteList => CommandId::RemoteList,
                    CommandId::RemoteRemove => CommandId::RemoteRemove,
                    CommandId::ScheduleAdd => CommandId::ScheduleAdd,
                    CommandId::ScheduleDisable => CommandId::ScheduleDisable,
                    CommandId::ScheduleEnable => CommandId::ScheduleEnable,
                    CommandId::ScheduleList => CommandId::ScheduleList,
                    CommandId::ScheduleRemove => CommandId::ScheduleRemove,
                    CommandId::ScheduleRun => CommandId::ScheduleRun,
                    CommandId::SessionList => CommandId::SessionList,
                    CommandId::SessionSend => CommandId::SessionSend,
                    CommandId::SessionStatus => CommandId::SessionStatus,
                    CommandId::SetupList => CommandId::SetupList,
                    CommandId::SetupShow => CommandId::SetupShow,
                    CommandId::SkillsAdd => CommandId::SkillsAdd,
                    CommandId::SkillsList => CommandId::SkillsList,
                    CommandId::SkillsRemove => CommandId::SkillsRemove,
                    CommandId::TerminalRestore => CommandId::TerminalRestore,
                    CommandId::WorkerAttach => CommandId::WorkerAttach,
                    CommandId::WorkerList => CommandId::WorkerList,
                    CommandId::WorkerLogs => CommandId::WorkerLogs,
                    CommandId::WorkerRelease => CommandId::WorkerRelease,
                    CommandId::WorkerSend => CommandId::WorkerSend,
                    CommandId::WorkerSessions => CommandId::WorkerSessions,
                    CommandId::WorkerStatus => CommandId::WorkerStatus,
                    CommandId::TaskAccept => CommandId::TaskAccept,
                    CommandId::TaskApprove => CommandId::TaskApprove,
                    CommandId::TaskCancel => CommandId::TaskCancel,
                    CommandId::TaskHold => CommandId::TaskHold,
                    CommandId::TaskList => CommandId::TaskList,
                    CommandId::TaskShow => CommandId::TaskShow,
                    CommandId::BacklogAccept => CommandId::BacklogAccept,
                    CommandId::BacklogAdd => CommandId::BacklogAdd,
                    CommandId::BacklogApprove => CommandId::BacklogApprove,
                    CommandId::BacklogCancel => CommandId::BacklogCancel,
                    CommandId::BacklogDepend => CommandId::BacklogDepend,
                    CommandId::BacklogHistory => CommandId::BacklogHistory,
                    CommandId::BacklogHold => CommandId::BacklogHold,
                    CommandId::BacklogList => CommandId::BacklogList,
                    CommandId::BacklogPark => CommandId::BacklogPark,
                    CommandId::BacklogPrioritise => CommandId::BacklogPrioritise,
                    CommandId::BacklogPropose => CommandId::BacklogPropose,
                    CommandId::BacklogRefresh => CommandId::BacklogRefresh,
                    CommandId::BacklogRelease => CommandId::BacklogRelease,
                    CommandId::BacklogRequest => CommandId::BacklogRequest,
                    CommandId::BacklogSetCheck => CommandId::BacklogSetCheck,
                    CommandId::BacklogShow => CommandId::BacklogShow,
                    CommandId::BacklogStatus => CommandId::BacklogStatus,
                    CommandId::BacklogUndepend => CommandId::BacklogUndepend,
                    CommandId::BacklogUnpark => CommandId::BacklogUnpark,
                    CommandId::BacklogWeight => CommandId::BacklogWeight,
                    CommandId::BacklogWorkplaceAdd => CommandId::BacklogWorkplaceAdd,
                    CommandId::BacklogWorkplaceShow => CommandId::BacklogWorkplaceShow,
                    CommandId::BacklogAttempts => CommandId::BacklogAttempts,
                    CommandId::BacklogCloseAttempt => CommandId::BacklogCloseAttempt,
                    CommandId::BacklogWakes => CommandId::BacklogWakes,
                    CommandId::BacklogNeedsYou => CommandId::BacklogNeedsYou,
                    CommandId::ConductorBacklogSet => CommandId::ConductorBacklogSet,
                    CommandId::ConductorBacklogClear => CommandId::ConductorBacklogClear,
                    CommandId::WorkflowApprove => CommandId::WorkflowApprove,
                    CommandId::WorkflowCancel => CommandId::WorkflowCancel,
                    CommandId::WorkflowCreate => CommandId::WorkflowCreate,
                    CommandId::WorkflowDelete => CommandId::WorkflowDelete,
                    CommandId::WorkflowEvents => CommandId::WorkflowEvents,
                    CommandId::WorkflowGet => CommandId::WorkflowGet,
                    CommandId::WorkflowList => CommandId::WorkflowList,
                    CommandId::WorkflowResult => CommandId::WorkflowResult,
                    CommandId::WorkflowResume => CommandId::WorkflowResume,
                    CommandId::WorkflowRun => CommandId::WorkflowRun,
                    CommandId::WorkflowRuns => CommandId::WorkflowRuns,
                    CommandId::WorkflowStep => CommandId::WorkflowStep,
                    CommandId::WorkflowStatus => CommandId::WorkflowStatus,
                    CommandId::WorkflowUpdate => CommandId::WorkflowUpdate,
                    CommandId::WorkflowUpgrade => CommandId::WorkflowUpgrade,
                    CommandId::WorkflowWait => CommandId::WorkflowWait,
                    CommandId::WorkflowValidate => CommandId::WorkflowValidate,
                    CommandId::WorkplaceInit => CommandId::WorkplaceInit,
                }
            }

            // Every variant, each passed through the exhaustive map above.
            [
                CommandId::DecisionsOff,
                CommandId::DecisionsEnable,
                CommandId::DecisionsDisable,
                CommandId::DecisionsShow,
                CommandId::DecisionsStatus,
                CommandId::DecisionsSet,
                CommandId::DecisionsTier,
                CommandId::DecisionsTable,
                CommandId::DecisionsExclude,
                CommandId::DecisionsTune,
                CommandId::DecisionsList,
                CommandId::DecisionsPurge,
                CommandId::DecisionsMatchCheck,
                CommandId::DecisionsMatchExplain,
                CommandId::DecisionsMatchShow,
                CommandId::Info,
                CommandId::Init,
                CommandId::Install,
                CommandId::Launch,
                CommandId::McpServer,
                CommandId::Shutdown,
                CommandId::Tui,
                CommandId::Update,
                CommandId::ActCheck,
                CommandId::ActRules,
                CommandId::AgentAssign,
                CommandId::AgentCancel,
                CommandId::AgentHandoff,
                CommandId::AgentResult,
                CommandId::AgentSendMessage,
                CommandId::AgentStatus,
                CommandId::ConfigGet,
                CommandId::ConfigList,
                CommandId::ConfigPath,
                CommandId::ConfigSet,
                CommandId::EnvGet,
                CommandId::EnvList,
                CommandId::EnvSet,
                CommandId::EnvUnset,
                CommandId::FleetShutdown,
                CommandId::FleetStatus,
                CommandId::FlowAdd,
                CommandId::FlowDisable,
                CommandId::FlowEnable,
                CommandId::FlowList,
                CommandId::FlowRemove,
                CommandId::FlowRun,
                CommandId::MemoryClear,
                CommandId::MemoryCompact,
                CommandId::MemoryDelete,
                CommandId::MemoryDoctor,
                CommandId::MemoryDream,
                CommandId::MemoryExport,
                CommandId::MemoryHeal,
                CommandId::MemoryImport,
                CommandId::MemoryLint,
                CommandId::MemoryList,
                CommandId::MemoryPromote,
                CommandId::MemoryRelationshipsInspect,
                CommandId::MemoryRelationshipsList,
                CommandId::MemoryRelationshipsPromote,
                CommandId::MemoryRelationshipsReject,
                CommandId::MemoryRepair,
                CommandId::MemoryShow,
                CommandId::MemoryStore,
                CommandId::MemoryVaultInit,
                CommandId::MemoryVaultMigrate,
                CommandId::MemoryVaultRebuild,
                CommandId::MemoryVaultReconcile,
                CommandId::MemoryVaultScan,
                CommandId::MemoryVaultStatus,
                CommandId::PluginAdd,
                CommandId::PluginList,
                CommandId::PluginRemove,
                CommandId::PluginValidate,
                CommandId::ProfileCreate,
                CommandId::ProfileFind,
                CommandId::ProfileList,
                CommandId::ProfilePreview,
                CommandId::ProfileRemove,
                CommandId::ProfileShow,
                CommandId::ProfileTemplates,
                CommandId::ProfileValidate,
                CommandId::RemoteAdd,
                CommandId::RemoteCheck,
                CommandId::RemoteConnect,
                CommandId::RemoteList,
                CommandId::RemoteRemove,
                CommandId::ScheduleAdd,
                CommandId::ScheduleDisable,
                CommandId::ScheduleEnable,
                CommandId::ScheduleList,
                CommandId::ScheduleRemove,
                CommandId::ScheduleRun,
                CommandId::SessionList,
                CommandId::SessionSend,
                CommandId::SessionStatus,
                CommandId::SetupList,
                CommandId::SetupShow,
                CommandId::SkillsAdd,
                CommandId::SkillsList,
                CommandId::SkillsRemove,
                CommandId::TaskAccept,
                CommandId::TaskApprove,
                CommandId::TaskCancel,
                CommandId::TaskHold,
                CommandId::TaskList,
                CommandId::TaskShow,
                CommandId::BacklogAccept,
                CommandId::BacklogAdd,
                CommandId::BacklogApprove,
                CommandId::BacklogCancel,
                CommandId::BacklogDepend,
                CommandId::BacklogHistory,
                CommandId::BacklogHold,
                CommandId::BacklogList,
                CommandId::BacklogPark,
                CommandId::BacklogPrioritise,
                CommandId::BacklogPropose,
                CommandId::BacklogRefresh,
                CommandId::BacklogRelease,
                CommandId::BacklogRequest,
                CommandId::BacklogSetCheck,
                CommandId::BacklogShow,
                CommandId::BacklogStatus,
                CommandId::BacklogUndepend,
                CommandId::BacklogUnpark,
                CommandId::BacklogWeight,
                CommandId::BacklogWorkplaceAdd,
                CommandId::BacklogWorkplaceShow,
                CommandId::BacklogAttempts,
                CommandId::BacklogCloseAttempt,
                CommandId::BacklogWakes,
                CommandId::BacklogNeedsYou,
                CommandId::ConductorBacklogSet,
                CommandId::ConductorBacklogClear,
                CommandId::TerminalRestore,
                CommandId::WorkerAttach,
                CommandId::WorkerList,
                CommandId::WorkerLogs,
                CommandId::WorkerRelease,
                CommandId::WorkerSend,
                CommandId::WorkerSessions,
                CommandId::WorkerStatus,
                CommandId::WorkflowApprove,
                CommandId::WorkflowCancel,
                CommandId::WorkflowCreate,
                CommandId::WorkflowDelete,
                CommandId::WorkflowEvents,
                CommandId::WorkflowGet,
                CommandId::WorkflowList,
                CommandId::WorkflowResult,
                CommandId::WorkflowResume,
                CommandId::WorkflowRun,
                CommandId::WorkflowRuns,
                CommandId::WorkflowStatus,
                CommandId::WorkflowStep,
                CommandId::WorkflowUpdate,
                CommandId::WorkflowUpgrade,
                CommandId::WorkflowWait,
                CommandId::WorkflowValidate,
                CommandId::WorkplaceInit,
            ]
            .into_iter()
            .map(identity)
            .collect()
        }

        let in_enum: BTreeSet<CommandId> = every_id().into_iter().collect();
        let in_display: BTreeSet<CommandId> = DISPLAY_ORDER.iter().copied().collect();

        // The load-bearing assertion. Set difference rather than a length compare, so the failure
        // NAMES the unreachable command instead of reporting an off-by-one.
        let missing: Vec<CommandId> = in_enum.difference(&in_display).copied().collect();
        assert!(
            missing.is_empty(),
            "these CommandId variants are absent from DISPLAY_ORDER and can therefore NEVER \
             appear in navigation: {missing:?}. Such a command still COMPILES and still passes \
             every other test — `entry()`'s exhaustive match forces it to be classified, and the \
             distribution test only counts what DISPLAY_ORDER already contains. It is the same \
             'built but never reached from production' defect this rewrite exists to fix \
             (FR-4.3). Add each to DISPLAY_ORDER in its group's position and bump COMMAND_COUNT."
        );

        // The converse: a variant listed for display that the enum no longer has cannot occur
        // (the array is typed `[CommandId; _]`), but a DUPLICATE can — and would make the set
        // smaller than the array while every length check above still passed.
        assert_eq!(
            in_display.len(),
            DISPLAY_ORDER.len(),
            "DISPLAY_ORDER contains a duplicate: {} distinct ids across {} slots",
            in_display.len(),
            DISPLAY_ORDER.len()
        );

        // And pin both against the module's own literal, so a wrong-but-internally-consistent
        // pair cannot drift past all three checks.
        assert_eq!(
            in_enum.len(),
            COMMAND_COUNT,
            "`CommandId` declares {} variants but COMMAND_COUNT is {COMMAND_COUNT}",
            in_enum.len()
        );
    }

    /// Test 2 — **`commands()` never returns a `Hidden` entry** (INV-1).
    ///
    /// FR-4.3 requires hidden commands be *absent from navigation*, not greyed out, so a
    /// `Hidden` row reaching a caller is a correctness defect rather than a display nit.
    ///
    /// The length assertion is what stops this being vacuous in the other direction: a
    /// `commands()` that returned an empty `Vec` would satisfy "contains no `Hidden` entry"
    /// perfectly. 42 is `24 + 18` written as a literal for the same reason as test 1. (#321)
    #[test]
    fn commands_excludes_every_hidden_entry() {
        let offered = commands();

        assert_eq!(
            offered.len(),
            42,
            "commands() must offer the 24 IN-APP plus 18 HANDOFF commands and nothing else; an \
             empty or short list would satisfy the Hidden check below while offering nothing. The \
             four `cao plugin *` rows are HIDE pending graduation (#1393), so they are \
             deliberately absent from navigation (requirements.md 16.5, FR-4.3)"
        );

        for command in &offered {
            assert_ne!(
                command.policy,
                Policy::Hidden,
                "commands() returned `cao {}` with policy Hidden; FR-4.3 requires hidden \
                 commands be ABSENT from navigation, not present-and-marked",
                full_name(command)
            );
        }
    }

    /// Test 3 — **every HANDOFF entry carries a non-empty reason** (BR-4, VR-1).
    ///
    /// This is the control against a **wrong** classification, which the exhaustive match cannot
    /// catch at all: `memory compact` and `memory heal` were classified HANDOFF during design,
    /// compiled cleanly, and were wrong — only human review found them. The reason field exists
    /// so the justification sits where a reviewer reads it.
    ///
    /// The count assertion is load-bearing, not decoration. A loop over "every HANDOFF entry"
    /// passes trivially when there are none, so reclassifying all five away would turn this test
    /// green while destroying what it checks. The literal 5 is what makes the loop's body
    /// guaranteed to execute. (#321)
    #[test]
    fn every_handoff_entry_states_a_reason() {
        let mut handoffs = Vec::new();

        for id in DISPLAY_ORDER {
            let command = entry(id);
            let name = full_name(&command);
            match command.policy {
                Policy::Handoff => {
                    let reason = command.handoff_reason.unwrap_or_else(|| {
                        panic!(
                            "`cao {name}` is HANDOFF with handoff_reason: None; BR-4 makes the \
                             reason mandatory because an exhaustive match catches a MISSING \
                             classification but never a WRONG one"
                        )
                    });
                    assert!(
                        !reason.trim().is_empty(),
                        "`cao {name}` is HANDOFF with an empty reason; an empty reason compiles \
                         and is still a defect (VR-1)"
                    );
                    handoffs.push(name);
                }
                // The converse: a reason on a non-HANDOFF row means a classification was
                // changed and its justification left behind, which misleads the next reviewer.
                _ => assert!(
                    command.handoff_reason.is_none(),
                    "`cao {name}` is not HANDOFF but carries a handoff_reason; a stale reason \
                     left behind by a reclassification misinforms review"
                ),
            }
        }

        // The exact list, not merely a count of it. A count alone cannot distinguish "the
        // right sixteen" from "one reclassified in and another out" — and VR-3 exists because a
        // count-only check passed while two commands were misclassified.
        //
        // Eleven of these were IN-APP until OQ-6 (#321): they have NO server route, so under
        // ADR-02's no-subprocess rule the TUI cannot run them captured in-pane at all. Their
        // reasons name the in-process call site, because "no route exists" is a different reason
        // for HANDOFF than the original five's "interactive or unbounded".
        assert_eq!(
            handoffs,
            vec![
                "install",
                "launch",
                "memory import",
                "memory lint",
                "memory promote",
                "memory repair",
                "profile create",
                "profile remove",
                "profile templates",
                "profile validate",
                "schedule run",
                "skills add",
                "skills list",
                "skills remove",
                "workflow events",
                "workflow resume",
                "workflow run",
                "workflow wait"
            ],
            "expected exactly these 18 HANDOFF commands; without this assertion the loop above \
             passes vacuously when zero entries are HANDOFF. `cao plugin *` is deliberately NOT \
             here: those four rows are HIDE until the surface graduates (#1393)"
        );
    }

    /// Test 4 — **all six `cao flow *` commands are HIDE** (FR-4.4).
    ///
    /// `flow` is a deprecated alias for `schedule` whose group Click itself marks
    /// `hidden=True`, at `cli/commands/schedule.py:133` (issue **#378**). FR-4.4 forbids the TUI
    /// resurrecting a command the CLI conceals — and the alias is not inert: invoking it emits a
    /// deprecation warning to stderr, so surfacing all six would give the operator six phantom
    /// commands that complain when run.
    ///
    /// The expected set is written out rather than filtered from the table, so the test reddens
    /// in **both** directions: a seventh `flow` command appearing, and one of the six vanishing.
    /// A `filter(parent == "flow")` loop would silently shrink with the table. (#321)
    #[test]
    fn every_flow_alias_command_is_hidden() {
        const FLOW_COMMANDS: [CommandId; 6] = [
            CommandId::FlowAdd,
            CommandId::FlowDisable,
            CommandId::FlowEnable,
            CommandId::FlowList,
            CommandId::FlowRemove,
            CommandId::FlowRun,
        ];

        for id in FLOW_COMMANDS {
            assert_eq!(
                policy(id),
                Policy::Hidden,
                "{id:?} must be Hidden: Click marks the `flow` group hidden=True at \
                 cli/commands/schedule.py:133, and FR-4.4 forbids the TUI resurrecting a \
                 command the CLI itself conceals (issue #378)"
            );
        }

        let in_table = DISPLAY_ORDER
            .iter()
            .filter(|id| entry(**id).parent == Some("flow"))
            .count();
        assert_eq!(
            in_table, 6,
            "expected exactly 6 `cao flow *` commands in the table; the hard-coded list above \
             cannot notice a seventh being added"
        );

        assert!(
            !commands()
                .iter()
                .any(|command| command.parent == Some("flow")),
            "no `cao flow *` command may appear in the navigable list"
        );
    }

    /// Test 5 — **`cao tui` is HIDE.**
    ///
    /// The 61st entry, and the one the design predicted would arrive: `business-logic-model.md`
    /// recorded `cao tui` as "absent from the table … `skeleton-wheel-bundle` adds the
    /// subcommand", and Bolt 1 duly added it. It is HIDE because the TUI must not offer itself —
    /// launching a second TUI from inside the first is either a no-op or a nested-terminal mess.
    ///
    /// This test is what guards the arithmetic correction described in test 1: if `cao tui` were
    /// ever reclassified, or dropped from the table, the 24/18/49 distribution would stop
    /// describing reality and the reason would be this specific command. (#321)
    #[test]
    fn the_tui_command_does_not_offer_itself() {
        assert_eq!(
            policy(CommandId::Tui),
            Policy::Hidden,
            "`cao tui` must be Hidden: the TUI offering itself as a runnable command nests a \
             second TUI inside the first"
        );

        assert!(
            !commands()
                .iter()
                .any(|command| command.id == CommandId::Tui),
            "`cao tui` must be absent from the navigable list, not merely marked (FR-4.3)"
        );
    }

    /// Test 6 — **`cao launch` has 12 parameters: 1 required, 7 text, 5 flags** (BR-9).
    ///
    /// Every number is hard-coded. The surface was enumerated from the Click tree, and getting
    /// it wrong is not cosmetic in either direction: marking a second parameter required blocks
    /// runs the CLI would accept (FR-2.2), while missing one hides a parameter the operator
    /// needs. An earlier artifact in this record claimed "all 12 parameters are reachable" while
    /// showing only 10 — `--auto-approve` and the positional `message` were the two omitted.
    ///
    /// `message` being **positional** is asserted separately because it changes how a caller
    /// builds argv. `params()` returns the CLI's own spelling (BR-8), so a positional argument
    /// is recognisable by having no `--` prefix — there is no separate flag on [`super::Param`]
    /// for it, and inventing `--message` would make the CLI reject the request. Note also that
    /// `--memory` is a **flag** despite reading like a value-taking option. (#321)
    #[test]
    fn launch_exposes_twelve_parameters_with_agents_the_only_required_one() {
        let launch = params(CommandId::Launch);

        assert_eq!(launch.len(), 12, "`cao launch` declares 12 parameters");

        let required: Vec<&str> = launch
            .iter()
            .filter(|p| p.required)
            .map(|p| p.name)
            .collect();
        assert_eq!(
            required,
            vec!["--agents"],
            "`--agents` is the ONLY required parameter of `cao launch`; marking a second one \
             required blocks runs the CLI would accept (FR-2.2)"
        );

        let text = launch.iter().filter(|p| p.kind == ParamKind::Text).count();
        let flags = launch.iter().filter(|p| p.kind == ParamKind::Flag).count();
        assert_eq!(text, 7, "7 of the 12 take a value");
        assert_eq!(flags, 5, "5 of the 12 are boolean flags");

        let message = launch
            .iter()
            .find(|p| p.name == "message")
            .expect("`cao launch` takes a trailing positional `message` argument");
        assert!(
            !message.name.starts_with("--"),
            "`message` is a POSITIONAL argument, so it must carry no `--` prefix; a caller \
             building argv places it by position and `--message` is a flag the CLI rejects"
        );
        assert!(
            !message.required,
            "the positional `message` is optional; only `--agents` is required"
        );
    }
}
