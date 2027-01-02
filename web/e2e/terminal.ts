import type { Page } from '@playwright/test'

export interface FakeAgent {
  /** Every window size the page asked for, oldest first. */
  sizes: { rows: number; cols: number }[]
  /** What was typed straight into the terminal. */
  typed: string[]
}

const TRANSCRIPT = [
  '> Look at the side panel and tell me what is wrong',
  '',
  '* I read the panel and its tests.',
  '',
  '  Three issues:',
  '  1. The close button has no label.',
  '  2. The list jumps when it reloads.',
  '  3. The badge counts read messages.',
  '',
  '  Issue 2 matters most: the list loses its',
  '  place every five seconds.',
  '',
  '* Update(src/SidePanel.tsx)',
  '  12 lines added, 4 removed',
  '',
  '* All 48 tests pass. Shall I open the pull',
  '  request now?',
  '',
  '-'.repeat(40),
  '> ',
  '-'.repeat(40),
  '  ? for shortcuts',
]

/** A stand-in for the terminal's WebSocket: an agent that redraws for each size. */
export async function fakeAgent(page: Page): Promise<FakeAgent> {
  const agent: FakeAgent = { sizes: [], typed: [] }
  await page.routeWebSocket(/\/terminals\/[^/]+\/ws/, ws => {
    ws.onMessage(message => {
      const frame = JSON.parse(String(message))
      if (frame.type === 'input') { agent.typed.push(frame.data); return }
      agent.sizes.push({ rows: frame.rows, cols: frame.cols })
      const lines = [...Array(Math.max(0, frame.rows - TRANSCRIPT.length)).fill(''), ...TRANSCRIPT].slice(-frame.rows)
      ws.send(Buffer.from('\x1b[2J\x1b[H' + lines.map(line => line.slice(0, frame.cols)).join('\r\n') + '\x1b[2A\x1b[3G'))
    })
  })
  return agent
}
