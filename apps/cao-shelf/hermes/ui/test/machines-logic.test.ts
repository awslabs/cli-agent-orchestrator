// src/shared/machines.ts: the Hermes page's rules and text for several machines.
import { describe, it, expect } from 'vitest'
import type { ShelfError } from '../src/shared/api'
import {
  MACHINE_TEXT, type MachineSource, defaultMachine, directoryOn, machineNotice, machineView, notSent, ownedElsewhere, pageKindOf,
  refusedBeforeRun, sameProfile,
} from '../src/shared/machines'
import type { ShelfResponse } from 'shelf-core-ui/types'

const ready: MachineSource = { id: 'vm-1', label: 'Build VM', reach: 'ready' }
const shelf = (cao: Record<string, unknown>, lastGood: string | null = '2026-12-14T00:00:00Z') =>
  ({ cao, last_good_at: lastGood, sessions: [] }) as unknown as ShelfResponse
const err = (code: ShelfError['code'], message = 'm'): ShelfError => ({ status: null, code, message, retryable: true })

describe('machineView', () => {
  it('a machine the host has not connected: no read, actions off', () => {
    const v = machineView({ ...ready, reach: 'not_connected' }, null, null)
    expect(v).toEqual({ line: MACHINE_TEXT.notConnected, disabledReason: MACHINE_TEXT.notConnected, showSessions: false })
  })

  it('a machine that is not reachable, with and without the host\'s reason', () => {
    expect(machineView({ ...ready, reach: 'unreachable', error: 'timed out' }, null, null).line)
      .toBe('This machine is not reachable: timed out.')
    const v = machineView({ ...ready, reach: 'unreachable' }, null, null)
    expect(v.line).toBe('This machine is not reachable.')
    expect(v.disabledReason).toBe(v.line)
  })

  it('a route the host would run as another profile: its text, no read, actions off, even with an earlier read', () => {
    const earlier = shelf({ reachable: true, base_url: 'http://127.0.0.1:9889', version: '2.b' })
    for (const last of [null, earlier]) {
      expect(machineView({ ...ready, reach: 'other_profile' }, last, null)).toEqual({
        line: MACHINE_TEXT.otherProfile, disabledReason: MACHINE_TEXT.otherProfile, showSessions: false,
      })
    }
  })

  it('a backend that cannot tell its profile has its own text, not another profile\'s (pr-review F1)', () => {
    for (const [message, text] of [[MACHINE_TEXT.servedUnknown, MACHINE_TEXT.servedUnknown], [MACHINE_TEXT.servedOther, MACHINE_TEXT.servedOther], ['x', MACHINE_TEXT.servedOther]]) {
      expect(machineView(ready, null, err('wrong_profile', message))).toEqual({ line: text, disabledReason: text, showSessions: false })
    }
  })

  it('no plugin on the machine', () => {
    expect(machineView(ready, null, err('backend_missing'))).toEqual({
      line: MACHINE_TEXT.noBackend, disabledReason: MACHINE_TEXT.noBackend, showSessions: false,
    })
  })

  it('the machine\'s backend does not own this profile\'s shelf: its text, actions off, no sessions', () => {
    const text = 'On this Hermes profile the CAO Shelf runs in the plugin host.'
    const earlier = shelf({ reachable: true, base_url: 'http://127.0.0.1:9889', version: '2.b' })
    for (const last of [null, earlier]) {
      expect(machineView(ready, last, err('runtime_elsewhere', text))).toEqual({
        line: text, disabledReason: text, showSessions: false,
      })
    }
  })

  it('the backend does not answer: the last read stays, actions off', () => {
    expect(machineView(ready, null, err('backend_unreachable', 'refused'))).toEqual({
      line: 'The CAO Shelf API on this machine is not answering: refused',
      disabledReason: MACHINE_TEXT.apiDown,
      showSessions: false,
    })
    expect(machineView(ready, shelf({ reachable: true }), err('backend_unreachable', '')).showSessions).toBe(true)
    expect(machineView(ready, null, err('backend_unreachable', '')).line).toBe(MACHINE_TEXT.backendDown)
  })

  it('not read yet', () => {
    expect(machineView(ready, null, null)).toEqual({ line: MACHINE_TEXT.reading, disabledReason: MACHINE_TEXT.reading, showSessions: false })
  })

  it('CAO down: the line says why; sessions only when there was an earlier read', () => {
    const down = machineView(ready, shelf({ reachable: false, error: { message: 'refused' } }, null), null)
    expect(down).toEqual({ line: 'CAO unreachable: refused', disabledReason: MACHINE_TEXT.caoNotReachable, showSessions: false })
    expect(machineView(ready, shelf({ reachable: false }), null)).toMatchObject({ line: MACHINE_TEXT.caoDown, showSessions: true })
  })

  it('CAO up: its address and version, actions on', () => {
    expect(machineView(ready, shelf({ reachable: true, base_url: 'http://127.0.0.1:9889', version: '2.1' }), null))
      .toEqual({ line: 'http://127.0.0.1:9889 · 2.1', disabledReason: null, showSessions: true })
    expect(machineView(ready, shelf({ reachable: true, base_url: 'http://127.0.0.1:9889' }), null).line)
      .toBe('http://127.0.0.1:9889 · CAO')
  })
})

describe('ownedElsewhere', () => {
  it('only the runtime_elsewhere refusal', () => {
    expect(ownedElsewhere(err('runtime_elsewhere'))).toBe(true)
    for (const code of ['backend_missing', 'backend_unreachable', 'not_found', 'internal'] as const) {
      expect(ownedElsewhere(err(code))).toBe(false)
    }
    expect(ownedElsewhere(null)).toBe(false)
  })
})

