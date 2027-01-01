import { expect, test, type Page } from '@playwright/test'
import { FIXED_NOW, mockApi, type ApiLog } from './fixtures'
import { fakeAgent } from './terminal'

// Read and reply on a phone (the mobile Web UI issue): open an agent from
// Home, read its latest output as plain text, reply to it or answer its prompt,
// with the bar above the soft keyboard, no polling while the page is hidden,
// and the screen and draft kept across a reload.

const TABS = ['home', 'profiles', 'agents', 'flows', 'settings', 'memory', 'workflows', 'workspace'] as const
type Tab = (typeof TABS)[number]

// Pages whose own content is still wider than a narrow phone. The tab strip no
// longer causes it; later steps of the mobile issue fix these pages. Each is an
// expected failure at viewport widths under `below`, so the suite notices when
// one starts to fit.
const KNOWN_OVERFLOW: Partial<Record<Tab, { below: number; why: string }>> = {
  profiles: { below: 390, why: 'the list/detail grid does not stack yet' },
  settings: { below: 420, why: 'the access-token row does not wrap yet' },
}

// A stand-in for window.visualViewport, so a test can shrink it the way the
// iOS soft keyboard does, and a switch for document.visibilityState.
async function installPhoneHooks(page: Page) {
  await page.addInitScript(() => {
    const vv = new EventTarget() as EventTarget & Record<string, number>
    let height = 0
    let offsetTop = 0
    for (const [name, get] of Object.entries({
      height: () => height || window.innerHeight,
      width: () => window.innerWidth,
      offsetTop: () => offsetTop,
      offsetLeft: () => 0,
      pageTop: () => window.scrollY + offsetTop,
      pageLeft: () => window.scrollX,
      scale: () => 1,
    })) Object.defineProperty(vv, name, { get })
    Object.defineProperty(window, 'visualViewport', { configurable: true, get: () => vv })
    ;(window as unknown as Record<string, unknown>).__keyboard = (keyboardHeight: number) => {
      height = keyboardHeight ? window.innerHeight - keyboardHeight : 0
      offsetTop = 0
      vv.dispatchEvent(new Event('resize'))
    }
    let hidden = false
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => (hidden ? 'hidden' : 'visible') })
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
    ;(window as unknown as Record<string, unknown>).__setHidden = (next: boolean) => {
      hidden = next
      document.dispatchEvent(new Event('visibilitychange'))
    }
  })
}

let api: ApiLog

test.beforeEach(async ({ page }) => {
  await installPhoneHooks(page)
  api = await mockApi(page)
})

async function sideways(page: Page) {
  const device = page.viewportSize()!.width
  // Chromium's phone emulation widens the layout viewport to fit content that
  // overflows, so compare against the device width, not innerWidth.
  const m = await page.evaluate(() => ({ scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth }))
  expect(m.innerWidth, 'layout viewport was widened by overflowing content').toBe(device)
  expect(m.scrollWidth).toBeLessThanOrEqual(device)
}

async function openAgentFromHome(page: Page, profile: string, id: string) {
  await page.goto('/')
  await page.getByRole('button', { name: `Open ${profile} ${id}` }).tap()
  await expect(page).toHaveURL(new RegExp(`#/agent/${id}$`))
  await expect(page.getByRole('heading', { name: profile })).toBeVisible()
}

for (const tab of TABS) {
  test(`no sideways scroll on ${tab}`, async ({ page }) => {
    const known = KNOWN_OVERFLOW[tab]
    if (known && page.viewportSize()!.width < known.below) test.fail(true, known.why)
    await page.goto(`/#/${tab}`)
    await expect(page.getByTestId('screen-title')).toHaveText(tab === 'home' ? 'Agents' : tab === 'agents' ? 'Sessions' : new RegExp(`^${tab}$`, 'i'))
    await page.waitForLoadState('networkidle')
    await sideways(page)
  })
}

test('the desktop tab strip is hidden and phone navigation stays within the viewport', async ({ page }) => {
  await page.goto('/')
  const strip = page.getByRole('tablist')
  await expect(strip).toBeHidden()
  await expect(page.getByRole('navigation', { name: 'Primary' })).toBeVisible()
  await sideways(page)
})

