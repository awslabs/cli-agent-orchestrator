import type { BacklogHold, BacklogNeed, BacklogOpenItem, BacklogOverview } from './api'

// What the Tasks page says about each backlog item: which part it belongs to, and
// why it is there, in words. All text written by people or agents stays plain text.

export interface TaskRow {
  id: string
  title: string
  /** What the user is asked, as its author wrote it. One command answers all of it. */
  asks?: string[]
  text: string
  /** Since when, in epoch ms; the page shows it as a duration. */
  since?: number | null
  late?: boolean
  agent?: BacklogOpenItem['agent']
  /** A command from the server, safe to copy, and what it does. */
  action?: string
  how?: string
}

export interface TaskParts { you: TaskRow[]; working: TaskRow[]; ready: TaskRow[]; waiting: TaskRow[] }

/** "40 min", "9 h" or "2 days". */
export function duration(ms: number): string {
  const minutes = Math.floor(ms / 60_000)
  if (minutes < 1) return 'less than 1 min'
  if (minutes < 60) return `${minutes} min`
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return `${hours} h`
  const days = Math.floor(hours / 24)
  return `${days} day${days === 1 ? '' : 's'}`
}

// A worker that CAO has lost sight of still holds its task, so it stays with the work.
const LOST_WORKER: Record<string, string> = {
  attempt_stale: 'No fresh news from its agent',
  attempt_unverified: 'CAO can’t tell if its agent still runs',
  attempt_conflict: 'Two agents have this task. One of them must stop',
}

const NEEDS: Record<string, { title?: string; text?: string; how: string }> = {
  approval_required: { how: 'Run this to say yes.' },
  person_accept: { how: 'If it is good, run this to say so. If not, tell your agent what to change.' },
  conductor_unbound: { title: 'No agent hands out the tasks', text: 'Tasks are ready, but the list has no conductor', how: 'Run this to choose the session whose agent hands out the tasks.' },
  wake_failing: { title: 'CAO can’t reach the conductor', text: 'Three messages in a row failed. Look at its terminal', how: 'Run this to see the messages. It changes nothing.' },
  wake_stalled: { title: 'The conductor doesn’t answer', text: 'Three messages waited too long. It may be busy or stuck', how: 'Run this to see the messages. It changes nothing.' },
  delivered_check_failing: { text: 'The work is delivered, but its check fails', how: 'Run this to end this try. The task can then start again.' },
  user_hold: { text: 'A question for you', how: 'Tell your agent the answer, then run this to let the task go on. The command takes no answer.' },
}

function workingRow(item: BacklogOpenItem, now: number): TaskRow {
  // Work starts when the task is assigned. Before that it is only reserved.
  const since = item.attempt?.assigned_at ?? item.attempt?.opened_at ?? item.since
  const row = { id: item.item_id, title: item.title }
  if (item.rule === 'attempt_reserved') return { ...row, text: `Taken ${duration(now - since)} ago, no agent has it yet` }
  if (item.agent) return { ...row, text: '', agent: item.agent, since }
  const text = LOST_WORKER[item.rule] ?? (item.rule === 'attempt_external' ? 'Worked on outside CAO' : 'An agent works on it')
  return { ...row, text, since }
}

function readyRow(item: BacklogOpenItem, now: number): TaskRow {
  const age = duration(now - (item.ready_since ?? item.since))
  const row = { id: item.item_id, title: item.title }
  if (!item.late) return { ...row, text: `Ready for ${age}${item.ask ? '. Its check asks for your OK' : ''}` }
  // In a dry run nothing was really offered, so only its age counts.
  const offered = item.late.reason === 'woken_not_started' && !item.late.simulated
  return { ...row, late: true, text: offered
    ? 'Late: offered to the conductor several times, and no agent has started it.'
    : `Late: ready for ${age}, and no agent has started it.` }
}

const GITHUB_WAIT = /^(pr|issue):([^:]+):(\d+):(merged|review|comment|closed)$/

function holdText(hold: BacklogHold, titles: Map<string, string>): string {
  const [, kind, repo, number, event] = GITHUB_WAIT.exec(hold.ref ?? '') ?? []
  if (kind) {
    const subject = `${kind === 'pr' ? 'pull request' : 'issue'} #${number} in ${repo}`
    if (event === 'merged') return `Waits until ${subject} is merged or closed`
    if (event === 'closed') return `Waits until ${subject} is closed`
    return `Waits for a ${event} on ${subject}`
  }
  if (hold.referenced_item_id) {
    const title = titles.get(hold.referenced_item_id)
    return title ? `Waits for the task “${title}”` : 'Waits for another task'
  }
  return `Waits for ${hold.who}: “${hold.ask}”`
}

const more = (count: number) => (count > 1 ? ` and ${count - 1} more` : '')

