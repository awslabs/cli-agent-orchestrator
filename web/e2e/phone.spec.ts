import { expect, test, type Page } from '@playwright/test'
import { BACKLOG, FIXED_NOW, mockApi, mockBacklog, type ApiLog } from './fixtures'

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

test('Tasks: More leads to the page, which fits, only reads, and opens the agent', async ({ page }) => {
  const calls = await mockBacklog(page)
  await page.goto('/#/more')
  const first = page.getByRole('list', { name: 'More pages' }).getByRole('button').first()
  await expect(first).toHaveText(/^Tasks/)
  await first.click()
  await expect(page).toHaveURL(/#\/tasks$/)
  await expect(page.getByTestId('screen-title')).toHaveText('Tasks')
  const you = page.getByRole('region', { name: 'Waits for you' })
  await expect(you.getByRole('listitem')).toHaveCount(3)
  await expect(you).toContainText('Which text do you like more, A or B?')
  await sideways(page)
  for (const button of await you.getByRole('button').all()) {
    const box = (await button.boundingBox())!
    expect(Math.min(box.width, box.height)).toBeGreaterThanOrEqual(44)
  }
  // The last part can be scrolled clear of the bottom bar.
  const last = page.getByRole('region', { name: 'Done lately' }).getByRole('listitem').last()
  await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight))
  const bar = (await page.getByRole('navigation', { name: 'Primary' }).boundingBox())!
  const row = (await last.boundingBox())!
  expect(row.y + row.height).toBeLessThanOrEqual(bar.y)
  await page.getByRole('link', { name: 'developer' }).click()
  await expect(page.getByRole('region', { name: 'Agent developer' })).toBeVisible()
  await page.getByRole('button', { name: 'Back' }).click()
  await expect(you).toBeVisible()
  expect(calls.filter(call => !call.startsWith('GET '))).toEqual([])
  expect(api.writes).toEqual([])
})

test('Tasks: names and commands are shown exactly as they are', async ({ page }) => {
  const groups = ['my group', 'my   group', `a${' '.repeat(62)}b`]
  const [need] = BACKLOG.overview.needs_you
  const needs_you = groups.map((group, id) => ({ ...need, id: `n-${id}`, group, action: `cao backlog approve --workplace demo '--group=${group}'` }))
  await mockBacklog(page, { overview: { ...BACKLOG.overview, needs_you } })
  await page.goto('/#/tasks')
  const rows = page.getByRole('region', { name: 'Waits for you' }).getByRole('listitem')
  await expect(rows).toHaveCount(groups.length)
  for (const [index, group] of groups.entries()) {
    // The text as the browser draws it, not as the page's source has it.
    expect(await rows.nth(index).innerText()).toContain(`in the group “${group}”`)
    expect(await rows.nth(index).locator('code').innerText()).toBe(needs_you[index].action)
  }
  await sideways(page)
})

test('Tasks: a refused read says so in words', async ({ page }) => {
  await mockBacklog(page, { refused: true })
  await page.goto('/#/tasks')
  await expect(page.getByRole('heading', { name: 'Your tasks can’t be shown here' })).toBeVisible()
  await sideways(page)
})

test('Tasks: not in More while the backlog is off', async ({ page }) => {
  await page.goto('/#/more')
  await expect(page.getByRole('list', { name: 'More pages' }).getByRole('button').first()).toBeVisible()
  await expect(page.getByRole('button', { name: /^Tasks/ })).toHaveCount(0)
})
