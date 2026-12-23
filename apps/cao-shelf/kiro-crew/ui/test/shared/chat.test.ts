import { describe, expect, it } from 'vitest'
import { relayErrorText, SENTENCES } from 'shelf-core-ui/chat'
import type { ShelfError } from 'shelf-core-ui/api'

const err = (code: ShelfError['code'], message = '', detail?: Record<string, unknown>): ShelfError => ({
  status: 500,
  code,
  message,
  retryable: true,
  ...(detail ? { detail } : {}),
})

describe('SENTENCES', () => {
  it('has entries for every listed error code', () => {
    const codes: ShelfError['code'][] = [
      'no_conductor', 'relay_exists', 'risk_not_acknowledged',
      'relay_cao_mismatch', 'gateway_unavailable', 'gateway_refused',
      'not_found', 'conflict_changed', 'cao_unreachable', 'cao_timeout',
      'invalid_request', 'backend_unreachable',
    ]
    for (const c of codes) {
      expect(SENTENCES[c]).toBeTruthy()
    }
  })
})

describe('relayErrorText', () => {
  it('uses the fixed sentence for a known code', () => {
    const text = relayErrorText(err('no_conductor'))
    expect(text).toBe('no_conductor: This session has no conductor, so there is nothing to remote control.')
  })

  it('appends a gateway_code when present', () => {
    const text = relayErrorText(err('gateway_refused', 'x', { gateway_code: 'session_approval_not_granted' }))
    expect(text).toContain('gateway_refused (session_approval_not_granted)')
    expect(text).toContain('Kiro Crew refused')
  })

  it('ignores a gateway_code that does not match the pattern', () => {
    const text = relayErrorText(err('gateway_refused', 'x', { gateway_code: 'INVALID CODE!' }))
    expect(text).toMatch(/^gateway_refused:/)
    expect(text).not.toContain('INVALID CODE!')
  })

  it('falls back to the message for an unknown code', () => {
    const text = relayErrorText(err('cao_error' as ShelfError['code'], 'specific detail'))
    expect(text).toContain('cao_error')
    expect(text).toContain('specific detail')
  })

  it('gives a default when the message is empty for an unknown code', () => {
    const text = relayErrorText(err('cao_error' as ShelfError['code'], ''))
    expect(text).toContain('The relay was not created.')
  })
})
