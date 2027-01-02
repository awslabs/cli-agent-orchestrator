// One live xterm.js terminal bound to a CAO terminal's WebSocket.
//
// Shared by the full-screen TerminalView overlay and the Workspace panes so the
// theme, clipboard handling, input forwarding and resize protocol live in one
// place. The session owns its own DOM element: callers move that element into
// whatever container should show it. Re-parenting keeps the xterm buffer and the
// socket alive, which is what lets the Workspace switch agent tabs without
// reconnecting and losing scrollback.
import { Terminal } from '@xterm/xterm'
import { FitAddon } from '@xterm/addon-fit'
import '@xterm/xterm/css/xterm.css'
import { terminalSocketUrl } from '../../api'

const TOUCH_TAP_SLOP_PX = 10
const MAX_KNOWN_BEFORE_CURSOR = 4096
const EXTENDING_CODE_POINT = /^[\p{Mark}\u200d\ufe0e\ufe0f]$/u
const PASSTHROUGH_INPUT_TYPES = new Set([
  'insertCompositionText',
  'deleteCompositionText',
  'insertFromComposition',
  'insertFromPaste',
  'insertFromPasteAsQuotation',
  'insertFromDrop',
  'insertFromYank',
  'historyUndo',
  'historyRedo',
])

interface EditSnapshot {
  value: string
  start: number
  end: number
  data: string | null
}

function isUncertainControl(codePoint: number): boolean {
  return codePoint < 0x20 || (codePoint >= 0x80 && codePoint <= 0x9f)
}

