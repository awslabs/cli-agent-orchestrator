import { useEffect, useRef, useState } from 'react'
import { api, errorDetailText, type ApiError, type BacklogOverview } from '../api'
import { usePoller } from '../hooks/usePoller'
import { parseRoute, routeHash } from '../router'
import { duration, taskParts, type TaskRow } from '../tasksModel'
import { copyText } from './workflow/runPageParts'

// The Tasks page: the backlog of one workplace in five parts, from "what waits for
// me?" to "what was done lately?". It only reads. A refresh is one call, however many
// tasks there are, so all five parts show the same moment.

// The server renews the list every 5 minutes, or 2 seconds after a change.
const REFRESH_MS = 30_000
// The server's own limit for an old list.
const OLD_MS = 10 * 60_000
const ROWS = 5
const CHOICE_KEY = 'cao.tasks.workplace'

interface Notice { title: string; text: string; command?: string }

const OFF: Notice = { title: 'The task list is off', text: 'Turn it on in a terminal, in your project folder. Then restart cao-server.', command: 'cao workplace init demo' }
const TASKS_OFF: Notice = { title: 'The task list needs one more setting', text: 'Set tasks.enabled to true and restart cao-server.' }
const NOT_DIRECT: Notice = { title: 'Your tasks can’t be shown here', text: 'CAO shows the task list only to a browser that connects directly to the computer it runs on. You came through a proxy or another address. Your tasks are safe. Open this page on that computer, or connect to it with an SSH tunnel.' }
const NO_ACCESS: Notice = { title: 'Your login can’t read tasks', text: 'Ask the person who runs this CAO server for read access, or check your token in Settings.' }
const OLDER: Notice = { title: 'This CAO server is older than this page', text: 'Update CAO to see your tasks here.' }
const NO_WORKPLACE: Notice = { title: 'No task list yet', text: 'A task list belongs to a project folder. Open a terminal in that folder and run this:', command: 'cao workplace init demo' }

function statusOf(error: unknown): number | undefined {
  return (error as ApiError | null)?.status
}

function refusal(error: unknown): Notice | null {
  const status = statusOf(error)
  if (status === 403 && /direct local/.test((error as ApiError).detail ?? '')) return NOT_DIRECT
  return status === 401 || status === 403 ? NO_ACCESS : null
}

function errorText(error: unknown): string {
  const status = statusOf(error)
  if (!status) return 'CAO didn’t answer.'
  return `CAO answered with an error (${status}: ${errorDetailText(error as ApiError) ?? 'no details'}).`
}

function savedChoice(): string | null {
  try { return localStorage.getItem(CHOICE_KEY) } catch { return null }
}

const hidden = () => document.visibilityState === 'hidden'

export function TasksPanel({ onOpenAgent }: { onOpenAgent: (id: string) => void }) {
  // Set once the backlog is known to be on.
  const [workplaces, setWorkplaces] = useState<string[] | null>(null)
  const [choice, setChoice] = useState(savedChoice)
  const [list, setList] = useState<BacklogOverview | null>(null)
  const [notice, setNotice] = useState<Notice | null>(null)
  const [error, setError] = useState<unknown>(null)
  const latestChoice = useRef(choice)
  latestChoice.current = choice

  // Null when the page was hidden meanwhile: a hidden page asks for nothing more.
  const find = async (): Promise<Notice | string[] | null> => {
    // Status goes first: 404 there means the backlog is off, on any server. Only a server
    // that has it on, but no list of workplaces, is too old for this page.
    const status = await api.getBacklogStatus().catch(e => {
      if (statusOf(e) === 404) return null
      throw e
    })
    if (!status) return OFF
    if (status.mode !== 'effective') return TASKS_OFF
    if (hidden()) return null
    const found = await api.listBacklogWorkplaces().catch(e => {
      if ([404, 405].includes(statusOf(e) ?? 0)) return null
      throw e
    })
    if (!found) return OLDER
    if (found.workplaces.length === 0) return NO_WORKPLACE
    return hidden() ? null : found.workplaces.map(entry => entry.slug)
  }

  const read = async (known: string[]) => {
    const wanted = latestChoice.current
    const overview = await api.getBacklogOverview(wanted && known.includes(wanted) ? wanted : known[0])
    // The user chose another workplace meanwhile; its own read follows.
    if (latestChoice.current === wanted) setList(overview)
  }

  const load = async () => {
    try {
      let known = workplaces
      if (known) {
        try {
          await read(known)
        } catch (e) {
          // The server restarted with other settings: look again from the start.
          if (statusOf(e) !== 404) throw e
          known = null
          setWorkplaces(null)
          if (hidden()) return
        }
      }
      if (!known) {
        const found = await find()
        if (!found) return
        if ('title' in found) { setList(null); setNotice(found); setError(null); return }
        await read(found)
        setWorkplaces(found)
      }
      setNotice(null)
      setError(null)
    } catch (e) {
      const refused = refusal(e)
      if (refused) setList(null)
      setNotice(refused)
      setError(e)
      throw e
    }
  }
  const { refresh } = usePoller(load, REFRESH_MS)

  const first = useRef(true)
  useEffect(() => {
    if (first.current) { first.current = false; return }
    refresh()
  }, [choice, refresh])

  const choose = (slug: string) => {
    try { localStorage.setItem(CHOICE_KEY, slug) } catch { /* the choice then lasts until a reload */ }
    setList(null)
    setChoice(slug)
  }

  const known = workplaces ?? []
  const selected = choice && known.includes(choice) ? choice : known[0]
  return (
    <div className="space-y-5">
      {known.length > 1 && !notice && (
        <select aria-label="Workplace" value={selected} onChange={event => choose(event.target.value)}
          className="min-h-11 w-full rounded-lg border border-gray-700 bg-gray-800 px-3 text-sm text-gray-200 lg:w-64">
          {known.map(slug => <option key={slug} value={slug}>{slug}</option>)}
        </select>
      )}
      {notice ? <NoticeBox {...notice} />
        : list ? <Tasks overview={list} error={error} onOpenAgent={onOpenAgent} />
        : error ? <NoticeBox title="The task list couldn’t be read" text={`${errorText(error)} The page keeps trying.`} />
        : <p className="text-sm text-gray-400">Loading…</p>}
    </div>
  )
}

