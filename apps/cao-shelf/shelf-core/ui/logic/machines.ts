import type { ShelfError } from '../api'
import type { ShelfResponse } from '../types'

/** How the host can reach one machine: `ready` (its backend can be called), `not_connected` (the
 *  host connects to it only when the user opens it), `unreachable`, or `other_profile` (the host
 *  would run the call as another profile than the one asked for, so it is not made). */
export type MachineReach = 'ready' | 'not_connected' | 'unreachable' | 'other_profile'

/** One machine the host is connected to. Each machine has its own backend and its own CAO. */
export interface MachineSource {
  id: string
  label: string
  reach: MachineReach
  /** The host's reason when the machine is not reachable. */
  error?: string
}

export const MACHINE_TEXT = {
  notConnected: 'Not connected. Connect to this machine, and the shelf then reads its CAO.',
  unreachable: 'This machine is not reachable',
  noBackend: 'The CAO Shelf plugin is not enabled on this machine.',
  backendDown: 'The CAO Shelf API on this machine is not answering',
  apiDown: 'The CAO Shelf API is not answering.',
  reading: 'Reading CAO…',
  caoDown: 'CAO unreachable',
  caoNotReachable: 'CAO is not reachable.',
  noSessions: 'No sessions on this machine.',
  tiersHidden: 'The tiers that hold sessions are hidden.',
  settingsOneMachine:
    'Settings are on this page only when it can read one machine (a machine that is not connected, ' +
    'not reachable or run as another profile does not count). Each machine keeps its own settings.',
  lastRead: 'Showing the last read. CAO is not answering, so actions are off.',
  noStart: 'No machine can start a session now.',
  cannotStart: 'This machine cannot start a session now.',
  notOnMachine: 'This is not available for a machine in the list yet.',
  askUnknown:
    'No answer from this machine in time, so it is not known whether the message was sent. ' +
    "Check the conductor's chat before you ask again.",
  answerUnknown:
    'No answer from this machine in time, so it is not known whether the answer was typed. ' +
    'Read the question again before you answer.',
  startUnknown:
    'No answer from this machine in time, so it is not known whether the session started. ' +
    'Press Start again without changing the form: it sends the same request key, and CAO starts ' +
    'at most one session for it.',
  stopUnknown:
    'No answer from this machine in time, so it is not known whether the session was stopped. ' +
    'The next read shows it.',
  otherProfile:
    "The desktop app sends this page's calls on this connection to the profile its gateway runs as, " +
    'not to this profile, so the page does not call it here. Focus an agent of its default profile, ' +
    "or make this connection the window's own.",
  routeMoved:
    "The desktop app now sends this page's calls to another machine or profile than the one this " +
    'was opened on, so nothing is sent. Close it and open it again.',
  stopBusy: 'Another Stop is open. Finish or cancel it first.',
} as const

/** A write the machine's host refused before its handler ran (`reason`: the host's own word for
 *  it): nothing was sent, so the form keeps what was typed. */
export function refusedBeforeRun(reason: string): string {
  return `This machine refused the call before it ran (${reason}), so nothing was sent.`
}

/** A write whose call never left for the machine (`detail`: the host's text): nothing was sent. */
export function notSent(detail: string): string {
  return `The call did not reach this machine, so nothing was sent${detail ? ` (${detail})` : ''}.`
}

/** The page kind for these machines: several only when two or more can be read (`ready`; also a
 *  route read over the host's REST door). A machine that is not connected, not reachable, or would
 *  be run as another profile does not count, so it cannot take the one-machine page (and its
 *  Settings) away. A ready machine whose backend then fails still counts: that is known only from
 *  its poll, and a poll error must not switch the page under the user. */
export function pageKindOf(machines: ReadonlyArray<Pick<MachineSource, 'reach'>>): 'one' | 'several' {
  return machines.filter(m => m.reach === 'ready').length >= 2 ? 'several' : 'one'
}

/** What one machine's part of the page shows. */
export interface MachineView {
  /** The status line under the machine's name. */
  line: string
  /** Why the actions on this machine are off, or null when they are on. */
  disabledReason: string | null
  /** True when the sessions of the last read are shown. */
  showSessions: boolean
}

const withReason = (text: string, reason: string | undefined) => (reason ? `${text}: ${reason}` : text)

/** True when the machine's backend refused the call because the process the host ran it in does
 *  not own this profile's shelf (`runtime_elsewhere`). Its message is the backend's own text and
 *  says what to do. The host's other door to that profile, if it has one, is the owner. */
export function ownedElsewhere(error: ShelfError | null): boolean {
  return error?.code === 'runtime_elsewhere'
}

/** The status line and the action state of one machine, from how it is reached and its last read.
 *  A machine that cannot be read never blocks the others: each machine has its own view. */
export function machineView(
  source: MachineSource,
  shelf: ShelfResponse | null,
  error: ShelfError | null,
): MachineView {
  if (source.reach === 'not_connected') {
    return { line: MACHINE_TEXT.notConnected, disabledReason: MACHINE_TEXT.notConnected, showSessions: false }
  }
  if (source.reach === 'other_profile') {
    return { line: MACHINE_TEXT.otherProfile, disabledReason: MACHINE_TEXT.otherProfile, showSessions: false }
  }
  if (source.reach === 'unreachable') {
    const line = `${withReason(MACHINE_TEXT.unreachable, source.error)}.`
    return { line, disabledReason: line, showSessions: false }
  }
  if (error && error.code === 'backend_missing') {
    return { line: MACHINE_TEXT.noBackend, disabledReason: MACHINE_TEXT.noBackend, showSessions: false }
  }
  if (error && ownedElsewhere(error)) {
    return { line: error.message, disabledReason: error.message, showSessions: false }
  }
  if (error) {
    // an earlier read stays on screen, as on the one-machine page; its actions are off
    return {
      line: withReason(MACHINE_TEXT.backendDown, error.message),
      disabledReason: MACHINE_TEXT.apiDown,
      showSessions: shelf !== null,
    }
  }
  if (!shelf) {
    return { line: MACHINE_TEXT.reading, disabledReason: MACHINE_TEXT.reading, showSessions: false }
  }
  if (!shelf.cao.reachable) {
    return {
      line: withReason(MACHINE_TEXT.caoDown, shelf.cao.error?.message),
      disabledReason: MACHINE_TEXT.caoNotReachable,
      showSessions: Boolean(shelf.last_good_at),
    }
  }
  return { line: `${shelf.cao.base_url} · ${shelf.cao.version || 'CAO'}`, disabledReason: null, showSessions: true }
}

/** The machine a new session starts on by default: the first of `preferred` (the focused agent's
 *  machine first) that can start one, else the first that can, else ''. */
export function defaultMachine(startable: string[], preferred: Array<string | null | undefined>): string {
  for (const id of preferred) {
    if (id && startable.includes(id)) return id
  }
  return startable[0] ?? ''
}

/** The working directory placeholder: the path is on the chosen machine. */
export function directoryOn(label: string): string {
  return `Working directory on ${label}`
}

/** A notice about one machine's session names the machine: two machines can have a session of the
 *  same name. */
export function machineNotice(label: string, message: string): string {
  return `${label}: ${message}`
}
