/**
 * Path prefix this bundle is served under, with no trailing slash.
 *
 * Vite fills `import.meta.env.BASE_URL` from the `base` config (or `--base` on
 * the CLI) and always terminates it with a slash. A default build therefore
 * gives `/`, so BASE is `''` and every URL built below is byte-identical to the
 * root-absolute paths it replaced. Only a build that opts in with
 * `--base=/some/prefix/` sees a different value.
 *
 * `--base` on its own is not enough to serve the app under a prefix: Vite
 * rewrites the asset references baked into index.html and the bundle, but it
 * cannot touch a URL the app assembles at runtime, because those are ordinary
 * strings it never sees as URLs. The three helpers here are those runtime URLs
 * — REST, the terminal WebSocket, the workflow event stream — and they are the
 * whole set (`DashboardHome`'s `fetch` is a local that shadows the global and
 * calls `api.getTerminalStatus`).
 *
 * A relative `--base` such as `./` cannot work for runtime calls and is not
 * supported; use an absolute prefix.
 */
import { tokenQuery, withAuth } from './auth'

const BASE = import.meta.env.BASE_URL.replace(/\/$/, '')

/**
 * URL for the terminal's xterm WebSocket, honouring BASE. Carries the stored
 * bearer as `?token=` when one is set: a browser cannot put a header on a
 * WebSocket handshake, and the server accepts the token from that query
 * parameter (and redacts it from its access log).
 */
export function terminalSocketUrl(terminalId: string): string {
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${protocol}//${location.host}${BASE}/terminals/${terminalId}/ws${tokenQuery('token', false)}`
}

/**
 * URL for a workflow run's SSE event stream, honouring BASE. Carries the stored
 * bearer as `?access_token=` when one is set, which is what the route accepts
 * for clients that cannot send headers; the `fetch`-based follower sends the
 * header as well.
 */
export function eventStreamUrl(runId: string, afterSeq?: number): string {
  const q = afterSeq != null ? `?after_seq=${afterSeq}` : ''
  return `${BASE}/workflows/runs/${encodeURIComponent(runId)}/events${q}${tokenQuery('access_token', q !== '')}`
}

/**
 * Error thrown by fetchJSON on a non-OK response. Carries the HTTP status and
 * the server's `detail` string so callers can branch on them (e.g. the graph
 * export's 422 secret-gate path surfaces `detail` — the matched PATTERN name
 * only, never the memory bytes). `message` stays "<status> <statusText>" for
 * back-compat with existing callers.
 */
export interface ApiError extends Error {
  status?: number
  detail?: string
  kind?: string
  detailMeta?: Record<string, unknown>
}

/**
 * The text of a list `detail`, such as FastAPI's 422 body or a plain list of
 * messages: each string item, or the `msg` or `message` of each object item,
 * one per line. Undefined when no item has text.
 */
function listDetailText(items: unknown[]): string | undefined {
  const lines: string[] = []
  for (const item of items) {
    const entry = item && typeof item === 'object' ? (item as { msg?: unknown; message?: unknown }) : null
    const text = typeof item === 'string' ? item : entry ? (entry.msg ?? entry.message) : undefined
    if (typeof text === 'string' && text !== '') lines.push(text)
  }
  return lines.length > 0 ? lines.join('\n') : undefined
}

/**
 * The server's explanation of a failed request, for display: `detail`, then
 * each string in an object detail's `errors` list that `detail` does not
 * already hold, one per line. Undefined when the server sent neither.
 */
export function errorDetailText(err: Pick<ApiError, 'detail' | 'detailMeta'> | null | undefined): string | undefined {
  const detail = typeof err?.detail === 'string' ? err.detail : ''
  const listed = err?.detailMeta && !Array.isArray(err.detailMeta) ? err.detailMeta.errors : undefined
  const extra = Array.isArray(listed)
    ? listed.filter((e): e is string => typeof e === 'string' && e !== '' && !detail.includes(e))
    : []
  const lines = [detail, ...extra].filter(line => line !== '')
  return lines.length > 0 ? lines.join('\n') : undefined
}

async function fetchJSON<T>(url: string, opts?: RequestInit & { timeoutMs?: number }): Promise<T> {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), opts?.timeoutMs ?? 10000)
  try {
    const res = await fetch(`${BASE}${url}`, { ...opts, headers: withAuth(opts?.headers), signal: controller.signal })
    if (!res.ok) {
      // Best-effort read of the JSON error body to expose the server's
      // `detail` without leaking a full response. A non-JSON body is fine —
      // detail just stays undefined.
      let detail: string | undefined
      let kind: string | undefined
      let detailMeta: Record<string, unknown> | undefined
      try {
        const body = await res.json()
        if (body && typeof body.detail === 'string') detail = body.detail
        // A list detail reads as its messages, not as a bare status.
        if (body && Array.isArray(body.detail)) detail = listDetailText(body.detail)
        if (body && body.detail && typeof body.detail === 'object') {
          detailMeta = body.detail as Record<string, unknown>
          if (typeof detailMeta.message === 'string') detail = detailMeta.message
          if (typeof detailMeta.kind === 'string') kind = detailMeta.kind
        }
      } catch { /* non-JSON error body */ }
      const err: ApiError = new Error(`${res.status} ${res.statusText}`)
      err.status = res.status
      err.detail = detail
      err.kind = kind
      err.detailMeta = detailMeta
      throw err
    }
    // A 204 No Content — e.g. the workflow-run DELETE (U7/#504) — has no JSON
    // to parse. Neither does ANY successful response whose body is empty or
    // whitespace-only, which is a real deployment condition on this
    // SSE-adjacent surface: an intermediary proxy can strip a body. Read the
    // body as text once and parse it ourselves so both cases return undefined
    // instead of letting res.json() throw. Additive: every pre-existing
    // endpoint returns a non-empty JSON body, so existing callers are
    // unaffected.
    const text = await res.text()
    if (text.trim() === '') return undefined as T
    return JSON.parse(text) as T
  } finally {
    clearTimeout(timeout)
  }
}

/** Shape of `GET /health`. Only the fields this client reads are declared. */
export interface HealthInfo {
  status: string
  service?: string
  terminal_backend?: string
  /** The init budget the SERVER applies, in seconds (#1002 P3-1). Absent on an older server. */
  provider_init_timeout?: number
  components?: Record<string, string>
  /** The server's installed package version. Absent on an older server. */
  version?: string
  /** The operator's name for this server (`CAO_INSTANCE_LABEL`). Null when unset, absent on an older server. */
  instance_label?: string | null
}

// ── Create budgets, sized from the server's provider_init_timeout ───────────
// Issues #710, #1002.
//
// `POST /sessions` (without `initial_message`), `POST /sessions/{name}/terminals`
// and `POST /flows/{name}/run` are answered only AFTER the server finishes
// `provider.initialize()`. The budget such a call needs is a function of the
// value the server is itself waiting out — `server.provider_init_timeout` — and
// of nothing else. These three carried a flat 90 s, which is below a SUCCESSFUL
// Antigravity init at stock settings (430 s, see below): the browser aborted and
// showed a failure while the server went on building the worker, the same defect
// #710 reported for the CLI.
//
// #1002 fixed the Python clients by routing every create through
// `utils/init_allowance.synchronous_create_timeout`, and added an AST lint
// (`test/test_synchronous_create_timeout_boundary.py`) that fails any new fixed
// literal on a create call. That lint cannot see TypeScript, so
// `web/src/test/create-budget.test.ts` is its web-side equivalent: it enumerates
// the create call sites by name, requires each to reach its budget through
// `createBudgetMs()`, and fails on a `timeoutMs` literal.

/**
 * Budget used when `GET /health` cannot be read, or reports no
 * `provider_init_timeout` because the server predates #1002.
 *
 * 90_000 is the fixed literal these three calls carried before the budget
 * became derived, kept exactly so an unreachable or older server leaves the UI
 * behaving as it did rather than changing two things at once.
 */
export const FALLBACK_CREATE_BUDGET_MS = 90000

/**
 * Budget for the `/health` read itself. Deliberately well under the 10 s
 * default: it sits in front of every create, and a server that cannot answer a
 * trivial localhost GET promptly is not one whose init budget is worth waiting
 * for — the create falls back and proceeds.
 */
const HEALTH_READ_BUDGET_MS = 5000

