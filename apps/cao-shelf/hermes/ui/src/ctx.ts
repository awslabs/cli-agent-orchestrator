import type { PluginRest } from './api'

export interface HermesPluginCtx {
  rest: PluginRest
  setInterval: (fn: () => void, ms: number) => () => void
  register: (contribution: Record<string, unknown>) => void
}

let _ctx: HermesPluginCtx | null = null

export function setCtx(ctx: HermesPluginCtx): void { _ctx = ctx }
export function getCtx(): HermesPluginCtx { return _ctx! }
export function ctxSetInterval(fn: () => void, ms: number) { return _ctx!.setInterval(fn, ms) }
