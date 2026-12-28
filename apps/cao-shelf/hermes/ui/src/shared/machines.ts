import type { ShelfError } from './api'
import type { ShelfResponse } from 'shelf-core-ui/types'

/** How the host can reach one machine: `ready` (its backend can be called), `not_connected` (the
 *  host connects to it only when the user opens it), `unreachable`, or `other_profile` (the host
 *  would run the call as another profile than the one asked for, so it is not made). */
export type MachineReach = 'ready' | 'not_connected' | 'unreachable' | 'other_profile'

/** One machine the host is connected to. Each machine has its own backend and its own CAO; on a
 *  host with a backend per profile, each profile can have its own CAO (`cao_url`). */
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
    "Settings are on this page only when it can read one machine, the one this page's own calls go to " +
    '(a machine that is not connected, not reachable or run as another profile does not count). Each ' +
    'machine keeps its own settings.',
  lastRead: 'Showing the last read. CAO is not answering, so actions are off.',
  noStart: 'No machine can start a session now.',
  cannotStart: 'This machine cannot start a session now.',
  // the Machine field with no machine chosen: the default machine (the focused agent's, else
  // the window's) cannot start
  chooseMachine: "The default machine cannot start a session now. Choose a machine.",
  // Start pressed after the focus moved to another profile on its machine (Copilot 5071389505)
  startProfileMoved:
    "This machine's Hermes profile changed since Start opened, so nothing was sent. Open Start again.",
  // the focus cannot be read: the page cannot tell which profile of a machine Start is for
  startFocusUnknown:
    'The desktop app does not tell which agent is focused, so the page cannot tell which profile ' +
    'of a machine to start on, and nothing is sent. Focus an agent, then open Start again.',
  notOnMachine: 'This is not available for a machine in the list yet.',
  // The expiry of a write bounds the Shelf's own request, not what CAO does with a request it got
  // in time: CAO types an accepted answer, and delivers a stored inbox message, after it answers
  // (Copilot 5064659253). So these texts give no time after which nothing happens.
  askUnknown:
    'No answer from this machine in time, so it is not known whether the message was sent. ' +
    "Check the conductor's chat before you ask again.",
  answerUnknown:
    'No answer from this machine in time, so it is not known whether the answer was typed. ' +
    'Read the question again before you answer.',
  startUnknown:
    'No answer from this machine in time, so it is not known whether the session started. Start ' +
    "stays off on this machine until the start's time has run out and this machine has read CAO " +
    'since then. Then check the shelf before you choose Start anyway.',
  // an Answer whose call got no reply may still wait in the gateway's queue, and run until its
  // expiry (Copilot 5066347133): no other answer to that terminal until then (`starts.ts`)
  answerHeld:
    'Answering is off for this terminal: the last answer has had no reply, so it may still be typed. ' +
    "It comes back when that answer's reply comes or its time has run out, within a minute.",
  stopUnknown:
    'No answer from this machine in time, so it is not known whether the session was stopped. ' +
    'The next read shows it.',
  // a Start whose result is not known holds Start on its whole machine; no read ends it
  // (`starts.ts`). Until its time ran out and the machine read CAO after that, on its own clock:
  startHeld:
    "Start is off on this machine: the last start's result is not known. It stays off until " +
    "that start's time has run out and this machine has read CAO since then.",
  // its machine's answers carry no clock (`main`'s backend): no Start anyway (Copilot 5065981858)
  startNoClock:
    "Start is off on this machine: the last start's result is not known. This machine's answers do " +
    'not carry its clock, so the page cannot tell when the shelf is newer than that start. Check ' +
    'the shelf, then use Reload desktop plugins (⌘K or Ctrl+K) to turn Start on again. That can ' +
    'start that session a second time.',
  // then: the user checks the shelf and ends the hold (pr-review F2)
  startCheck:
    "Start is off on this machine: the last start's result is not known, and it may still have " +
    'made a session. Check the shelf first: Start anyway can start that session a second time.',
  startAnyway: 'Start anyway',
  noClock: "the page has not read this machine's clock yet",
  restBusy: "another call to this machine is still on the desktop app's REST door",
  focusedProfileMissing:
    "its list of profiles does not have the focused agent's profile yet, so the page does " +
    'not call another profile in its place',
  otherProfile:
    "The desktop app sends this page's calls on this connection to the profile its gateway runs as, " +
    'not to this profile, so the page does not call it here. Focus an agent of its default profile, ' +
    "or make this connection the window's own.",
  servedOther:
    "This machine's backend runs this page's calls as another profile than this one, so the page " +
    'shows nothing of it and sends nothing. Focus an agent of this profile, or make this connection ' +
    "the window's own.",
  // pr-review F1: the backend's host did not say which profile it serves (`served_profile`
  // null): focusing another agent does not help, the backend's log says why
  servedUnknown:
    "This machine's backend cannot tell which profile it serves, so the page shows nothing of it " +
    "and sends nothing. The gateway log on that machine says why.",
  routeMoved:
    "The desktop app now sends this page's calls to another machine or profile than the one this " +
    'was opened on, so nothing is sent. Close it and open it again.',
  routeUnknown:
    "The desktop app does not tell which machine this page's calls go to, so nothing is sent. " +
    'Focus an agent of the machine you mean, and open this again.',
  readMoved:
    "The desktop app now sends this page's calls to another machine or profile than the one these " +
    'sessions were read from, so nothing is sent from them until the page has read it.',
  otherMachines: 'Other machines',
  stopBusy: 'Another Stop is open. Finish or cancel it first.',
  stopPlanning: 'Another Stop is being planned. Wait for it, or cancel it.',
  planning: 'Reading what Stop would end…',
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