// The constants below mirror `cli_agent_orchestrator/utils/init_allowance.py`
// and the two provider modules it reads, so this client and the Python clients
// derive the SAME number from the same `provider_init_timeout`. They are
// duplicated because the browser cannot import Python; the drift guard is
// `create-budget.test.ts`, which reads all three Python sources and fails if any
// of these values stops matching.
//
// `_INIT_PHASES`: a successful init legitimately spans several T-bounded phases;
// the longest linear shape is ~3T, and the fourth T is margin.
const INIT_PHASES = 4
// `_DELIVERY_CONFIRM_ALLOWANCE`: the server's confirm-and-resubmit loop after a
// send, with headroom for pre-dispatch work and polling.
const DELIVERY_CONFIRM_ALLOWANCE_S = 60
// `antigravity_cli.SHELL_WAIT_TIMEOUT_S` / `READY_TIMEOUT_FLOOR_S`.
const ANTIGRAVITY_SHELL_WAIT_S = 10
const ANTIGRAVITY_READY_FLOOR_S = 180
// `kimi_cli.READY_TIMEOUT_FLOOR_S`.
const KIMI_READY_FLOOR_S = 120

/**
 * Milliseconds a client should allow for server-side init plus delivery
 * confirmation, given the server's `provider_init_timeout` in seconds.
 *
 * The port of `init_allowance.init_allowance`: the largest of the linear
 * `INIT_PHASES * T` bound and the two fixed-floor provider shapes, so a
 * successful init on any known shape of provider stays inside the budget, then
 * the delivery-confirmation headroom on top. Both floor shapes exceed the
 * linear bound at stock settings — at T=60 Antigravity needs
 * `10 + 2*180 = 370 s` against a linear 240 s — which is precisely why a flat
 * literal could not be right.
 *
 * `Math.trunc` rather than `Math.round`, matching the Python `int(bound)`.
 */
export function initAllowanceMs(providerInitTimeoutS: number): number {
  const t = providerInitTimeoutS
  const bound = Math.max(
    INIT_PHASES * t,
    ANTIGRAVITY_SHELL_WAIT_S + 2 * Math.max(ANTIGRAVITY_READY_FLOOR_S, t),
    t + 2 * Math.max(KIMI_READY_FLOOR_S, t),
  )
  return (Math.trunc(bound) + DELIVERY_CONFIRM_ALLOWANCE_S) * 1000
}

/**
 * Cached derived budget. `provider_init_timeout` is server configuration, so one
 * read per page load is enough; a reload picks up a change.
 *
 * Only a SUCCESSFUL read is cached. Caching a failure would pin the 90 s
 * fallback for the lifetime of the page over one transient blip, and the cost of
 * retrying is a 5 s GET in front of an operation that takes minutes.
 */
let cachedCreateBudgetMs: number | null = null
let inFlightHealthRead: Promise<number> | null = null

/**
 * Client deadline (ms) for a create the server answers only after init.
 *
 * Every create call site in this module takes its budget from here. Never write
 * a literal on one: raising `provider_init_timeout` has to move the client
 * deadline with it, which is the whole defect in #710.
 *
 * Known limit: the Python helper also honours a PROFILE-level
 * `provider_init_timeout` override, which `GET /health` does not report — the UI
 * sizes from the server's global value only. A profile that overrides it ABOVE
 * the global is therefore still under-budgeted here, which is the pre-existing
 * behaviour and not a regression.
 */
export async function createBudgetMs(): Promise<number> {
  if (cachedCreateBudgetMs !== null) return cachedCreateBudgetMs
  if (inFlightHealthRead !== null) return inFlightHealthRead

  const read = (async (): Promise<number> => {
    try {
      const health = await fetchJSON<HealthInfo>('/health', { timeoutMs: HEALTH_READ_BUDGET_MS })
      const timeout = health?.provider_init_timeout
      if (typeof timeout !== 'number' || !Number.isFinite(timeout) || timeout <= 0) {
        return FALLBACK_CREATE_BUDGET_MS
      }
      cachedCreateBudgetMs = initAllowanceMs(timeout)
      return cachedCreateBudgetMs
    } catch {
      // Sizing a wait must never fail the call it is sizing.
      return FALLBACK_CREATE_BUDGET_MS
    } finally {
      inFlightHealthRead = null
    }
  })()
  inFlightHealthRead = read
  return read
}

export interface Session {
  id: string
  name: string
  status: string
}

export interface Terminal {
  ephemeral?: boolean
  description: string | null
  id: string
  name: string
  provider: string
  session_name: string
  agent_profile: string | null
  status: string | null
  status_generation?: number | null
  last_active: string | null
}

/** One node of `GET /terminals/{id}/lineage` (#1667). Keys that do not apply to a kind are null. */
export interface LineageNode {
  id: string
  /** A node in the same response, or null. */
  parent_id: string | null
  /** 0 at the walk's root, 1 for its children, -1 for its parent. */
  level: number
  kind: 'launch' | 'run' | 'unresolved'
  launch_id: number | null
  terminal_id: string | null
  run_id: string | null
  primitive: string | null
  parent_source: string | null
  root_reason: string | null
  session_name: string | null
  target_name: string | null
  provider: string | null
  alive: boolean | null
  has_edge: boolean | null
  started_at: string | null
  ended_at: string | null
  end_reason: string | null
  reason: string | null
}

export interface Lineage {
  /** The `id` of the node for the terminal that was asked about. */
  root: string
  nodes: LineageNode[]
  /** A depth or node limit left a node out. */
  truncated: boolean
}

export interface SessionDetail {
  session: Session
  terminals: TerminalMeta[]
}

export interface TerminalMeta {
  ephemeral?: boolean
  description: string | null
  id: string
  pending_inbox_count?: number
  oldest_pending_inbox_at?: string | null
  tmux_session: string
  tmux_window: string
  provider: string
  agent_profile: string | null
  created_at: string | null
  last_active: string | null
  /** Live status, lowercase (`idle`, `processing`, ...). Set by GET /sessions/{name}
      from the status monitor; absent on other routes that return terminal rows. */
  status?: string | null
}

/**
 * Known profile source values the backend can emit.
 * Using `string` (not a closed union) so new provider-discovered directories
 * and custom agent directories are accepted without repeated type widening.
 */
export type AgentProfileSource = string

export interface AgentProfileInfo {
  name: string
  description: string
  source: AgentProfileSource
  // Other enabled directories that also define this profile name (the winner
  // above is what loads). Empty/absent when the name is unique. (GH #280)
  duplicated_in?: string[]
}

/**
 * One row from `GET /agents/profiles/search`. The backend contract
 * (services/profile_search.py RESULT_FIELDS) is metadata-only: the profile
 * prompt body is never returned. `score` = `coverage` + a BM25 tie-break
 * fraction below 1, so descending score always agrees with the server's
 * result order — the client must preserve that order, never re-sort.
 */
export interface ProfileSearchResult {
  name: string
  description: string
  capabilities: string[]
  tags: string[]
  role: string
  source: AgentProfileSource
  coverage: number
  score: number
}

/**
 * One entry of a profile's `params` block: a param that a workflow step using
 * the profile fills in. A missing `type` means `string` and a missing
 * `required` means `false`. `default`, `description` and `enum` are present
 * only when the profile sets them. An int default is a number and a bool
 * default is a boolean.
 */
export interface ProfileParamDecl {
  type?: 'string' | 'int' | 'bool'
  required?: boolean
  default?: string | number | boolean
  description?: string
  enum?: Array<string | number>
}

/**
 * Parsed profile from `GET /agents/profiles/{name}`. This response is
 * *resolved* (env-var placeholders substituted) — fine for display, but an
 * editor must load `GET /agents/profiles/{name}/source` instead so a save
 * never persists resolved secrets. Only the fields this client reads are
 * declared; the endpoint returns the full model with nulls excluded.
 */
export interface AgentProfileDetail {
  name: string
  description: string
  provider?: string
  model?: string
  role?: string
  tags?: string[]
  capabilities?: string[]
  /** The params a workflow step must fill, in declaration order. */
  params?: Record<string, ProfileParamDecl>
}

/** One scaffold template from `GET /agents/profiles/templates`. `name` is `category/name`. */
export interface TemplateSummary {
  name: string
  description: string
}

/**
 * One finding from the profile validator, shared by
 * `POST /agents/profiles/validate` and the write routes' `warnings`.
 */
export interface ProfileValidationMessage {
  severity: 'error' | 'warning'
  message: string
  path?: string | null
}

