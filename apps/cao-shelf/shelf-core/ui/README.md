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

## Rules

**Only allowed imports.** Files here may import only relative specifiers
(`./`, `../`), `react`, `react/jsx-runtime` and the `shelf-core-ui/` build
alias. Everything else is refused. `shelf-core/tests/test_cao_shelf_shared_ui.py`
scans every source file for all import forms (static, dynamic `import()`,
`require()`, `export … from`, multiline, template literals). The Kiro Crew
install test (`kiro-crew/tests/test_cao_shelf_install_sh.py`) checks the
bundle input hash.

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