test('the phone bar reaches every destination with touch-sized targets', async ({ page }) => {
  await page.goto('/#/home')
  const nav = page.getByRole('navigation', { name: 'Primary' })
  for (const [name, hash, title] of [
    ['Inbox', 'inbox', 'Inbox'], ['More', 'more', 'More'], ['Agents', 'home', 'Agents'],
  ] as const) {
    const target = nav.getByRole('button', { name })
    const box = (await target.boundingBox())!
    expect(box.width).toBeGreaterThanOrEqual(44)
    expect(box.height).toBeGreaterThanOrEqual(44)
    await target.tap()
    await expect(page).toHaveURL(new RegExp(`#/` + hash + '$'))
    await expect(target).toHaveAttribute('aria-current', 'page')
    await expect(page.getByTestId('screen-title')).toHaveText(title)
  }
})

test('More opens Workspace by touch', async ({ page }) => {
  await page.goto('/#/more')
  await page.getByRole('list', { name: 'More pages' }).getByRole('button', { name: 'Workspace' }).tap()
  await expect(page).toHaveURL(/#\/workspace$/)
  await expect(page.getByTestId('screen-title')).toHaveText('Workspace')
})

for (const route of ['inbox', 'more', 'new'] as const) {
  test(`${route} survives a reload`, async ({ page }) => {
    await page.goto(`/#/${route}`)
    await page.reload()
    await expect(page).toHaveURL(new RegExp(`#/` + route + '$'))
    if (route === 'new') await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toBeVisible()
    else await expect(page.getByTestId('screen-title')).toHaveText(route === 'inbox' ? 'Inbox' : 'More')
  })
}

test('New closes with Back or Cancel without trapping browser history', async ({ page }) => {
  await page.goto('/#/inbox')
  const newAgent = page.getByRole('navigation', { name: 'Primary' }).getByRole('button', { name: 'New agent' })
  await newAgent.tap()
  await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toBeVisible()
  await page.getByRole('button', { name: 'Cancel' }).tap()
  await expect(page).toHaveURL(/#\/inbox$/)
  await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toHaveCount(0)
  await newAgent.tap()
  await page.goBack()
  await expect(page).toHaveURL(/#\/inbox$/)
  await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toHaveCount(0)
  await newAgent.tap()
  await page.evaluate(() => { window.location.hash = '#/agents' })
  await expect(page).toHaveURL(/#\/agents$/)
  await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toHaveCount(0)
})

test('the bottom bar is inert while the Sessions spawn dialog covers it', async ({ page }) => {
  await page.goto('/#/agents')
  await page.getByRole('button', { name: 'Spawn Agent' }).first().tap()
  await expect(page.getByRole('heading', { name: 'Spawn Agent' })).toBeVisible()
  const bar = page.locator('nav[aria-label="Primary"]')
  await expect(bar.locator('..')).toHaveAttribute('inert', '')
  await page.getByRole('button', { name: 'Cancel' }).tap()
  await expect(bar.locator('..')).not.toHaveAttribute('inert', '')
})

test('Add Agent inline form never traps the bottom bar, even after deselecting', async ({ page }) => {
  await page.goto('/#/agents')
  await page.getByText('cao-demo-alpha', { exact: true }).first().tap()
  await page.getByRole('button', { name: 'Add Agent' }).tap()
  const bar = page.locator('nav[aria-label="Primary"]')
  await expect(bar.locator('..')).not.toHaveAttribute('inert', '')
  await page.getByText('cao-demo-alpha', { exact: true }).first().tap()
  await expect(page.getByRole('button', { name: 'Add Agent' })).toHaveCount(0)
  await expect(bar.locator('..')).not.toHaveAttribute('inert', '')
  await bar.getByRole('button', { name: 'Inbox' }).tap()
  await expect(page).toHaveURL(/#\/inbox$/)
})

test('Inbox stops fetching while hidden and refreshes on return', async ({ page }) => {
  await page.goto('/#/inbox')
  await page.waitForLoadState('networkidle')
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(true))
  const hiddenAt = Date.now()
  await page.waitForTimeout(12_000)
  expect(api.calls.filter(call => call.at > hiddenAt)).toEqual([])
  const shownAt = Date.now()
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(false))
  await expect.poll(() => api.calls.filter(call => call.at > shownAt).map(call => call.what), { timeout: 2000 })
    .toEqual(expect.arrayContaining(['GET /sessions/cao-demo-alpha']))
})

test('reply: open an agent from Home, read its latest output, and send a message', async ({ page }) => {
  await openAgentFromHome(page, 'developer', 'alpha001')
  const log = page.getByRole('log', { name: 'Latest output' })
  await expect(log).toContainText('Done. Three issues found in the side panel.')
  await expect(page.getByText('Showing 200 of 262 recent lines since the last input')).toBeVisible()
  expect(parseFloat(await log.evaluate(el => getComputedStyle(el).fontSize))).toBeGreaterThanOrEqual(16)
  await sideways(page)

  const field = page.getByRole('textbox', { name: 'Message to the agent' })
  await field.tap()
  await field.fill('Please fix issue 2 first')
  await page.getByRole('button', { name: 'Send' }).tap()
  await expect(field).toHaveValue('')
  expect(api.writes).toContain(`POST /terminals/alpha001/input?message=${encodeURIComponent('Please fix issue 2 first')}&refuse_if_waiting=true&allow_failed_turn=true`)
})

test('answer: a waiting agent gets an answer bar with quick replies', async ({ page }) => {
  await openAgentFromHome(page, 'reviewer', 'review01')
  await expect(page.getByRole('region', { name: 'Agent reviewer' }).getByText('Awaiting Input')).toBeVisible()
  await expect(page.getByText('No quick replies for this prompt yet. If it is a menu, use the arrow keys and Enter, or Esc; otherwise open the live terminal.')).toBeVisible()
  await expect(page.getByRole('textbox', { name: 'Answer for the agent' })).toHaveCount(0)
  await expect(page.getByRole('log', { name: 'Latest output' })).toContainText('Apply the suggested fix to App.tsx?')
  const replies = page.getByRole('group', { name: 'Quick replies' })
  await expect(replies).toBeVisible()
  await expect(replies.getByRole('button', { name: 'Answer 1' })).toHaveCount(0)
  for (const button of await replies.getByRole('button').all()) {
    const b = (await button.boundingBox())!
    expect(Math.min(b.width, b.height)).toBeGreaterThanOrEqual(44)
  }
  await replies.getByRole('button', { name: 'Press Down' }).tap()
  await expect(replies).toBeVisible()
  await replies.getByRole('button', { name: 'Press Enter' }).tap()
  await expect.poll(() => api.writes).toEqual(expect.arrayContaining([
    'POST /terminals/review01/answer',
  ]))
  await expect(replies).not.toBeVisible()
  await expect(page.getByText('Answer sent; waiting for the agent.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Open live terminal' })).toHaveCount(0)
  await page.clock.setFixedTime(new Date(FIXED_NOW.getTime() + 7_000))
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect(page.getByText('Prompt still open: open the live terminal.')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Open live terminal' })).toBeVisible()
  expect(api.writes.filter(write => write === 'POST /terminals/review01/answer')).toHaveLength(2)
  await sideways(page)
})

test('the message bar and the last output line stay above the soft keyboard', async ({ page }) => {
  await openAgentFromHome(page, 'developer', 'alpha001')
  const vh = page.viewportSize()!.height
  const keyboard = Math.round(vh * 0.45)
  await page.getByRole('textbox', { name: 'Message to the agent' }).tap()
  await page.evaluate(k => (window as unknown as { __keyboard: (k: number) => void }).__keyboard(k), keyboard)
  const visibleBottom = vh - keyboard
  const send = page.getByRole('button', { name: 'Send' })
  await expect.poll(async () => (await send.boundingBox())!.y + (await send.boundingBox())!.height).toBeLessThanOrEqual(visibleBottom + 0.5)
  const bar = (await page.getByRole('textbox', { name: 'Message to the agent' }).boundingBox())!
  expect(bar.y + bar.height).toBeLessThanOrEqual(visibleBottom + 0.5)
  const log = (await page.getByRole('log', { name: 'Latest output' }).boundingBox())!
  expect(log.height).toBeGreaterThan(20)
  expect(log.y + log.height).toBeLessThanOrEqual(bar.y + 0.5)
  // The pane follows the end of the output, so the prompt's last lines stay in
  // view after the keyboard shrank the screen.
  await expect.poll(() => page.getByRole('log', { name: 'Latest output' }).evaluate(el => el.scrollHeight - el.scrollTop - el.clientHeight))
    .toBeLessThanOrEqual(2)
  await page.evaluate(() => (window as unknown as { __keyboard: (k: number) => void }).__keyboard(0))
})

test('a hidden page makes no requests, and refreshes at once when shown again', async ({ page }) => {
  await openAgentFromHome(page, 'reviewer', 'review01')
  await page.waitForLoadState('networkidle')
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(true))
  await page.waitForTimeout(500)
  const hiddenAt = Date.now()
  await page.waitForTimeout(12_000)
  expect(api.calls.filter(c => c.at > hiddenAt).map(c => c.what)).toEqual([])
  const shownAt = Date.now()
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(false))
  await expect.poll(() => api.calls.filter(c => c.at > shownAt).map(c => c.what), { timeout: 2000 })
    .toEqual(expect.arrayContaining(['GET /terminals/review01/output?mode=full']))
})

test('the agent screen and its draft survive a reload, and Back returns Home', async ({ page }) => {
  await openAgentFromHome(page, 'developer', 'alpha001')
  await page.getByRole('textbox', { name: 'Message to the agent' }).fill('half a thought')
  await page.reload()
  await expect(page.getByRole('heading', { name: 'developer' })).toBeVisible()
  await expect(page.getByRole('textbox', { name: 'Message to the agent' })).toHaveValue('half a thought')
  await page.getByRole('button', { name: 'Back' }).tap()
  await expect(page.getByRole('heading', { name: 'developer' })).toBeHidden()
  await expect(page.getByRole('navigation', { name: 'Primary' }).getByRole('button', { name: 'Agents' })).toHaveAttribute('aria-current', 'page')
  await expect(page.getByTestId('screen-title')).toHaveText('Agents')
})

test('a tab survives a reload', async ({ page }) => {
  await page.goto('/#/flows')
  await page.reload()
  await expect(page.getByTestId('screen-title')).toHaveText('Flows')
})

test('form fields are at least 16 px, so iOS does not zoom on focus', async ({ page }) => {
  const sizes: string[] = []
  const collect = async (where: string) => {
    for (const s of await page.evaluate(() => [...document.querySelectorAll('input, textarea, select')]
      .filter(el => {
        const t = (el as HTMLInputElement).type
        const r = el.getBoundingClientRect()
        return !['checkbox', 'radio', 'range', 'file', 'hidden'].includes(t) && r.width > 0 && r.height > 0
      })
      .map(el => `${(el as HTMLInputElement).placeholder || el.getAttribute('aria-label') || el.tagName}=${getComputedStyle(el).fontSize}`))) {
      sizes.push(`${where}: ${s}`)
    }
  }
  await openAgentFromHome(page, 'reviewer', 'review01')
  await collect('agent detail')
  await page.getByRole('button', { name: 'Back' }).tap()
  await page.getByText('Message agent...').first().tap()
  await collect('home quick send')
  for (const tab of ['settings', 'profiles', 'agents'] as const) {
    await page.goto(`/#/${tab}`)
    await page.waitForLoadState('networkidle')
    await collect(tab)
  }
  expect(sizes.length).toBeGreaterThanOrEqual(4)
  const small = sizes.filter(s => parseFloat(s.split('=').pop()!) < 16)
  expect(small, sizes.join('\n')).toEqual([])
})

// The live terminal with a soft keyboard. `slide` moves the keyboard in over
// about 300 ms, one step per frame, as a phone does.
const slide = (page: Page, height: number) => page.evaluate(async target => {
  const set = (window as unknown as { __keyboard: (k: number) => void }).__keyboard
  const from = window.innerHeight - window.visualViewport!.height
  for (let step = 1; step <= 18; step++) {
    await new Promise(resolve => requestAnimationFrame(resolve))
    set(Math.round(from + (target - from) * step / 18))
  }
}, height)

async function openLiveTerminal(page: Page) {
  const agent = await fakeAgent(page)
  await openAgentFromHome(page, 'developer', 'alpha001')
  await page.getByRole('button', { name: 'Live terminal' }).tap()
  await expect(page.locator('.xterm-rows')).toContainText('? for shortcuts')
  await page.waitForTimeout(400)
  const view = page.locator('div.fixed', { has: page.getByTestId('terminal-host') }).last()
  return { agent, view, field: view.getByRole('textbox', { name: 'Message to the agent' }) }
}

const lastLine = (page: Page) => page.locator('.xterm-rows > div', { hasText: '? for shortcuts' }).boundingBox()

test('live terminal: the keyboard covers neither the last lines nor the typing bar', async ({ page }) => {
  const { agent, view, field } = await openLiveTerminal(page)
  const vh = page.viewportSize()!.height
  const keyboard = Math.round(vh * 0.45)
  const before = agent.sizes.length
  await field.tap()
  await slide(page, keyboard)
  await page.waitForTimeout(500)
  const bottom = vh - keyboard + 0.5
  const bar = (await field.boundingBox())!
  const last = (await lastLine(page))!
  expect(bar.y + bar.height).toBeLessThanOrEqual(bottom)
  expect(last.y + last.height).toBeLessThanOrEqual(bar.y)
  const keys = (await view.getByRole('group', { name: 'Terminal keys' }).boundingBox())!
  expect(keys.y + keys.height).toBeLessThanOrEqual(bottom)
  expect(last.y + last.height).toBeLessThanOrEqual(Math.min(keys.y, bar.y) + 0.5)
  // At least six lines of the terminal are left to read, even on its side.
  const seen = (await page.getByTestId('terminal-host').locator('..').boundingBox())!.height
  expect(seen).toBeGreaterThanOrEqual(6 * 17)
  // One new size for the whole slide, and never a sliver.
  expect(agent.sizes.length - before).toBeLessThanOrEqual(1)
  expect(Math.min(...agent.sizes.map(size => size.rows))).toBeGreaterThanOrEqual(10)
  await slide(page, 0)
  await page.waitForTimeout(500)
  expect(agent.sizes.length - before).toBeLessThanOrEqual(2)
  expect(agent.sizes.at(-1)).toEqual(agent.sizes[before - 1])
  await sideways(page)
})

const agentIs = async (page: Page, status: string) => {
  await page.route(/\/terminals\/alpha001$/, route => route.fulfill({
    json: { id: 'alpha001', provider: 'mock_cli', agent_profile: 'developer', session_name: 'cao-demo-alpha', status },
  }))
  await page.route(/\/terminals\/alpha001\/answer-options$/, route => route.fulfill({ json: { answers: [], asking: status === 'waiting_user_answer' } }))
}

test('live terminal: the notice about a question goes once the question was answered', async ({ page }) => {
  const { view, field } = await openLiveTerminal(page)
  await agentIs(page, 'waiting_user_answer')
  await page.route(/\/terminals\/alpha001\/input/, route => route.fulfill({
    status: 409, json: { detail: { kind: 'terminal_waiting_for_answer', message: 'waiting' } },
  }))
  await field.fill('later')
  await view.getByRole('button', { name: 'Send' }).tap()
  const notice = view.getByText('The agent is asking something')
  await expect(notice).toBeVisible()
  await page.waitForTimeout(3500)
  await expect(notice).toBeVisible()
  await agentIs(page, 'processing')
  await expect(notice).toHaveCount(0, { timeout: 10_000 }) // two reads, 3 s apart
  await expect(field).toHaveValue('later')
})

test('live terminal: a longer draft or a notice never resizes the agent', async ({ page }) => {
  const { agent, view, field } = await openLiveTerminal(page)
  await field.tap()
  await slide(page, Math.round(page.viewportSize()!.height * 0.45))
  await page.waitForTimeout(500)
  const before = agent.sizes.length
  const oneLine = (await field.boundingBox())!.height
  await field.fill('one\ntwo\nthree\nfour\nfive\nsix\nseven')
  await agentIs(page, 'waiting_user_answer')
  await page.route(/\/terminals\/alpha001\/input/, route => route.fulfill({
    status: 409, json: { detail: { kind: 'terminal_waiting_for_answer', message: 'waiting' } },
  }))
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(view.getByRole('alert')).toContainText('The agent is asking something')
  await page.waitForTimeout(500)
  expect((await field.boundingBox())!.height).toBeGreaterThan(oneLine)
  expect(agent.sizes.length).toBe(before)
  await expect(field).toHaveValue('one\ntwo\nthree\nfour\nfive\nsix\nseven')
  const alert = (await view.getByRole('alert').boundingBox())!
  const last = (await lastLine(page))!
  expect(last.y).toBeGreaterThanOrEqual(0)
  expect(last.y + last.height).toBeLessThanOrEqual(alert.y + 0.5)
  await view.getByRole('button', { name: 'Down' }).tap()
  await expect.poll(() => api.writes).toContain('POST /terminals/alpha001/key?key=Down')
  await expect(view.getByRole('alert')).toBeVisible()
  await view.getByRole('button', { name: 'Enter' }).tap()
  await expect.poll(() => api.writes).toContain('POST /terminals/alpha001/key?key=Enter')
  await page.waitForTimeout(500)
  await expect(view.getByRole('alert')).toBeVisible() // delivered, but the agent still asks
  expect(agent.sizes.length).toBe(before)
})

test('live terminal: two notices leave the keys, Send and Close above the keyboard', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 })
  let lose = () => {}
  await openAgentFromHome(page, 'developer', 'alpha001')
  await page.routeWebSocket(/\/terminals\/[^/]+\/ws/, ws => { lose = () => void ws.close() })
  await page.getByRole('button', { name: 'Live terminal' }).tap()
  const view = page.getByRole('dialog', { name: 'Live terminal' })
  const field = view.getByRole('textbox', { name: 'Message to the agent' })
  await agentIs(page, 'waiting_user_answer')
  await page.route(/\/terminals\/alpha001\/input/, route => route.fulfill({
    status: 409, json: { detail: { kind: 'terminal_waiting_for_answer', message: 'waiting' } },
  }))
  await field.tap()
  await slide(page, 667 - 180)
  await field.fill('one\ntwo\nthree\nfour')
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(view.getByText('The agent is asking something')).toBeVisible()
  lose()
  // First, because it is why the keys do nothing now. The terminal takes a bit of its lower edge.
  await expect(view.getByText('Connection lost')).toBeInViewport({ ratio: 0.8 })
  for (const control of [field, ...await view.getByRole('button').all()]) {
    const box = (await control.boundingBox())!
    expect(box.y).toBeGreaterThanOrEqual(0)
    expect(box.y + box.height, await control.getAttribute('aria-label') ?? 'close').toBeLessThanOrEqual(180.5)
    expect(box.height).toBeGreaterThanOrEqual(44)
  }
  // The rest of the notices can be scrolled to.
  const asking = view.getByText('The agent is asking something')
  await asking.scrollIntoViewIfNeeded()
  await expect(asking).toBeInViewport()
  await view.getByRole('button', { name: 'Close terminal' }).tap()
  await expect(view).toHaveCount(0)
})