export interface ProfileValidationResponse {
  valid: boolean
  messages: ProfileValidationMessage[]
  /**
   * The params block the validator read from the submitted text, as written
   * (a `${X}` stays `${X}`), in declaration order. An object, possibly empty,
   * when the frontmatter has a `params` key and the validator reports no
   * error for it. null when there is no `params` key, the block has errors,
   * or the document has an error that stopped the checks.
   */
  params?: Record<string, ProfileParamDecl> | null
}

/**
 * Outcome of a profile create or replace. `warnings` carries advisory
 * findings that did not block the write; error findings reject with 400
 * (detail shape `{message, errors}`) and never reach here.
 */
export interface ProfileWriteResponse {
  name: string
  warnings: ProfileValidationMessage[]
}

export interface TemplatePreview {
  template: string
  content: string
}

export interface AgentDirsSettings {
  agent_dirs: Record<string, string>
  extra_dirs: string[]
  // Directory paths toggled OFF: kept in the list but skipped when scanning
  // for agent profiles. (GH #280/#281)
  disabled_dirs?: string[]
}

export interface DirectoryListing {
  path: string
  parent: string | null
  dirs: string[]
}

export interface InboxMessage {
  id: string
  sender_id: string
  receiver_id: string
  message: string
  status: 'pending' | 'delivered' | 'failed'
  created_at: string | null
}

export interface Flow {
  name: string
  file_path: string
  schedule: string
  agent_profile: string
  provider: string
  script: string | null
  last_run: string | null
  next_run: string | null
  enabled: boolean
  prompt_template: string | null
}

export interface ProviderInfo {
  name: string
  binary: string
  installed: boolean
}

export interface MemoryStatus {
  enabled: boolean
}

export interface MemorySummary {
  key: string
  scope: string
  scope_id: string | null
  memory_type: string
  tags: string
  created_at: string
  updated_at: string
}

export interface MemoryDetail extends MemorySummary {
  content: string
}

// ── Graph layer (Issue #348) ────────────────────────────────────────────
// Wire shape of GET /graph/{provider}. Mirrors the server's GraphView.to_dict
// (src/cli_agent_orchestrator/api/main.py get_graph_endpoint). `attrs` is an
// open bag — the renderer reads is_hub / is_orphan but the server may add more.
export interface GraphNode {
  id: string
  kind: string
  label: string
  status: string
  attrs: Record<string, unknown>
}

export interface GraphEdge {
  source: string
  target: string
  type: string
  attrs: Record<string, unknown>
}

export interface GraphView {
  nodes: GraphNode[]
  edges: GraphEdge[]
  meta: Record<string, unknown>
}

// Request body for POST /graph/{provider}/export. `dest` MUST be a relative
// name; the server confines it under CAO_GRAPH_EXPORT_ROOT and rejects
// absolute/traversal paths with 400.
export interface GraphExportBody {
  sink: string
  dest: string
  options?: Record<string, unknown>
}

export interface GraphExportResult {
  written_files: string[]
  sink: string
  dest: string
}

// ── Workflow run journal (Issue #504 / U8) ──────────────────────────────
// Wire shapes for the durable workflow-run read APIs consumed by the
// Workflows web surface. Each interface mirrors a server Pydantic model in
// src/cli_agent_orchestrator/api/main.py (RunInspection, StepInspection,
// EventTimelinePage, RunComparison, DiagnosticBundle) or a sibling-intent
// (#505) shape (RunSummaryRow). All read-only over already-built endpoints;
// U8 adds NO server code.

/**
 * One durable event row (server EventRow, workflow_journal.py — all 21 columns).
 * `seq` is the SOLE ordering authority (never order by `ts`). The two
 * `terminal_offset_*` fields are the null-offset seam: currently ALWAYS null until
 * offset-capture emission is wired — SyncedTerminalPane degrades gracefully
 * on null and lights up unchanged the moment they populate.
 */
export interface WorkflowEvent {
  run_id: string
  seq: number
  event_type: string
  event_schema_version: number
  ts: string
  step_id?: string | null
  attempt?: number | null
  state?: string | null
  elapsed_ms?: number | null
  provider?: string | null
  agent_profile?: string | null
  engine?: string | null
  terminal_id?: string | null
  terminal_offset_start?: number | null
  terminal_offset_len?: number | null
  error_kind?: string | null
  reason?: string | null
  validation_result?: string | null
  output_ref?: string | null
  iteration?: number | null
  which_guard_fired?: string | null
}

/**
 * A DECLARED hole in a run's event sequence (server GapMarker). The API
 * declares gaps as data — the client renders exactly what it is told and
 * NEVER infers a gap from event numbering (BR-4).
 */
export interface GapMarker {
  after_seq: number
  before_seq: number
  missing_count: number
  reason: string
}

/**
 * A step's saved final answer: the step row's `result_json` envelope as the
 * inspection returns it. `text` is the agent's last message, with secrets
 * redacted and capped by the server; `truncated` and `redacted` say whether
 * either happened.
 */
export interface StepResultEnvelope {
  text: string
  status: string
  truncated: boolean
  redacted: boolean
}

/** One step's durable projection inside a RunInspection (server StepInspection). */
export interface StepInspection {
  id: string
  state: string
  attempts: number
  output_json?: string | null
  error?: string | null
  error_kind?: string | null
  /** Set while the step runs, from the moment its terminal exists. */
  terminal_id?: string | null
  reprompted?: number | null
  call_fingerprint?: string | null
  /** The saved final answer, or null when the row has none (an older run, or a step that has not settled). */
  result?: StepResultEnvelope | null
}

/**
 * `GET /workflows/runs/{run_id}/steps/{step_id}/screen`: a read-only capture of
 * a running step's screen as plain text, with secrets redacted. 410 once the
 * step's terminal has ended.
 */
export interface StepScreen {
  terminal_id: string
  text: string
  truncated: boolean
  redacted: boolean
  /** ISO-8601 UTC time of the capture. */
  captured_at: string
}

/**
 * `GET /workflows/runs/{run_id}/steps/{step_id}/transcript`: the saved
 * transcript of a finished step, with secrets redacted. 404 until the file
 * exists, and after retention deletes it.
 */
export interface StepTranscript {
  terminal_id: string
  text: string
  truncated: boolean
  redacted: boolean
}

/** Enriched single-run inspection (server RunInspection, FR-5.1). */
export interface RunInspection {
  run_id: string
  workflow_name: string
  state: string
  current_step_id?: string | null
  started_at: string
  finished_at?: string | null
  tier: string
  steps: StepInspection[]
}

/** A batch page of a run's ordered event timeline (server EventTimelinePage). */
export interface EventTimelinePage {
  events: WorkflowEvent[]
  gaps: GapMarker[]
  next_after_seq: number | null
}

/** An offset-ranged terminal-log read (server TerminalOutputRange, U5/FR-4.3). */
export interface TerminalOutputRange {
  terminal_id: string
  offset: number
  length: number
  data: string
}

/** One run's side of an aligned comparison step (server StepComparisonSide). */
export interface StepComparisonSide {
  attempts: number
  duration_ms?: number | null
  provider?: string | null
  agent_profile?: string | null
  validation?: string | null
  state: string
  error_kind?: string | null
  reprompted?: number | null
}

/**
 * One aligned step across two runs (server StepComparison). `status` is
 * `aligned` | `added` (only in compare) | `removed` (only in baseline) — a
 * step present in one run and absent in the other is ALWAYS surfaced (BR-1).
 */
export interface StepComparison {
  step_id: string
  status: 'aligned' | 'added' | 'removed' | string
  a?: StepComparisonSide | null
  b?: StepComparisonSide | null
}

/** A reference-level output/artifact difference for an aligned step (server OutputDiff). */
export interface OutputDiff {
  step_id: string
  a_refs: string[]
  b_refs: string[]
}

/** Compare two runs by aligned step (server RunComparison, FR-8). */
export interface RunComparison {
  baseline_run_id: string
  compare_run_id: string
  steps: StepComparison[]
  output_diffs: OutputDiff[]
}

/** A step's terminal outcome inside a DiagnosticBundle (server StepOutcome). */
export interface StepOutcome {
  step_id: string
  state: string
  error_kind?: string | null
}

/** Provider/agent/engine metadata for a bundle (server BundleEnvironment). */
export interface BundleEnvironment {
  providers: string[]
  agent_profiles: string[]
  engines: string[]
}

/** A terminal-log offset-range reference in a bundle (server TerminalReference). */
export interface TerminalReference {
  terminal_id: string
  offset_start?: number | null
  offset_len?: number | null
}

