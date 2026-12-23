import { describe, expect, it } from 'vitest'
import { relayErrorText, NEUTRAL_SENTENCES } from 'shelf-core-ui/chat'
import type { ShelfError } from 'shelf-core-ui/api'

const err = (code: ShelfError['code'], message = '', detail?: Record<string, unknown>): ShelfError => ({
  status: 500,
  code,
  message,
  retryable: true,
  ...(detail ? { detail } : {}),
})

describe('NEUTRAL_SENTENCES', () => {
  it('has entries for every host-neutral error code', () => {
    const codes: ShelfError['code'][] = [
      'no_conductor', 'relay_exists', 'risk_not_acknowledged',
      'not_found', 'conflict_changed', 'cao_unreachable', 'cao_timeout',
      'invalid_request', 'backend_unreachable',
    ]
    for (const c of codes) {
      expect(NEUTRAL_SENTENCES[c]).toBeTruthy()
    }
  })

  it('does not contain host-specific codes', () => {
    expect(NEUTRAL_SENTENCES.relay_cao_mismatch).toBeUndefined()
    expect(NEUTRAL_SENTENCES.gateway_unavailable).toBeUndefined()
    expect(NEUTRAL_SENTENCES.gateway_refused).toBeUndefined()
  })
})

describe('relayErrorText', () => {
  const sentences: Partial<Record<ShelfError['code'], string>> = {
    ...NEUTRAL_SENTENCES,
    gateway_refused: 'The host refused to create the relay chat.',
  }

  it('uses the fixed sentence for a known code', () => {
    const text = relayErrorText(err('no_conductor'), sentences)
    expect(text).toBe('no_conductor: This session has no conductor, so there is nothing to remote control.')
  })

  it('appends a gateway_code when present', () => {
    const text = relayErrorText(err('gateway_refused', 'x', { gateway_code: 'session_approval_not_granted' }), sentences)
    expect(text).toContain('gateway_refused (session_approval_not_granted)')
    expect(text).toContain('The host refused')
  })

  it('ignores a gateway_code that does not match the pattern', () => {
    const text = relayErrorText(err('gateway_refused', 'x', { gateway_code: 'INVALID CODE!' }), sentences)
    expect(text).toMatch(/^gateway_refused:/)
    expect(text).not.toContain('INVALID CODE!')
  })

  it('falls back to the message for an unknown code', () => {
    const text = relayErrorText(err('cao_error' as ShelfError['code'], 'specific detail'), sentences)
    expect(text).toContain('cao_error')
    expect(text).toContain('specific detail')
  })

  it('gives a default when the message is empty for an unknown code', () => {
    const text = relayErrorText(err('cao_error' as ShelfError['code'], ''), sentences)
    expect(text).toContain('The relay was not created.')
  })
})
