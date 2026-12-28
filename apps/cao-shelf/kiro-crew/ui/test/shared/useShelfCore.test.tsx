import { act, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useShelfCore, pollMs, POLL_MS, type PollTimer, type UseShelfOpts } from 'shelf-core-ui/hooks/useShelf'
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
    expect(last.data).toBeNull()
    expect(last.loading).toBe(true)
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

  it('switching enabled from true to false stops the poll and drops the in-flight response', async () => {
    type Snap = ReturnType<typeof busy>
    const pending: Array<(r: Snap) => void> = []
    const signals: AbortSignal[] = []
    const apiFn = vi.fn((_since: number | null, signal?: AbortSignal) => {
      if (signal) signals.push(signal)
      return new Promise<Snap>((resolve) => void pending.push(resolve))
    })
    const { rerender } = render(<Probe opts={{ apiFn, toError, enabled: true }} />)
    await tick(10)
    expect(apiFn).toHaveBeenCalledOnce()
    expect(pending).toHaveLength(1)
    rerender(<Probe opts={{ apiFn, toError, enabled: false }} />)
    await act(async () => pending[0](busy()))
    await tick(0)
    expect(last.data).toBeNull()
    expect(signals.some((s) => s.aborted)).toBe(true)
    await tick(20000)
    expect(apiFn).toHaveBeenCalledOnce()
  })

  describe('with a host timer', () => {
    // a host timer that records each wait and runs only when the test fires it
    function hostTimer() {
      const waits: Array<{ fn: () => void; ms: number; cancelled: boolean }> = []
      const timer: PollTimer = {
        set(fn, ms) {
          const w = { fn, ms, cancelled: false }
          waits.push(w)
          return () => {
            w.cancelled = true
          }
        },
      }
      const fire = async () => {
        const w = waits.filter((x) => !x.cancelled).at(-1)
        await act(async () => {
          w?.fn()
          await vi.advanceTimersByTimeAsync(0)
        })
      }
      return { timer, waits, fire }
    }

    it('schedules every read through the host timer, not setTimeout', async () => {
      const apiFn = vi.fn(async () => busy())
      const h = hostTimer()
      render(<Probe opts={{ apiFn, toError, enabled: true, timer: h.timer }} />)
      await tick(10)
      expect(apiFn).toHaveBeenCalledOnce()
      expect(h.waits.map((w) => w.ms)).toEqual([POLL_MS])
      // the browser timers never start a read
      await tick(60000)
      expect(apiFn).toHaveBeenCalledOnce()
      await h.fire()
      expect(apiFn).toHaveBeenCalledTimes(2)
      expect(h.waits).toHaveLength(2)
    })

    it('backs off through the host timer after an error', async () => {
      const apiFn = vi.fn(async () => {
        throw new Error('down')
      })
      const h = hostTimer()
      render(<Probe opts={{ apiFn, toError, enabled: true, timer: h.timer }} />)
      await tick(10)
      await h.fire()
      expect(h.waits.map((w) => w.ms)).toEqual([POLL_MS * 2, POLL_MS * 4])
    })

    it('cancels through the host timer on unmount, on enabled:false and on refresh', async () => {
      const apiFn = vi.fn(async () => busy())
      const h = hostTimer()
      const view = render(<Probe opts={{ apiFn, toError, enabled: true, timer: h.timer }} />)
      await tick(10)
      await act(async () => {
        last.refresh()
        await vi.advanceTimersByTimeAsync(0)
      })
      // refresh cancels the pending wait before it reads
      expect(h.waits[0].cancelled).toBe(true)
      view.rerender(<Probe opts={{ apiFn, toError, enabled: false, timer: h.timer }} />)
      expect(h.waits.every((w) => w.cancelled)).toBe(true)
      view.rerender(<Probe opts={{ apiFn, toError, enabled: true, timer: h.timer }} />)
      await tick(10)
      view.unmount()
      expect(h.waits.every((w) => w.cancelled)).toBe(true)
    })
  })
})
