import { Button } from '@hermes/plugin-sdk'
import { MACHINE_TEXT } from '../shared/machines'
import { heldReason, startAnyway, useStarts } from '../starts'

/** Why Start on a machine is off while a Start sent to it is not resolved (`starts.ts`), and
 *  nothing while it is on. No read ends that hold: once that Start's time ran out and the machine
 *  read CAO after that, on its own clock, the user who checked the shelf ends it (pr-review F2,
 *  Copilot 5065981858). A machine whose answers carry no clock says how to end it instead. */
export function StartHold({ connection, id }: { connection: string | null; id: string }) {
  useStarts()
  const why = heldReason(connection)
  if (why === null) return null
  return (
    <div className="text-(--ui-text-secondary)" data-start-held={id}>
      {why}
      {why === MACHINE_TEXT.startCheck && connection !== null ? (
        <>
          {' '}
          <Button variant="outline" size="sm" onClick={() => startAnyway(connection)}>{MACHINE_TEXT.startAnyway}</Button>
        </>
      ) : null}
    </div>
  )
}