/** Terminal + artifact references for a bundle (server BundleReferences). */
export interface BundleReferences {
  terminals: TerminalReference[]
  artifacts: string[]
}

/** A retention-safe, size-limited output excerpt (server BundleExcerpt). */
export interface BundleExcerpt {
  step_id: string
  excerpt: string
}

/** A run's troubleshooting export bundle (server DiagnosticBundle, FR-9). */
export interface DiagnosticBundle {
  spec_id: string
  spec_content_hash: string
  inputs: string
  events: WorkflowEvent[]
  gaps: GapMarker[]
  step_outcomes: StepOutcome[]
  environment: BundleEnvironment
  references: BundleReferences
  excerpts: BundleExcerpt[]
  capture_enabled: boolean
}

/** The largest page `GET /workflows/runs` returns (its `limit` is at most 500). */
export const WORKFLOW_RUN_PAGE_MAX = 500

/**
 * The run-list row owned by sibling intent #505 (FINAL, stable shape — #505 is
 * done). CONSUMED here, not built. `GET /workflows/runs` returns an array of
 * these; U8 never reimplements the list endpoint.
 */
export interface RunSummaryRow {
  run_id: string
  workflow_name: string
  state: string
  tier: string
  started_at: string
  finished_at: string | null
  current_step_id: string | null
}

/** Read-only fleet summary from `GET /fleet/status`. */
export interface FleetStatus {
  broker: string
  live: number
  cleanup_pending: number
  states: Record<string, number>
}

/** One broker inventory row from `GET /fleet/workers` (server-side allowlisted). */
export interface FleetWorker {
  worker_id: string
  state: string
  reason: string | null
  agent_profile: string | null
  provider: string | null
  age_seconds: number | null
  workload_present: boolean
  cleanup_pending: boolean
  lease_tracked: boolean
}

export interface FleetWorkerList {
  broker: string
  workers: FleetWorker[]
}

/** `GET /fleet/workers/{id}`: the `cao worker status` view. */
export interface FleetWorkerDetail {
  worker_id: string
  lease: FleetWorker | null
  terminal: {
    id: string
    name: string | null
    session_name: string | null
    agent_profile: string | null
    provider: string | null
    status: string | null
  } | null
  terminal_error: string | null
  last_output: string | null
}

/**
 * Optional, deployment-supplied UI presets, read from `ui-presets.json` next to
 * the built UI (a provisioning step drops it into web/public before the build).
 * Absent on a plain install, which is the common case: every field is optional
 * and a missing or malformed file means "no presets".
 */
export interface UiPresets {
  prompts?: { label: string; text: string }[]
  installs?: { label: string; source: string; provider?: string }[]
}

/** Result of `POST /agents/profiles/install` (server InstallResult). */
export interface InstallResult {
  success: boolean
  message: string
  agent_name?: string | null
  context_file?: string | null
  agent_file?: string | null
  unresolved_vars?: string[] | null
  source_kind?: 'url' | 'file' | 'name' | null
  provider?: string | null
}

/**
 * One indexed workflow DEFINITION from `GET /workflows` (server WorkflowIndexRow,
 * models/workflow_runtime.py). Distinct from a run (RunSummaryRow). Consumed by
 * the web UI's workflow launcher, which runs a stored workflow from the UI —
 * the `cao workflow run` equivalent.
 */
export interface WorkflowDefRow {
  name: string
  source_path: string
  mode: string
  step_count: number | null
  description: string
  indexed_at: string
  /** The YAML format the file is written in, or null for a Python workflow. */
  format_version?: number | null
}

/**
 * The 202 ack from `POST /workflows/runs:submit` — the run is durably journaled
 * and driven in the background; poll the run list / inspect for progress.
 */
export interface WorkflowRunAck {
  run_id: string
  state: string
  links?: Record<string, string>
}

/**
 * Result of `POST /workflows/plans/approve` (issue #583). Idempotent: `changed`
 * is false when the plan was already approved, with the ORIGINAL approval time.
 */
export interface PlanApproval {
  plan_id: string
  approved: boolean
  changed: boolean
  approved_at?: string
  approved_by?: string
}

/** One script-lint finding (server LintFinding). `line` is 1-based. */
export interface WorkflowLintFinding {
  rule_id: string
  severity: 'error' | 'warning'
  line: number
  message: string
}

/** `POST /workflows/validate` result (server ValidationResult / ScriptValidationResult). */
export interface WorkflowValidation {
  /** `upgrade_required`: valid, but written in an older spec format, so it cannot run until upgraded. */
  status: 'pass' | 'pass_reserved' | 'upgrade_required' | 'fail'
  errors: string[]
  reserved_notes?: string[]
  findings?: WorkflowLintFinding[]
}

/** One step of a run's retained result (server StepResult). */
export interface WorkflowStepResult {
  id: string
  state: string
  attempts: number
  output?: Record<string, unknown> | null
  error?: string | null
  error_kind?: string | null
}

/**
 * `GET /workflows/runs/{id}/result` (server WorkflowRunResult). Journal-built, so
 * there is no run-level output; per-step outputs carry what a run emitted. A
 * failed/cancelled run adds `failure_envelope`.
 */
export interface WorkflowRunResult {
  run_id: string
  workflow_name: string
  state: string
  steps: WorkflowStepResult[]
  started_at: string
  finished_at?: string | null
  kind?: string | null
  warnings?: string[]
  failure_envelope?: Record<string, unknown>
}

/** The call a step's orchestrator makes. Only `handoff` runs today; the other two are reserved. */
export type WorkflowStepCall = 'handoff' | 'assign' | 'send_message'

/** The spec format a write or a source validation targets. The server defaults to `python`. */
export type WorkflowTier = 'python' | 'yaml'

/** One declared run input (server InputDecl). */
export interface WorkflowInputDecl {
  type: 'string' | 'int' | 'bool' | 'path'
  required?: boolean
  default?: string | number | boolean | null
}

/**
 * One case of a step's `next` list (server NextCase), as `model_dump()` writes
 * it: every key present, an unset one null. A case with a `when` routes on that
 * comparison and names its target in `to`; the closing case has no `when` and
 * names its target in `else`. A target written empty (null) ends the run.
 */
export interface WorkflowSpecNextCase {
  when?: string | null
  to?: string | null
  else?: string | null
}

/**
 * Where a run goes after a step (server StepNext): a step id lower in the list,
 * a list of cases, or null (written empty), which ends the run.
 */
export type WorkflowSpecNext = string | null | WorkflowSpecNextCase[]

/**
 * One step of a YAML spec as the server parsed it (server WorkflowStep). The
 * response is a `model_dump()`, so an unset field arrives as null.
 */
export interface WorkflowSpecStep {
  id: string
  provider: string
  agent: string
  prompt: string
  /** null means handoff. */
  call?: WorkflowStepCall | null
  /** Literal strings, appended to the step prompt in declaration order. */
  params?: Record<string, string> | null
  retries?: number | null
  on_failure?: 'halt' | 'continue' | null
  engine?: string | null
  output_schema?: Record<string, unknown> | null
  when?: string | null
  /** Required in format 2. Absent only in data written before the format existed. */
  next?: WorkflowSpecNext
  until?: string | null
  max_iterations?: number | null
  on_stall?: string | null
  on_no_progress?: string | null
  [key: string]: unknown
}

/**
 * `GET /workflows/{name}`. A script workflow is the server's ScriptSpec (path,
 * source, hash, findings, inputs). A YAML workflow is the parsed WorkflowSpec
 * (description, mode, inputs, steps) plus `path`, `source` and `content_hash`.
 */
export interface WorkflowSpec {
  name: string
  description?: string
  mode?: string
  path?: string
  source?: string
  content_hash?: string
  findings?: WorkflowLintFinding[]
  inputs?: Record<string, WorkflowInputDecl>
  steps?: WorkflowSpecStep[]
  /** The format of the spec in this body, which is always the current one. */
  version?: number
  /** The format the FILE is written in, which can be older. */
  format_version?: number
  /** True when the file is older than the current format: Run is refused until it is upgraded. */
  needs_upgrade?: boolean
  [key: string]: unknown
}

/**
 * `GET /workflows/{name}/upgrade`: a YAML workflow's upgrade to the current
 * format, without writing it. A file already current returns its own text as
 * `upgraded_source` with `needs_upgrade` false. `content_hash` is what the
 * POST requires, so a file edited since the preview is refused with a 409.
 */
