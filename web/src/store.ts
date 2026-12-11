import { create } from 'zustand'
import {
  api,
  errorDetailText,
  sessionDescriptionRevision,
  SESSION_DESCRIPTION_READ_ATTEMPTS,
  ApiError,
  Session,
  SessionDetail,
  TerminalMeta,
  RunSummaryRow,
  RunInspection,
  WorkflowEvent,
  GapMarker,
  WORKFLOW_RUN_PAGE_MAX,
} from './api'

// Only trigger React re-renders when data actually changed
function jsonEqual(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b)
}

interface Snackbar {
  type: 'success' | 'error' | 'info'
  message: string
}

// What starting a workflow run produced: the new run id, the plan id a human
// must approve first (issue #583 approval gate), or null on any other error.
export type StartRunOutcome =
  | { runId: string }
  | { approvalPlanId: string; message?: string }
  | null

interface Store {
  sessions: Session[]
  activeSession: string | null
  activeSessionDetail: SessionDetail | null
  connected: boolean
  sessionsFetchAttempted: boolean
  snackbar: Snackbar | null
  terminalStatuses: Record<string, string>

  fetchSessions: () => Promise<void>
  selectSession: (name: string | null) => Promise<void>
  createSession: (provider: string, agentProfile: string, workingDirectory?: string, sessionName?: string) => Promise<boolean>
  deleteSession: (name: string) => Promise<void>
  showSnackbar: (snackbar: Snackbar) => void
  hideSnackbar: () => void
  /** The Workflows page's own message, shown in its bar under the tab row. `seq`
      changes with every message, so the bar restarts its timer for a repeat. */
  workflowNotice: (Snackbar & { seq: number }) | null
  /** How many Workflows message bars are mounted. While none is, a workflow
      message falls back to the app-wide toast, so it is never lost. */
  workflowNoticeHosts: number
  showWorkflowNotice: (notice: Snackbar) => void
  hideWorkflowNotice: () => void
  /** Called by the bar on mount; the returned function unregisters it. */
  registerWorkflowNoticeHost: () => () => void
  /** Positive while some in-flight interaction (an authoring modal's save)
      owns navigation: App-level tab changes must be refused, because a tab
      switch unmounts the panel and its modal, discarding the draft and
      landing any rejection on an unmounted component (#692 review). A
      counter, not a boolean, so overlapping holders cannot release each
      other's lock. */
  navLockCount: number
  modalCount: number
  acquireModal: () => void
  releaseModal: () => void
  acquireNavLock: () => void
  releaseNavLock: () => void
  setConnected: (connected: boolean) => void
  setTerminalStatus: (id: string, status: string) => void
  clearTerminalStatuses: (ids: string[]) => void

  // ── Workflow run journal slice (Issue #504 / U8) ──────────────────────
  // Additive. The Workflows surface's run-list + selected-run playback state.
  // Events are seq-ordered and gaps are the DECLARED holes the API returns
  // (never inferred from numbering). `selectedIndex` is the playback scrub
  // position into `wfEvents`; `followConnected` reflects the live SSE stream.
  workflowRuns: RunSummaryRow[]
  selectedRun: RunInspection | null
  // The run id the CURRENT selection is for, set synchronously the moment
  // `selectWorkflowRun` is called — before its awaits. It is the request-generation
  // token that lets an in-flight fetch tell whether it is still the live selection
  // (PR #526 review round 3). Distinct from `selectedRun?.run_id`, which is null
  // while a fetch is in flight and therefore useless as a guard.
  selectedRunId: string | null
  // Why the last selectWorkflowRun failed to load its run, or null. The run
  // page shows it in place of a spinner that would never stop.
  selectedRunError: string | null
  wfEvents: WorkflowEvent[]
  wfGaps: GapMarker[]
  selectedIndex: number
  // True while the timeline selection follows the newest event: each event
  // that arrives selects itself. Picking an event (a click, the transport, the
  // scrubber) stops following; `followLatestEvent` resumes it.
  followLatest: boolean
  followConnected: boolean

  // Resolves to an error message when the list read failed, or null on success.
  // The snackbar still fires here; the returned signal is what lets a caller
  // (WorkflowsPanel) also render an inline error. It never rejects, so the 10s
  // poll cannot produce an unhandled rejection.
  fetchWorkflowRuns: () => Promise<string | null>
  selectWorkflowRun: (runId: string | null) => Promise<void>
  refreshSelectedRun: () => Promise<void>
  // Workflow run controls. Each surfaces a snackbar,
  // refreshes the run list, and (re)selects the affected run so the detail pane
  // follows it live. startWorkflowRun resolves to a StartRunOutcome.
  startWorkflowRun: (nameOrPath: string, inputs: Record<string, unknown>, runId?: string) => Promise<StartRunOutcome>
  cancelWorkflowRun: (runId: string) => Promise<void>
  resumeWorkflowRun: (runId: string) => Promise<StartRunOutcome>
  setWorkflowEvents: (events: WorkflowEvent[], gaps: GapMarker[]) => void
  appendWorkflowEvent: (event: WorkflowEvent) => void
  addWorkflowGap: (gap: GapMarker) => void
  setSelectedIndex: (index: number) => void
  // Select the newest event and follow new ones again (the timeline's Latest).
  followLatestEvent: () => void
  setFollowConnected: (connected: boolean) => void
  clearSelectedRun: () => void
}

