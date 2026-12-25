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
      // Only the host adapter modules and the shared machine rules. The page components and the
      // useMachines hook are tested in tests/page, which renders the built desktop/plugin.js in
      // jsdom (Node's test runner, no coverage).
      include: ['src/api.ts', 'src/ctx.ts', 'src/rpc.ts', 'src/machines.ts', resolve(here, '../../shelf-core/ui/logic/machines.ts')],
      reporter: ['text-summary', 'json-summary'],
      thresholds: { statements: 92, branches: 96, functions: 86, lines: 92 },
    },
  },
})