test('live terminal: send, keys and focus', async ({ page }) => {
  const { agent, view, field } = await openLiveTerminal(page)
  await expect(field).not.toBeFocused()
  expect(await field.evaluate(el => getComputedStyle(el).fontSize)).toBe('16px')
  await field.tap()
  await field.fill('Please fix issue 2 first\nand then stop')
  for (const button of await view.getByRole('button').all()) {
    const box = (await button.boundingBox())!
    expect(Math.min(box.width, box.height), await button.getAttribute('aria-label') ?? 'close').toBeGreaterThanOrEqual(44)
  }
  await view.getByRole('button', { name: 'Escape' }).tap()
  await expect(field).toBeFocused()
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(field).toHaveValue('')
  await expect(field).toBeFocused()
  expect(api.writes).toEqual([
    'POST /terminals/alpha001/key?key=Escape',
    `POST /terminals/alpha001/input?message=${encodeURIComponent('Please fix issue 2 first\nand then stop')}&refuse_if_waiting=true&allow_failed_turn=true`,
  ])
  // Typing straight into the terminal still works, and the bar says so.
  await page.locator('.xterm-screen').tap()
  await expect(view.getByText('Typing straight into the terminal')).toBeVisible()
  await page.keyboard.type('hi')
  await expect.poll(() => agent.typed.join('')).toBe('hi')
})

