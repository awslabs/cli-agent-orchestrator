import { useSlow } from './outbox'

/** The words of what is still on its way, and the warning on a text that may have arrived. */
export function OutboxLines({ sending, unsure }: { sending: string; unsure: boolean }) {
  return (
    <>
      {useSlow(sending) && (
        <div role="status" className="bg-gray-800 px-3 py-2 text-sm text-gray-200">
          <p className="line-clamp-2 break-words">Still sending: “{sending}”</p>
          <p className="text-gray-400">The terminal waits a moment after someone types in it.</p>
        </div>
      )}
      {unsure && (
        <p role="alert" className="bg-amber-950 px-3 py-2 text-sm text-amber-100">
          This may have arrived already. Look at the terminal before you send it again.
        </p>
      )}
    </>
  )
}
