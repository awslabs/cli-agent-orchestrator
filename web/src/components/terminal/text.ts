// Terminal scrollback as plain text, for reading output without the xterm.

const CSI = /\x1b\[[0-9;?]*[ -/]*[@-~]/g // colours, cursor moves, modes
const OSC = /\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g // window titles, hyperlinks
const ESC = /\x1b[()][A-Za-z0-9]|\x1b[=>78DEHMc]/g // charset picks and one-byte escapes
const CONTROL = /[\x00-\x08\x0b-\x1f\x7f]/g // other C0 controls except tab and newline

/** Strips escape sequences and control characters, and normalises line ends. */
export function cleanTerminalText(text: string): string {
  return text
    .replace(OSC, '')
    .replace(CSI, '')
    .replace(ESC, '')
    .replace(/\r\n/g, '\n')
    .replace(CONTROL, '')
}
