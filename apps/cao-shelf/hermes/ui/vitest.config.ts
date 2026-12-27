import react from '@vitejs/plugin-react'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vitest/config'

const here = dirname(fileURLToPath(import.meta.url))
const stub = (f: string) => fileURLToPath(new URL(`./test/sdk-stub/${f}`, import.meta.url))

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: [
      { find: 'shelf-core-ui', replacement: resolve(here, '../../shelf-core/ui') },
      { find: '@hermes/plugin-sdk', replacement: stub('index.tsx') },
    ],
    dedupe: ['react'],
  },
  test: {
    // The unit tests cover the host adapter and the bundle guard, which need no DOM. The page is
    // rendered in jsdom by tests/page, against the built desktop/plugin.js.
    environment: 'node',
    globals: true,
    include: ['test/**/*.test.{ts,tsx}'],
    css: false,
    coverage: {
      provider: 'v8',
      // Only the host adapter modules. The page components are tested in tests/page, which
      // renders the built desktop/plugin.js in jsdom (Node's test runner, no coverage).
      include: ['src/api.ts', 'src/ctx.ts'],
      reporter: ['text-summary', 'json-summary'],
      thresholds: { statements: 71, branches: 90, functions: 60, lines: 69 },
    },
  },
})
