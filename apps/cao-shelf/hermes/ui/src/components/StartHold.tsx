import { Button } from '@hermes/plugin-sdk'
import { MACHINE_TEXT } from '../shared/machines'
import { heldReason, startAnyway, useStarts } from '../starts'

/** Why Start on a machine is off while a Start sent to it is not resolved (`starts.ts`), and
 *  nothing while it is on. Once that Start's time ran out and the read since could not end its hold
 *  (its route's read was not complete, or a complete read came through another route), the user
 *  who checked the shelf can end it (pr-review F2). */
export function StartHold({ connection, id }: { connection: string | null; id: string }) {
  useStarts()
  const why = heldReason(connection)
  if (why === null) return null
  return (
    <div className="text-(--ui-text-secondary)" data-start-held={id}>
      {why}
      {why === MACHINE_TEXT.startIncomplete && connection !== null ? (
        <>
          {' '}
          <Button variant="outline" size="sm" onClick={() => startAnyway(connection)}>{MACHINE_TEXT.startAnyway}</Button>
        </>
      ) : null}
    </div>
  )
}