test('live terminal: the draft survives closing and a reload', async ({ page }) => {
  const { view, field } = await openLiveTerminal(page)
  await field.fill('half a thought')
  await view.getByRole('button', { name: 'Close terminal' }).tap()
  await expect(page.getByRole('textbox', { name: 'Message to the agent' })).toHaveValue('half a thought')
  await page.reload()
  await page.getByRole('button', { name: 'Live terminal' }).tap()
  await expect(field).toHaveValue('half a thought')
})

test('live terminal: leaving with the keyboard open gives the agent its size back', async ({ page }) => {
  const { agent, view, field } = await openLiveTerminal(page)
  const full = agent.sizes.at(-1)!
  await field.tap()
  await field.fill('one\ntwo\nthree')
  await slide(page, Math.round(page.viewportSize()!.height * 0.45))
  await expect.poll(() => agent.sizes.at(-1)!.rows).toBeLessThan(full.rows)
  const small = agent.sizes.at(-1)!
  // To another app and back.
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(true))
  await expect.poll(() => agent.sizes.at(-1)).toEqual(full)
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(false))
  await expect.poll(() => agent.sizes.at(-1)).toEqual(small)
  await view.getByRole('button', { name: 'Close terminal' }).tap()
  await expect(page.getByTestId('terminal-host')).toHaveCount(0)
  await expect.poll(() => agent.sizes.at(-1)).toEqual(full)
})