function NoticeBox({ title, text, command }: Notice) {
  return (
    <div className="max-w-2xl space-y-2 rounded-xl border border-gray-800 bg-gray-900/60 p-5">
      <h2 className="text-lg font-semibold text-white">{title}</h2>
      <p className="text-base text-gray-300">{text}</p>
      {command && <Command text={command} />}
    </div>
  )
}

function Tasks({ overview, error, onOpenAgent }: { overview: BacklogOverview; error: unknown; onOpenAgent: (id: string) => void }) {
  const now = Date.now()
  const parts = taskParts(overview, now)
  const { you, working, ready, waiting } = parts
  const done: TaskRow[] = overview.done.map(item => ({ id: item.item_id, title: item.title, text: `${duration(now - item.done_at)} ago` }))
  const late = (rows: TaskRow[]) => {
    const count = rows.filter(row => row.late).length
    return count ? ` (${count} ${count === 1 ? 'is' : 'are'} late)` : ''
  }
  const at = overview.computed_at
  const age = at === null ? 0 : now - at
  const clock = at === null ? '' : new Date(at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })

  const warning = error
    ? { title: statusOf(error) ? errorText(error) : 'No connection to CAO.', text: `You see the list from ${clock || 'before'}. The page keeps trying.` }
    : age > OLD_MS
      ? { title: `This list is ${duration(age)} old.`, text: 'CAO normally updates it every 5 minutes. What you see may have changed.' }
      : null

  const banner = warning && (
    <div role="status" className="rounded-xl border border-amber-700 bg-amber-950/40 px-4 py-3 text-sm text-amber-200">
      <p className="font-semibold">{warning.title}</p>
      <p>{warning.text}</p>
    </div>
  )

  if (Object.values(overview.counts).every(count => !count)) {
    return (
      <>
        {banner}
        <NoticeBox title="No tasks yet" text="This list is empty. Ask your agent to add a task, or try one in a terminal. This one is done when your project folder has a file hello.txt."
          command={`cao backlog add first:hello --workplace ${overview.workplace} --title "Write hello.txt" --check '{"kind":"artifact_present@1","path":"hello.txt"}'`} />
      </>
    )
  }
  const things = (count: number, one: string, many: string) => `${count} ${count === 1 ? one : many}`
  return (
    <>
      {banner}
      <div>
        <p className="text-lg text-white">
          {you.length ? `${things(you.length, 'thing waits', 'things wait')} for you${late(you)}.` : 'Nothing waits for you.'}
          {` ${things(working.length, 'task is', 'tasks are')} being worked on, ${ready.length} can start${late(ready)}, ${things(waiting.length, 'waits', 'wait')} for something else.`}
        </p>
        {at !== null && <p className="text-sm text-gray-400">{`List from ${clock}, ${duration(age)} ago`}</p>}
        {overview.open_truncated && <p className="text-sm text-amber-200">There are more open tasks than this page shows. In a terminal, <code>cao backlog list --workplace {overview.workplace}</code> lists all tasks, 100 at a time. For the next 100, add <code>--after=</code> and the “Next cursor” that it prints.</p>}
      </div>
      <Part name="Waits for you" rows={you} empty="Nothing waits for you. Enjoy your coffee." highlight onOpenAgent={onOpenAgent} />
      <div className="grid gap-5 lg:grid-cols-2">
        <div className="min-w-0 space-y-5">
          <Part name="Being worked on" rows={working} empty="No agent works on a task now." onOpenAgent={onOpenAgent} />
          <Part name="Can start now" rows={ready} empty="No task is ready to start." onOpenAgent={onOpenAgent} />
        </div>
        <div className="min-w-0 space-y-5">
          <Part name="Waits for something else" rows={waiting} empty="No task waits for something else." onOpenAgent={onOpenAgent} />
          <Part name="Done lately" rows={done} total={overview.counts.done ?? 0} empty="No task is done yet." onOpenAgent={onOpenAgent} />
        </div>
      </div>
    </>
  )
}

