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
| `Section.tsx` | A titled section with a count and a grid. Uses only React. |

## Rule

No host SDK import. Files here must not import `@kirocrew/*`, `lucide-react`,
`@tanstack/*` or any other host-specific package. A test in the Kiro Crew App
(`tests/test_cao_shelf_install_sh.py`) and the shelf-core tests
(`tests/test_cao_shelf_shared_ui.py`) grep every source file for banned
patterns.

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
