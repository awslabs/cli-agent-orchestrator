import { describe, expect, it } from 'vitest'
import { DELIVERY, deliveryText } from 'shelf-core-ui/logic/answers'

describe('DELIVERY map', () => {
  it('has entries for delivered, pending, failed and unknown', () => {
    expect(DELIVERY.delivered).toContain('{name}')
    expect(DELIVERY.pending).toContain('{name}')
    expect(DELIVERY.failed).toContain('{name}')
    expect(DELIVERY.unknown).toContain('{name}')
  })
})

describe('deliveryText', () => {
  it('replaces {name} with the session name', () => {
    expect(deliveryText('delivered', 'my-session')).toBe('Message delivered to the conductor of my-session.')
  })

  it('pending says the conductor is busy', () => {
    expect(deliveryText('pending', 'x')).toContain('busy')
  })

  it('failed says CAO could not deliver', () => {
    expect(deliveryText('failed', 'x')).toContain('could not deliver')
  })

  it('unknown code falls back to unknown text', () => {
    expect(deliveryText('something_new', 'x')).toContain('delivery could not be confirmed')
  })
})
