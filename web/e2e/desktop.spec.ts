import { expect, test } from '@playwright/test'
import { mockApi, mockBacklog } from './fixtures'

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

test('Tasks is the last tab and shows its five parts without sideways scroll', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await mockBacklog(page)
  await page.goto('/')
  const tab = page.getByRole('tab').last()
  await expect(tab).toHaveText('Tasks')
  await tab.click()
  for (const name of ['Waits for you', 'Being worked on', 'Can start now', 'Waits for something else', 'Done lately']) {
    await expect(page.getByRole('region', { name })).toBeVisible()
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.getByRole('button', { name: 'Copy the command for Check the new start page on a phone' }).click()
  await expect(page.getByText('Copied')).toBeVisible()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe('cao backlog accept --workplace demo site:start-page')
})

test('Tasks has no tab while the backlog is off', async ({ page }) => {
  await page.goto('/')
  await expect(page.getByRole('tab', { name: /Workspace/ })).toBeVisible()
  await expect(page.getByRole('tab', { name: /Tasks/ })).toHaveCount(0)
})