describe('defaultMachine', () => {
  it('the focused agent\'s machine (the first preferred one) when it can start, else none', () => {
    expect(defaultMachine(['a', 'b'], ['b', 'a'])).toBe('b')
    expect(defaultMachine(['a', 'b'], [null, undefined, 'a', 'b'])).toBe('a')
    // it cannot start: no other machine in its place, though one can (Copilot 5071889810)
    expect(defaultMachine(['a', 'b'], [null, undefined, 'c', 'a'])).toBe('')
    expect(defaultMachine(['a', 'b'], ['c'])).toBe('')
    expect(defaultMachine(['a'], ['b', 'a'])).toBe('')
    expect(defaultMachine([], ['a'])).toBe('')
    expect(defaultMachine(['a'], [])).toBe('')
  })
})

describe('texts', () => {
  it('names the machine', () => {
    expect(machineNotice('Build VM', 'Started pay')).toBe('Build VM: Started pay')
    expect(directoryOn('Build VM')).toBe('Working directory on Build VM')
  })
})

describe('pageKindOf (F1)', () => {
  const m = (reach: MachineSource['reach']) => ({ reach })

  it('is several only when two or more machines can be read', () => {
    expect(pageKindOf([m('ready'), m('ready')])).toBe('several')
    expect(pageKindOf([m('ready'), m('ready'), m('not_connected')])).toBe('several')
    expect(pageKindOf([])).toBe('one')
    expect(pageKindOf([m('ready')])).toBe('one')
  })

  it('a machine that is not connected, not reachable or run as another profile does not count', () => {
    for (const other of ['not_connected', 'unreachable', 'other_profile'] as const) {
      expect(pageKindOf([m('ready'), m(other)])).toBe('one')
      expect(pageKindOf([m(other), m(other)])).toBe('one')
    }
  })

  it('the machines page note says the same rule', () => {
    expect(MACHINE_TEXT.settingsOneMachine).toContain('only when it can read one machine')
    expect(MACHINE_TEXT.settingsOneMachine).toContain('not connected, not reachable or run as another profile')
  })

  // round 5, Copilot 5063708331: the one machine that can be read is not where the host's own
  // door (its REST calls) goes, for example the focused agent's machine is not reachable
  it('one machine that can be read, not on the host\'s own door: several (its section)', () => {
    const one = [{ id: 'local', reach: 'ready' as const }, { id: 'vm-1', reach: 'unreachable' as const }]
    expect(pageKindOf(one, m => m.id === 'vm-1')).toBe('several')
    expect(pageKindOf(one, m => m.id === 'local')).toBe('one')
    expect(pageKindOf(one)).toBe('one') // a host that cannot tell: the one-machine page, as before
    expect(pageKindOf([{ id: 'vm-1', reach: 'unreachable' as const }], () => false)).toBe('one')
  })

  it('the note says the one machine is the one the page\'s own calls go to', () => {
    expect(MACHINE_TEXT.settingsOneMachine).toContain("the one this page's own calls go to")
  })
})

describe('the profile a call ran in (round 5, Copilot 5063708307)', () => {
  it('is the same profile only by name, as hosts compare them', () => {
    expect(sameProfile('default', 'default')).toBe(true)
    expect(sameProfile('Work', 'work')).toBe(true)
    for (const [want, got] of [['default', 'work'], ['default', null], ['default', undefined], ['', ''], ['default', 7]] as const) {
      expect(sameProfile(want, got)).toBe(false)
    }
  })

  it('a backend that runs as another profile: no sessions, actions off, even with an earlier read', () => {
    const earlier = shelf({ reachable: true, base_url: 'http://127.0.0.1:9889', version: '2.b' })
    for (const last of [null, earlier]) {
      expect(machineView(ready, last, err('wrong_profile', 'the backend text'))).toEqual({
        line: MACHINE_TEXT.servedOther, disabledReason: MACHINE_TEXT.servedOther, showSessions: false,
      })
    }
  })
})

describe('Start whose outcome is not known (round 5, Copilot 5063708277)', () => {
  it('offers no retry: it sends the user to the shelf', () => {
    expect(MACHINE_TEXT.startUnknown).toContain('Then check the shelf before you choose Start anyway.')
    expect(MACHINE_TEXT.startUnknown).not.toMatch(/same request key|at most one|Press Start again/)
  })
})

describe('a write that did not run (5060796688)', () => {
  it('says why, and that nothing was sent', () => {
    expect(refusedBeforeRun('permission_denied')).toBe("This machine refused the call before it ran (permission_denied), so nothing was sent.")
    expect(notSent('Could not connect')).toBe('The call did not reach this machine, so nothing was sent (Could not connect).')
    expect(notSent('')).toBe('The call did not reach this machine, so nothing was sent.')
  })
})

describe('round 11: the not-known texts give no time (Copilot 5064659253)', () => {
  // the expiry bounds the plugin's request, not CAO: an accepted answer is typed, and a stored
  // inbox message delivered, after CAO answered, so no text says when nothing more happens
  it('Ask and Answer say only that it is not known, and what to check', () => {
    expect(MACHINE_TEXT.askUnknown).toBe(
      "No answer from this machine in time, so it is not known whether the message was sent. Check the conductor's chat before you ask again.",
    )
    expect(MACHINE_TEXT.answerUnknown).toBe(
      'No answer from this machine in time, so it is not known whether the answer was typed. Read the question again before you answer.',
    )
    for (const text of [MACHINE_TEXT.askUnknown, MACHINE_TEXT.answerUnknown]) expect(text).not.toMatch(/minute|later than/)
  })
})
