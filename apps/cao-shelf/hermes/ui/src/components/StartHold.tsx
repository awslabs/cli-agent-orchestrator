import { Button } from '@hermes/plugin-sdk'
import { MACHINE_TEXT } from 'shelf-core-ui/logic/machines'
import { heldReason, startAnyway, useStarts } from '../starts'

/** Why Start on a route is off while a Start that may have gone to its CAO is not resolved
 *  (`starts.ts`), and nothing while it is on. Once that Start's time ran out and the read of its CAO
 *  since was not complete, the user who checked the shelf can end the hold (pr-review F2). */
export function StartHold({ connection, profile, id }: { connection: string | null; profile: string | null; id: string }) {
  useStarts()
  const why = heldReason(connection, profile)
  if (why === null) return null
  return (
    <div className="text-(--ui-text-secondary)" data-start-held={id}>
      {why}
      {why === MACHINE_TEXT.startIncomplete && connection !== null ? (
        <>
          {' '}
          <Button variant="outline" size="sm" onClick={() => startAnyway(connection, profile)}>{MACHINE_TEXT.startAnyway}</Button>
        </>
      ) : null}
    </div>
  )
}
