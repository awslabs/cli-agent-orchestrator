import { defineConfig, devices } from '@playwright/test'

// Phone checks for the Web UI (the mobile Web UI issue): reading an agent's
// output and replying to it on a phone, without sideways scroll or input zoom.
//
// The suite runs the production build under `vite preview` and answers every
// API call from e2e/fixtures/api.json (see e2e/fixtures.ts), so it needs no
// cao-server, tmux or agent CLI. Run it with `npm run test:e2e` after
// `npm run test:e2e:install`.
//
// PW_WEBKIT_EXECUTABLE optionally points the WebKit projects at a WebKit build
// whose system libraries are not installed system-wide (a host without the
// Playwright system dependencies). CI's Playwright image never needs it.
const PORT = Number(process.env.E2E_PORT ?? 4174)
const webkitLaunch = process.env.PW_WEBKIT_EXECUTABLE
  ? { launchOptions: { executablePath: process.env.PW_WEBKIT_EXECUTABLE } }
  : {}

const IPHONE_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1'

// 390x844 is an iPhone 12-16, 375x667 an iPhone SE; both in both orientations.
const PHONES = [
  { name: '390x844', width: 390, height: 844 },
  { name: '375x667', width: 375, height: 667 },
  { name: '844x390', width: 844, height: 390 },
  { name: '667x375', width: 667, height: 375 },
]

const phone = (browserName: 'chromium' | 'webkit', p: (typeof PHONES)[number]) => ({
  name: `${browserName}-${p.name}`,
  testMatch: /phone\.spec\.ts/,
  use: {
    browserName,
    viewport: { width: p.width, height: p.height },
    deviceScaleFactor: 3,
    // Playwright supports isMobile in Chromium and WebKit, not Firefox.
    isMobile: true,
    hasTouch: true,
    userAgent: IPHONE_UA,
    ...(browserName === 'webkit' ? webkitLaunch : {}),
  },
})

export default defineConfig({
  testDir: './e2e',
  timeout: 30_000,
  expect: { timeout: 5_000 },
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [['github'], ['list']] : 'list',
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    trace: 'on-first-retry',
  },
  projects: [
    ...PHONES.map(p => phone('chromium', p)),
    ...PHONES.map(p => phone('webkit', p)),
    {
      name: 'desktop-1280',
      testMatch: /desktop\.spec\.ts/,
      use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 800 } },
    },
    {
      name: 'desktop-1024',
      testMatch: /desktop\.spec\.ts/,
      use: { ...devices['Desktop Chrome'], viewport: { width: 1024, height: 768 } },
    },
  ],
  webServer: {
    command: `npm run build && npx vite preview --host 127.0.0.1 --port ${PORT} --strictPort`,
    url: `http://127.0.0.1:${PORT}/`,
    timeout: 120_000,
    reuseExistingServer: !process.env.CI,
  },
})
