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
      // jsdom (Node's test runner, no coverage). The shared file is outside this folder, and
      // Vitest drops such a file before `include` unless allowExternal is on.
      allowExternal: true,
      include: ['src/api.ts', 'src/ctx.ts', 'src/rpc.ts', 'src/machines.ts', 'src/starts.ts', resolve(here, '../../shelf-core/ui/logic/machines.ts')],
      reporter: ['text-summary', 'json-summary'],
      // About two points under the measured figures, for all files and for each file, so new files
      // cannot hide a drop in api.ts or ctx.ts (whose floors stay above the 71/90/60/69 they had).
      thresholds: {
        statements: 94, branches: 97, functions: 90, lines: 94,
        'src/api.ts': { statements: 80, branches: 93, functions: 69, lines: 78 },
        'src/ctx.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/rpc.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/machines.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
        'src/starts.ts': { statements: 94, branches: 98, functions: 89, lines: 95 },
        '../../shelf-core/ui/logic/machines.ts': { statements: 98, branches: 98, functions: 98, lines: 98 },
      },
    },
  },
})
