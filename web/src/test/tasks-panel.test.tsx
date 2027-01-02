import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { TasksPanel } from '../components/TasksPanel'
import backlog from '../../e2e/fixtures/backlog.json'

type Answer = { status?: number; body?: unknown } | Error
type Answers = Record<string, Answer>

const BASE: Answers = {
  '/backlog/status': { body: backlog.status },
  '/backlog/workplaces': { body: backlog.workplaces },
  '/backlog/workplaces/demo/overview': { body: backlog.overview },
}
let calls: string[] = []
let answers: Answers = {}

function serve(changes: Answers = {}) {
  answers = { ...BASE, ...changes }
  vi.stubGlobal('fetch', vi.fn(async (url: string, options?: RequestInit) => {
    calls.push(`${options?.method ?? 'GET'} ${url}`)
    const answer = answers[url] ?? { status: 404, body: { detail: 'Not Found' } }
    if (answer instanceof Error) throw answer
    const status = answer.status ?? 200
    return { ok: status < 400, status, statusText: 'x', json: async () => answer.body, text: async () => JSON.stringify(answer.body) }
  }))
}

const flush = () => act(async () => { await vi.advanceTimersByTimeAsync(0) })

async function open(changes: Answers = {}, onOpenAgent = vi.fn()) {
  serve(changes)
  render(<TasksPanel onOpenAgent={onOpenAgent} />)
  await flush()
  return onOpenAgent
}

const OVERVIEW = '/backlog/workplaces/demo/overview'
const overview = (changes: object) => ({ body: { ...backlog.overview, ...changes } })
const part = (name: string) => within(screen.getByRole('region', { name: new RegExp(`^${name}`) }))
const rows = (name: string) => part(name).queryAllByRole('listitem').map(row => row.textContent ?? '')
const row = (name: string, title: string) => rows(name).find(text => text.includes(title)) ?? ''

