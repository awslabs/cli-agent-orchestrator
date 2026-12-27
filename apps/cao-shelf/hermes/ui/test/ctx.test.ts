import { describe, it, expect, vi, beforeEach } from 'vitest'
import { setCtx, getCtx, ctxSetInterval, type HermesPluginCtx } from '../src/ctx'

function fakeCtx(overrides: Partial<HermesPluginCtx> = {}): HermesPluginCtx {
  return {
    rest: vi.fn() as unknown as HermesPluginCtx['rest'],
    setInterval: vi.fn((_fn, _ms) => vi.fn()),
    register: vi.fn(),
    ...overrides,
  }
}

describe('setCtx / getCtx', () => {
  beforeEach(() => {
    setCtx(fakeCtx())
  })

  it('returns the context after setCtx', () => {
    const ctx = fakeCtx()
    setCtx(ctx)
    expect(getCtx()).toBe(ctx)
  })

  it('overwrites the previous context', () => {
    const a = fakeCtx()
    const b = fakeCtx()
    setCtx(a)
    setCtx(b)
    expect(getCtx()).toBe(b)
  })
})

describe('ctxSetInterval', () => {
  it('calls the host setInterval with the function and ms, returns the stop function', () => {
    const stop = vi.fn()
    const ctx = fakeCtx({ setInterval: vi.fn(() => stop) })
    setCtx(ctx)

    const fn = () => {}
    const result = ctxSetInterval(fn, 5000)

    expect(ctx.setInterval).toHaveBeenCalledWith(fn, 5000)
    expect(result).toBe(stop)
  })
})
