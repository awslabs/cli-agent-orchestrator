import type { ShelfError } from './api'

/** Fixed sentences for relay failures that name no host product. Each host spreads these into its
 *  own full map and adds the host-specific entries (gateway_unavailable, gateway_refused, etc.). */
export const NEUTRAL_SENTENCES: Partial<Record<ShelfError['code'], string>> = {
  no_conductor: 'This session has no conductor, so there is nothing to remote control.',
  relay_exists: 'This session already has an active relay.',
  risk_not_acknowledged: 'Remote control was not set up: accept the stated risk first.',
  not_found: 'That session or relay is gone. Wait for the next refresh.',
  conflict_changed: 'That relay is no longer active. Press Remote control to start a new one.',
  cao_unreachable: 'CAO is not reachable, so the session could not be checked.',
  cao_timeout: 'CAO did not answer in time. Try again.',
  invalid_request: 'The request was refused as invalid.',
  backend_unreachable: 'Cannot reach the CAO Shelf backend.',
}

/** Format a relay error as a one-line sentence. `sentences` is the host's full map (neutral +
 *  host-specific entries); the backend's own text is never shown for codes that have a sentence. */
export function relayErrorText(e: ShelfError, sentences: Partial<Record<ShelfError['code'], string>>): string {
  const gw = e.detail?.gateway_code
  const code = typeof gw === 'string' && /^[a-z0-9_]{1,64}$/.test(gw) ? `${e.code} (${gw})` : e.code
  const sentence = sentences[e.code]
  if (sentence) return `${code}: ${sentence}`
  // other codes come from the Start path, whose messages the backend writes itself (never CAO text)
  return `${code}: ${e.message || 'The relay was not created.'}`
}
