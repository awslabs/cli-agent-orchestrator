// createXtermSession against fake xterm/fit/WebSocket: it must never send a size
// while detached, hidden or parked (tmux sizes the agent's window from it), and
// it must report a closed socket so the pool can reconnect.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const fit = vi.fn()
const focused = vi.fn()
const tracking = vi.hoisted(() => ({ mouseTrackingMode: 'vt200' }))
vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    rows = 24
    cols = 80
    options: Record<string, unknown> = {}
    modes = tracking
    onDataCallback: ((data: string) => void) | undefined
    loadAddon() {}
    element: HTMLElement | undefined
    open(host: HTMLElement) {
      this.element = document.createElement('div')
      const screen = document.createElement('div')
      screen.className = 'xterm-screen'
      screen.addEventListener('wheel', event => {
        if (this.modes.mouseTrackingMode === 'none') this.onDataCallback?.(event.deltaY > 0 ? '\u001b[B' : '\u001b[A')
      })
      this.element.appendChild(screen)
      host.appendChild(this.element)
    }
    write() {}
    focus() { focused() }
    dispose() {}
    onSelectionChange() {}
    onData(callback: (data: string) => void) { this.onDataCallback = callback }
    attachCustomKeyEventHandler() {}
    getSelection() { return '' }
  },
}))
vi.mock('@xterm/addon-fit', () => ({ FitAddon: class { fit = fit } }))
vi.mock('@xterm/xterm/css/xterm.css', () => ({}))

class FakeSocket {
  static OPEN = 1
  static last: FakeSocket
  readyState = 1
  binaryType = ''
  sent: string[] = []
  onopen: (() => void) | null = null
  onclose: (() => void) | null = null
  onmessage: ((e: unknown) => void) | null = null
  constructor(public url: string) { FakeSocket.last = this }
  send(data: string) { this.sent.push(data) }
  close() {}
}

import { createXtermSession, PARKED_ATTR } from '../components/terminal/xtermSession'

function sized(el: HTMLElement, w: number, h: number) {
  Object.defineProperty(el, 'clientWidth', { configurable: true, get: () => w })
  Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => h })
}

beforeEach(() => {
  fit.mockReset()
  focused.mockReset()
  tracking.mouseTrackingMode = 'vt200'
  vi.stubGlobal('WebSocket', FakeSocket)
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
})
afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

const resizes = () => FakeSocket.last.sent.filter(m => JSON.parse(m).type === 'resize')

function touch(element: HTMLElement, type: string, y: number, fingers = 1) {
  const event = new Event(type, { bubbles: true, cancelable: true })
  Object.defineProperty(event, 'touches', {
    value: Array.from({ length: fingers }, (_, identifier) => ({ identifier, clientX: 100, clientY: y })),
  })
  element.dispatchEvent(event)
  return event
}

