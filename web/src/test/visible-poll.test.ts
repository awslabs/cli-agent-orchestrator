import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { useVisiblePoll } from '../hooks/useVisiblePoll'

let visibility: DocumentVisibilityState = 'visible'

function setVisibility(next: DocumentVisibilityState) {
  visibility = next
  document.dispatchEvent(new Event('visibilitychange'))
}

beforeEach(() => {
  vi.useFakeTimers()
  visibility = 'visible'
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility })
})

afterEach(() => {
  vi.useRealTimers()
  // @ts-expect-error restore the jsdom default getter
  delete document.visibilityState
})

describe('useVisiblePoll', () => {
  it('runs at once, then on every interval while the page is visible', () => {
    const fn = vi.fn()
    renderHook(() => useVisiblePoll(fn, 1000))
    expect(fn).toHaveBeenCalledTimes(1)
    act(() => { vi.advanceTimersByTime(3000) })
    expect(fn).toHaveBeenCalledTimes(4)
  })

  it('makes no calls while the page is hidden', () => {
    const fn = vi.fn()
    renderHook(() => useVisiblePoll(fn, 1000))
    fn.mockClear()
    act(() => setVisibility('hidden'))
    act(() => { vi.advanceTimersByTime(10_000) })
    expect(fn).not.toHaveBeenCalled()
  })

  it('does not start while the page loads hidden', () => {
    visibility = 'hidden'
    const fn = vi.fn()
    renderHook(() => useVisiblePoll(fn, 1000))
    act(() => { vi.advanceTimersByTime(5000) })
    expect(fn).not.toHaveBeenCalled()
  })

  it('refreshes at once when the page becomes visible again, then resumes the interval', () => {
    const fn = vi.fn()
    renderHook(() => useVisiblePoll(fn, 1000))
    act(() => setVisibility('hidden'))
    fn.mockClear()
    act(() => setVisibility('visible'))
    expect(fn).toHaveBeenCalledTimes(1)
    act(() => { vi.advanceTimersByTime(1000) })
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('refreshes at once on pageshow and online while visible', () => {
    const fn = vi.fn()
    renderHook(() => useVisiblePoll(fn, 60_000))
    fn.mockClear()
    act(() => { window.dispatchEvent(new Event('pageshow')) })
    act(() => { window.dispatchEvent(new Event('online')) })
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('stops for good after unmount', () => {
    const fn = vi.fn()
    const { unmount } = renderHook(() => useVisiblePoll(fn, 1000))
    unmount()
    fn.mockClear()
    act(() => { vi.advanceTimersByTime(5000) })
    act(() => setVisibility('hidden'))
    act(() => setVisibility('visible'))
    expect(fn).not.toHaveBeenCalled()
  })

  it('always calls the latest callback', () => {
    const first = vi.fn()
    const second = vi.fn()
    const { rerender } = renderHook(({ cb }) => useVisiblePoll(cb, 1000), { initialProps: { cb: first } })
    rerender({ cb: second })
    act(() => { vi.advanceTimersByTime(1000) })
    expect(second).toHaveBeenCalledTimes(1)
    expect(first).toHaveBeenCalledTimes(1)
  })
})