test('live terminal: the size it gives back leaves out the home indicator', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'only Chromium can pretend to have a home indicator')
  const devtools = await page.context().newCDPSession(page)
  await devtools.send('Emulation.setSafeAreaInsetsOverride', { insets: { bottom: 34, bottomMax: 34 } })
  const { agent, view, field } = await openLiveTerminal(page)
  expect(await view.evaluate(el => getComputedStyle(el).paddingBottom)).toBe('34px')
  const full = agent.sizes.at(-1)!
  await field.tap()
  await slide(page, Math.round(page.viewportSize()!.height * 0.45))
  await expect.poll(() => agent.sizes.at(-1)!.rows).toBeLessThan(full.rows)
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(true))
  await expect.poll(() => agent.sizes.at(-1)).toEqual(full)
  await page.evaluate(() => (window as unknown as { __setHidden: (h: boolean) => void }).__setHidden(false))
  await expect.poll(() => agent.sizes.at(-1)!.rows).toBeLessThan(full.rows)
  await view.getByRole('button', { name: 'Close terminal' }).tap()
  await expect.poll(() => agent.sizes.at(-1)).toEqual(full)
})

test('live terminal: with little room a part of the terminal stays in view, or Enter does nothing', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 667 })
  const { view, field } = await openLiveTerminal(page)
  await agentIs(page, 'waiting_user_answer')
  await field.tap()
  await slide(page, 667 - 180)
  await field.fill('one\ntwo\nthree\nfour')
  // First a text that may have arrived, then its retry meets a question: two notices.
  await page.route(/\/terminals\/alpha001\/input/, route => route.fulfill({ status: 500, json: { detail: 'failed' } }))
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(view.getByText('This may have arrived already')).toBeVisible()
  await page.route(/\/terminals\/alpha001\/input/, route => route.fulfill({
    status: 409, json: { detail: { kind: 'terminal_waiting_for_answer', message: 'waiting' } },
  }))
  await view.getByRole('button', { name: 'Send' }).tap()
  await view.getByRole('button', { name: 'Send again' }).tap()
  await expect(view.getByText('The agent is asking something')).toHaveCount(1)
  await expect(view.getByText('This may have arrived already')).toHaveCount(1)
  const terminal = page.getByTestId('terminal-host').locator('..')
  expect((await terminal.boundingBox())!.height).toBeGreaterThanOrEqual(34)
  const last = (await lastLine(page))!
  const shown = (await terminal.boundingBox())!
  expect(last.y + last.height).toBeLessThanOrEqual(shown.y + shown.height + 0.5)
  for (const control of [field, ...await view.getByRole('button').all()]) {
    const box = (await control.boundingBox())!
    expect(box.y + box.height).toBeLessThanOrEqual(180.5)
  }
  await view.getByRole('button', { name: 'Enter' }).tap()
  await expect.poll(() => api.writes).toContain('POST /terminals/alpha001/key?key=Enter')
  // Even less: only the controls fit.
  await slide(page, 667 - 110)
  await view.getByRole('button', { name: 'Escape' }).tap()
  await page.waitForTimeout(300)
  expect(api.writes.filter(write => write.includes('key=Escape'))).toEqual([])
  await slide(page, 0)
  await expect(view.getByText('Escape was not sent, because the terminal is out of view.')).toBeVisible()
})