export interface WorkflowUpgradePreview {
  name: string
  path: string
  from_version: number
  to_version: number
  needs_upgrade: boolean
  source: string
  upgraded_source: string
  /** Keys the upgrade drops, as `step 'x': key` or a bare top-level key. */
  removed_keys: string[]
  /** The file has comments, which the rewritten file does not keep. */
  has_comments: boolean
  content_hash: string
}

/**
 * Result of `POST /workflows` (201) and `PUT /workflows/{name}` (200).
 * `status` and `reserved_notes` come back for a YAML write only.
 */
export interface WorkflowWriteResult {
  name: string
  path: string
  content_hash: string
  findings: WorkflowLintFinding[]
  status?: 'pass' | 'pass_reserved'
  reserved_notes?: string[]
}

/** A run input that names a report file (`GET /workflows/runs/{id}/artifacts`). */
export interface WorkflowArtifactRef {
  input: string
  path: string
  available: boolean
  size: number | null
}

export interface WorkflowArtifactList {
  run_id: string
  artifacts: WorkflowArtifactRef[]
}

/** `GET /workflows/runs/{id}/artifacts/{input}`: the report text. */
export interface WorkflowArtifact {
  run_id: string
  input: string
  path: string
  size: number
  content: string
}

// ── Agent Plugins (Agent Plugins 1.0.0) ──────────────────────────────────────
// Distinct from CAO's event-plugin system, which has no web surface.

export interface PluginFinding {
  severity: 'fatal' | 'skipped' | 'warning' | 'info'
  code: string
  /** The specification clause this finding enforces, e.g. "§5.2". */
  spec_ref: string
  message: string
  path: string | null
}

export interface PluginDiscoveredSkill {
  name: string
  directory: string
  description: string
}

/** A live session whose profile references a skill a removal would withdraw. */
export interface PluginAffectedSession {
  terminal_id: string
  session_name: string
  profile_name: string
  skill_names: string[]
}

export interface InstalledPlugin {
  name: string
  version: string | null
  source: { kind: string; location: string; ref: string | null; subdir: string | null }
  resolved_ref: string | null
  installed_at: string
  schema_id: string
  skill_names: string[]
  projected_skill_names: string[]
  findings: PluginFinding[]
  affected_sessions: PluginAffectedSession[]
}

export interface PluginListResponse {
  plugins: InstalledPlugin[]
  untrusted_content_warning: string
}

export interface PluginValidationReport {
  root: string
  loadable: boolean
  name: string | null
  version: string | null
  description: string | null
  schema_id: string | null
  skills: PluginDiscoveredSkill[]
  mcp_present: boolean
  findings: PluginFinding[]
}

export interface PluginInstallOutcome {
  installed: boolean
  dry_run: boolean
  report: PluginValidationReport
  record: InstalledPlugin | null
  projection_findings: PluginFinding[]
}

export interface PluginUninstallOutcome {
  name: string
  removed: boolean
  purged_data: boolean
  affected_sessions: PluginAffectedSession[]
  projection_findings: PluginFinding[]
}

export interface PluginInstallBody {
  source: string
  kind?: 'path' | 'git'
  ref?: string
  subdir?: string
  force?: boolean
}

/** `GET /backlog/status`. */
export interface BacklogStatus { mode: string }

export interface BacklogHold {
  who: string
  ask: string
  referenced_item_id: string | null
  /** A pull request or issue, such as `pr:owner/name:7:merged`. */
  ref?: string
}

/** One open item of `GET /backlog/workplaces/{workplace}/overview`. Times are epoch ms. */
export interface BacklogOpenItem {
  item_id: string
  title: string
  group: string | null
  state: string
  rule: string
  since: number
  ready_since: number | null
  park_reason: string | null
  ask: string | null
  dependencies: { key: string; title: string }[]
  dependency_count: number
  holds: BacklogHold[]
  hold_count: number
  pull_requests: { repo: string; pr: number }[]
  attempt: { opened_at: number; assigned_at: number | null } | null
  agent: { terminal_id: string; profile: string | null } | null
  late?: { reason: string; simulated: boolean } | null
}

export interface BacklogOverview {
  workplace: string
  computed_at: number | null
  counts: Record<string, number>
  needs_you: BacklogNeed[]
  open: BacklogOpenItem[]
  open_truncated: boolean
  done: { item_id: string; title: string; done_at: number }[]
}

/** Something that waits for the user, from the same moment as the rest of the overview. */
export interface BacklogNeed {
  id: string
  reason: string
  waiting_since: string
  item_id?: string
  key?: string
  title?: string
  group?: string
  ask?: string
  /** Every question that one acceptance answers. */
  asks?: string[]
  /** For an approval: how many items it covers, and one that has no check and one whose check is no longer valid. */
  approves?: number
  without_check?: string | null
  without_check_key?: string | null
  invalid_check?: string | null
  invalid_check_key?: string | null
  /** The server did not look at the checks, because the list is long. They are looked at when the approval runs. */
  not_checked?: boolean
  /** The group's name has characters that CAO puts in no command, so there is no `action`. */
  no_group_command?: boolean
  action?: string
}

const backlogPath = (workplace: string) => `/backlog/workplaces/${encodeURIComponent(workplace)}`

export let sessionDescriptionRevision = 0
export const SESSION_DESCRIPTION_READ_ATTEMPTS = 3

