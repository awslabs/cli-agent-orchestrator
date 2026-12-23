# CAO Shelf front-end

The page is a React component that Kiro Crew loads into its dashboard. It shows every CAO
session as a card, sorted into tiers, with controls to ask, answer, start, stop and remote
control. The page talks only to its own backend through the Kiro Crew proxy.

## Develop and test

Run everything from `apps/cao-shelf/kiro-crew/ui/`. The tasks below need Node 20.19+,
22.13+ or 24+ (ESLint 10 needs it). `install.sh` rebuilds the bundle only on Node 22.12
or later; on Node 20 it refuses and asks for a newer Node.

| Task | Command |
|---|---|
| Install exact dependencies (needs the npm registry once; `node_modules` is git-ignored) | `npm ci` |
| Type check | `npm run typecheck` |
| Lint (`eslint.config.js`: no `dangerouslySetInnerHTML`, no inline `style` or `target` on DOM elements; lints `src/` and `shelf-core/ui/` with the same rules) | `npm run lint` |
| Component tests | `npm test -- --run` (one file: `npm test -- --run useShelf`, `dialogs`, `a11y`) |
| Component tests with the coverage floors in `vitest.config.ts` | `npm run test:coverage` |
| Regenerate `../../shelf-core/ui/types.ts` from `../../shelf-core/schemas/*.json` (every response body has a schema; no hand-typed shapes in `src/api.ts`) | `npm run gen:types` (`test/types.test.ts` fails on drift) |
| Build the committed bundle `bundle/index.mjs` | `npm run build` |
| Bundle guards (no HTML sinks, no direct fetch, no status "running", under 120 KB) | `npm run check:bundle` |
| All the page's checks (rebuilds `bundle/` but does not compare it with the committed one) | `npm run check` |
| The committed bundle matches its sources | `make bundle-drift` from `..`; `make check` includes it |

The done-check is what CI runs: `npm ci && npm run check` (type check, lint, the tests with
the coverage floors, build, bundle guards), then `make bundle-drift` from `..`.

## How the page reaches Kiro Crew

* Entry: `src/App.tsx`, default export, a React component. `app.json` sets
  `ui.entry = "bundle/index.mjs"`.
* The host provides `react`, `react-dom`, `react/jsx-runtime`, `@kirocrew/app-sdk`,
  `@kirocrew/app-sdk/ui`, `lucide-react` and `@tanstack/react-query` through its import map.
  They are Vite externals, so none of them is in the bundle. `react` and `react-dom` are
  installed (as devDependencies) for the build, the tests and the dependency gate's record.
  The other three are not installed (`hostProvided` in `vite.config.ts`). `src/sdk.d.ts`
  declares the SDK pieces the page uses: `useAppApi`, `useAppInfo`, `useNavBadge` and
  `useChatLauncher` from `@kirocrew/app-sdk`. From the host's App Kit
  (`@kirocrew/app-sdk/ui`): `Badge`, `Btn`, `Card`, `CardTitle`, `EmptyState`,
  `ErrorNotice`, `Input`, `Modal`, `PageHeader`, `Skeleton` and `Toggle`. `Select` and
  `guideCaution` are read only through the namespace import in `src/components/kit.tsx`,
  with a native `<select>` fallback. `scripts/check-bundle.mjs` fails the build on a named
  import outside that list.
* Every page button goes through `src/components/Button.tsx`. It uses the host `Btn`,
  `type="button"` by default, the `cs-btn` class for the 44 px touch rule, and the
  guide's caution marker on danger.
* The page calls only `/apps/cao-shelf/api/*` through `useAppApi()`. `permissions.api` needs
  `/apps/cao-shelf/api` and `/apps/cao-shelf/api/*`. No `fetch` appears in `src/`.
* Tests alias the two SDK module names to `test/sdk-stub/`: `index.tsx` is an in-memory
  double that enforces the declared path and throws `AppApiError`-shaped errors.
  `ui.tsx` copies the host App Kit's DOM contract at Kiro Crew 0.12.2 (roles, ARIA, test
  ids, variant classes). `test/sdk-stub.test.tsx` pins that contract. The same `ui.tsx` is what
  `make dev` serves, so there is one stub. The tests also replace `globalThis.fetch` with a
  router (`test/helpers.tsx`) fed by `../../shelf-core/fixtures/expected/*`.

## Look at the page without Kiro Crew

Run `make dev` from the example folder (`examples/ui/apps/cao-shelf/kiro-crew/`). It starts a
fake CAO, the real backend, a signing proxy and the built page with the SDK stub on
`http://127.0.0.1:8765/`. It includes the host's light and dark token blocks and an
approximation of its component look
([`e2e/rig/dev_host/host-kit.css`](../../../../examples/ui/apps/cao-shelf/kiro-crew/e2e/rig/dev_host/host-kit.css)).
The stub renders Profile as a native list (the host's touch path). The desktop Radix picker,
the dashboard chrome and the exact host look are only on the real host.
`make e2e` takes the screenshots of record. See the
[rig README](../../../../examples/ui/apps/cao-shelf/kiro-crew/e2e/rig/README.md).

## Conventions

* Every CAO string is a React text node. No `dangerouslySetInnerHTML`, no markdown, no
  `href` or `src` from data (the source rules test greps for them).
* Host-neutral modules (`types.ts`, `format.ts`, `styles.ts`, `Section.tsx`,
  `api.ts`, `chat.ts`, `context.ts`, `logic/*`, `hooks/useShelf.ts`) live in
  [`../../shelf-core/ui/`](../../shelf-core/ui/README.md) and are imported through the
  `shelf-core-ui` alias (`vite.config.ts`, `vitest.config.ts`, `tsconfig.json`).
  `scripts/inputs_hash.py` includes the shared files in the bundle input hash.
  Relay texts that name Kiro Crew (`RELAY_EXPLAIN*`, `RELAY_RISK*`, `NOT_TOLD`, `PENDING_NOTICE`
  and the three host-specific error sentences) stay in `src/chat.ts` and
  `src/components/RelayControls.tsx`. `test/shared/no-host-words.test.ts` keeps host words out of
  the shared files. The shared files have no
  `node_modules` above them, so `tsconfig.json` sets `typeRoots` to this folder's
  `node_modules`: without it, `tsc` cannot find `react` or `react/jsx-runtime` for them.
* Colours come from host tokens only: `shelf-core/ui/styles.ts` reads an allowlisted set
  of `var(--x)` with no fallback value, defines no variables, has no dark-mode branch and
  no colour literal. `test/styles.test.ts` and `test/kit-imports.test.ts` enforce it. Dark
  mode is whatever the host paints. No inline `style` props (the `no-restricted-syntax` rule
  in `eslint.config.js`).
* Session-level wording follows PROPOSAL 4.3: idle age, never "running"; "last message N
  ago" for closed helpers; "waiting on helper" instead of "handoff".
