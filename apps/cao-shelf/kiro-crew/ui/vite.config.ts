import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

import { bundledPackagesPlugin } from '../../../../scripts/shipped-packages.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const shelfCoreUi = resolve(here, '../../shelf-core/ui')

// Library build: one unminified ES module, host-provided packages stay external
// (the Kiro Crew dashboard resolves them through its import map at runtime).
// bundledPackagesPlugin records what the build bundled (and the externals) in
// .shipped/bundled-packages.kiro-crew-page.json, the shipped set the dependency gate reads:
// npm's `dev` flag says nothing about what a bundle contains.
export default defineConfig({
  resolve: {
    alias: [{ find: 'shelf-core-ui', replacement: shelfCoreUi }],
    dedupe: ['react'],
  },
  plugins: [
    react(),
    bundledPackagesPlugin({
      project: 'apps/cao-shelf/kiro-crew/ui',
      config: 'kiro-crew-page',
      projectRoot: here,
      repoRoot: resolve(here, '../../../..'),
      // supplied by the Kiro Crew dashboard's import map, not installed here
      hostProvided: ['@kirocrew/app-sdk', 'lucide-react', '@tanstack/react-query'],
    }),
  ],
  define: { 'process.env.NODE_ENV': JSON.stringify('production') },
  build: {
    lib: { entry: 'src/App.tsx', formats: ['es'], fileName: () => 'index.mjs' },
    outDir: 'bundle',
    emptyOutDir: true,
    minify: false,
    rollupOptions: {
      external: [
        'react',
        'react-dom',
        'react/jsx-runtime',
        '@kirocrew/app-sdk',
        '@kirocrew/app-sdk/ui',
        'lucide-react',
        '@tanstack/react-query',
      ],
    },
  },
})
