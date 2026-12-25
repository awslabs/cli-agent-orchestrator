const CONTROL_STRING = /\x1b(?:\]|_|\^|X)[^\x07\x1b]*(?:\x07|\x1b\\)/y
const CSI = /\x1b\[([\x30-\x3f]*)(?:[\x20-\x2f]*)([\x40-\x7e])/y
const ESC = /\x1b(?:[()][A-Za-z0-9]|[=>78DEHMc])/y

/** Approximate cursor redraws and strip terminal protocol bytes for plain-text reading. */
export function cleanTerminalText(text: string): string {
  const lines: string[] = []
  let line = ''
  let column = 0
  const nextLine = () => { lines.push(line); line = ''; column = 0 }
  for (let index = 0; index < text.length;) {
    const character = text[index]
    if (character === '\x1b') {
      if (text[index + 1] === 'P') {
        let end = index + 2
        while (end < text.length && end - index < 4096) {
          if (text[end] === '\x1b' && text[end + 1] === '\\') { end += 2; break }
          end++
        }
        index = end
        continue
      }
      CONTROL_STRING.lastIndex = index
      CSI.lastIndex = index
      ESC.lastIndex = index
      const stringMatch = CONTROL_STRING.exec(text)
      if (stringMatch) { index = CONTROL_STRING.lastIndex; continue }
      if (/^\x1b[\]P_^X]/.test(text.slice(index, index + 2))) {
        const nextEscape = text.indexOf('\x1b', index + 2)
        index = nextEscape < 0 ? Math.min(text.length, index + 4096) : Math.min(nextEscape, index + 4096)
        continue
      }
      const csiMatch = CSI.exec(text)
      if (csiMatch) {
        index = CSI.lastIndex
        const amount = Number(csiMatch[1].split(';')[0]) || 1
        switch (csiMatch[2]) {
          case 'K':
            if (csiMatch[1] === '2') { line = ''; column = 0 }
            else if (csiMatch[1] === '1') { line = ' '.repeat(Math.min(column + 1, line.length)) + line.slice(column + 1) }
            else line = line.slice(0, column)
            break
          case 'H': case 'f': case 'A': case 'B': case 'E': case 'F':
            if (line) nextLine()
            else column = 0
            break
          case 'C': column = Math.min(column + amount, 4096); break
          case 'D': column = Math.max(0, column - amount); break
          case 'G': column = Math.min(amount - 1, 4096); break
        }
        continue
      }
      const escapeMatch = ESC.exec(text)
      index = escapeMatch ? ESC.lastIndex : index + Math.min(2, text.length - index)
      continue
    }
    index++
    if (character === '\r') {
      let end = index
      while (text[end] === '\r') end++
      if (text[end] === '\n') { index = end; continue }
      column = 0; index = end; continue
    }
    if (character === '\n') { nextLine(); continue }
    if (character === '\b') { column = Math.max(0, column - 1); continue }
    if (character === '\t') { column = Math.min(Math.ceil((column + 1) / 8) * 8, 4096); continue }
    if (character < ' ' || character === '\x7f') continue
    line = line.padEnd(Math.min(column, line.length + 256), ' ')
    line = line.slice(0, column) + character + line.slice(column + 1)
    column++
  }
  return [...lines, line].join('\n')
}