test('live terminal: a hardware keyboard stays inside and always has a way out', async ({ page }) => {
  await fakeAgent(page)
  await openAgentFromHome(page, 'developer', 'alpha001')
  const opener = page.getByRole('button', { name: 'Live terminal' })
  await opener.focus()
  await page.keyboard.press('Enter')
  const view = page.getByRole('dialog', { name: 'Live terminal' })
  await expect(view).toBeFocused()
  for (const key of ['Shift+Tab', 'Tab']) {
    for (let step = 0; step < 13; step++) {
      await page.keyboard.press(key)
      expect(await view.evaluate(el => el !== document.activeElement && el.contains(document.activeElement)), `${key} ${step}`).toBe(true)
    }
  }
  // On its side with the keyboard open there is no header, but still a Close button.
  await view.getByRole('textbox', { name: 'Message to the agent' }).focus()
  await slide(page, page.viewportSize()!.height - 215)
  await expect(view.getByText('alpha001')).toHaveCount(0)
  const close = view.getByRole('button', { name: 'Close terminal' })
  await expect(close).toBeInViewport({ ratio: 1 })
  const box = (await close.boundingBox())!
  expect(Math.min(box.width, box.height)).toBeGreaterThanOrEqual(44)
  await sideways(page)
  await page.keyboard.press('Escape') // Escape is the agent's, not the page's
  await expect(view).toBeVisible()
  await close.focus()
  await page.keyboard.press('Enter')
  await expect(view).toHaveCount(0)
  await expect(opener).toBeFocused()
})

