import { describe, expect, it } from 'vitest'
import {
  NO_CONDUCTOR,
  PENDING_SHORT,
} from 'shelf-core-ui/logic/relays'

describe('relay text constants', () => {
  it('NO_CONDUCTOR mentions no conductor', () => {
    expect(NO_CONDUCTOR).toContain('no conductor')
  })

  it('PENDING_SHORT says deny', () => {
    expect(PENDING_SHORT).toContain('Deny it unless you expect it')
  })
})
