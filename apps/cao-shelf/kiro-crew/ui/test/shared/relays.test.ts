import { describe, expect, it } from 'vitest'
import {
  NO_CONDUCTOR,
  NOT_TOLD,
  PENDING_NOTICE,
  PENDING_SHORT,
  RELAY_EXPLAIN,
  RELAY_EXPLAIN_DETAIL,
  RELAY_EXPLAIN_SUMMARY,
} from 'shelf-core-ui/logic/relays'

describe('relay text constants', () => {
  it('NO_CONDUCTOR mentions no conductor', () => {
    expect(NO_CONDUCTOR).toContain('no conductor')
  })

  it('NOT_TOLD mentions the chat has not been told', () => {
    expect(NOT_TOLD).toContain('has not been told the relay ended')
  })

  it('PENDING_SHORT says deny', () => {
    expect(PENDING_SHORT).toContain('Deny it unless you expect it')
  })

  it('PENDING_NOTICE mentions five tools', () => {
    expect(PENDING_NOTICE).toContain('one of those five tools')
  })

  it('RELAY_EXPLAIN describes remote control', () => {
    expect(RELAY_EXPLAIN).toContain('Remote control ties')
  })

  it('RELAY_EXPLAIN_SUMMARY is the disclosure title', () => {
    expect(RELAY_EXPLAIN_SUMMARY).toBe('What is remote control?')
  })

  it('RELAY_EXPLAIN_DETAIL has 5 paragraphs', () => {
    expect(RELAY_EXPLAIN_DETAIL).toHaveLength(5)
    expect(RELAY_EXPLAIN_DETAIL[0]).toContain('[REMOTE-CONTROL]')
    expect(RELAY_EXPLAIN_DETAIL[4]).toContain('Remote control')
  })
})