export const useStore = create<Store>((set, get) => ({
  sessions: [],
  activeSession: null,
  activeSessionDetail: null,
  connected: false,
  sessionsFetchAttempted: false,
  snackbar: null,
  navLockCount: 0,
  modalCount: 0,
  terminalStatuses: {},

  workflowRuns: [],
  selectedRun: null,
  selectedRunId: null,
  selectedRunError: null,
  wfEvents: [],
  wfGaps: [],
  selectedIndex: 0,
  followLatest: true,
  followConnected: false,

  fetchSessions: async () => {
    try {
      const sessions = await api.listSessions()
      const prev = get()
      // Only skip empty responses when reconnecting (connected was false),
      // not after intentional deletions.
      if (sessions.length === 0 && prev.sessions.length > 0 && !prev.connected) {
        set({ connected: true, sessionsFetchAttempted: true })
        return
      }
      if (!prev.connected || !jsonEqual(prev.sessions, sessions)) {
        set({ sessions, connected: true, sessionsFetchAttempted: true })
      } else if (!prev.sessionsFetchAttempted) {
        set({ sessionsFetchAttempted: true })
      }
    } catch {
      const previous = get()
      if (previous.connected || !previous.sessionsFetchAttempted) {
        set({ connected: false, sessionsFetchAttempted: true })
      }
    }
  },

  selectSession: async (name) => {
    if (!name) {
      set({ activeSession: null, activeSessionDetail: null })
      return
    }
    set({ activeSession: name })
    try {
      // A PATCH can complete between the API promise resolving and this
      // continuation. Bound this second revision check as well as the API's.
      for (let attempt = 0; attempt < SESSION_DESCRIPTION_READ_ATTEMPTS; attempt++) {
        const revision = sessionDescriptionRevision
        const detail = await api.getSession(name)
        if (get().activeSession !== name) return
        if (revision !== sessionDescriptionRevision) continue
        if (!jsonEqual(get().activeSessionDetail, detail)) {
          set({ activeSessionDetail: detail })
        }
        return
      }
      throw new Error('Session descriptions kept changing; retry on the next poll')
    } catch (error) {
      // Preserve the mounted editor on transient failures, but remove deleted
      // sessions. A late failure must never clear a different selection.
      if (get().activeSession === name && (
        (error as ApiError | null)?.status === 404 || get().activeSessionDetail?.session.id !== name
      )) {
        set({ activeSessionDetail: null })
      }
    }
  },

  createSession: async (provider, agentProfile, workingDirectory, sessionName) => {
    try {
      await api.createSession(provider, agentProfile, sessionName, workingDirectory)
      get().showSnackbar({ type: 'success', message: 'Session created' })
      await get().fetchSessions()
      return true
    } catch (e: any) {
      get().showSnackbar({ type: 'error', message: e.message || 'Failed to create session' })
      return false
    }
  },

  deleteSession: async (name) => {
    try {
      await api.deleteSession(name)
      get().showSnackbar({ type: 'success', message: `Deleted ${name}` })
      if (get().activeSession === name) {
        set({ activeSession: null, activeSessionDetail: null })
      }
      await get().fetchSessions()
    } catch (e: any) {
      get().showSnackbar({
        type: 'error',
        message: e.detail || e.message || 'Failed to delete session; retry after cleanup finishes',
      })
    }
  },

  showSnackbar: (snackbar) => set({ snackbar }),
  hideSnackbar: () => set({ snackbar: null }),
  workflowNotice: null,
  workflowNoticeHosts: 0,
  showWorkflowNotice: (notice) => {
    if (get().workflowNoticeHosts === 0) {
      get().showSnackbar(notice)
      return
    }
    set(state => ({ workflowNotice: { ...notice, seq: (state.workflowNotice?.seq ?? 0) + 1 } }))
  },
  hideWorkflowNotice: () => set({ workflowNotice: null }),
  registerWorkflowNoticeHost: () => {
    set(state => ({ workflowNoticeHosts: state.workflowNoticeHosts + 1 }))
    return () =>
      set(state => {
        const hosts = Math.max(0, state.workflowNoticeHosts - 1)
        return hosts === 0 ? { workflowNoticeHosts: 0, workflowNotice: null } : { workflowNoticeHosts: hosts }
      })
  },
  acquireNavLock: () => set(state => ({ navLockCount: state.navLockCount + 1 })),
  releaseNavLock: () => set(state => ({ navLockCount: Math.max(0, state.navLockCount - 1) })),
  acquireModal: () => set(state => ({ modalCount: state.modalCount + 1 })),
  releaseModal: () => set(state => ({ modalCount: Math.max(0, state.modalCount - 1) })),
  setConnected: (connected) => set({ connected }),
  setTerminalStatus: (id, status) =>
    set(state => {
      const normalized = status ? status.toUpperCase() : status
      if (state.terminalStatuses[id] === normalized) return state
      return { terminalStatuses: { ...state.terminalStatuses, [id]: normalized } }
    }),
  clearTerminalStatuses: (ids) =>
    set(state => {
      const next: Record<string, string> = {}
      for (const id of ids) {
        if (state.terminalStatuses[id]) next[id] = state.terminalStatuses[id]
      }
      if (Object.keys(next).length === Object.keys(state.terminalStatuses).length) return state
      return { terminalStatuses: next }
    }),

  // ── Workflow run journal actions (Issue #504 / U8) ────────────────────
  fetchWorkflowRuns: async () => {
    try {
      // The server's largest page. A full page means older runs exist that it
      // does not hold, and the Workflows page labels its counts that way.
      const runs = await api.listWorkflowRuns(WORKFLOW_RUN_PAGE_MAX)
      if (!jsonEqual(get().workflowRuns, runs)) set({ workflowRuns: runs })
      return null
    } catch (e: any) {
      // Surface, do not swallow: an unreachable list endpoint is a real error
      // the RunList renders. Keep any prior list so a transient blip is inert.
      const message = e?.message || 'Failed to load workflow runs'
      get().showWorkflowNotice({ type: 'error', message })
      // Returned (not thrown) so the caller can mirror it into an inline error
      // without every call site needing a .catch to stay rejection-safe.
      return message
    }
  },

  selectWorkflowRun: async (runId) => {
    if (!runId) {
      get().clearSelectedRun()
      return
    }
    // Reset the playback view before loading a new run so stale events/gaps
    // from the previously selected run never bleed into the new timeline.
    // `selectedRunId` is set HERE, synchronously before the awaits below, so it is
    // the request-generation token both branches compare against.
    set({
      selectedRun: null,
      selectedRunId: runId,
      selectedRunError: null,
      wfEvents: [],
      wfGaps: [],
      selectedIndex: 0,
      followLatest: true,
      followConnected: false,
    })
    try {
      const [inspection, page] = await Promise.all([
        api.inspectWorkflowRun(runId),
        api.getWorkflowRunEvents(runId),
      ])
      // STALE-RESPONSE GUARD (PR #526 review round 3). Selecting run A then quickly
      // run B leaves two fetches in flight; without this, whichever RESOLVES last
      // wins, so A's response can overwrite B's and leave the detail pane and the
      // live-follow keyed to different runs. Bail before touching state.
      if (get().selectedRunId !== runId) return
      set({
        selectedRun: inspection,
        wfEvents: page.events,
        wfGaps: page.gaps,
        // Start scrubbed to the latest event so a freshly opened run shows its
        // most recent state rather than an empty pending fold.
        selectedIndex: Math.max(0, page.events.length - 1),
      })
    } catch (e: any) {
      // The SAME guard on the error path, which is not symmetric decoration: this
      // branch clears `selectedRun` and raises a snackbar, so a FAILED fetch for A
      // arriving after B succeeded would blank B's loaded detail pane and blame it
      // for an error that belongs to a run the user already navigated away from.
      if (get().selectedRunId !== runId) return
      const message = e?.message || 'Failed to load run'
      set({ selectedRun: null, selectedRunError: message })
      get().showWorkflowNotice({ type: 'error', message })
    }
  },

  // Re-read the selected run's inspection (state + steps) in place. Unlike
  // selectWorkflowRun it neither blanks the pane nor resets the timeline, so the
  // detail can poll it while a run is live. Same stale-response guard; a failed
  // read keeps the last snapshot and the next poll retries.
  refreshSelectedRun: async () => {
    const runId = get().selectedRunId
    if (!runId || !get().selectedRun) return
    try {
      const inspection = await api.inspectWorkflowRun(runId)
      if (get().selectedRunId !== runId) return
      set({ selectedRun: inspection })
    } catch { /* keep the last snapshot */ }
  },

  startWorkflowRun: async (nameOrPath, inputs, runId) => {
    try {
      const ack = await api.submitWorkflowRun({
        name_or_path: nameOrPath,
        inputs,
        run_id: runId || undefined,
      })
      get().showWorkflowNotice({ type: 'success', message: `Started run ${ack.run_id}` })
      await get().fetchWorkflowRuns()
      await get().selectWorkflowRun(ack.run_id)
      return { runId: ack.run_id }
    } catch (e: any) {
      // A first run of a new plan is refused until a human approves it. That is
      // an expected step, not a failure, so hand the plan id back to the caller.
      const planId = e?.detailMeta?.plan_id
      if (e?.kind === 'approval_required' && typeof planId === 'string' && planId) {
        return { approvalPlanId: planId, message: e?.detail }
      }
      // A refused run, such as a 422 for a step param, shows every message the server sent.
      get().showWorkflowNotice({ type: 'error', message: errorDetailText(e) || e?.message || 'Failed to start workflow run' })
      return null
    }
  },

  cancelWorkflowRun: async (runId) => {
    try {
      await api.cancelWorkflowRun(runId)
      get().showWorkflowNotice({ type: 'success', message: `Cancelling ${runId}` })
      await get().fetchWorkflowRuns()
      if (get().selectedRunId === runId) await get().selectWorkflowRun(runId)
    } catch (e: any) {
      get().showWorkflowNotice({ type: 'error', message: e?.detail || e?.message || 'Failed to cancel run' })
    }
  },

  resumeWorkflowRun: async (runId) => {
    try {
      await api.resumeWorkflowRun(runId)
      get().showWorkflowNotice({ type: 'success', message: `Resuming ${runId}` })
      await get().fetchWorkflowRuns()
      if (get().selectedRunId === runId) await get().selectWorkflowRun(runId)
      return { runId }
    } catch (e: any) {
      // Resume re-checks the plan, so an edited script comes back approval_required.
      const planId = e?.detailMeta?.plan_id
      if (e?.kind === 'approval_required' && typeof planId === 'string' && planId) {
        return { approvalPlanId: planId, message: e?.detail }
      }
      get().showWorkflowNotice({ type: 'error', message: e?.detail || e?.message || 'Failed to resume run' })
      return null
    }
  },

  setWorkflowEvents: (events, gaps) => set({ wfEvents: events, wfGaps: gaps }),

  appendWorkflowEvent: (event) =>
    set(state => {
      // Dedupe by seq (a reconnect can replay the boundary event); keep the
      // list seq-ordered. seq is the sole ordering authority (never ts).
      if (state.wfEvents.some(e => e.seq === event.seq)) return state
      // ORDERED INSERT, not append-then-sort. The list is already sorted, so the
      // arrival position is found by scanning from the END — an SSE frame is almost
      // always the newest event, making the common case O(1) instead of the
      // O(n log n) full re-sort this ran on EVERY frame (a live follow re-sorted
      // the whole timeline hundreds of times). Out-of-order arrival still lands
      // correctly: the scan walks back to the right slot.
      const events = [...state.wfEvents]
      let i = events.length
      while (i > 0 && events[i - 1].seq > event.seq) i--
      events.splice(i, 0, event)
      // While following, the newest event selects itself. Otherwise the
      // selection stays on the event the user picked: an insert at or before it
      // moves that event one place down the list.
      const selectedIndex = state.followLatest
        ? events.length - 1
        : i <= state.selectedIndex && state.wfEvents.length > 0
          ? state.selectedIndex + 1
          : state.selectedIndex
      return { wfEvents: events, selectedIndex }
    }),

  addWorkflowGap: (gap) =>
    set(state => {
      // A declared gap the API sent — render it, never infer from numbering.
      // Dedupe on the (after_seq, before_seq) span.
      if (state.wfGaps.some(g => g.after_seq === gap.after_seq && g.before_seq === gap.before_seq)) {
        return state
      }
      return { wfGaps: [...state.wfGaps, gap] }
    }),

  setSelectedIndex: (index) =>
    set(state => {
      const max = Math.max(0, state.wfEvents.length - 1)
      const clamped = Math.min(Math.max(0, index), max)
      // Every caller is a user's pick (a row, the transport, the scrubber), so
      // the selection stops following the newest event.
      if (clamped === state.selectedIndex && !state.followLatest) return state
      return { selectedIndex: clamped, followLatest: false }
    }),

  followLatestEvent: () =>
    set(state => {
      const last = Math.max(0, state.wfEvents.length - 1)
      if (state.followLatest && state.selectedIndex === last) return state
      return { selectedIndex: last, followLatest: true }
    }),

  setFollowConnected: (connected) =>
    set(state => (state.followConnected === connected ? state : { followConnected: connected })),

  clearSelectedRun: () =>
    set({
      selectedRun: null,
      // Cleared too, so an in-flight fetch for the run being closed cannot resolve
      // afterwards and re-populate a pane the user has dismissed.
      selectedRunId: null,
      selectedRunError: null,
      wfEvents: [],
      wfGaps: [],
      selectedIndex: 0,
      followLatest: true,
      followConnected: false,
    }),
}))
