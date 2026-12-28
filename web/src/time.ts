const HAS_ZONE = /(?:[zZ]|[+-]\d\d:?\d\d)$/

export function parseServerTime(value: string): Date {
  return new Date(HAS_ZONE.test(value) ? value : value + 'Z')
}

export function formatRelativeTime(value: string | null | undefined, minimumSeconds = 0): string {
  if (!value) return ''
  const seconds = Math.floor((Date.now() - parseServerTime(value).getTime()) / 1000)
  if (!Number.isFinite(seconds) || (minimumSeconds > 0 && seconds < minimumSeconds)) return ''
  if (seconds < 0) return 'just now'
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours}h ago`
  return `${Math.floor(hours / 24)}d ago`
}