export const api = {
  // Agent Profiles & Providers
  listProfiles: () => fetchJSON<AgentProfileInfo[]>('/agents/profiles'),
  // Server-ranked search. Result order is the relevance ranking — render as-is.
  searchProfiles: (q: string, limit?: number) =>
    fetchJSON<ProfileSearchResult[]>(`/agents/profiles/search?q=${encodeURIComponent(q)}${limit ? `&limit=${limit}` : ''}`),
  getProfile: (name: string) => fetchJSON<AgentProfileDetail>(`/agents/profiles/${encodeURIComponent(name)}`),
  // Profile authoring (issue #510).
  getProfileSchema: () => fetchJSON<Record<string, any>>('/agents/profiles/schema'),
  listProfileTemplates: () => fetchJSON<TemplateSummary[]>('/agents/profiles/templates'),
  // The template identifier is `category/name` and travels as two path
  // segments — the backend route is declared as
  // `/templates/{category}/{name}/schema` — so the slash must NOT be encoded.
  getTemplateSchema: (template: string) =>
    fetchJSON<Record<string, any>>(`/agents/profiles/templates/${template.split('/').map(encodeURIComponent).join('/')}/schema`),
  previewTemplate: (template: string, config: Record<string, unknown>) =>
    fetchJSON<TemplatePreview>('/agents/profiles/templates/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ template, config }),
      // Authoring calls run the full validator server-side; the 10s
      // default turns a slow round-trip into a phantom 'Validation failed'.
      timeoutMs: 30000
    }),
  validateProfile: (content: string) =>
    fetchJSON<ProfileValidationResponse>('/agents/profiles/validate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
      // Authoring calls run the full validator server-side; the 10s
      // default turns a slow round-trip into a phantom 'Validation failed'.
      timeoutMs: 30000
    }),
  createProfile: (name: string, content: string) =>
    fetchJSON<ProfileWriteResponse>('/agents/profiles', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, content }),
      // Authoring calls run the full validator server-side; the 10s
      // default turns a slow round-trip into a phantom 'Validation failed'.
      timeoutMs: 30000
    }),
  // The authoring read: returns the document exactly as stored, with env-var
  // placeholders intact. An editor MUST read from here — the parsed
  // GET /agents/profiles/{name} is resolved, and round-tripping it through a
  // write would persist resolved secrets into a plaintext profile.
  getProfileSource: (name: string) =>
    fetchJSON<{ name: string; content: string }>(`/agents/profiles/${encodeURIComponent(name)}/source`),
  replaceProfile: (name: string, content: string) =>
    fetchJSON<ProfileWriteResponse>(`/agents/profiles/${encodeURIComponent(name)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content }),
      // Authoring calls run the full validator server-side; the 10s
      // default turns a slow round-trip into a phantom 'Validation failed'.
      timeoutMs: 30000
    }),
  deleteProfile: (name: string) =>
    fetchJSON<void>(`/agents/profiles/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  listProviders: () => fetchJSON<ProviderInfo[]>('/agents/providers'),

  // Settings
  getAgentDirs: () => fetchJSON<AgentDirsSettings>('/settings/agent-dirs'),
  setAgentDirs: (data: { agent_dirs?: Record<string, string>; extra_dirs?: string[]; disabled_dirs?: string[] }) =>
    fetchJSON<AgentDirsSettings>('/settings/agent-dirs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
    }),
  listDirs: (path?: string) =>
    fetchJSON<DirectoryListing>(`/fs/dirs${path ? `?path=${encodeURIComponent(path)}` : ''}`),

  // Sessions
  listSessions: () => fetchJSON<Session[]>('/sessions'),
  getSession: async (name: string): Promise<SessionDetail> => {
    // Never return a pre-edit response, but let a future poll recover if edits
    // keep invalidating every read instead of keeping this request alive forever.
    for (let attempt = 0; attempt < SESSION_DESCRIPTION_READ_ATTEMPTS; attempt++) {
      const revision = sessionDescriptionRevision
      const detail = await fetchJSON<SessionDetail>(`/sessions/${name}`)
      if (revision === sessionDescriptionRevision) return detail
    }
    throw new Error('Session descriptions kept changing; retry on the next poll')
  },
  // Synchronous create: no `initial_message`, so the server holds the response
  // until provider.initialize() returns. Budget from createBudgetMs(), never a
  // literal (#710, #1002).
  // `create_working_directory=true` rides along with a typed path (#724): the
  // operator picked a folder in the launch form, so a folder that does not
  // exist yet is a request to create it, not a mistake to report. The server
  // defaults the flag to false, which is what keeps the MCP tools' fail-fast
  // contract intact -- they send nothing.
  createSession: async (provider: string, agentProfile: string, sessionName?: string, workingDirectory?: string) =>
    fetchJSON<Terminal>(`/sessions?provider=${encodeURIComponent(provider)}&agent_profile=${encodeURIComponent(agentProfile)}${sessionName ? `&session_name=${encodeURIComponent(sessionName)}` : ''}${workingDirectory ? `&working_directory=${encodeURIComponent(workingDirectory)}&create_working_directory=true` : ''}`, { method: 'POST', timeoutMs: await createBudgetMs() }),
  deleteSession: async (name: string) => {
    const result = await fetchJSON<{ success: boolean; deleted: string[]; errors: any[] }>(`/sessions/${name}`, { method: 'DELETE' })
    if (!result?.success || (result.errors && result.errors.length > 0)) {
      const err: ApiError = new Error(result?.errors?.[0]?.error || 'Session cleanup is pending; retry delete')
      err.status = 409
      err.detail = err.message
      throw err
    }
    return result
  },

  // Terminals
  updateTerminalDescription: async (id: string, description: string | null) => {
    const terminal = await fetchJSON<Terminal>(`/terminals/${encodeURIComponent(id)}/description`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ description }),
    })
    sessionDescriptionRevision++
    return terminal
  },
  getTerminalStatus: (id: string) =>
    fetchJSON<Terminal>(`/terminals/${id}`).then(t => t.status),
  /** One terminal's record, including its status (the phone agent screen). */
  getTerminal: (id: string) =>
    fetchJSON<Terminal>(`/terminals/${encodeURIComponent(id)}`),
  /** Who started an agent and whom it started, `depth` levels each way (#1667). */
  getLineage: (id: string, depth = 10) =>
    fetchJSON<Lineage>(`/terminals/${encodeURIComponent(id)}/lineage?depth=${depth}`),
  getTerminalOutput: (id: string, mode: 'full' | 'last' = 'full') =>
    fetchJSON<{ output: string; mode: string }>(`/terminals/${id}/output?mode=${mode}`),
  // Both wait out the server, which can hold text or a key back for up to 90 s
  // after someone typed in the terminal (herdr-app). A page that gives up first
  // can't say whether the text arrived.
  /** Text that a person typed. Only this function sets allow_failed_turn; no automation may call it. */
  sendInput: (id: string, message: string, refuseIfWaiting = false) =>
    fetchJSON<{ success: boolean }>(`/terminals/${id}/input?message=${encodeURIComponent(message)}${refuseIfWaiting ? '&refuse_if_waiting=true' : ''}&allow_failed_turn=true`, { method: 'POST', timeoutMs: 95_000 }),
  /** Press one key by its tmux name, such as `Escape`, `Up` or `C-c`. */
  sendKey: (id: string, key: string) =>
    fetchJSON<{ success: boolean }>(`/terminals/${encodeURIComponent(id)}/key?key=${encodeURIComponent(key)}`, { method: 'POST', timeoutMs: 95_000 }),
  getPromptOptions: (id: string) =>
    fetchJSON<{ answers: string[]; prompt_digest?: string; server_run_id?: string }>(`/terminals/${encodeURIComponent(id)}/answer-options`),
  answerPrompt: (id: string, action: ({ answer: string } | { key: string }) & { prompt_digest?: string; server_run_id?: string }, statusGeneration: number) =>
    fetchJSON<{ success: boolean }>(`/terminals/${encodeURIComponent(id)}/answer`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...action, status_generation: statusGeneration }),
    }),
  exitTerminal: (id: string) =>
    fetchJSON<{ success: boolean }>(`/terminals/${id}/exit`, { method: 'POST' }),
  deleteTerminal: async (id: string) => {
    const result = await fetchJSON<{ success: boolean }>(`/terminals/${id}`, { method: 'DELETE' })
    if (!result?.success) {
      const err: ApiError = new Error('Terminal cleanup is pending; retry delete')
      err.status = 409
      err.detail = err.message
      throw err
    }
    return result
  },
  getWorkingDirectory: (id: string) =>
    fetchJSON<{ working_directory: string | null }>(`/terminals/${id}/working-directory`),
  // Synchronous create: no `defer_init`, so the server holds the response until
  // provider.initialize() returns. Budget from createBudgetMs() (#710, #1002).
  // The operator form of the in-session create. `POST /sessions/{name}/terminals`
  // is the agents' route and requires caller_id (403 without it); the UI has no
  // delegating terminal, so it uses the distinct `:operator` sub-path, which the
  // server records like a `POST /sessions` launch. test/api/test_web_client_contract.py
  // posts this exact shape at the real route, so a server-side tightening that
  // breaks this button fails CI instead of the browser.
  // `create_working_directory=true` as in createSession above (#724).
  addTerminalToSession: async (sessionName: string, provider: string, agentProfile: string, workingDirectory?: string) =>
    fetchJSON<Terminal>(`/sessions/${sessionName}/terminals:operator?provider=${encodeURIComponent(provider)}&agent_profile=${encodeURIComponent(agentProfile)}${workingDirectory ? `&working_directory=${encodeURIComponent(workingDirectory)}&create_working_directory=true` : ''}`, { method: 'POST', timeoutMs: await createBudgetMs() }),

  // Inbox
  getInboxMessages: (terminalId: string, limit?: number, status?: string) =>
    fetchJSON<InboxMessage[]>(`/terminals/${terminalId}/inbox/messages?limit=${limit || 50}${status ? `&status=${status}` : ''}`),
  sendInboxMessage: (receiverId: string, senderId: string, message: string) =>
    fetchJSON<{ success: boolean }>(`/terminals/${receiverId}/inbox/messages?sender_id=${senderId}&message=${encodeURIComponent(message)}`, { method: 'POST' }),

  // Flows
  listFlows: () => fetchJSON<Flow[]>('/flows'),
  createFlow: (data: { name: string; schedule: string; agent_profile: string; provider?: string; prompt_template: string }) =>
    fetchJSON<Flow>('/flows', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data),
      timeoutMs: 30000,
    }),
  deleteFlow: (name: string) => fetchJSON<{ success: boolean }>(`/flows/${name}`, { method: 'DELETE' }),
  enableFlow: (name: string) => fetchJSON<{ success: boolean }>(`/flows/${name}/enable`, { method: 'POST' }),
  disableFlow: (name: string) => fetchJSON<{ success: boolean }>(`/flows/${name}/disable`, { method: 'POST' }),
  // An on-demand flow run launches a session behind this one POST, so it waits
  // out the same provider init as a create. Budget from createBudgetMs()
  // (#710, #1002). `createFlow` above only writes the flow file and keeps its
  // own literal.
  runFlow: async (name: string) => fetchJSON<{ executed: boolean }>(`/flows/${name}/run`, { method: 'POST', timeoutMs: await createBudgetMs() }),

  // Memory
  getBacklogStatus: () => fetchJSON<BacklogStatus>('/backlog/status'),
  listBacklogWorkplaces: () => fetchJSON<{ workplaces: { slug: string }[] }>('/backlog/workplaces'),
  getBacklogOverview: (workplace: string) => fetchJSON<BacklogOverview>(`${backlogPath(workplace)}/overview`),
  getMemoryStatus: () => fetchJSON<MemoryStatus>('/settings/memory'),
  listMemories: (filters?: { scope?: string; type?: string; scopeId?: string; limit?: number }) => {
    const params = [
      filters?.scope ? `scope=${encodeURIComponent(filters.scope)}` : '',
      filters?.type ? `type=${encodeURIComponent(filters.type)}` : '',
      filters?.scopeId ? `scope_id=${encodeURIComponent(filters.scopeId)}` : '',
      filters?.limit ? `limit=${filters.limit}` : '',
    ].filter(Boolean).join('&')
    return fetchJSON<MemorySummary[]>(`/memory${params ? `?${params}` : ''}`)
  },
  getMemory: (key: string, scope?: string, scopeId?: string) => {
    const params = [
      scope ? `scope=${encodeURIComponent(scope)}` : '',
      scopeId ? `scope_id=${encodeURIComponent(scopeId)}` : '',
    ].filter(Boolean).join('&')
    return fetchJSON<MemoryDetail>(`/memory/${encodeURIComponent(key)}${params ? `?${params}` : ''}`)
  },
  deleteMemory: (key: string, scope: string, scopeId?: string) =>
    fetchJSON<{ success: boolean }>(`/memory/${encodeURIComponent(key)}?scope=${encodeURIComponent(scope)}${scopeId ? `&scope_id=${encodeURIComponent(scopeId)}` : ''}`, { method: 'DELETE' }),
  clearMemories: (scope: string, scopeId?: string) =>
    fetchJSON<{ success: boolean; deleted_count: number }>(`/memory?scope=${encodeURIComponent(scope)}${scopeId ? `&scope_id=${encodeURIComponent(scopeId)}` : ''}`, { method: 'DELETE' }),

  // Graph (Issue #348). The projection runs wiki_lint (ripgrep detectors)
  // server-side, so both routes get a wide timeout — a populated scope can take
  // ~30s typical, up to ~148s under load. Errors surface as ApiError (status +
  // server detail) for the caller.
  getGraph: (provider = 'memory', scope?: string, scopeId?: string) => {
    const params = [
      scope ? `scope=${encodeURIComponent(scope)}` : '',
      scopeId ? `scope_id=${encodeURIComponent(scopeId)}` : '',
    ].filter(Boolean).join('&')
    return fetchJSON<GraphView>(
      `/graph/${encodeURIComponent(provider)}${params ? `?${params}` : ''}`,
      { timeoutMs: 120000 },
    )
  },
  exportGraph: (provider = 'memory', body: GraphExportBody, scope?: string, scopeId?: string) => {
    const params = [
      scope ? `scope=${encodeURIComponent(scope)}` : '',
      scopeId ? `scope_id=${encodeURIComponent(scopeId)}` : '',
    ].filter(Boolean).join('&')
    return fetchJSON<GraphExportResult>(
      `/graph/${encodeURIComponent(provider)}/export${params ? `?${params}` : ''}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ options: {}, ...body }),
        timeoutMs: 60000,
      },
    )
  },

  // ── Workflow run journal (Issue #504 / U8) — read + delete over the
  // already-built durable-journal APIs. All additive; no server code here.

  // #505's run list (FINAL RunSummaryRow shape), newest first across every
  // workflow. `limit` is optional; without it the server returns its default
  // page of 50, and it accepts at most WORKFLOW_RUN_PAGE_MAX.
  listWorkflowRuns: (limit?: number) =>
    fetchJSON<RunSummaryRow[]>(`/workflows/runs${limit != null ? `?limit=${limit}` : ''}`),

  // U3 inspect — enriched single-run projection (journal-authoritative).
  inspectWorkflowRun: (runId: string) =>
    fetchJSON<RunInspection>(`/workflows/runs/${encodeURIComponent(runId)}`),

  // A running step's screen as plain text: a read-only capture, so polling it
  // never attaches to, resizes or types into the agent's terminal. 410 once the
  // step's terminal has ended; read the transcript then.
  getWorkflowStepScreen: (runId: string, stepId: string) =>
    fetchJSON<StepScreen>(
      `/workflows/runs/${encodeURIComponent(runId)}/steps/${encodeURIComponent(stepId)}/screen`,
    ),

  // A finished step's saved transcript. 404 while the file does not exist yet.
  getWorkflowStepTranscript: (runId: string, stepId: string) =>
    fetchJSON<StepTranscript>(
      `/workflows/runs/${encodeURIComponent(runId)}/steps/${encodeURIComponent(stepId)}/transcript`,
    ),

  // U3/U4 batch event page. `afterSeq` is the replay/next-page cursor (events
  // with seq strictly greater); omit to read from the start of the timeline.
  getWorkflowRunEvents: (runId: string, afterSeq?: number) => {
    const q = afterSeq != null ? `?after_seq=${afterSeq}` : ''
    return fetchJSON<EventTimelinePage>(`/workflows/runs/${encodeURIComponent(runId)}/events${q}`)
  },

  // U6 compare — aligned-step diff of the path run against `against` (BR-1:
  // added/removed steps always surfaced; a missing side is a 404).
  compareWorkflowRuns: (runId: string, against: string) =>
    fetchJSON<RunComparison>(
      `/workflows/runs/${encodeURIComponent(runId)}/compare?against=${encodeURIComponent(against)}`,
    ),

  // U6 diagnostics — the run's troubleshooting bundle (redaction + size limits
  // are enforced server-side; this is a plain read).
  getWorkflowRunDiagnostics: (runId: string) =>
    fetchJSON<DiagnosticBundle>(`/workflows/runs/${encodeURIComponent(runId)}/diagnostics`, {
      timeoutMs: 30000,
    }),

  // U7 delete — cascade-delete a run's durable data. 204 No Content on success
  // (fetchJSON returns undefined). Idempotent server-side (unknown id -> 204).
  deleteWorkflowRun: (runId: string) =>
    fetchJSON<void>(`/workflows/runs/${encodeURIComponent(runId)}`, { method: 'DELETE' }),

  // Read-only fleet summary (`cao fleet status`). 503 when no broker is configured or it
  // is unreachable — the caller renders that as "fleet not reachable".
  getFleetStatus: () => fetchJSON<FleetStatus>('/fleet/status'),

  // Worker inventory (`cao worker list`; `all` = include settled leases) and one
  // worker's lease + terminal + last output (`cao worker status`). Read-only.
  listFleetWorkers: (all = false) =>
    fetchJSON<FleetWorkerList>(`/fleet/workers${all ? '?all=true' : ''}`),
  getFleetWorker: (workerId: string) =>
    fetchJSON<FleetWorkerDetail>(`/fleet/workers/${encodeURIComponent(workerId)}`),

  // Deployment presets (see UiPresets). Never rejects: any failure is "none".
  getUiPresets: async (): Promise<UiPresets> => {
    try {
      const data = await fetchJSON<unknown>('/ui-presets.json')
      if (!data || typeof data !== 'object') return {}
      const d = data as Record<string, unknown>
      const prompts = Array.isArray(d.prompts)
        ? d.prompts.filter((p: any) => p && typeof p.label === 'string' && typeof p.text === 'string')
        : undefined
      const installs = Array.isArray(d.installs)
        ? d.installs.filter((p: any) => p && typeof p.label === 'string' && typeof p.source === 'string')
        : undefined
      return { prompts, installs }
    } catch {
      return {}
    }
  },

  // Install an agent profile (POST /agents/profiles/install) — the `cao install`
  // equivalent. `source` is a built-in profile name or an https:// URL (the
  // server refuses local paths); `provider` defaults to the profile's
  // frontmatter when omitted (same flag > frontmatter > default order as the CLI).
  // `content` installs a profile file the browser read itself (the file
  // picker): `source` is then the file's stem, and the server never sees a path.
  installProfile: (source: string, provider?: string, content?: string) =>
    fetchJSON<InstallResult>('/agents/profiles/install', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source,
        ...(provider ? { provider } : {}),
        ...(content !== undefined ? { content } : {}),
      }),
      timeoutMs: 30000,
    }),

  // GET /health, for the Home tab's server card (backend, components, version).
  getHealth: () => fetchJSON<HealthInfo>('/health'),

  // Download one memory scope as an OKF tarball (GET /memory/export). The server
  // refuses private scopes and needs scope_id for project. Returns the blob and
  // a filename so the caller can hand it to the browser; errors surface as
  // ApiError like fetchJSON's.
  exportMemory: async (opts: { scope: string; scopeId?: string; redact?: boolean }) => {
    const q = new URLSearchParams({ scope: opts.scope })
    if (opts.scopeId) q.set('scope_id', opts.scopeId)
    if (opts.redact) q.set('redact', 'true')
    const res = await fetch(`${BASE}/memory/export?${q}`, { headers: withAuth() })
    if (!res.ok) {
      const err: ApiError = new Error(`${res.status} ${res.statusText}`)
      err.status = res.status
      try {
        const body = await res.json()
        if (body && typeof body.detail === 'string') err.detail = body.detail
      } catch { /* non-JSON error body */ }
      throw err
    }
    return { blob: await res.blob(), filename: `cao-memory-${opts.scope}.tar.gz` }
  },

  // ── Workflow run controls — the write side over the existing run-control
  // endpoints: the UI equivalents of `cao workflow run/cancel/resume`.

  // Indexed workflow definitions, for the launcher's workflow picker.
  listWorkflows: () => fetchJSON<WorkflowDefRow[]>('/workflows'),

  // Async start (202) — durably journaled, then driven in the background. We use
  // the :submit twin (not the blocking POST /workflows/runs) because a run that
  // drives real agents can take minutes; the run list/detail poll shows progress.
  // `inputs` maps the workflow's declared input names to values.
  submitWorkflowRun: (body: { name_or_path: string; inputs?: Record<string, unknown>; run_id?: string }) =>
    fetchJSON<WorkflowRunAck>('/workflows/runs:submit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),

  // Approve a script-workflow plan so its runs may start (issue #583). A first
  // run of a new plan is refused 403 with detail {kind: 'approval_required',
  // plan_id, message}; this is the human act that clears it. plan_id travels in
  // the body verbatim (it contains a ':'), never as a path segment.
  approveWorkflowPlan: (planId: string) =>
    fetchJSON<PlanApproval>('/workflows/plans/approve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plan_id: planId }),
    }),

  // Lint a stored workflow file without running it (the `cao workflow validate`
  // equivalent). `path` is the definition's source_path from GET /workflows.
  validateWorkflow: (path: string) =>
    fetchJSON<WorkflowValidation>('/workflows/validate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    }),

  // Cooperative cancel of a running run (no body). Returns {success, run_id}.
  cancelWorkflowRun: (runId: string) =>
    fetchJSON<{ success: boolean; run_id: string }>(
      `/workflows/runs/${encodeURIComponent(runId)}/cancel`,
      { method: 'POST' },
    ),

  // Resume a crashed/failed/cancelled/waiting run from its durable journal (optional
  // body omitted — default resume-from-last-completed). Drives in the background.
  resumeWorkflowRun: (runId: string) =>
    fetchJSON<WorkflowRunAck>(
      `/workflows/runs/${encodeURIComponent(runId)}/resume`,
      { method: 'POST', timeoutMs: 30000 },
    ),

  // A run's retained result (the `cao workflow result` equivalent).
  getWorkflowRunResult: (runId: string) =>
    fetchJSON<WorkflowRunResult>(`/workflows/runs/${encodeURIComponent(runId)}/result`),

  // A stored workflow's spec (the `cao workflow get` equivalent): source, hash, findings.
  getWorkflowSpec: (name: string) =>
    fetchJSON<WorkflowSpec>(`/workflows/${encodeURIComponent(name)}`),

  // The upgrade of a YAML workflow to the current format, without writing it:
  // the diff, removed keys and comment warning that `cao workflow upgrade` shows
  // before it asks. 404 unknown name, 400 a Python workflow or an upgrade that
  // does not validate.
  previewWorkflowUpgrade: (name: string) =>
    fetchJSON<WorkflowUpgradePreview>(`/workflows/${encodeURIComponent(name)}/upgrade`),

  // Write the upgrade the preview showed. The server recomputes the upgraded
  // text from the file itself, so only the hash travels: `expectedHash` is the
  // preview's content_hash, and a file changed since then is a 409.
  upgradeWorkflow: (name: string, expectedHash: string) =>
    fetchJSON<WorkflowWriteResult>(`/workflows/${encodeURIComponent(name)}/upgrade`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expected_hash: expectedHash }),
      timeoutMs: 30000,
    }),

  // Workflow authoring, for the builder. `tier` picks the spec format and is
  // always sent: the server defaults to python. Each write validates the spec
  // server-side before it lands, so the writes get the same 30s budget as the
  // profile authoring calls.

  // Create a new workflow. 409 when the name exists in either tier.
  createWorkflow: (name: string, source: string, tier: WorkflowTier) =>
    fetchJSON<WorkflowWriteResult>('/workflows', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, source, tier }),
      timeoutMs: 30000,
    }),

  // Replace an existing workflow. `expectedHash` is the content_hash read from
  // GET /workflows/{name}; a stale one is a 409, so a concurrent edit is never
  // overwritten.
  updateWorkflow: (name: string, source: string, expectedHash: string, tier: WorkflowTier) =>
    fetchJSON<WorkflowWriteResult>(`/workflows/${encodeURIComponent(name)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, expected_hash: expectedHash, tier }),
      timeoutMs: 30000,
    }),

  // Delete a workflow's file and its index row (needs cao:admin).
  deleteWorkflow: (name: string) =>
    fetchJSON<{ success: boolean; name: string }>(`/workflows/${encodeURIComponent(name)}`, { method: 'DELETE' }),

  // Validate spec text without saving it (the source form of POST /workflows/validate).
  validateWorkflowSource: (source: string, tier: WorkflowTier) =>
    fetchJSON<WorkflowValidation>('/workflows/validate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source, tier }),
      timeoutMs: 30000,
    }),

  // Report files a run was given as inputs (e.g. report=/tmp/report.md). The
  // server only lists/reads a .md directly in its temp dir; see docs/api.md.
  listWorkflowArtifacts: (runId: string) =>
    fetchJSON<WorkflowArtifactList>(`/workflows/runs/${encodeURIComponent(runId)}/artifacts`),
  getWorkflowArtifact: (runId: string, input: string) =>
    fetchJSON<WorkflowArtifact>(
      `/workflows/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(input)}`,
    ),

  // U5 terminal offset-range read — the bytes produced around a selected event
  // (FR-7.3). Called by SyncedTerminalPane only when an event carries non-null
  // terminal_offset_start/len (the null-offset seam). `length` is capped server-side.
  getTerminalOutputRange: (terminalId: string, offset: number, length: number) =>
    fetchJSON<TerminalOutputRange>(
      `/terminals/${encodeURIComponent(terminalId)}/output/range?offset=${offset}&length=${length}`,
    ),
  // Agent Plugins. Install clones or copies a whole package tree and rebuilds
  // the skill projection, so it gets a wider timeout than the 10s default —
  // a git source has a network fetch in the middle of it.
  //
  // 330_000 is derived, not chosen: the server's clone budget is
  // `GIT_TIMEOUT_S = 300` in `agent_plugins/resolver.py`, plus 30s of margin for
  // validation and the projection rebuild that follow the clone. The client MUST
  // outlast the server, because the route awaits `asyncio.to_thread(...)`, which
  // cannot be cancelled and sees no client disconnect: aborting first showed the
  // operator a failure for an install the backend went on to commit. `validatePlugin`
  // carries the same budget because validation resolves — and therefore clones — the
  // source first. If `GIT_TIMEOUT_S` moves, these move with it;
  // `test/agent_plugins/test_web_timeout_drift.py` fails if they ever cross.
  listPlugins: () => fetchJSON<PluginListResponse>('/plugins'),
  installPlugin: (body: PluginInstallBody) =>
    fetchJSON<PluginInstallOutcome>('/plugins', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      timeoutMs: 330000,
    }),
  validatePlugin: (body: PluginInstallBody) =>
    fetchJSON<PluginValidationReport>('/plugins/validate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      timeoutMs: 330000,
    }),
  // No git involved in a removal, so it keeps the narrower budget.
  uninstallPlugin: (name: string, purgeData = false) =>
    fetchJSON<PluginUninstallOutcome>(
      `/plugins/${encodeURIComponent(name)}${purgeData ? '?purge_data=true' : ''}`,
      { method: 'DELETE', timeoutMs: 60000 },
    ),
}