/** The page kind for these machines: several when two or more can be read (`ready`; also a route
 *  read over the host's REST door), or when the one that can be read is not where the page's own
 *  calls go (`ownDoor` false for it: the one-machine page would show another machine, for example
 *  the focused one that is not reachable). A machine that is not connected, not reachable, or would
 *  be run as another profile does not count, so it cannot take the one-machine page (and its
 *  Settings) away. A ready machine whose backend then fails still counts: that is known only from
 *  its poll, and a poll error must not switch the page under the user. Without `ownDoor` (a host
 *  that cannot tell), one machine is the one-machine page. */
export function pageKindOf<T extends Pick<MachineSource, 'reach'>>(
  machines: ReadonlyArray<T>,
  ownDoor: (machine: T) => boolean = () => true,
): 'one' | 'several' {
  const ready = machines.filter(m => m.reach === 'ready')
  return ready.length >= 2 || (ready.length === 1 && !ownDoor(ready[0])) ? 'several' : 'one'
}

/** True when the profile a backend says it ran a call in (`served`) is the one the call was for
 *  (`expected`), by name as hosts compare them. Anything else, a missing name too, is not. The
 *  backend's rule is the same (`cao_shelf/served.py`). */
export function sameProfile(expected: unknown, served: unknown): boolean {
  const key = (v: unknown) => (typeof v === 'string' ? v.trim().toLowerCase() : '')
  return key(expected) !== '' && key(expected) === key(served)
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
  if (error && error.code === 'wrong_profile') {
    // its sessions are another profile's, or its backend cannot tell whose: none is shown, and
    // nothing is sent
    const text = error.message === MACHINE_TEXT.servedUnknown ? MACHINE_TEXT.servedUnknown : MACHINE_TEXT.servedOther
    return { line: text, disabledReason: text, showSessions: false }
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

/** The machine a new session starts on by default: the focused agent's machine (the first of
 *  `preferred`) when it can start one, else '' (none chosen). Another machine in its place would
 *  start the session where the user did not choose: the user picks one. */
export function defaultMachine(startable: string[], preferred: Array<string | null | undefined>): string {
  const focused = preferred.find(Boolean)
  return focused && startable.includes(focused) ? focused : ''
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
