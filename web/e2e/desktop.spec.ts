import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures'
import { fakeAgent } from './terminal'

// At 1024 px and wider the desktop layout is unchanged: the full header and the
// tab strip, with no sideways scrolling strip. The agent detail still works.

test.beforeEach(async ({ page }) => {
  await mockApi(page)
})

test('desktop keeps its header and tab strip', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'CLI Agent Orchestrator' })).toBeVisible()
  const strip = page.getByRole('tablist')
  await expect(strip).toBeVisible()
  expect(await strip.evaluate(el => getComputedStyle(el).overflowX)).toBe('visible')
})

test('desktop tabs write and resume the hash', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('tab', { name: /Flows/ }).click()
  await expect(page).toHaveURL(/#\/flows$/)
  await page.reload()
  await expect(page.getByRole('tab', { name: /Flows/ })).toHaveAttribute('aria-selected', 'true')
})

test('phone-only hashes render Home at desktop width', async ({ page }) => {
  for (const route of ['inbox', 'more']) {
    await page.goto(`/#/${route}`)
    await expect(page.getByRole('tab', { name: /Home/ })).toHaveAttribute('aria-selected', 'true')
    await expect(page.getByRole('button', { name: 'Open developer alpha001' })).toBeVisible()
    await expect(page.getByRole('list', { name: 'More pages' })).toHaveCount(0)
  }
})

test('the agent detail opens from Home on desktop too', async ({ page }) => {
  await page.goto('/')
  await page.getByRole('button', { name: 'Open developer alpha001' }).click()
  await expect(page.getByRole('log', { name: 'Latest output' })).toContainText('Done. Three issues found')
  await page.getByRole('button', { name: 'Back' }).click()
  await expect(page.getByRole('tab', { name: /Home/ })).toHaveAttribute('aria-selected', 'true')
})

test('the live terminal has no typing bar on a desktop and takes the keyboard at once', async ({ page }) => {
  const agent = await fakeAgent(page)
  await page.goto('/')
  await page.getByRole('button', { name: 'Open developer alpha001' }).click()
  await page.getByRole('button', { name: 'Live terminal' }).click()
  await expect(page.locator('.xterm-rows')).toContainText('? for shortcuts')
  await expect(page.getByRole('group', { name: 'Terminal keys' })).toHaveCount(0)
  await expect(page.getByText('Click X to close')).toBeVisible()
  await page.keyboard.type('hi')
  await expect.poll(() => agent.typed.join('')).toBe('hi')
})
