# Shared UI modules

Host-neutral TypeScript sources shared by every CAO Shelf front end. Each host
imports these modules through its own build alias and supplies its own SDK
components, API adapter and navigation.

## Contents

| Module | Purpose |
|--------|---------|
| `types.ts` | Generated from `../schemas/*.json` by `kiro-crew/ui/scripts/gen-types.mjs`. |
| `format.ts` | Date and age formatting: `fmtAge`, `ageSince`, `ageWords`, `hours`, `helperName`. |
| `styles.ts` | CSS string using host tokens only. Injected as `<style data-cao-shelf>`. |
| `api.ts` | `ShelfError` and `ShelfApi` interface. Each host supplies a concrete adapter. |
| `chat.ts` | `NEUTRAL_SENTENCES` error map and `relayErrorText(e, sentences)`. Each host spreads these into its own full map and adds host-specific entries. |
| `context.ts` | `ShelfCtx` interface and `ShelfContext` React context. |
| `logic/shelf.ts` | `caoProblem()`, `statusText()`, `tagVariant()`, `tagText()`, tier logic, `groupByTier()`, `loadTiers()`, `NAME_RE`, `newStartKey()`, `MODEL_MAX`, `MODEL_RE`, `modelProblem()`, `startModel()`, `modelNotApplied()`. |
| `logic/machines.ts` | Several machines, each with its own backend and CAO: `MachineSource`, `MachineReach` (`ready`, `not_connected`, `unreachable`, `other_profile`), `MACHINE_TEXT`, `machineView()` (a machine's status line and why its actions are off), `ownedElsewhere()` (the backend refused with `runtime_elsewhere`: another process owns that profile's shelf), `defaultMachine()`, `directoryOn()` (the working directory placeholder: the path is on the chosen machine), `machineNotice()`, `pageKindOf()` (several only when two or more machines can be read), `refusedBeforeRun()` and `notSent()` (the text of a write that proves it did not run). |
| `logic/answers.ts` | `DELIVERY` map and `deliveryText()`. Answer delivery status text. |
| `logic/stops.ts` | `OUTCOME` map and `StopTarget` type. Stop outcome text. |
| `logic/relays.ts` | Host-neutral relay text: `NO_CONDUCTOR`, `PENDING_SHORT`. Texts that name a host product stay in the host. |
| `hooks/useShelf.ts` | Host-neutral poll hook `useShelfCore()`. Accepts `apiFn`, `toError`, `enabled`; each host wraps it with its SDK. |
| `Section.tsx` | A titled section with a count and a grid. Uses only React. |

## Rules

**Only allowed imports.** Files here may import only relative specifiers
(`./`, `../`) that stay inside the shared folder, `react`,
`react/jsx-runtime` and the `shelf-core-ui/` build alias (its path must also
stay inside the shared folder). Everything else is refused.
`kiro-crew/ui/test/shared-imports.test.ts` parses each source with the
TypeScript compiler API and checks every module reference: imports,
exports, `import()`, `require()`, type imports, triple-slash references,
Vite's `import.meta.glob` (always refused) and `new URL(…, import.meta.url)`
assets. The Kiro Crew install test
(`kiro-crew/tests/test_cao_shelf_install_sh.py`) checks the bundle input hash.

**No host-specific words.** `kiro-crew/ui/test/shared/no-host-words.test.ts`
reads every source file (except the top-level `README.md` and the generated
top-level `types.ts`) and
fails if the text contains `Kiro Crew`, `kirocrew`, `kas backend`,
`claude backend`, `install.sh` or `Hermes` (case-insensitive). Text that
names a host product stays in the host's own source tree.

**Only `.ts`, `.tsx` and `.md` files.** `shared-imports.test.ts` also refuses any other file
in this folder (`.js`, `.mts`, `.cts`, `.d.ts`, `.json`, `.css` and so on),
so no file type can reach a host build without the import check reading it.

**Same ESLint safety rules as `src/`.** The Kiro Crew `npm run lint` lints
this directory with the same parser, `@eslint-react` recommended set, and
page safety rules (no `dangerouslySetInnerHTML`, no inline `style`, no
`target` on DOM elements). The config is `kiro-crew/ui/eslint.config.js`;
the lint script sets the working directory to `apps/cao-shelf/` so both
directories are within ESLint's base path.

`styles.ts` stays a TypeScript module that exports a CSS string. Converting it
to a `.css` file changes how the bundle loads styles and is deferred to a later
phase.

## How hosts import

Kiro Crew: a Vite `resolve.alias` maps the bare specifier `shelf-core-ui` to
this directory; a TypeScript `paths` entry does the same for `tsc`. The build
resolves the alias to file paths, so the shared sources are inlined into the
bundle like any other local module.

A `file:` dependency in `package.json` was rejected because
`bundledPackagesPlugin` (`scripts/shipped-packages.mjs`) treats `file:` deps
as linked packages and records them in the dependency security gate's shipped
set. These are plain source files, not an npm package.

## Hashing

`kiro-crew/ui/scripts/inputs_hash.py` includes these sources in the bundle
input hash. A change here makes the Kiro Crew bundle stale.