beforeEach(() => {
  calls = []
  localStorage.clear()
  vi.useFakeTimers()
  vi.setSystemTime(backlog.now)
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('the five parts', () => {
  it('sums up the work in one sentence', async () => {
    await open()
    expect(screen.getByText('3 things wait for you. 4 tasks are being worked on, 2 can start (1 is late), 4 wait for something else.')).toBeInTheDocument()
    expect(screen.getByText(/^List from .*, 1 min ago$/)).toBeInTheDocument()
  })

  it('says what waits for the user, with the ask and the command', async () => {
    await open()
    expect(rows('Waits for you')).toHaveLength(3)
    const text = row('Waits for you', 'Choose the text')
    expect(text).toContain('Which text do you like more, A or B?')
    expect(text).toContain('for 17 h')
    expect(text).toContain('cao backlog release --workplace demo login:error-text 4f1c09d2a7b35e68')
    expect(row('Waits for you', 'Check the new start page')).toContain('Is everything easy to read?')
    expect(row('Waits for you', 'Check the new start page')).toContain('The work is delivered. It needs your OK')
    expect(row('Waits for you', 'Write the release notes')).toContain('New, and 1 more in the group “release”')
  })

  it('says beside each command what it does', async () => {
    await open()
    expect(row('Waits for you', 'Choose the text')).toContain('Tell your agent the answer, then run this to let the task go on. The command takes no answer.')
    expect(row('Waits for you', 'Check the new start page')).toContain('If it is good, run this to say so. If not, tell your agent what to change.')
    expect(row('Waits for you', 'Write the release notes')).toContain('Run this to say yes to the whole group.')
  })

  it.each([
    ['approval_required', 'Run this to say yes.'],
    ['delivered_check_failing', 'Run this to end this try. The task can then start again.'],
    ['conductor_unbound', 'Run this to choose the session whose agent hands out the tasks.'],
    ['wake_failing', 'Run this to see the messages. It changes nothing.'],
    ['wake_stalled', 'Run this to see the messages. It changes nothing.'],
  ])('says what the command for %s does', async (reason, text) => {
    const need = { kind: 'backlog_item', id: 'n', item_id: 'i-dark', waiting_since: '2026-12-28T22:10:00+00:00', reason, action: 'cao backlog x' }
    await open({ [OVERVIEW]: overview({ needs_you: [need] }) })
    expect(rows('Waits for you')[0]).toContain(text)
  })

  it('shows a missing conductor when no tasks are ready', async () => {
    const need = {
      id: 'missing-conductor', reason: 'conductor_unbound', waiting_since: '2026-12-28T22:10:00+00:00',
      ready_count: 0, action: 'cao conductor backlog set --workplace demo',
    }
    const waiting = backlog.overview.open.filter(item => item.item_id === 'i-text')
    await open({ [OVERVIEW]: overview({ needs_you: [need], counts: { waiting: 1 }, open: waiting }) })
    const text = row('Waits for you', 'No agent hands out the tasks')
    expect(text).toContain('No tasks are ready, and the list has no conductor')
    expect(text).toContain(need.action)
  })

  it('names the cancelled prerequisite in the task that waits for you', async () => {
    const need = {
      id: 'blocked-task', reason: 'dependency_cancelled', waiting_since: '2026-12-28T22:10:00+00:00',
      item_id: 'i-text', title: 'Choose the text for the login error', cancelled_prerequisite: 'login:choose-style',
      action: 'cao backlog undepend --workplace demo login:error-text login:choose-style',
    }
    await open({ [OVERVIEW]: overview({ needs_you: [need] }) })
    const text = row('Waits for you', 'Choose the text')
    expect(text).toContain('The prerequisite “login:choose-style” was cancelled')
    expect(text).toContain(need.action)
  })

  it.each([
    ['a task with no check', { without_check: 'Tag it', without_check_key: 'release:tag' }, '“Tag it” (release:tag) has no check that says when it is done. Add one with cao backlog set-check'],
    ['a check that is no longer valid', { invalid_check: 'Tag it', invalid_check_key: 'release:tag' }, 'the check of “Tag it” (release:tag) is no longer valid. Set a new one with cao backlog set-check'],
    ['no check, and others it did not look at', { without_check: 'Tag it', without_check_key: 'release:tag', not_checked: true }, 'New, and 1 more in the group “release”, but “Tag it” (release:tag) has no check that says when it is done. Add one with cao backlog set-check, then you can say yes. CAO has not looked at the other checks yet, because too many wait'],
    ['a group name that gets no command, and checks it did not look at', { no_group_command: true, group: 'a\\\'; touch PWNED; #', not_checked: true }, 'New (release:notes), and 1 more in the group “a\\\'; touch PWNED; #”. CAO gives no command for a group name with special characters. In a terminal, approve each task by its key with cao backlog approve. CAO has not looked at their checks yet, because too many wait'],
    ['a group name with hidden characters', { no_group_command: true, group: 'a \u0003\u202e\u00a0é!' }, 'New (release:notes), and 1 more in the group “a ???é!”. CAO gives no command for a group name with special characters. In a terminal, approve each task by its key with cao backlog approve'],
    ['a group name that gets no command, with one task', { no_group_command: true, group: 'é', approves: 1 }, 'New (release:notes) in the group “é”. CAO gives no command for a group name with special characters. In a terminal, approve the task by its key with cao backlog approve'],
  ])('offers no approval command, and says why: %s', async (_name, changes, why) => {
    const needs_you = backlog.overview.needs_you.map(({ action, ...need }) => need.reason === 'approval_required' ? { ...need, ...changes } : { ...need, action })
    await open({ [OVERVIEW]: overview({ needs_you }) })
    const text = row('Waits for you', 'Write the release notes')
    expect(text).toContain(why)
    expect(text).not.toContain('Run this')
    expect(rows('Waits for you')).toHaveLength(3)
  })

  it.each([
    ['one task', { group: undefined, approves: 1, action: 'cao backlog approve --workplace demo release:notes' },
      'New (release:notes). CAO has not looked at its check yet, because too many wait', 'Run this to say yes. '],
    ['a group', {}, 'New, and 1 more in the group “release”. CAO has not looked at their checks yet, because too many wait', 'Run this to say yes to the whole group. '],
  ])('names what it did not look at, and gives its command: %s', async (_name, changes, why, how) => {
    const needs_you = backlog.overview.needs_you.map(need => need.reason === 'approval_required' ? { ...need, not_checked: true, ...changes } : need)
    await open({ [OVERVIEW]: overview({ needs_you }) })
    const text = row('Waits for you', 'Write the release notes')
    expect(text).toContain(why)
    expect(text).toContain(`${how}CAO looks at the checks then, and approves nothing if one is not valid.`)
    expect(text).toContain(needs_you.find(need => need.reason === 'approval_required')!.action)
  })

  it('says what a yes to a group does, and does not promise that all of it starts', async () => {
    await open()
    const text = row('Waits for you', 'Write the release notes')
    expect(text).toContain('in the group “release”. Your yes approves them, and their checks stay as they are now. A task that waits for something else still waits')
    expect(text).not.toContain('can start')
  })

  it('keeps the spaces of a name, and no line breaks', async () => {
    const needs_you = backlog.overview.needs_you.map(need => need.group ? { ...need, group: 'my   group', without_check: 'Tag\n\n\nit', without_check_key: 'release:tag' } : need)
    await open({ [OVERVIEW]: overview({ needs_you }) })
    const text = screen.getByText(/in the group/).textContent
    expect(text).toContain('in the group “my   group”, but “Tag it” (release:tag)')
  })

  it('shows every question that one command answers, and says so', async () => {
    const asks = ['Is the text right?', 'Is it easy to read?']
    const needs_you = backlog.overview.needs_you.map(need => need.reason === 'person_accept' ? { ...need, ask: asks[0], asks } : need)
    await open({ [OVERVIEW]: overview({ needs_you }) })
    const text = row('Waits for you', 'Check the new start page')
    for (const ask of asks) expect(text).toContain(ask)
    expect(text).toContain('It needs your OK, one for all 2 questions')
    expect(text).toContain('This answers all 2 questions. If all of it is good, run this to say so.')
  })

  it('says that a task which waits for the user is late too', async () => {
    const late = { reason: 'ready_too_long', simulated: true }
    const open_ = backlog.overview.open.map(item => item.item_id === 'i-page' ? { ...item, state: 'ready', rule: 'eligible', late } : item)
    await open({ [OVERVIEW]: overview({ open: open_ }) })
    expect(row('Waits for you', 'Check the new start page')).toContain('It needs your OK. It is late')
    expect(row('Waits for you', 'Choose the text')).not.toContain('late')
    expect(screen.getByText(/^3 things wait for you \(1 is late\)\. 4 tasks are being worked on, 2 can start \(1 is late\)/)).toBeInTheDocument()
    expect(rows('Can start now')).toHaveLength(2)
  })

  it('shows what waits for the user even if its task is not in the capped list', async () => {
    await open({ [OVERVIEW]: overview({ open: [], open_truncated: true }) })
    expect(rows('Waits for you')).toHaveLength(3)
    expect(row('Waits for you', 'Choose the text')).toContain('Which text do you like more, A or B?')
    expect(row('Waits for you', 'Write the release notes')).toContain('New, and 1 more in the group “release”')
  })

  it('shows a row without a command when the server sends none', async () => {
    const needs_you = backlog.overview.needs_you.map(({ action: _, ...need }) => need)
    await open({ [OVERVIEW]: overview({ needs_you }) })
    expect(row('Waits for you', 'Choose the text')).toContain('Which text do you like more, A or B?')
    expect(screen.queryByRole('button', { name: /^Copy/ })).toBeNull()
    expect(row('Waits for you', 'Choose the text')).not.toContain('run this')
  })

  it('names the agent that works on a task, and opens it', async () => {
    const onOpenAgent = await open()
    expect(row('Being worked on', 'Show waiting messages')).toContain('developer · for 30 min')
    expect(row('Being worked on', 'Correct the setup guide')).toContain('Taken 3 min ago, no agent has it yet')
    expect(row('Being worked on', 'Make the server')).toContain('Worked on outside CAO · for 2 h')
    expect(row('Being worked on', 'Test the shop')).toContain('No fresh news from its agent')
    const link = screen.getByRole('link', { name: 'developer' })
    expect(link).toHaveAttribute('href', '#/agent/alpha001')
    fireEvent.click(link)
    expect(onOpenAgent).toHaveBeenCalledWith('alpha001')
  })

  it('puts late tasks first in "Can start now", and nowhere else', async () => {
    await open()
    expect(rows('Can start now')[0]).toContain('Late: ready for 9 h, and no agent has started it.')
    expect(rows('Can start now')[1]).toContain('Ready for 25 min')
    expect(row('Waits for you', 'Remove the old export')).toBe('')
  })

  it.each([[false, 'Late: offered to the conductor several times'], [true, 'Late: ready for 9 h']])(
    'says that a late task was offered only if it really was (dry run: %s)', async (simulated, text) => {
      const open_ = backlog.overview.open.map(item => item.item_id === 'i-export' ? { ...item, late: { reason: 'woken_not_started', simulated } } : item)
      await open({ '/backlog/workplaces/demo/overview': overview({ open: open_ }) })
      expect(rows('Can start now')[0]).toContain(text)
    })

  it('says that a task which can start needs the user’s OK to be done', async () => {
    const open_ = backlog.overview.open.map(item => item.state === 'ready' ? { ...item, ask: 'Is it clear?' } : item)
    await open({ '/backlog/workplaces/demo/overview': overview({ open: open_ }) })
    expect(rows('Can start now')[1]).toContain('Ready for 25 min. Its check asks for your OK')
  })

  it('says for whom or what the other tasks wait', async () => {
    await open()
    expect(row('Waits for something else', 'Publish')).toContain('Waits for the task “Write the release notes for 2.9” and 1 more')
    expect(row('Waits for something else', 'Remove the workaround')).toContain('Waits until pull request #412 in example/shop is merged or closed')
    expect(row('Waits for something else', 'Turn on')).toContain('Waits for pull request #418 in example/shop')
    expect(row('Waits for something else', 'Move the docs')).toContain('Set aside: “After the release”')
  })

  it('lists the last done with the full count', async () => {
    await open()
    expect(rows('Done lately')[0]).toContain('Send the weekly report by mail')
    expect(rows('Done lately')[0]).toContain('20 min ago')
    expect(part('Done lately').getByText('312')).toBeInTheDocument()
  })

  it('shows every open task exactly once', async () => {
    await open()
    const all = ['Waits for you', 'Being worked on', 'Can start now', 'Waits for something else'].flatMap(rows)
    // The second task of the group is counted in the group's one row.
    expect(all).toHaveLength(backlog.overview.open.length - 1)
  })

  it('shows five rows of a long part, then all', async () => {
    const many = Array.from({ length: 8 }, (_, n) => ({ ...backlog.overview.open[13], item_id: `p${n}`, title: `Parked ${n}` }))
    await open({ '/backlog/workplaces/demo/overview': overview({ open: many }) })
    expect(rows('Waits for something else')).toHaveLength(5)
    fireEvent.click(screen.getByRole('button', { name: 'Show all 8' }))
    expect(rows('Waits for something else')).toHaveLength(8)
  })

  it('does not call the last ten "all" of the done tasks', async () => {
    const done = Array.from({ length: 10 }, (_, n) => ({ item_id: `d${n}`, key: `d${n}`, title: `Done ${n}`, done_at: backlog.now }))
    await open({ '/backlog/workplaces/demo/overview': overview({ done }) })
    fireEvent.click(screen.getByRole('button', { name: 'Show the last 10' }))
    expect(rows('Done lately')).toHaveLength(10)
  })

  it('says when the list is cut', async () => {
    await open({ '/backlog/workplaces/demo/overview': overview({ open_truncated: true }) })
    expect(screen.getByText(/more open tasks than this page shows/)).toHaveTextContent('In a terminal, cao backlog list --workplace demo lists all tasks, 100 at a time. For the next 100, add --after= and the “Next cursor” that it prints.')
  })

  it('has a friendly line when nothing waits', async () => {
    await open({ '/backlog/workplaces/demo/overview': overview({ needs_you: [], open: [] }) })
    expect(part('Waits for you').getByText('Nothing waits for you. Enjoy your coffee.')).toBeInTheDocument()
    expect(screen.getByText(/^Nothing waits for you\. 0 tasks are being worked on/)).toBeInTheDocument()
  })
})

describe('safety', () => {
  it('shows written text as plain text', async () => {
    const evil = '<img src=x onerror=alert(1)> [click](https://evil.example) https://evil.example'
    const open_ = backlog.overview.open.map(item => ({ ...item, title: evil, park_reason: item.park_reason && evil }))
    const needs_you = backlog.overview.needs_you.map(need => ({ ...need, title: evil, ask: evil, group: need.group && evil }))
    await open({ [OVERVIEW]: overview({ open: open_, needs_you }) })
    expect(document.querySelector('img')).toBeNull()
    expect(screen.getAllByRole('link').map(link => link.getAttribute('href'))).toEqual(['#/agent/alpha001'])
    expect(screen.getAllByText(new RegExp('<img src=x')).length).toBeGreaterThan(3)
  })

  it('makes no link from a terminal id that is not one', async () => {
    const open_ = backlog.overview.open.map(item => item.agent ? { ...item, agent: { terminal_id: 'a/../b', profile: 'developer' } } : item)
    await open({ '/backlog/workplaces/demo/overview': overview({ open: open_ }) })
    expect(screen.queryByRole('link')).toBeNull()
    expect(row('Being worked on', 'Show waiting messages')).toContain('developer')
  })

  it('only reads, with one call per refresh', async () => {
    await open()
    expect(calls).toEqual(Object.keys(BASE).map(path => `GET ${path}`))
    calls = []
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(calls).toEqual(['GET /backlog/workplaces/demo/overview'])
  })
})

describe('copy', () => {
  it('copies the command as the server sent it', async () => {
    const writeText = vi.fn(async () => {})
    vi.stubGlobal('navigator', { clipboard: { writeText } })
    await open()
    fireEvent.click(part('Waits for you').getAllByRole('button', { name: /^Copy the command/ })[0])
    await flush()
    expect(writeText).toHaveBeenCalledWith('cao backlog accept --workplace demo site:start-page')
    expect(screen.getByText('Copied')).toBeInTheDocument()
  })

  it('says when it could not copy', async () => {
    vi.stubGlobal('navigator', {})
    await open()
    fireEvent.click(part('Waits for you').getAllByRole('button', { name: /^Copy the command/ })[0])
    await flush()
    expect(screen.getByText('Not copied')).toBeInTheDocument()
  })
})

describe('several workplaces', () => {
  const two = { '/backlog/workplaces': { body: { workplaces: [{ slug: 'demo' }, { slug: 'zoo' }] } } }
  const zoo = { '/backlog/workplaces/zoo/overview': overview({ workplace: 'zoo', done: [{ item_id: 'z', key: 'z', title: 'Feed the lions', done_at: backlog.now }] }) }

  it('has no selector for one workplace', async () => {
    await open()
    expect(screen.queryByRole('combobox')).toBeNull()
  })

  it('reads the first workplace when the remembered one is gone', async () => {
    localStorage.setItem('cao.tasks.workplace', 'gone')
    await open(two)
    expect(screen.getByLabelText('Workplace')).toHaveValue('demo')
    expect(calls).toContain('GET /backlog/workplaces/demo/overview')
    expect(calls.some(call => call.includes('gone'))).toBe(false)
  })

  it('switches the list and remembers the choice', async () => {
    await open({ ...two, ...zoo })
    fireEvent.change(screen.getByRole('combobox', { name: 'Workplace' }), { target: { value: 'zoo' } })
    await flush()
    expect(rows('Done lately')).toEqual([expect.stringContaining('Feed the lions')])
    cleanup()
    await open({ ...two, ...zoo })
    expect(screen.getByRole('combobox', { name: 'Workplace' })).toHaveValue('zoo')
  })
})

describe('when there is no list to show', () => {
  const refused = { status: 403, body: { detail: 'direct local backlog access required' } }

  it.each<[string, Answers, string]>([
    ['off', { '/backlog/status': { status: 404 } }, 'The task list is off'],
    ['tasks off', { '/backlog/status': { body: { mode: 'diagnostic', reason: 'tasks_required' } } }, 'The task list needs one more setting'],
    ['not direct', { '/backlog/status': refused }, 'Your tasks can’t be shown here'],
    ['no scope', { '/backlog/status': { status: 403, body: { detail: 'Insufficient scope' } } }, 'Your login can’t read tasks'],
    ['no login', { '/backlog/status': { status: 401 } }, 'Your login can’t read tasks'],
    ['older server, 405', { '/backlog/workplaces': { status: 405 } }, 'This CAO server is older than this page'],
    ['older server, 404', { '/backlog/workplaces': { status: 404 } }, 'This CAO server is older than this page'],
    ['no workplace', { '/backlog/workplaces': { body: { workplaces: [] } } }, 'No task list yet'],
    ['no tasks', { '/backlog/workplaces/demo/overview': { body: { ...backlog.overview, counts: {}, needs_you: [], open: [], done: [] } } }, 'No tasks yet'],
    ['error', { '/backlog/workplaces/demo/overview': { status: 503, body: { detail: 'backlog storage unavailable' } } }, 'The task list couldn’t be read'],
  ])('%s', async (_name, changes, title) => {
    await open(changes)
    expect(screen.getAllByRole('heading').map(heading => heading.textContent)).toEqual([title])
  })

  it('suggests a first task that can be approved', async () => {
    await open({ '/backlog/workplaces/demo/overview': overview({ counts: {}, needs_you: [], open: [], done: [] }) })
    expect(screen.getByText(/^cao backlog add first:hello --workplace demo .* --check '\{"kind":"artifact_present@1","path":"hello.txt"\}'$/)).toBeInTheDocument()
  })

  it('never calls an off backlog an older server', async () => {
    await open({ '/backlog/status': { status: 404 }, '/backlog/workplaces': { status: 404 } })
    expect(screen.queryByText(/older than this page/)).toBeNull()
  })

  it('shows the list as soon as the backlog is on', async () => {
    await open({ '/backlog/status': { status: 404 } })
    serve()
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(rows('Waits for you')).toHaveLength(3)
  })

  it('names the error of the server', async () => {
    await open({ '/backlog/workplaces/demo/overview': { status: 503, body: { detail: 'backlog storage unavailable' } } })
    expect(screen.getByText(/503: backlog storage unavailable/)).toBeInTheDocument()
  })
})

describe('old data', () => {
  it('warns when the server has not renewed the list for ten minutes', async () => {
    await open({ '/backlog/workplaces/demo/overview': overview({ computed_at: backlog.now - 25 * 60_000 }) })
    expect(screen.getByRole('status')).toHaveTextContent('This list is 25 min old.')
  })

  it('keeps the last list when the connection is lost', async () => {
    await open()
    serve({ '/backlog/workplaces/demo/overview': new TypeError('Failed to fetch') })
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.getByRole('status')).toHaveTextContent('No connection to CAO.')
    expect(rows('Waits for you')).toHaveLength(3)
  })

  it('says that the connection is lost beside an empty list too', async () => {
    await open({ [OVERVIEW]: overview({ counts: {}, needs_you: [], open: [], done: [] }) })
    serve({ [OVERVIEW]: new TypeError('Failed to fetch') })
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.getByRole('status')).toHaveTextContent('No connection to CAO.')
    expect(screen.getByRole('heading', { name: 'No tasks yet' })).toBeInTheDocument()
  })

  it('hides the list when the server now refuses it', async () => {
    await open()
    serve({ '/backlog/workplaces/demo/overview': { status: 403, body: { detail: 'direct local backlog access required' } } })
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.queryByRole('listitem')).toBeNull()
    expect(screen.getByRole('heading', { name: 'Your tasks can’t be shown here' })).toBeInTheDocument()
  })

  it('turns to "off" when the server restarts without the backlog', async () => {
    await open()
    serve({ '/backlog/status': { status: 404 }, '/backlog/workplaces/demo/overview': { status: 404 } })
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.getByRole('heading', { name: 'The task list is off' })).toBeInTheDocument()
  })
})

describe('a hidden page', () => {
  const see = (state: DocumentVisibilityState) => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state)
    document.dispatchEvent(new Event('visibilitychange'))
  }
  afterEach(() => { vi.restoreAllMocks() })

  it.each([['/backlog/status', 1], ['/backlog/workplaces', 2]])('starts no other request once hidden during %s', async (path, count) => {
    serve()
    const answer = fetch
    let release = () => {}
    vi.stubGlobal('fetch', async (url: string, options?: RequestInit) => {
      if (url === path) await new Promise<void>(resolve => { release = resolve })
      return answer(url, options)
    })
    render(<TasksPanel onOpenAgent={vi.fn()} />)
    await flush()
    see('hidden')
    release()
    await flush()
    expect(calls).toHaveLength(count)
    vi.stubGlobal('fetch', answer)
    see('visible')
    await flush()
    expect(rows('Waits for you')).toHaveLength(3)
  })
  it('does not look again from the start once hidden', async () => {
    await open()
    calls = []
    serve({ [OVERVIEW]: { status: 404 } })
    const answer = fetch
    vi.stubGlobal('fetch', async (url: string, options?: RequestInit) => { see('hidden'); return answer(url, options) })
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(calls).toEqual([`GET ${OVERVIEW}`])
  })
})
