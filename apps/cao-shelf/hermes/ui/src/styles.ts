// The shared page stylesheet (shelf-core/ui/styles.ts, the one Kiro Crew uses) on the Hermes theme.
//
// The shared sheet reads host tokens such as --text, --muted, --card and --border. Hermes paints its
// kit with tokens of its own, some of them with the same names but another meaning (a muted fill, not
// a muted text colour), so the sheet's names are not set on the Hermes page. Every `var(--name)` in the
// shared sheet is read here as `var(--cs-name)`, and the --cs- tokens are set on the page root and on
// each dialog body from the Hermes text and stroke colours. Status hues are mid tones with tints mixed
// from them, so they read on the light and the dark theme alike; text stays the Hermes text colour.
import { CSS } from 'shelf-core-ui/styles'

const TOKENS = `
.cs-root,.cs-dlg{
--cs-text:var(--ui-text-primary,currentColor);
--cs-text-strong:var(--ui-text-primary,currentColor);
--cs-muted:var(--ui-text-tertiary,currentColor);
--cs-border:var(--ui-stroke-secondary,color-mix(in srgb,currentColor 20%,transparent));
--cs-border-strong:color-mix(in srgb,var(--cs-text) 35%,transparent);
--cs-card:transparent;
--cs-bg:transparent;
--cs-bg-elevated:transparent;
--cs-bg-hover:color-mix(in srgb,var(--cs-text) 7%,transparent);
--cs-ok:#16a34a;
--cs-warn:#d97706;
--cs-danger:#dc2626;
--cs-info:#2563eb;
--cs-accent:var(--cs-info);
--cs-accent-subtle:color-mix(in srgb,var(--cs-info) 14%,transparent);
--cs-warn-subtle:color-mix(in srgb,var(--cs-warn) 12%,transparent);
--cs-danger-subtle:color-mix(in srgb,var(--cs-danger) 12%,transparent);
--cs-warn-text:var(--cs-text);
--cs-danger-text:var(--cs-danger);
--cs-radius-md:4px;
--cs-radius-lg:6px;
--cs-shadow-sm:0 0 #0000;
--cs-mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}`

// What the Kiro Crew kit draws (the Card edge, the ErrorNotice box, the Skeleton) and the Hermes kit
// has no component for.
const HERMES = `
.cs-root{color:var(--cs-text)}
.cs-card{border:1px solid var(--cs-border);border-radius:var(--cs-radius-lg)}
.cs-head-row{display:flex;flex-wrap:wrap;align-items:flex-start;justify-content:space-between;gap:8px}
.cs-title{display:flex;align-items:center;gap:8px;margin:0;font-size:16px;font-weight:600;color:var(--cs-text-strong)}
.cs-sub{margin:2px 0 0;font-size:13px;color:var(--cs-muted)}
.cs-alert{padding:8px 10px;border-radius:var(--cs-radius-md);background:var(--cs-danger-subtle);border-left:3px solid var(--cs-danger);font-size:13px;color:var(--cs-text);display:flex;flex-direction:column;gap:6px;align-items:flex-start}
.cs-alert>b{font-weight:600}
.cs-skel{background:var(--cs-bg-hover)}
.cs-empty{display:flex;flex-direction:column;align-items:flex-start;gap:8px;padding:8px 0}
.cs-select{background:transparent;color:var(--cs-text);border:1px solid var(--cs-border);border-radius:var(--cs-radius-md);padding:6px 8px;font:inherit}
.cs-select option{color:initial}
`

export const HERMES_CSS = TOKENS + CSS.replace(/var\(--/g, 'var(--cs-') + HERMES
