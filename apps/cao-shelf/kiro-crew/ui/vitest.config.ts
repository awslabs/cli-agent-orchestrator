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
      { find: '@kirocrew/app-sdk/ui', replacement: stub('ui.tsx') },
      { find: '@kirocrew/app-sdk', replacement: stub('index.tsx') },
    ],
    dedupe: ['react'],
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./test/setup.ts'],
    include: ['test/**/*.test.{ts,tsx}'],
    css: false,
    // `npm run test:coverage` (and CI) fail below these. They sit about two points under the
    // measured figures, so a change that drops coverage fails, while normal churn does not.
    coverage: {
      provider: 'v8',
      allowExternal: true,
      include: ['src/**', resolve(here, '../../shelf-core/ui') + '/**'],
      reporter: ['text-summary', 'json-summary'],
      thresholds: { statements: 92, branches: 83, functions: 90, lines: 94 },
    },
  },
})