interface PartProps {
  name: string
  rows: TaskRow[]
  empty: string
  /** The full number, when the rows are only the last ones. */
  total?: number
  highlight?: boolean
  onOpenAgent: (id: string) => void
}

function Part({ name, rows, empty, total = rows.length, highlight, onOpenAgent }: PartProps) {
  const [all, setAll] = useState(false)
  const shown = all ? rows : rows.slice(0, ROWS)
  return (
    <section aria-label={name}>
      <h2 className="mb-2 flex items-center gap-2 px-0.5 text-sm font-semibold text-gray-300">
        {name}
        {total > 0 && <span className={`rounded-full px-2 py-0.5 text-xs text-white ${highlight ? 'bg-emerald-600' : 'bg-gray-700'}`}>{total}</span>}
      </h2>
      <div className={`overflow-hidden rounded-xl border bg-gray-900/60 ${highlight ? 'border-emerald-800' : 'border-gray-800'}`}>
        {rows.length === 0 ? <p className="px-4 py-3 text-base text-gray-300">{empty}</p> : (
          <ul className="divide-y divide-gray-800">
            {shown.map(row => <Row key={row.id} row={row} onOpenAgent={onOpenAgent} />)}
          </ul>
        )}
        {rows.length > shown.length && (
          <button type="button" onClick={() => setAll(true)} className="min-h-11 w-full border-t border-gray-800 px-4 text-left text-sm text-emerald-400">
            {total > rows.length ? 'Show the last' : 'Show all'} {rows.length}
          </button>
        )}
      </div>
    </section>
  )
}

function Row({ row, onOpenAgent }: { row: TaskRow; onOpenAgent: (id: string) => void }) {
  const age = row.since ? `for ${duration(Date.now() - row.since)}` : ''
  return (
    <li className={`px-4 py-3 ${row.action ? 'gap-5 lg:grid lg:grid-cols-2 lg:items-center' : ''}`}>
      <div className="min-w-0 wrap-anywhere">
        <p className="text-base font-medium text-gray-100">{row.title}</p>
        {row.asks?.map(ask => <p key={ask} className="text-base text-gray-200">{ask}</p>)}
        {/* Names are shown exactly as they are; a line break is still one space. */}
        <p className={`whitespace-break-spaces text-sm ${row.late ? 'text-amber-300' : 'text-gray-400'}`}>
          {row.agent ? <AgentLink agent={row.agent} onOpenAgent={onOpenAgent} /> : row.text.replace(/[\n\r]+/g, ' ')}
          {age && ` · ${age}`}
        </p>
      </div>
      {row.action && (
        <div className="mt-2 min-w-0 lg:mt-0">
          {row.how && <p className="mb-1 text-sm text-gray-300">{row.how}</p>}
          <Command text={row.action} label={row.title} />
        </div>
      )}
    </li>
  )
}

function AgentLink({ agent, onOpenAgent }: { agent: NonNullable<TaskRow['agent']>; onOpenAgent: (id: string) => void }) {
  const name = agent.profile || 'An agent'
  const hash = routeHash({ kind: 'agent', id: agent.terminal_id })
  // Only an id that the router accepts becomes a link.
  if (parseRoute(hash)?.kind !== 'agent') return <>{name}</>
  return (
    <a href={hash} className="text-emerald-400 underline underline-offset-2"
      onClick={event => { event.preventDefault(); onOpenAgent(agent.terminal_id) }}>{name}</a>
  )
}

function Command({ text, label }: { text: string; label?: string }) {
  const [state, setState] = useState<'Copy' | 'Copied' | 'Not copied'>('Copy')
  useEffect(() => {
    if (state === 'Copy') return
    const timer = setTimeout(() => setState('Copy'), 3000)
    return () => clearTimeout(timer)
  }, [state])
  return (
    <div className="flex overflow-hidden rounded-lg border border-gray-700 bg-[#0b0d13]">
      <code className="min-w-0 flex-1 self-center overflow-x-auto whitespace-pre px-3 py-2 font-mono text-sm text-gray-300 select-all">{text}</code>
      <button type="button" aria-label={`Copy the command${label ? ` for ${label}` : ''}`}
        onClick={async () => setState(await copyText(text) ? 'Copied' : 'Not copied')}
        className="min-h-11 shrink-0 bg-gray-800 px-4 text-sm font-medium text-gray-200 hover:bg-gray-700">
        <span aria-live="polite">{state}</span>
      </button>
    </div>
  )
}
