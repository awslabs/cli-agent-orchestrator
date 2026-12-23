import type { ShelfError } from './api'

export const SENTENCES: Partial<Record<ShelfError['code'], string>> = {
  no_conductor: 'This session has no conductor, so there is nothing to remote control.',
  relay_exists: 'This session already has an active relay.',
  risk_not_acknowledged: 'Remote control was not set up: accept the stated risk first.',
  relay_cao_mismatch: "The remote-control agent was installed for another CAO address. Run install.sh again with --cao-url set to this page's CAO address.",
  gateway_unavailable: 'CAO Shelf could not reach Kiro Crew to set up the relay chat. Try again in a moment.',
  gateway_refused: 'Kiro Crew refused to create the relay chat.',
  not_found: 'That session or relay is gone. Wait for the next refresh.',
  conflict_changed: 'That relay is no longer active. Press Remote control to start a new one.',
  cao_unreachable: 'CAO is not reachable, so the session could not be checked.',
  cao_timeout: 'CAO did not answer in time. Try again.',
  invalid_request: 'The request was refused as invalid.',
  backend_unreachable: 'Cannot reach the CAO Shelf backend.',
}

export function relayErrorText(e: ShelfError): string {
  const gw = e.detail?.gateway_code
  const code = typeof gw === 'string' && /^[a-z0-9_]{1,64}$/.test(gw) ? `${e.code} (${gw})` : e.code
  const sentence = SENTENCES[e.code]
  if (sentence) return `${code}: ${sentence}`
  return `${code}: ${e.message || 'The relay was not created.'}`
}