test('live terminal: a slow text shows its words, and a reload marks it', async ({ page }) => {
  const { view, field } = await openLiveTerminal(page)
  await page.route(/\/terminals\/alpha001\/input/, () => {}) // held, like behind someone's typing
  await field.fill('one message')
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(field).toHaveValue('')
  await field.fill('the next')
  await expect(view.getByText('Still sending: “one message”')).toBeVisible()
  await view.getByRole('button', { name: 'Escape' }).tap({ force: true }) // it looks disabled, but says why
  await expect(view.getByText('Esc must wait: your text is still being sent.')).toBeVisible()
  expect(api.writes.filter(write => write.includes('/key'))).toEqual([])
  await page.reload()
  const bar = page.getByRole('textbox', { name: 'Message to the agent' })
  await expect(bar).toHaveValue('one message\nthe next')
  await expect(page.getByRole('alert')).toContainText('This may have arrived already')
  await page.getByRole('button', { name: 'Live terminal' }).tap()
  await expect(view.getByRole('alert')).toContainText('This may have arrived already')
  await expect(field).toHaveValue('one message\nthe next')
  await view.getByRole('button', { name: 'Send' }).tap()
  await expect(view.getByRole('button', { name: 'Send again' })).toBeVisible()
})

test('a failed send loses no text on a reload when the browser storage is nearly full', async ({ page }) => {
  await openAgentFromHome(page, 'developer', 'alpha001')
  const field = page.getByRole('textbox', { name: 'Message to the agent' })
  const first = 'x'.repeat(3600)
  const second = 'y'.repeat(3000)
  await page.evaluate(() => sessionStorage.setItem('fill', 'x'.repeat(5 * 1024 * 1024 - 8192)))
  await field.fill(first)
  let finish!: () => void
  const finished = new Promise<void>(resolve => { finish = resolve })
  await page.route(/\/terminals\/alpha001\/input/, async route => {
    await finished
    await route.fulfill({ status: 503, json: { detail: 'outcome unknown' } })
  })
  await page.getByRole('button', { name: 'Send' }).tap()
  await field.fill(second)
  finish()
  await expect(field).toHaveValue(`${first}\n${second}`)
  await page.reload()
  await expect(field).toHaveValue(`${first}\n${second}`)
  await expect(page.getByText('This may have arrived already')).toBeVisible()
})
