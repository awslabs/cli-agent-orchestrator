import { describe, expect, it } from 'vitest'
import { parseRoute, routeHash, TAB_KEYS } from '../router'

describe('hash routes', () => {
  it('reads every tab from its hash', () => {
    for (const tab of TAB_KEYS) {
      expect(parseRoute(routeHash({ kind: 'tab', tab }))).toEqual({ kind: 'tab', tab })
    }
  })

  it('reads an agent route', () => {
    expect(parseRoute('#/agent/alpha001')).toEqual({ kind: 'agent', id: 'alpha001' })
    expect(routeHash({ kind: 'agent', id: 'alpha001' })).toBe('#/agent/alpha001')
  })

  it('writes a #/ path', () => {
    expect(routeHash({ kind: 'tab', tab: 'flows' })).toBe('#/flows')
  })

  it('tolerates a trailing slash, a missing slash and a query', () => {
    expect(parseRoute('#/flows/')).toEqual({ kind: 'tab', tab: 'flows' })
    expect(parseRoute('#flows')).toEqual({ kind: 'tab', tab: 'flows' })
    expect(parseRoute('#/settings?x=1')).toEqual({ kind: 'tab', tab: 'settings' })
    expect(parseRoute('#/agent/alpha001/')).toEqual({ kind: 'agent', id: 'alpha001' })
  })

  it('answers null for an empty, unknown or malformed hash', () => {
    for (const hash of ['', '#', '#/', '#/nope', '#/constructor', '#/FLOWS', '#/agent', '#/agent/', '#/agent/a/b',
      '#/agent/has space', '#/agent/%2e%2e', `#/agent/${'x'.repeat(65)}`]) {
      expect(parseRoute(hash), hash).toBeNull()
    }
  })
})