describe('createXtermSession', () => {
  it('fits and sends its size once it is shown in a sized container', () => {
    const s = createXtermSession('t1')
    document.body.appendChild(s.element)
    sized(s.element, 800, 400)

    s.fit()

    expect(fit).toHaveBeenCalledTimes(1)
    expect(resizes()).toHaveLength(1)
    s.dispose()
  })

  it('never fits while detached or 0x0', () => {
    const s = createXtermSession('t1')
    s.fit() // detached
    document.body.appendChild(s.element)
    sized(s.element, 0, 0)
    s.fit() // hidden

    expect(fit).not.toHaveBeenCalled()
    expect(resizes()).toHaveLength(0)
    s.dispose()
  })

  it('never fits while parked, even at a real size', () => {
    const holder = document.createElement('div')
    holder.setAttribute(PARKED_ATTR, '')
    document.body.appendChild(holder)
    const s = createXtermSession('t1')
    holder.appendChild(s.element)
    sized(s.element, 800, 400)

    s.fit()
    FakeSocket.last.onopen?.()

    expect(fit).not.toHaveBeenCalled()
    expect(resizes()).toHaveLength(0)
    s.dispose()
  })

  it('waits until its size has settled before it resizes the agent, once', () => {
    vi.useFakeTimers()
    let resized!: () => void
    vi.stubGlobal('ResizeObserver', class { constructor(callback: () => void) { resized = callback } observe() {} disconnect() {} })
    const s = createXtermSession('t1', undefined, 250)
    document.body.appendChild(s.element)
    sized(s.element, 390, 700)
    // The keyboard slides in, and its suggestion row follows a moment later.
    for (const pause of [16, 16, 16, 120, 16, 200]) { resized(); vi.advanceTimersByTime(pause) }
    expect(resizes()).toHaveLength(0)
    vi.advanceTimersByTime(250)
    expect(resizes()).toHaveLength(1)
    s.dispose()
    vi.useRealTimers()
  })

  it('reports a closed socket', () => {
    const s = createXtermSession('t1')
    expect(s.closed).toBe(false)

    FakeSocket.last.onclose?.()

    expect(s.closed).toBe(true)
    s.dispose()
  })

  it('turns both swipe directions into one wheel event per terminal row', () => {
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const screen = s.element.querySelector<HTMLElement>('.xterm-screen')!
    const wheels: WheelEvent[] = []
    screen.addEventListener('wheel', event => wheels.push(event))

    touch(screen, 'touchstart', 100)
    expect(touch(screen, 'touchmove', 98).defaultPrevented).toBe(false)
    const up = touch(screen, 'touchmove', 52)
    expect(up.defaultPrevented).toBe(true)
    expect(wheels.map(event => event.deltaY)).toEqual([1, 1, 1])
    expect(wheels.every(event => event.deltaMode === WheelEvent.DOM_DELTA_LINE)).toBe(true)
    expect(wheels.every(event => event.clientX === 100 && event.clientY === 52)).toBe(true)

    touch(screen, 'touchend', 52, 0)
    touch(screen, 'touchstart', 50)
    touch(screen, 'touchmove', 82)
    expect(wheels.map(event => event.deltaY)).toEqual([1, 1, 1, -1, -1])
    expect(FakeSocket.last.sent.filter(message => JSON.parse(message).type === 'input')).toEqual([])
    s.dispose()
  })

  it('never sends a swipe as keyboard input when mouse tracking is off', () => {
    tracking.mouseTrackingMode = 'none'
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const screen = s.element.querySelector<HTMLElement>('.xterm-screen')!
    const wheels = vi.fn()
    screen.addEventListener('wheel', wheels)

    touch(screen, 'touchstart', 100)
    touch(screen, 'touchmove', 52)
    expect(FakeSocket.last.sent.filter(message => JSON.parse(message).type === 'input')).toEqual([])
    expect(wheels).not.toHaveBeenCalled()
    s.dispose()
  })

  it('carries sub-row movement across a swipe without duplicating wheel steps', () => {
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const screen = s.element.querySelector<HTMLElement>('.xterm-screen')!
    const wheels: WheelEvent[] = []
    screen.addEventListener('wheel', event => wheels.push(event))

    touch(screen, 'touchstart', 100)
    for (const [y, count] of [[90, 0], [80, 1], [70, 1], [60, 2], [50, 3], [40, 3]]) {
      touch(screen, 'touchmove', y)
      expect(wheels.map(event => event.deltaY)).toEqual(Array(count).fill(1))
    }
    touch(screen, 'touchend', 40, 0)
    s.dispose()
  })

  it('drops swipe distance and pending tap after touchcancel', () => {
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const screen = s.element.querySelector<HTMLElement>('.xterm-screen')!
    const wheels = vi.fn()
    screen.addEventListener('wheel', wheels)

    touch(screen, 'touchstart', 100)
    touch(screen, 'touchmove', 75)
    expect(wheels).toHaveBeenCalledTimes(1)
    touch(screen, 'touchcancel', 75, 0)
    expect(touch(screen, 'touchmove', 59).defaultPrevented).toBe(false)
    touch(screen, 'touchend', 59, 0)
    expect(wheels).toHaveBeenCalledTimes(1)
    expect(focused).not.toHaveBeenCalled()

    touch(screen, 'touchstart', 100)
    expect(touch(screen, 'touchmove', 95).defaultPrevented).toBe(false)
    touch(screen, 'touchend', 95, 0)
    expect(focused).toHaveBeenCalledTimes(1)
    expect(wheels).toHaveBeenCalledTimes(1)
    s.dispose()
  })

  it('leaves a tap to focus without generating wheel input', () => {
    const s = createXtermSession('t1')
    const wheels = vi.fn()
    s.element.addEventListener('wheel', wheels)
    touch(s.element, 'touchstart', 60)
    touch(s.element, 'touchend', 60, 0)
    expect(focused).toHaveBeenCalledTimes(1)
    expect(wheels).not.toHaveBeenCalled()
    s.dispose()
  })

  it('keeps a jittery tap eligible to focus and click', () => {
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const screen = s.element.querySelector<HTMLElement>('.xterm-screen')!
    const wheels = vi.fn()
    const clicks = vi.fn()
    screen.addEventListener('wheel', wheels)
    screen.addEventListener('click', clicks)

    touch(screen, 'touchstart', 100)
    for (const y of [97, 94, 92]) {
      expect(touch(screen, 'touchmove', y).defaultPrevented).toBe(false)
    }
    touch(screen, 'touchend', 92, 0)
    screen.click()
    expect(focused).toHaveBeenCalledTimes(1)
    expect(clicks).toHaveBeenCalledTimes(1)
    expect(wheels).not.toHaveBeenCalled()
    s.dispose()
  })

  it('does not alter a desktop wheel event', () => {
    const s = createXtermSession('t1')
    const wheel = new WheelEvent('wheel', { deltaY: 90, bubbles: true, cancelable: true })
    const received = vi.fn()
    s.element.addEventListener('wheel', received)
    s.element.querySelector('.xterm-screen')!.dispatchEvent(wheel)
    expect(received).toHaveBeenCalledExactlyOnceWith(wheel)
    expect(wheel.defaultPrevented).toBe(false)
    s.dispose()
  })

  it('ignores a two-finger gesture, including its remaining finger', () => {
    const s = createXtermSession('t1')
    sized(s.element, 800, 384)
    const wheels = vi.fn()
    s.element.addEventListener('wheel', wheels)
    touch(s.element, 'touchstart', 100, 2)
    touch(s.element, 'touchmove', 30, 2)
    touch(s.element, 'touchmove', 10)
    expect(wheels).not.toHaveBeenCalled()
    s.dispose()
  })

  it('removes touch listeners when disposed from the Workspace pool', () => {
    const s = createXtermSession('t1')
    const remove = vi.spyOn(s.element, 'removeEventListener')
    s.dispose()
    expect(remove.mock.calls.map(([type]) => type)).toEqual(expect.arrayContaining([
      'touchstart', 'touchmove', 'touchend', 'touchcancel',
    ]))
  })
})

describe('the end of the connection', () => {
  it('is reported when it was lost, not when the session was disposed', () => {
    const onLost = vi.fn()
    const lost = createXtermSession('t1', undefined, 50, onLost)
    FakeSocket.last.onclose!()
    expect(onLost).toHaveBeenCalledOnce()
    expect(lost.closed).toBe(true)
    createXtermSession('t1', undefined, 50, onLost).dispose()
    FakeSocket.last.onclose?.()
    expect(onLost).toHaveBeenCalledOnce()
  })

  it('waits for a last size only when asked to', () => {
    vi.useFakeTimers()
    const close = vi.spyOn(FakeSocket.prototype, 'close')
    createXtermSession('t1').dispose()
    expect(close).toHaveBeenCalledOnce()
    createXtermSession('t1').dispose(500)
    vi.advanceTimersByTime(499)
    expect(close).toHaveBeenCalledOnce()
    vi.advanceTimersByTime(1)
    expect(close).toHaveBeenCalledTimes(2)
    vi.useRealTimers()
    close.mockRestore()
  })
})
