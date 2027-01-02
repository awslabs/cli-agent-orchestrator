// Live-terminal dictation and keyboard replacement against real @xterm/xterm 6.0.0 (#2283).
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const stubCanvas2d = {
  fillRect() {},
  clearRect() {},
  fillText() {},
  measureText: (text: string) => ({ width: text.length * 8 }),
  save() {},
  restore() {},
  scale() {},
  beginPath() {},
  rect() {},
  clip() {},
  createLinearGradient: () => ({ addColorStop() {} }),
  getImageData: () => ({ data: new Uint8ClampedArray(4) }),
  putImageData() {},
} as unknown as CanvasRenderingContext2D

// Stub before @xterm/xterm probes canvas support on import in jsdom.
HTMLCanvasElement.prototype.getContext = vi.fn(() => stubCanvas2d) as unknown as typeof HTMLCanvasElement.prototype.getContext

import { createXtermSession } from '../components/terminal/xtermSession'

class FakeSocket {
  static OPEN = 1
  static last: FakeSocket
  readyState = 1
  binaryType = ''
  sent: string[] = []
  onopen: (() => void) | null = null
  onclose: (() => void) | null = null
  onmessage: ((e: unknown) => void) | null = null
  constructor(public url: string) {
    FakeSocket.last = this
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {}
}

/** Apply chunks sent over the terminal WebSocket to a simulated agent input line. */
function applyToLine(chunks: string[]): { line: string; deletesPastStart: number; raw: string } {
  const chars: string[] = []
  let deletesPastStart = 0
  for (const chunk of chunks) {
    for (const ch of chunk) {
      if (ch === '\x7f') {
        if (chars.length > 0) chars.pop()
        else deletesPastStart++
      } else if (ch === '\r' || ch === '\n' || ch === '\x15' || ch === '\x03') {
        chars.length = 0
      } else if (ch >= ' ') {
        chars.push(ch)
      }
    }
  }
  return { line: chars.join(''), deletesPastStart, raw: chunks.join('') }
}

function sentInputs(): string[] {
  return FakeSocket.last.sent
    .map(msg => JSON.parse(msg) as { type: string; data?: string })
    .filter(msg => msg.type === 'input')
    .map(msg => msg.data ?? '')
}

function dispatchInputEvent(
  textarea: HTMLTextAreaElement,
  type: 'beforeinput' | 'input',
  init: {
    inputType: string
    data?: string | null
    dataTransferText?: string
    isComposing?: boolean
    composed?: boolean
  },
) {
  const event = new Event(type, { bubbles: true, cancelable: type === 'beforeinput', composed: init.composed ?? true })
  Object.defineProperty(event, 'inputType', { value: init.inputType })
  Object.defineProperty(event, 'data', { value: init.data ?? null })
  Object.defineProperty(event, 'isComposing', { value: init.isComposing ?? false })
  if (init.dataTransferText !== undefined) {
    Object.defineProperty(event, 'dataTransfer', {
      value: { getData: (mime: string) => (mime === 'text/plain' ? init.dataTransferText : '') },
    })
  }
  textarea.dispatchEvent(event)
  return event
}

function dictateReplace(textarea: HTMLTextAreaElement, start: number, end: number, nextText: string, inputType = 'insertText') {
  textarea.setSelectionRange(start, end)
  const before = dispatchInputEvent(textarea, 'beforeinput', { inputType, data: nextText })
  if (!before.defaultPrevented) {
    const prev = textarea.value
    textarea.value = prev.slice(0, start) + nextText + prev.slice(end)
    const caret = start + nextText.length
    textarea.setSelectionRange(caret, caret)
    dispatchInputEvent(textarea, 'input', { inputType, data: nextText })
  }
}

beforeEach(() => {
  vi.stubGlobal('WebSocket', FakeSocket)
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.stubGlobal('matchMedia', () => ({
    matches: false,
    media: '',
    onchange: null,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent: () => false,
  }))
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('live terminal phone dictation and replacement (#2283)', () => {
  it('delivers progressive phone dictation tail replacements once on the agent line', () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    for (const guess of ['coo', 'cool', 'cool, but', 'cool, but can you']) {
      dictateReplace(textarea, 0, textarea.value.length, guess)
    }

    const result = applyToLine(sentInputs())
    expect(result.line).toBe('cool, but can you')
    expect(result.deletesPastStart).toBe(0)
    session.dispose()
  })

  it('deletes replaced characters when dictation or keyboard autocorrect revises a word (including shorter and dataTransfer replacements)', () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    dictateReplace(textarea, 0, 0, 'cool, bat')
    // Collapsed-caret insertReplacementText via dataTransfer (WebKit / spellcheck replacement)
    dispatchInputEvent(textarea, 'beforeinput', {
      inputType: 'insertReplacementText',
      data: null,
      dataTransferText: 'but',
    })
    textarea.value = 'cool, but'
    textarea.setSelectionRange(textarea.value.length, textarea.value.length)
    dispatchInputEvent(textarea, 'input', {
      inputType: 'insertReplacementText',
      data: null,
      dataTransferText: 'but',
    })

    // Shorter dictation revision: "cool, but" -> "ok"
    dictateReplace(textarea, 0, textarea.value.length, 'ok')

    const result = applyToLine(sentInputs())
    expect(result.line).toBe('ok')
    expect(result.deletesPastStart).toBe(0)
    session.dispose()
  })

  it('handles deleteContentBackward and deleteWordBackward followed by insertText', () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    dictateReplace(textarea, 0, 0, 'coo')
    textarea.setSelectionRange(0, 3)
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'deleteContentBackward', data: null })
    textarea.value = ''
    textarea.setSelectionRange(0, 0)
    dispatchInputEvent(textarea, 'input', { inputType: 'deleteContentBackward', data: null })

    dictateReplace(textarea, 0, 0, 'cool')

    const result = applyToLine(sentInputs())
    expect(result.line).toBe('cool')
    expect(result.deletesPastStart).toBe(0)
    session.dispose()
  })

  it('handles replacement compositions (selectionStart < selectionEnd at compositionstart)', async () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    dictateReplace(textarea, 0, 0, 'hello coo')
    textarea.setSelectionRange(6, 9)
    textarea.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: 'coo' }))
    textarea.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: 'cat' }))
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertCompositionText', data: 'cat', isComposing: true })
    textarea.value = 'hello cat'
    textarea.setSelectionRange(9, 9)
    dispatchInputEvent(textarea, 'input', { inputType: 'insertCompositionText', data: 'cat', isComposing: true })
    textarea.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: 'cat' }))
    await new Promise(resolve => setTimeout(resolve, 10))

    const result = applyToLine(sentInputs())
    expect(result.line).toBe('hello cat')
    expect(result.deletesPastStart).toBe(0)
    session.dispose()
  })

  it('does not re-emit accumulated textarea text on keyCode 229 edits (#6078)', async () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    textarea.value = 'STOPTOUCHINGTHEDESIGN'
    textarea.setSelectionRange(textarea.value.length, textarea.value.length)

    const kd = new KeyboardEvent('keydown', { key: 'Process', bubbles: true, cancelable: true })
    Object.defineProperty(kd, 'keyCode', { get: () => 229 })
    textarea.dispatchEvent(kd)

    textarea.value = 'STOPTOUCHINGTHEDESIGé'
    textarea.setSelectionRange(textarea.value.length, textarea.value.length)
    await new Promise(resolve => setTimeout(resolve, 10))

    expect(sentInputs().join('')).toBe('é')
    session.dispose()
  })

  it('deletes nothing when cursor movement or blur makes the text before the cursor uncertain', () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    dictateReplace(textarea, 0, 0, 'coo')
    // Move cursor left: page is no longer sure "coo" stands immediately before the cursor.
    const left = new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true, cancelable: true })
    Object.defineProperty(left, 'keyCode', { get: () => 37 })
    textarea.dispatchEvent(left)
    textarea.dispatchEvent(new KeyboardEvent('keyup', { key: 'ArrowLeft', bubbles: true }))

    const beforeReplaceCount = sentInputs().length
    dictateReplace(textarea, 0, textarea.value.length, 'cat', 'insertReplacementText')
    const afterCursorMove = sentInputs().slice(beforeReplaceCount).join('')

    expect(afterCursorMove).not.toContain('\x7f')
    expect(afterCursorMove).toBe('cat')

    // After blur, any stale deletion also emits zero DEL bytes.
    textarea.dispatchEvent(new FocusEvent('blur'))
    textarea.value = 'stale'
    const beforeDeleteCount = sentInputs().length
    textarea.setSelectionRange(0, 5)
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'deleteContentBackward', data: null })
    textarea.value = ''
    textarea.setSelectionRange(0, 0)
    dispatchInputEvent(textarea, 'input', { inputType: 'deleteContentBackward', data: null })
    expect(sentInputs().slice(beforeDeleteCount)).toEqual([])

    session.dispose()
  })

  it('handles surrogate pairs, combining marks, lone surrogates, and mixed desktop+dictation prefixes', () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    // Desktop typing where lowercase skips textarea.value while uppercase and space remain ("H "),
    // followed by dictation selecting the whole textarea ("H coo" -> "H cool").
    for (const [key, code, upper] of [['H', 72, true], ['i', 73, false], [' ', 32, true]] as const) {
      const kd = new KeyboardEvent('keydown', { key, shiftKey: upper && key !== ' ', bubbles: true, cancelable: true })
      Object.defineProperty(kd, 'keyCode', { get: () => code })
      textarea.dispatchEvent(kd)
      if (upper) {
        const kp = new KeyboardEvent('keypress', { key, bubbles: true, cancelable: true })
        Object.defineProperty(kp, 'charCode', { get: () => key.charCodeAt(0) })
        Object.defineProperty(kp, 'which', { get: () => key.charCodeAt(0) })
        textarea.dispatchEvent(kp)
        dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertText', data: key })
        textarea.value += key
        dispatchInputEvent(textarea, 'input', { inputType: 'insertText', data: key })
      }
      textarea.dispatchEvent(new KeyboardEvent('keyup', { key, bubbles: true }))
    }

    dictateReplace(textarea, textarea.value.length, textarea.value.length, 'cafe\u0301 👍')
    dictateReplace(textarea, 0, textarea.value.length, 'H cafe\u0300 ✅')
    // Lone high surrogate followed by ASCII does not throw or tear surrounding characters
    dictateReplace(textarea, textarea.value.length, textarea.value.length, ' \ud800x')
    dictateReplace(textarea, textarea.value.length - 1, textarea.value.length, 'y')

    const result = applyToLine(sentInputs())
    expect(result.line).toBe('Hi cafe\u0300 ✅ \ud800y')
    expect(result.deletesPastStart).toBe(0)
    session.dispose()
  })

  // Pins existing behavior: desktop typing, Japanese/Chinese IME composition, pastes and cleanup stay intact.
  it('preserves desktop typing, Japanese/Chinese IME composition, pastes, and listener cleanup', async () => {
    const session = createXtermSession('alpha001')
    document.body.appendChild(session.element)
    const textarea = session.element.querySelector<HTMLTextAreaElement>('textarea.xterm-helper-textarea')!

    const kdH = new KeyboardEvent('keydown', { key: 'h', bubbles: true, cancelable: true })
    Object.defineProperty(kdH, 'keyCode', { get: () => 72 })
    textarea.dispatchEvent(kdH)
    textarea.dispatchEvent(new KeyboardEvent('keyup', { key: 'h', bubbles: true }))

    const kdI = new KeyboardEvent('keydown', { key: 'I', shiftKey: true, bubbles: true, cancelable: true })
    Object.defineProperty(kdI, 'keyCode', { get: () => 73 })
    textarea.dispatchEvent(kdI)
    const kpI = new KeyboardEvent('keypress', { key: 'I', shiftKey: true, bubbles: true, cancelable: true })
    Object.defineProperty(kpI, 'charCode', { get: () => 73 })
    Object.defineProperty(kpI, 'which', { get: () => 73 })
    textarea.dispatchEvent(kpI)
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertText', data: 'I' })
    textarea.value += 'I'
    dispatchInputEvent(textarea, 'input', { inputType: 'insertText', data: 'I' })
    textarea.dispatchEvent(new KeyboardEvent('keyup', { key: 'I', bubbles: true }))

    const startOffset = textarea.value.length
    textarea.setSelectionRange(startOffset, startOffset)
    textarea.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '' }))
    textarea.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: 'にほん' }))
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertCompositionText', data: 'にほん', isComposing: true })
    textarea.value = textarea.value.slice(0, startOffset) + 'にほん'
    dispatchInputEvent(textarea, 'input', { inputType: 'insertCompositionText', data: 'にほん', isComposing: true })
    textarea.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: '日本' }))
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertCompositionText', data: '日本', isComposing: true })
    textarea.value = textarea.value.slice(0, startOffset) + '日本'
    dispatchInputEvent(textarea, 'input', { inputType: 'insertCompositionText', data: '日本', isComposing: true })
    textarea.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '日本' }))
    await new Promise(resolve => setTimeout(resolve, 10))

    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true })
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: { getData: (type: string) => (type === 'text/plain' ? ' ok' : '') },
    })
    textarea.dispatchEvent(pasteEvent)
    dispatchInputEvent(textarea, 'beforeinput', { inputType: 'insertFromPaste', data: null })
    textarea.value = ' ok'
    dispatchInputEvent(textarea, 'input', { inputType: 'insertFromPaste', data: null })

    expect(sentInputs().join('')).toBe('hI日本 ok')

    const remove = vi.spyOn(session.element, 'removeEventListener')
    session.dispose()
    expect(remove.mock.calls.map(([type]) => type)).toEqual(
      expect.arrayContaining([
        'keydown',
        'keyup',
        'compositionstart',
        'compositionupdate',
        'compositionend',
        'beforeinput',
        'input',
        'blur',
      ]),
    )
  })
})
