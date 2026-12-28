export const DELIVERY: Record<string, string> = {
  delivered: 'Message delivered to the conductor of {name}.',
  pending: 'Message queued: the conductor of {name} is busy and CAO will deliver it when it is idle.',
  failed: 'CAO could not deliver the message to the conductor of {name}.',
  unknown: 'CAO accepted the message for {name}; its delivery could not be confirmed.',
}

export function deliveryText(delivery: string, name: string): string {
  const tpl = DELIVERY[delivery] ?? DELIVERY.unknown
  return tpl.replace('{name}', name)
}
