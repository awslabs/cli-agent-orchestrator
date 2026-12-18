import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { usePoller } from '../hooks/usePoller'

let visibility: DocumentVisibilityState = 'visible'

function setVisibility(next: DocumentVisibilityState) {
  visibility = next
  document.dispatchEvent(new Event('visibilitychange'))
}

// Lets the poller's awaited callback settle under fake timers.
async function flush() {
  await act(async () => { await Promise.resolve(); await Promise.resolve() })
}

async function advance(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-30T09:00:00Z'))
  visibility = 'visible'
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })
})

afterEach(() => {
  vi.useRealTimers()
  // @ts-expect-error drop the override, back to jsdom's own getter
  delete document.visibilityState
})

describe('usePoller', () => {
  it('runs at once, then once per interval while the page is visible', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 1000))
    await flush()
    expect(fn).toHaveBeenCalledTimes(1)
    await advance(3000)
    expect(fn).toHaveBeenCalledTimes(4)
  })

  it('records when it last succeeded', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    const { result } = renderHook(() => usePoller(fn, 1000))
    await flush()
    expect(result.current.lastUpdated).toBe(new Date('2026-11-30T09:00:00Z').getTime())
    expect(result.current.lastStarted).toBe(new Date('2026-11-30T09:00:00Z').getTime())
    expect(result.current.stale).toBe(false)
  })

  it('does not mistake a slow read for one started after the grace period', async () => {
    let finishRead!: () => void
    const callback = vi.fn(() => new Promise<void>(resolve => { finishRead = resolve }))
    const { result } = renderHook(() => usePoller(callback, 1000))
    await flush()
    const started = Date.now()
    await advance(6000)
    await act(async () => { finishRead(); await Promise.resolve() })
    expect(result.current.lastStarted).toBe(started)
    expect(result.current.lastUpdated).toBe(started + 6000)
  })

  it('makes no calls while the page is hidden', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 1000))
    await flush()
    fn.mockClear()
    act(() => setVisibility('hidden'))
    await advance(30_000)
    expect(fn).not.toHaveBeenCalled()
  })

  it('does not start while the page loads hidden', async () => {
    visibility = 'hidden'
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 1000))
    await advance(5000)
    expect(fn).not.toHaveBeenCalled()
  })

  it('refreshes at once when the page is visible again, then resumes the interval', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 1000))
    await flush()
    act(() => setVisibility('hidden'))
    fn.mockClear()
    act(() => setVisibility('visible'))
    await flush()
    expect(fn).toHaveBeenCalledTimes(1)
    await advance(1000)
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('refreshes at once on pageshow and online', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 60_000))
    await flush()
    fn.mockClear()
    act(() => { window.dispatchEvent(new Event('pageshow')) })
    await flush()
    act(() => { window.dispatchEvent(new Event('online')) })
    await flush()
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('backs off after failures, up to a cap, and recovers on success', async () => {
    let fail = true
    const fn = vi.fn(async () => { if (fail) throw new Error('offline') })
    const { result } = renderHook(() => usePoller(fn, 1000, { maxBackoffMs: 4000 }))
    await flush()                       // call 1 fails: next in 2 s
    expect(result.current.stale).toBe(true)
    await advance(1000)
    expect(fn).toHaveBeenCalledTimes(1)
    await advance(1000)                 // call 2 at 2 s fails: next in 4 s
    expect(fn).toHaveBeenCalledTimes(2)
    await advance(3999)
    expect(fn).toHaveBeenCalledTimes(2)
    await advance(1)                    // call 3 at 6 s fails: capped at 4 s
    expect(fn).toHaveBeenCalledTimes(3)
    fail = false
    await advance(4000)                 // call 4 succeeds: back to 1 s
    expect(fn).toHaveBeenCalledTimes(4)
    expect(result.current.stale).toBe(false)
    await advance(1000)
    expect(fn).toHaveBeenCalledTimes(5)
  })

  it('refresh() runs at once', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    const { result } = renderHook(() => usePoller(fn, 60_000))
    await flush()
    act(() => result.current.refresh())
    await flush()
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('does nothing while disabled', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    renderHook(() => usePoller(fn, 1000, { enabled: false }))
    await advance(5000)
    expect(fn).not.toHaveBeenCalled()
  })

  it('stops for good after unmount', async () => {
    const fn = vi.fn().mockResolvedValue(undefined)
    const { unmount } = renderHook(() => usePoller(fn, 1000))
    await flush()
    unmount()
    fn.mockClear()
    await advance(5000)
    act(() => setVisibility('hidden'))
    act(() => setVisibility('visible'))
    await flush()
    expect(fn).not.toHaveBeenCalled()
  })

  it('always calls the latest callback', async () => {
    const first = vi.fn().mockResolvedValue(undefined)
    const second = vi.fn().mockResolvedValue(undefined)
    const { rerender } = renderHook(({ cb }) => usePoller(cb, 1000), { initialProps: { cb: first } })
    await flush()
    rerender({ cb: second })
    await advance(1000)
    expect(second).toHaveBeenCalledTimes(1)
    expect(first).toHaveBeenCalledTimes(1)
  })

  it('does not overlap a pending call when the interval changes', async () => {
    let finishFirst!: () => void
    const pending = new Promise<void>(resolve => { finishFirst = resolve })
    const first = vi.fn(() => pending)
    const next = vi.fn().mockResolvedValue(undefined)
    const { rerender } = renderHook(({ callback, interval }) => usePoller(callback, interval), {
      initialProps: { callback: first, interval: 1000 },
    })
    expect(first).toHaveBeenCalledTimes(1)
    rerender({ callback: next, interval: 500 })
    expect(next).not.toHaveBeenCalled()
    await act(async () => { finishFirst(); await pending })
    await flush()
    expect(next).toHaveBeenCalledTimes(1)
  })
})
