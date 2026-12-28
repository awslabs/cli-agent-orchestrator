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
      // Only the host adapter modules and the machine rules. The page components and the
      // useMachines hook are tested in tests/page, which renders the built desktop/plugin.js in
      // jsdom (Node's test runner, no coverage).
      include: ['src/api.ts', 'src/ctx.ts', 'src/rpc.ts', 'src/machines.ts', 'src/starts.ts', 'src/shared/machines.ts'],
      reporter: ['text-summary', 'json-summary'],
      // About two points under the measured figures (none above 98), for all files and for each
      // file, so new files cannot hide a drop in api.ts or ctx.ts (whose floors stay above the
      // 71/90/60/69 they had).
      thresholds: {
        statements: 96, branches: 97, functions: 93, lines: 96,
        'src/api.ts': { statements: 88, branches: 96, functions: 76, lines: 87 },
        'src/ctx.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/rpc.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/machines.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/starts.ts': { statements: 96, branches: 98, functions: 92, lines: 96 },
        'src/shared/machines.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
      },
    },
  },
})