const XTERM_NON_CURSOR_REPORT = /^(?:\x1b\[<[\d;]+[Mm]|\x1b\[M[\s\S]{3}|\x1b\[[IO]|\x1b\[[\d;?]+[Rcn])$/

function advanceKnownBeforeCursor(known: string[], data: string): void {
  // Xterm-generated mouse, focus, and DSR/DA reports do not move the agent cursor.
  if (XTERM_NON_CURSOR_REPORT.test(data)) return
  for (const ch of data) {
    const cp = ch.codePointAt(0)!
    if (cp === 0x7f) {
      known.pop()
    } else if (isUncertainControl(cp)) {
      // Clear the entire tracked tail and stop so trailing CSI/SS3/Alt bytes (e.g. "[D" in ESC[D)
      // are never recorded as printable text before the cursor.
      known.length = 0
      return
    } else {
      known.push(ch)
    }
  }
  if (known.length > MAX_KNOWN_BEFORE_CURSOR) {
    known.splice(0, known.length - MAX_KNOWN_BEFORE_CURSOR)
  }
}

function commonPrefixUnits(a: string, b: string): number {
  const aCps = Array.from(a)
  const bCps = Array.from(b)
  const limit = Math.min(aCps.length, bCps.length)
  let count = 0
  while (count < limit && aCps[count] === bCps[count]) count++
  // Keep combining marks, variation selectors and ZWJ joiners attached to their base character.
  while (
    count > 0 &&
    ((count < aCps.length && EXTENDING_CODE_POINT.test(aCps[count])) ||
      (count < bCps.length && EXTENDING_CODE_POINT.test(bCps[count])))
  ) {
    count--
  }
  let units = 0
  for (let i = 0; i < count; i++) units += aCps[i].length
  return units
}

function commonSuffixUnits(a: string, b: string): number {
  const aCps = Array.from(a)
  const bCps = Array.from(b)
  let aIdx = aCps.length
  let bIdx = bCps.length
  while (aIdx > 0 && bIdx > 0 && aCps[aIdx - 1] === bCps[bIdx - 1]) {
    aIdx--
    bIdx--
  }
  while (bIdx < bCps.length && EXTENDING_CODE_POINT.test(bCps[bIdx])) {
    aIdx++
    bIdx++
  }
  let units = 0
  for (let i = bIdx; i < bCps.length; i++) units += bCps[i].length
  return units
}

function alignBeforeExtending(beforeText: string, afterText: string, offset: number): number {
  if (offset <= 0) return 0
  const prefixCps = Array.from(beforeText.slice(0, offset))
  let units = offset
  while (prefixCps.length > 0) {
    const nextBefore = Array.from(beforeText.slice(units))[0]
    const nextAfter = Array.from(afterText.slice(units))[0]
    if (
      (nextBefore && EXTENDING_CODE_POINT.test(nextBefore)) ||
      (nextAfter && EXTENDING_CODE_POINT.test(nextAfter))
    ) {
      units -= prefixCps.pop()!.length
    } else {
      break
    }
  }
  return units
}

function computeTextareaDelta(
  known: string,
  beforeValue: string,
  afterValue: string,
  afterCursor: number,
  explicitRange: { start: number; end: number } | null,
  insertedHint: string | null,
  allowUnconfirmedDelete = false,
): string {
  if (beforeValue === afterValue) return ''

  const clampedCursor = Math.max(0, Math.min(afterValue.length, afterCursor))
  const suffix = afterValue.slice(clampedCursor)

  // Non-tail edits have text after the caret in the textarea, so we cannot know
  // what stands immediately before the terminal cursor; never delete backwards.
  if (suffix.length > 0) {
    if (beforeValue.endsWith(suffix)) {
      const beforeMid = beforeValue.slice(0, beforeValue.length - suffix.length)
      const afterMid = afterValue.slice(0, clampedCursor)
      const p = commonPrefixUnits(beforeMid, afterMid)
      return afterMid.slice(p)
    }
    return insertedHint ?? ''
  }

  let editStart: number
  if (
    explicitRange &&
    explicitRange.start >= 0 &&
    explicitRange.start < explicitRange.end &&
    explicitRange.end === beforeValue.length &&
    explicitRange.start <= afterValue.length &&
    beforeValue.slice(0, explicitRange.start) === afterValue.slice(0, explicitRange.start)
  ) {
    editStart = alignBeforeExtending(beforeValue, afterValue, explicitRange.start)
  } else {
    const lcp = commonPrefixUnits(beforeValue, afterValue)
    const hinted =
      insertedHint && afterValue.endsWith(insertedHint)
        ? Math.min(lcp, afterValue.length - insertedHint.length)
        : lcp
    editStart = alignBeforeExtending(beforeValue, afterValue, hinted)
  }

  const selectedOld = beforeValue.slice(editStart)
  const selectedNew = afterValue.slice(editStart)

  if (selectedOld.length === 0) return selectedNew

  const p = commonPrefixUnits(selectedOld, selectedNew)
  const oldRem = selectedOld.slice(p)
  const newRem = selectedNew.slice(p)

  const confirmedSuffix = commonSuffixUnits(known, selectedOld)
  const trailingWordLen = selectedOld.length - (selectedOld.lastIndexOf(' ') + 1) || selectedOld.length
  const minConfirmedUnits = oldRem.length > 0 ? oldRem.length : trailingWordLen

  if (confirmedSuffix >= minConfirmedUnits) {
    return '\x7f'.repeat(Array.from(oldRem).length) + newRem
  }

  // Pure backward deletion (e.g. soft-keyboard Backspace after blur or cursor keys)
  // always maps to DEL per deleted code point, matching xterm and hardware Backspace.
  if (allowUnconfirmedDelete && oldRem.length > 0 && newRem.length === 0) {
    return '\x7f'.repeat(Array.from(oldRem).length)
  }

  // Not sure what stands immediately before the agent's cursor: delete nothing.
  return selectedNew
}

function readInsertedHint(event: Event): string | null {
  const ie = event as InputEvent
  if (typeof ie.data === 'string' && ie.data.length > 0) return ie.data
  const transferred = ie.dataTransfer?.getData('text/plain')
  return typeof transferred === 'string' && transferred.length > 0 ? transferred : null
}

export interface XtermSession {
  readonly terminalId: string
  /** Host element; append it to a sized container to display the terminal. */
  readonly element: HTMLDivElement
  /** Refit to the current container size and tell the server the new size. */
  fit: () => void
  focus: () => void
  /** True once the socket has closed; the session can no longer reach the agent. */
  readonly closed: boolean
  /** Change the font size; refits so rows/cols follow (and tmux with them). */
  setFontSize: (px: number) => void
  dispose: () => void
}

export const DEFAULT_FONT_SIZE = 14

/** Marks the Workspace pool's off-screen holder; sessions inside it never fit. */
export const PARKED_ATTR = 'data-cao-parked'

export const XTERM_THEME = {
  background: '#0d1117',
  foreground: '#c9d1d9',
  cursor: '#58a6ff',
  selectionBackground: '#264f78',
  black: '#0d1117',
  red: '#ff7b72',
  green: '#3fb950',
  yellow: '#d29922',
  blue: '#58a6ff',
  magenta: '#bc8cff',
  cyan: '#39d353',
  white: '#c9d1d9',
}

export function createXtermSession(terminalId: string, fontSize = DEFAULT_FONT_SIZE): XtermSession {
  const element = document.createElement('div')
  element.style.position = 'absolute'
  element.style.inset = '0'

  const term = new Terminal({
    cursorBlink: true,
    fontSize,
    fontFamily: 'JetBrains Mono, Menlo, Monaco, Consolas, monospace',
    scrollback: 10000,
    theme: XTERM_THEME,
  })
  const fitAddon = new FitAddon()
  term.loadAddon(fitAddon)
  term.open(element)

  let touchY: number | null = null
  let touchStartY: number | null = null
  let touchPixels = 0
  let touchMoved = false
  const onTouchStart = (event: TouchEvent) => {
    touchY = event.touches.length === 1 ? event.touches[0].clientY : null
    touchStartY = touchY
    touchPixels = 0
    touchMoved = false
  }
  const onTouchMove = (event: TouchEvent) => {
    if (event.touches.length !== 1 || touchY === null) {
      touchY = null
      touchStartY = null
      return
    }
    const nextY = event.touches[0].clientY
    const movement = touchY - nextY
    touchY = nextY
    if (!touchMoved && Math.abs(touchStartY! - nextY) <= TOUCH_TAP_SLOP_PX) return
    if (movement === 0) return
    const scrollPixels = touchMoved ? movement : touchStartY! - nextY
    touchMoved = true
    event.preventDefault()
    if (term.modes.mouseTrackingMode === 'none') return
    touchPixels += scrollPixels
    const lineHeight = element.clientHeight / term.rows || term.options.fontSize! * (term.options.lineHeight ?? 1)
    const steps = Math.trunc(touchPixels / lineHeight)
    touchPixels -= steps * lineHeight
    const screen = term.element?.querySelector('.xterm-screen') ?? term.element
    for (let step = 0; step < Math.abs(steps); step++) {
      screen?.dispatchEvent(new WheelEvent('wheel', {
        bubbles: true,
        cancelable: true,
        deltaMode: WheelEvent.DOM_DELTA_LINE,
        deltaY: Math.sign(steps),
        clientX: event.touches[0].clientX,
        clientY: nextY,
      }))
    }
  }
  const onTouchEnd = (event: TouchEvent) => {
    if (event.touches.length === 0 && touchY !== null && !touchMoved) term.focus()
    touchY = null
    touchStartY = null
    touchPixels = 0
  }
  const onTouchCancel = () => {
    touchY = null
    touchStartY = null
    touchPixels = 0
    touchMoved = false
  }
  element.addEventListener('touchstart', onTouchStart)
  element.addEventListener('touchmove', onTouchMove, { passive: false })
  element.addEventListener('touchend', onTouchEnd)
  element.addEventListener('touchcancel', onTouchCancel)

  const ws = new WebSocket(terminalSocketUrl(terminalId))
  ws.binaryType = 'arraybuffer'

  const sendSize = () => {
    if (ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'resize', rows: term.rows, cols: term.cols }))
    }
  }

  // Every fit is sent to tmux as this client's size, and tmux sizes the agent's
  // window from its clients. So never fit while detached, hidden (0x0), or
  // parked off screen by the Workspace pool (PARKED_ATTR on an ancestor):
  // any of those would shrink the agent's real window to a sliver.
  const fit = () => {
    if (!element.isConnected || element.clientWidth === 0 || element.clientHeight === 0) return
    if (element.closest(`[${PARKED_ATTR}]`)) return
    fitAddon.fit()
    sendSize()
  }

  ws.onopen = () => fit()
  ws.onmessage = (e) => {
    if (e.data instanceof ArrayBuffer) term.write(new Uint8Array(e.data))
  }
  let closed = false
  ws.onclose = () => {
    closed = true
    term.write('\r\n\x1b[33m[Connection closed]\x1b[0m\r\n')
  }

  // Copy selection to clipboard on mouse-up
  term.onSelectionChange(() => {
    const selection = term.getSelection()
    if (selection) navigator.clipboard.writeText(selection).catch(() => {})
  })

  // Ctrl+Shift+C to copy selection
  term.attachCustomKeyEventHandler((e) => {
    if (e.ctrlKey && e.shiftKey && e.key === 'C') {
      const selection = term.getSelection()
      if (selection) navigator.clipboard.writeText(selection).catch(() => {})
      return false
    }
    return true
  })

  // Track the exact plain-text tail confirmed to stand immediately before the
  // agent's cursor so mobile dictation and keyboard replacements delete only
  // characters known to sit before the cursor (#2283).
  const knownBeforeCursor: string[] = []
  let lastTextareaValue = term.textarea?.value ?? ''
  let beforeEdit: EditSnapshot | null = null
  let composing = false
  let replacingComposition: EditSnapshot | null = null
  let inHardwareKey = false
  let keyPressJustEmitted: string | null = null
  let pending229Timer: ReturnType<typeof setTimeout> | undefined
  let compositionEndTimer: ReturnType<typeof setTimeout> | undefined

  const isHelperTextarea = (target: EventTarget | null): target is HTMLTextAreaElement =>
    target instanceof HTMLTextAreaElement && (!term.textarea || target === term.textarea)

  const sendInput = (data: string) => {
    if (!data) return
    if (ws.readyState === WebSocket.OPEN) {
      advanceKnownBeforeCursor(knownBeforeCursor, data)
      ws.send(JSON.stringify({ type: 'input', data }))
    }
  }

  // onData handles xterm's own keyboard, CJK composition and paste paths
  term.onData((data) => {
    if (inHardwareKey) keyPressJustEmitted = data
    if (term.textarea) lastTextareaValue = term.textarea.value
    sendInput(data)
  })

  const onKeyDownCapture = (event: KeyboardEvent) => {
    if (!isHelperTextarea(event.target) || term.options.screenReaderMode) return
    if (event.keyCode === 229) {
      if (replacingComposition) {
        event.stopPropagation()
        return
      }
      if (composing) return
      // Intercept non-composing 229 before xterm's _handleAnyTextareaChanges
      // schedules its whole-textarea replace() timer (#6078).
      event.stopPropagation()
      const textarea = event.target
      const snapValue = textarea.value
      lastTextareaValue = snapValue
      clearTimeout(pending229Timer)
      pending229Timer = setTimeout(() => {
        pending229Timer = undefined
        if (composing || replacingComposition) return
        const nextValue = textarea.value
        if (nextValue === snapValue) return
        const delta = computeTextareaDelta(
          knownBeforeCursor.join(''),
          snapValue,
          nextValue,
          textarea.selectionEnd ?? nextValue.length,
          null,
          null,
          true,
        )
        lastTextareaValue = nextValue
        if (delta) {
          if (term.options.scrollOnUserInput !== false && term.buffer?.active && term.buffer.active.baseY !== term.buffer.active.viewportY) {
            term.scrollToBottom()
          }
          sendInput(delta)
        }
      }, 0)
      return
    }
    inHardwareKey = true
    keyPressJustEmitted = null
  }

  const onKeyUpCapture = (event: KeyboardEvent) => {
    if (!isHelperTextarea(event.target)) return
    inHardwareKey = false
    keyPressJustEmitted = null
    lastTextareaValue = event.target.value
  }

  const onCompositionStartCapture = (event: CompositionEvent) => {
    if (!isHelperTextarea(event.target) || term.options.screenReaderMode) return
    clearTimeout(pending229Timer)
    pending229Timer = undefined
    clearTimeout(compositionEndTimer)
    compositionEndTimer = undefined
    const textarea = event.target
    const start = textarea.selectionStart ?? textarea.value.length
    const end = textarea.selectionEnd ?? textarea.value.length
    if (start < end) {
      replacingComposition = {
        value: textarea.value,
        start,
        end,
        data: event.data || null,
      }
      composing = false
      event.stopPropagation()
      return
    }
    replacingComposition = null
    composing = true
  }

  const onCompositionUpdateCapture = (event: CompositionEvent) => {
    if (!isHelperTextarea(event.target)) return
    if (replacingComposition) event.stopPropagation()
  }

  const onCompositionEndCapture = (event: CompositionEvent) => {
    if (!isHelperTextarea(event.target)) return
    const textarea = event.target
    if (replacingComposition) {
      const snap = replacingComposition
      replacingComposition = null
      beforeEdit = null
      event.stopPropagation()
      const nextValue = textarea.value
      const delta = computeTextareaDelta(
        knownBeforeCursor.join(''),
        snap.value,
        nextValue,
        textarea.selectionEnd ?? nextValue.length,
        { start: snap.start, end: snap.end },
        event.data || null,
      )
      lastTextareaValue = nextValue
      if (delta) {
        if (term.options.scrollOnUserInput !== false && term.buffer?.active && term.buffer.active.baseY !== term.buffer.active.viewportY) {
          term.scrollToBottom()
        }
        sendInput(delta)
      }
      return
    }
    // xterm's CompositionHelper finalizes inside setTimeout(..., 0); wait for
    // that tick before accepting standalone input events again.
    clearTimeout(compositionEndTimer)
    compositionEndTimer = setTimeout(() => {
      compositionEndTimer = undefined
      composing = false
      lastTextareaValue = textarea.value
    }, 0)
  }

  const onBeforeInputCapture = (event: Event) => {
    if (!isHelperTextarea(event.target) || term.options.screenReaderMode) return
    const ie = event as InputEvent
    if (replacingComposition) {
      event.stopPropagation()
      return
    }
    if (composing || ie.isComposing || PASSTHROUGH_INPUT_TYPES.has(ie.inputType)) return
    const textarea = event.target
    beforeEdit = {
      value: textarea.value,
      start: textarea.selectionStart ?? textarea.value.length,
      end: textarea.selectionEnd ?? textarea.value.length,
      data: readInsertedHint(event),
    }
  }

  const onInputCapture = (event: Event) => {
    if (!isHelperTextarea(event.target) || term.options.screenReaderMode) return
    const textarea = event.target
    const ie = event as InputEvent
    clearTimeout(pending229Timer)
    pending229Timer = undefined

    if (replacingComposition) {
      event.stopPropagation()
      return
    }
    if (composing || ie.isComposing || PASSTHROUGH_INPUT_TYPES.has(ie.inputType)) {
      beforeEdit = null
      lastTextareaValue = textarea.value
      return
    }
    if (
      inHardwareKey &&
      keyPressJustEmitted !== null &&
      ie.inputType === 'insertText' &&
      ie.data === keyPressJustEmitted
    ) {
      keyPressJustEmitted = null
      beforeEdit = null
      lastTextareaValue = textarea.value
      return
    }
    inHardwareKey = false
    keyPressJustEmitted = null

    const snap = beforeEdit
    beforeEdit = null
    const beforeValue = snap ? snap.value : lastTextareaValue
    const explicitRange = snap && snap.start < snap.end ? { start: snap.start, end: snap.end } : null
    const insertedHint = readInsertedHint(event) ?? snap?.data ?? null
    const nextValue = textarea.value
    const isPureBackwardDelete =
      !explicitRange &&
      (ie.inputType === 'deleteContentBackward' || ie.inputType === 'deleteWordBackward' || ie.inputType === 'deleteSoftLineBackward')
    const delta = computeTextareaDelta(
      knownBeforeCursor.join(''),
      beforeValue,
      nextValue,
      textarea.selectionEnd ?? nextValue.length,
      explicitRange,
      insertedHint,
      isPureBackwardDelete,
    )
    lastTextareaValue = nextValue
    event.stopPropagation()
    if (delta) {
      if (term.options.scrollOnUserInput !== false && term.buffer?.active && term.buffer.active.baseY !== term.buffer.active.viewportY) {
        term.scrollToBottom()
      }
      sendInput(delta)
    }
  }

  const onBlurCapture = (event: FocusEvent) => {
    if (!isHelperTextarea(event.target)) return
    clearTimeout(pending229Timer)
    pending229Timer = undefined
    clearTimeout(compositionEndTimer)
    compositionEndTimer = undefined
    knownBeforeCursor.length = 0
    lastTextareaValue = ''
    beforeEdit = null
    composing = false
    replacingComposition = null
    inHardwareKey = false
    keyPressJustEmitted = null
  }

  element.addEventListener('keydown', onKeyDownCapture, true)
  element.addEventListener('keyup', onKeyUpCapture, true)
  element.addEventListener('compositionstart', onCompositionStartCapture, true)
  element.addEventListener('compositionupdate', onCompositionUpdateCapture, true)
  element.addEventListener('compositionend', onCompositionEndCapture, true)
  element.addEventListener('beforeinput', onBeforeInputCapture, true)
  element.addEventListener('input', onInputCapture, true)
  element.addEventListener('blur', onBlurCapture, true)

  // Debounced so a drag-resize does not flood the socket
  let resizeTimer: ReturnType<typeof setTimeout> | undefined
  const resizeObserver = new ResizeObserver(() => {
    clearTimeout(resizeTimer)
    resizeTimer = setTimeout(fit, 50)
  })
  resizeObserver.observe(element)

  let disposed = false
  return {
    terminalId,
    element,
    get closed() {
      return closed
    },
    fit,
    focus: () => term.focus(),
    setFontSize: (px: number) => {
      if (term.options.fontSize === px) return
      term.options.fontSize = px
      fit()
    },
    dispose: () => {
      if (disposed) return
      disposed = true
      clearTimeout(resizeTimer)
      clearTimeout(pending229Timer)
      clearTimeout(compositionEndTimer)
      resizeObserver.disconnect()
      element.removeEventListener('touchstart', onTouchStart)
      element.removeEventListener('touchmove', onTouchMove)
      element.removeEventListener('touchend', onTouchEnd)
      element.removeEventListener('touchcancel', onTouchCancel)
      element.removeEventListener('keydown', onKeyDownCapture, true)
      element.removeEventListener('keyup', onKeyUpCapture, true)
      element.removeEventListener('compositionstart', onCompositionStartCapture, true)
      element.removeEventListener('compositionupdate', onCompositionUpdateCapture, true)
      element.removeEventListener('compositionend', onCompositionEndCapture, true)
      element.removeEventListener('beforeinput', onBeforeInputCapture, true)
      element.removeEventListener('input', onInputCapture, true)
      element.removeEventListener('blur', onBlurCapture, true)
      ws.close()
      term.dispose()
      element.remove()
    },
  }
}