function waitingText(item: BacklogOpenItem, titles: Map<string, string>): string {
  const [pull] = item.pull_requests
  switch (item.rule) {
    case 'dependency_pending': return `Waits for the task “${item.dependencies[0]?.title}”${more(item.dependency_count)}`
    case 'active_hold': return item.holds[0] ? holdText(item.holds[0], titles) + more(item.hold_count) : 'Waits for an answer'
    case 'github_pending': return pull
      ? `Waits for pull request #${pull.pr} in ${pull.repo}${more(item.pull_requests.length)}: its merge or its checks`
      : 'Waits for a pull request'
    case 'ci_repo_wide': return 'Waits for automatic checks that also fail outside its pull request'
    case 'parked': return `Set aside: “${item.park_reason}”`
    case 'attempt_delivered': return 'The work is delivered, but its check has not passed yet'
    case 'source_unavailable': return 'CAO can’t tell if it may start: no fresh news from its source'
    case 'invalid_check': return 'CAO can’t tell when it is done: its check is not valid'
    default: return `Waits (${item.rule})`
  }
}

function approvalText(need: BacklogNeed): string {
  const { group, approves = 1, without_check, invalid_check, not_checked, no_group_command } = need
  const many = approves > 1
  // As `cao backlog needs-you` prints it: a hidden character shows as `?`.
  const name = group?.replace(/(?! )[\p{C}\p{Z}]/gu, '?')
  const start = `New${no_group_command || (name == null && not_checked) ? ` (${need.key})` : ''}${many ? `, and ${approves - 1} more` : ''}${name != null ? ` in the group “${name}”` : ''}`
  const unseen = not_checked ? `. CAO has not looked at ${without_check ? 'the other checks' : many ? 'their checks' : 'its check'} yet, because too many wait` : ''
  // The server refuses to approve a task that has no valid check, and with it the whole group.
  if (without_check) return `${start}, but “${without_check}” (${need.without_check_key}) has no check that says when it is done. Add one with cao backlog set-check, then you can say yes${unseen}`
  if (invalid_check) return `${start}, but the check of “${invalid_check}” (${need.invalid_check_key}) is no longer valid. Set a new one with cao backlog set-check, then you can say yes`
  if (no_group_command) return `${start}. CAO gives no command for a group name with special characters. In a terminal, approve ${many ? 'each task by its key' : 'the task by its key'} with cao backlog approve${unseen}`
  if (unseen) return `${start}${unseen}`
  if (name == null) return `${start}. It can start after your yes`
  return `${start}. Your yes approves ${many ? 'them, and their checks stay as they are' : 'it, and its check stays as it is'} now. A task that waits for something else still waits`
}

type TaskNeed = BacklogNeed & {
  ready_count?: number
  cancelled_prerequisite?: string
}

function needRow(need: TaskNeed, open: BacklogOpenItem[]): TaskRow {
  const known = NEEDS[need.reason]
  const item = need.item_id ? open.find(entry => entry.item_id === need.item_id) : undefined
  const asks = need.asks ?? (need.ask ? [need.ask] : [])
  const all = asks.length > 1 ? `all ${asks.length} questions` : ''
  let text = need.reason === 'approval_required' ? approvalText(need)
    : need.reason === 'person_accept' ? `${item?.rule === 'attempt_delivered' ? 'The work is delivered. ' : ''}It needs your OK${all && `, one for ${all}`}`
    : known?.text ?? 'It waits for you'
  if (need.reason === 'conductor_unbound' && need.ready_count === 0) {
    text = 'No tasks are ready, and the list has no conductor'
  }
  if (need.reason === 'dependency_cancelled') {
    const prerequisite = need.cancelled_prerequisite
    text = prerequisite ? `The prerequisite “${prerequisite}” was cancelled` : 'A prerequisite was cancelled'
  }
  const yes = need.group != null ? 'Run this to say yes to the whole group.' : known?.how
  return {
    id: need.id,
    title: known?.title ?? need.title ?? 'Something needs you',
    asks,
    text: item?.late ? `${text}. It is late` : text,
    late: Boolean(item?.late),
    since: Date.parse(need.waiting_since),
    action: need.action,
    how: all ? `This answers ${all}. If all of it is good, run this to say so. If not, tell your agent what to change.`
      : need.reason !== 'approval_required' ? known?.how
        : need.not_checked ? `${yes} CAO looks at the checks then, and approves nothing if one is not valid.` : yes,
  }
}

/** Each open task once, in the first part that fits. */
export function taskParts({ needs_you: asked, open }: BacklogOverview, now: number): TaskParts {
  // New tasks come after questions.
  const isNew = (need: BacklogNeed) => Number(need.reason === 'approval_required')
  const taken = new Set(asked.map(need => need.item_id))
  const titles = new Map(open.map(item => [item.item_id, item.title]))
  const parts: TaskParts = { you: [...asked].sort((a, b) => isNew(a) - isNew(b)).map(need => needRow(need, open)), working: [], ready: [], waiting: [] }
  for (const item of open) {
    if (taken.has(item.item_id) || item.rule === 'approval_required') continue
    if (item.state === 'working' || item.rule in LOST_WORKER) parts.working.push(workingRow(item, now))
    else if (item.state === 'ready') parts.ready.push(readyRow(item, now))
    else parts.waiting.push({ id: item.item_id, title: item.title, text: waitingText(item, titles), since: item.since })
  }
  parts.ready.sort((a, b) => Number(b.late ?? false) - Number(a.late ?? false))
  return parts
}
