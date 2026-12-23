import { act, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useShelfCore, pollMs, POLL_MS, type UseShelfOpts } from 'shelf-core-ui/hooks/useShelf'
import type { ShelfError } from 'shelf-core-ui/api'
import { busy } from '../helpers'

const toError = (e: unknown): ShelfError => ({
  status: 502,
  code: 'backend_unreachable',
  message: String(e),
  retryable: true,
})

let last: ReturnType<typeof useShelfCore>
function Probe({ opts }: { opts: UseShelfOpts }) {
  last = useShelfCore(opts)
  return null
}

const setHidden = (hidden: boolean) => {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (hidden ? 'hidden' : 'visible') })
  document.dispatchEvent(new Event('visibilitychange'))
}
const tick = async (ms: number) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

describe('pollMs', () => {
  it('returns POLL_MS for undefined', () => expect(pollMs(undefined)).toBe(POLL_MS))
  it('returns POLL_MS for NaN', () => expect(pollMs(NaN)).toBe(POLL_MS))
  it('clamps to 3000 ms minimum', () => expect(pollMs(1)).toBe(3000))
  it('clamps to 60000 ms maximum', () => expect(pollMs(600)).toBe(60000))
  it('passes through 12 s', () => expect(pollMs(12)).toBe(12000))
})

describe('useShelfCore', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    setHidden(false)
  })
  afterEach(() => {
    vi.useRealTimers()
    setHidden(false)
  })

  it('polls and returns data', async () => {
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(apiFn).toHaveBeenCalledOnce()
    expect(last.data?.counts.sessions).toBe(12)
    expect(last.error).toBeNull()
    expect(last.loading).toBe(false)
  })

  it('sends since= on the second poll', async () => {
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(apiFn).toHaveBeenCalledWith(null, expect.any(AbortSignal))
    await tick(5000)
    expect(apiFn).toHaveBeenCalledWith(1, expect.any(AbortSignal))
  })

  it('drops a superseded response even when the adapter ignores cancellation', async () => {
    type Snap = ReturnType<typeof busy>
    const pending: Array<(r: Snap) => void> = []
    // This adapter never reads the signal: each call stays open until the test resolves it.
    const apiFn = vi.fn(() => new Promise<Snap>((resolve) => void pending.push(resolve)))
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(apiFn).toHaveBeenCalledTimes(1)
    act(() => last.refresh())
    await tick(10)
    expect(apiFn).toHaveBeenCalledTimes(2)
    const older: Snap = { ...busy(), revision: 1, counts: { ...busy().counts, sessions: 1 } }
    const newer: Snap = { ...busy(), revision: 2, counts: { ...busy().counts, sessions: 2 } }
    // The answers come back in reverse order: the newer request first, then the superseded one.
    await act(async () => pending[1](newer))
    await tick(0)
    expect(last.data?.revision).toBe(2)
    await act(async () => pending[0](older))
    await tick(0)
    expect(last.data?.revision).toBe(2)
    expect(last.data?.counts.sessions).toBe(2)
  })

  it('keeps data when the response is unchanged', async () => {
    let n = 0
    const apiFn = vi.fn(async () => (n++ === 0 ? busy() : { revision: 1, unchanged: true as const }))
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    await tick(5000)
    expect(last.data?.counts.sessions).toBe(12)
    expect(last.error).toBeNull()
  })

  it('does not poll when disabled', async () => {
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: false }} />)
    await tick(20000)
    expect(apiFn).not.toHaveBeenCalled()
  })

  it('does not poll when hidden', async () => {
    setHidden(true)
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(20000)
    expect(apiFn).not.toHaveBeenCalled()
    setHidden(false)
    await tick(10)
    expect(apiFn).toHaveBeenCalled()
  })

  it('backs off after errors', async () => {
    let fail = true
    const apiFn = vi.fn(async () => {
      if (fail) throw new Error('down')
      return busy()
    })
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(last.error?.code).toBe('backend_unreachable')
    await tick(5000)
    expect(apiFn).toHaveBeenCalledTimes(1) // backed off to 10 s
    await tick(5000)
    expect(apiFn).toHaveBeenCalledTimes(2)
    fail = false
    await tick(20000)
    expect(last.error).toBeNull()
    expect(last.data).not.toBeNull()
  })

  it('refresh forces a full read', async () => {
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(apiFn).toHaveBeenCalledWith(null, expect.any(AbortSignal))
    await tick(5000)
    expect(apiFn).toHaveBeenLastCalledWith(1, expect.any(AbortSignal))
    await act(async () => { last.refresh() })
    await tick(10)
    expect(apiFn).toHaveBeenLastCalledWith(null, expect.any(AbortSignal))
  })

  it('stops polling on unmount', async () => {
    const apiFn = vi.fn(async () => busy())
    const { unmount } = render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    unmount()
    await tick(30000)
    expect(apiFn).toHaveBeenCalledOnce()
  })

  it('enabled:false makes no request even after 20 s', async () => {
    const apiFn = vi.fn(async () => busy())
    render(<Probe opts={{ apiFn, toError, enabled: false }} />)
    await tick(20000)
    expect(apiFn).toHaveBeenCalledTimes(0)
    expect(last.data).toBeNull()
    expect(last.loading).toBe(true)
  })

  it('switching enabled from true to false stops the poll and aborts in-flight', async () => {
    const signals: AbortSignal[] = []
    const apiFn = vi.fn(async (_since: number | null, signal?: AbortSignal) => {
      if (signal) signals.push(signal)
      return busy()
    })
    const { rerender } = render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    const countBefore = apiFn.mock.calls.length
    expect(countBefore).toBeGreaterThanOrEqual(1)
    rerender(<Probe opts={{ apiFn, toError, enabled: false }} />)
    await tick(20000)
    expect(apiFn.mock.calls.length).toBe(countBefore)
    expect(signals.some((s) => s.aborted)).toBe(true)
  })
})
