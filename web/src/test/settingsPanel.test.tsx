import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { SettingsPanel } from '../components/SettingsPanel'
import { joinChildPath, normalizeDirForCompare } from '../components/FolderBrowserModal'
import { useStore } from '../store'
import viteConfig from '../../vite.config'

const AGENT_STORE = '/home/u/.aws/cli-agent-orchestrator/agent-store'
const DEFAULTS = {
  kiro_cli: '/home/u/.kiro/agents',
  claude_code: AGENT_STORE,
  codex: AGENT_STORE, // shares a path with claude_code -> must render once
  cao_installed: '/home/u/.aws/cli-agent-orchestrator/agent-context',
}

// fetchJSON reads the body via res.text() and parses it itself (so an
// empty/proxy-stripped body yields undefined), so a mock must supply text().
const okJson = (data: unknown) => ({
  ok: true,
  status: 200,
  statusText: 'OK',
  json: () => Promise.resolve(data),
  text: () => Promise.resolve(JSON.stringify(data)),
})

describe('SettingsPanel — directory enable/disable (GH #280/#281)', () => {
  let state: any
  let posts: any[]

  const mockFetch = vi.fn(async (url: string, opts?: any) => {
    const method = opts?.method || 'GET'
    if (url.includes('/settings/agent-dirs') && method === 'POST') {
      const body = JSON.parse(opts.body)
      posts.push(body)
      if (body.extra_dirs !== undefined) state.extra_dirs = body.extra_dirs
      if (body.disabled_dirs !== undefined) state.disabled_dirs = body.disabled_dirs
      return okJson(state)
    }
    if (url.includes('/settings/agent-dirs')) {
      return okJson(state)
    }
    if (url.includes('/agents/profiles')) {
      return okJson([
        { name: 'dev', description: '', source: 'custom', duplicated_in: ['built-in'] },
        { name: 'analyst', description: '', source: 'built-in', duplicated_in: [] },
      ])
    }
    return okJson({})
  })

  beforeEach(() => {
    state = { agent_dirs: { ...DEFAULTS }, extra_dirs: ['/team/a'], disabled_dirs: [] }
    posts = []
    vi.stubGlobal('fetch', mockFetch)
  })
  afterEach(() => vi.restoreAllMocks())

  it('lists defaults (deduped) + custom dirs, profile count, and duplicate note', async () => {
    render(<SettingsPanel />)
    expect(await screen.findByText('/home/u/.kiro/agents')).toBeInTheDocument()
    expect(screen.getByText('/team/a')).toBeInTheDocument()
    // agent-store shared by two providers renders exactly once
    expect(screen.getAllByText(AGENT_STORE)).toHaveLength(1)
    expect(await screen.findByTestId('profile-count')).toHaveTextContent('2 profiles discovered')
    expect(await screen.findByTestId('dup-note')).toBeInTheDocument()
  })

  it('disabling a directory POSTs it in disabled_dirs and flips the switch off', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')

    const toggle = screen.getByRole('switch', { name: 'Enable /team/a' })
    expect(toggle).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(toggle)

    await waitFor(() =>
      expect(posts.some(p => p.disabled_dirs?.includes('/team/a'))).toBe(true)
    )
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: 'Enable /team/a' })).toHaveAttribute(
        'aria-checked',
        'false'
      )
    )
  })

  it('disabling a built-in default persists it (no more silent reappear — #281)', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/home/u/.kiro/agents')
    fireEvent.click(screen.getByRole('switch', { name: 'Enable /home/u/.kiro/agents' }))
    await waitFor(() =>
      expect(posts.some(p => p.disabled_dirs?.includes('/home/u/.kiro/agents'))).toBe(true)
    )
  })

  it('removing a custom dir POSTs extra_dirs without it', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByRole('button', { name: 'Remove /team/a' }))
    await waitFor(() =>
      expect(
        posts.some(p => Array.isArray(p.extra_dirs) && !p.extra_dirs.includes('/team/a'))
      ).toBe(true)
    )
  })

  it('built-in defaults cannot be removed (no remove button)', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/home/u/.kiro/agents')
    expect(screen.queryByRole('button', { name: 'Remove /home/u/.kiro/agents' })).toBeNull()
  })
})

const errJson = (detail: string, status = 400) => ({
  ok: false,
  status,
  statusText: status === 400 ? 'Bad Request' : 'Internal Server Error',
  json: () => Promise.resolve({ detail }),
  text: () => Promise.resolve(JSON.stringify({ detail })),
})

describe('joinChildPath', () => {
  it.each([
    ['/', 'tmp', '/tmp'],
    ['/home/u', 'projects', '/home/u/projects'],
    ['/home/u/', 'projects', '/home/u/projects'],
    ['C:\\', 'Users', 'C:\\Users'],
    ['C:\\Users\\u', '.kiro', 'C:\\Users\\u\\.kiro'],
  ])('joins %s and %s -> %s', (base, child, expected) => {
    expect(joinChildPath(base, child)).toBe(expected)
  })
})

describe('normalizeDirForCompare', () => {
  it.each([
    ['', ''],
    ['   ', ''],
    ['/', '/'],
    ['///', '/'],
    ['/home/u/', '/home/u'],
    ['/home/u', '/home/u'],
    ['C:\\', 'C:\\'],
    ['C:\\\\', 'C:\\'],
    ['C:\\Users\\u\\', 'C:\\Users\\u'],
  ])('normalizes %j -> %j', (input, expected) => {
    expect(normalizeDirForCompare(input)).toBe(expected)
  })
})

describe('/fs dev proxy', () => {
  it('proxies /fs to http://localhost:9889', () => {
    const resolved: any = typeof viteConfig === 'function'
      ? (viteConfig as any)({ mode: 'development', command: 'serve' })
      : viteConfig
    expect(resolved?.server?.proxy?.['/fs']).toEqual({
      target: 'http://localhost:9889',
      changeOrigin: true,
    })
  })
})

describe('SettingsPanel — folder browser (GH #282)', () => {
  let state: any
  let posts: any[]
  let dirRequests: string[]
  let fsHandler: (path: string | null, url: string) => Promise<any>
  let postShouldFail: boolean

  beforeEach(() => {
    state = { agent_dirs: { ...DEFAULTS }, extra_dirs: ['/team/a'], disabled_dirs: [] }
    posts = []
    dirRequests = []
    postShouldFail = false
    useStore.setState({ modalCount: 0, snackbar: null })
    fsHandler = async path => {
      if (!path || path === '/home/u') {
        return okJson({ path: '/home/u', parent: '/home', dirs: ['projects', '.kiro'] })
      }
      if (path === '/home/u/projects') {
        return okJson({ path: '/home/u/projects', parent: '/home/u', dirs: ['empty-dir'] })
      }
      if (path === '/home/u/projects/empty-dir') {
        return okJson({ path: '/home/u/projects/empty-dir', parent: '/home/u/projects', dirs: [] })
      }
      if (path === '/home') {
        return okJson({ path: '/home', parent: '/', dirs: ['u'] })
      }
      if (path === '/') {
        return okJson({ path: '/', parent: null, dirs: ['home', 'tmp'] })
      }
      if (path === '/home/u/.kiro') {
        return okJson({ path: '/home/u/.kiro', parent: '/home/u', dirs: ['agents'] })
      }
      if (path === '/home/u/.kiro/agents') {
        return okJson({ path: '/home/u/.kiro/agents', parent: '/home/u/.kiro', dirs: [] })
      }
      if (path === '/team/a') {
        return okJson({ path: '/team/a', parent: '/team', dirs: [] })
      }
      return errJson(`Folder does not exist: ${path}`, 400)
    }

    vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: any) => {
      const method = opts?.method || 'GET'
      if (url.startsWith('/fs/dirs')) {
        const parsed = new URL(url, 'http://localhost')
        const reqPath = parsed.searchParams.get('path')
        dirRequests.push(url)
        return fsHandler(reqPath, url)
      }
      if (url.includes('/settings/agent-dirs') && method === 'POST') {
        if (postShouldFail) return errJson('Save failed', 500)
        const body = JSON.parse(opts.body)
        posts.push(body)
        if (body.extra_dirs !== undefined) state.extra_dirs = body.extra_dirs
        if (body.disabled_dirs !== undefined) state.disabled_dirs = body.disabled_dirs
        return okJson(state)
      }
      if (url.includes('/settings/agent-dirs')) return okJson(state)
      if (url.includes('/agents/profiles')) return okJson([])
      return okJson({})
    }))
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    useStore.setState({ modalCount: 0, snackbar: null })
  })

  it('opens modal on Browse…, requests /fs/dirs, preserves visible/hidden order, and tracks modalCount', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')

    expect(useStore.getState().modalCount).toBe(0)
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    const modal = await screen.findByTestId('folder-browser-modal')
    expect(modal).toHaveAttribute('role', 'dialog')
    expect(modal).toHaveAttribute('aria-modal', 'true')
    expect(useStore.getState().modalCount).toBe(1)

    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u')
    )
    expect(dirRequests).toEqual(['/fs/dirs'])
    const labels = within(modal)
      .getAllByRole('button')
      .map(b => b.textContent)
      .filter(t => t === 'projects' || t === '.kiro')
    expect(labels).toEqual(['projects', '.kiro'])
  })

  it('passes typed input path as initial path when opening Browse…', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')

    const input = screen.getByPlaceholderText('/path/to/agent-profiles')
    fireEvent.change(input, { target: { value: '  /home/u/projects  ' } })
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/projects')
    )
    expect(dirRequests).toEqual([`/fs/dirs?path=${encodeURIComponent('/home/u/projects')}`])
  })

  it('navigates into subfolders, back up via .., and hides .. at root', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await screen.findByRole('button', { name: 'projects' })
    fireEvent.click(screen.getByRole('button', { name: 'projects' }))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/projects')
    )

    fireEvent.click(screen.getByTestId('folder-browser-up'))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u')
    )

    fireEvent.click(screen.getByTestId('folder-browser-up'))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home')
    )

    fireEvent.click(screen.getByTestId('folder-browser-up'))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/')
    )
    expect(screen.queryByTestId('folder-browser-up')).toBeNull()
  })

  it('selects a folder, closes modal, POSTs extra_dirs, renders row, and clears input', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await screen.findByRole('button', { name: 'projects' })
    fireEvent.click(screen.getByRole('button', { name: 'projects' }))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/projects')
    )

    fireEvent.click(screen.getByTestId('folder-browser-select'))
    await waitFor(() => expect(screen.queryByTestId('folder-browser-modal')).toBeNull())
    expect(useStore.getState().modalCount).toBe(0)
    await waitFor(() =>
      expect(posts.some(p => p.extra_dirs?.includes('/home/u/projects'))).toBe(true)
    )
    expect(await screen.findByText('/home/u/projects')).toBeInTheDocument()
    expect((screen.getByPlaceholderText('/path/to/agent-profiles') as HTMLInputElement).value).toBe('')
  })

  it('keeps the selected path in the input when POST fails', async () => {
    postShouldFail = true
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await screen.findByRole('button', { name: 'projects' })
    fireEvent.click(screen.getByRole('button', { name: 'projects' }))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/projects')
    )

    fireEvent.click(screen.getByTestId('folder-browser-select'))
    await waitFor(() => expect(screen.queryByTestId('folder-browser-modal')).toBeNull())
    await waitFor(() =>
      expect(useStore.getState().snackbar?.type).toBe('error')
    )
    expect((screen.getByPlaceholderText('/path/to/agent-profiles') as HTMLInputElement).value).toBe('/home/u/projects')
  })

  it('shows empty message for a leaf folder while still allowing selection', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await screen.findByRole('button', { name: 'projects' })
    fireEvent.click(screen.getByRole('button', { name: 'projects' }))
    fireEvent.click(await screen.findByRole('button', { name: 'empty-dir' }))

    expect(await screen.findByTestId('folder-browser-empty')).toHaveTextContent('No subfolders in this directory.')
    expect(screen.getByTestId('folder-browser-select')).toBeEnabled()
  })

  it.each(['/home/u/.kiro/agents', '/team/a'])(
    'disables Select this folder and shows note when %s is already added',
    async existing => {
      render(<SettingsPanel />)
      await screen.findByText('/team/a')

      fireEvent.change(screen.getByPlaceholderText('/path/to/agent-profiles'), { target: { value: existing } })
      fireEvent.click(screen.getByTestId('browse-dirs-button'))

      await waitFor(() =>
        expect(screen.getByTestId('folder-browser-path')).toHaveTextContent(existing)
      )
      expect(screen.getByTestId('folder-browser-already-added')).toHaveTextContent('Already in profile directories')
      expect(screen.getByTestId('folder-browser-select')).toBeDisabled()
    },
  )

  it('shows alert and preserves parent listing when child navigation returns 400', async () => {
    const baseHandler = fsHandler
    fsHandler = async (path, url) => {
      if (path === '/home/u/restricted') return errJson('No permission to read that folder', 400)
      if (!path) return okJson({ path: '/home/u', parent: '/home', dirs: ['projects', 'restricted'] })
      return baseHandler(path, url)
    }

    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    fireEvent.click(await screen.findByRole('button', { name: 'restricted' }))
    expect(await screen.findByTestId('folder-browser-error')).toHaveAttribute('role', 'alert')
    expect(screen.getByTestId('folder-browser-error')).toHaveTextContent('No permission to read that folder')
    expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u')
    expect(screen.getByRole('button', { name: 'projects' })).toBeInTheDocument()
  })

  it('disables Select on initial load error and recovers via Go to Home', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')

    fireEvent.change(screen.getByPlaceholderText('/path/to/agent-profiles'), { target: { value: '/nope' } })
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    const alert = await screen.findByTestId('folder-browser-error')
    expect(alert).toHaveAttribute('role', 'alert')
    expect(alert).toHaveTextContent('Folder does not exist: /nope')
    expect(screen.getByTestId('folder-browser-select')).toBeDisabled()

    fireEvent.click(within(alert).getByRole('button', { name: 'Go to Home' }))
    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u')
    )
    expect(screen.queryByTestId('folder-browser-error')).toBeNull()
    expect(screen.getByTestId('folder-browser-select')).toBeEnabled()
  })

  it('discards stale out-of-order listing responses', async () => {
    let resolveSlow!: (res: any) => void
    let resolveFast!: (res: any) => void
    fsHandler = async path => {
      if (!path) return okJson({ path: '/home/u', parent: '/home', dirs: ['slow', 'fast'] })
      if (path === '/home/u/slow') return new Promise(resolve => { resolveSlow = resolve })
      if (path === '/home/u/fast') return new Promise(resolve => { resolveFast = resolve })
      return errJson('unexpected', 400)
    }

    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    fireEvent.click(await screen.findByRole('button', { name: 'slow' }))
    fireEvent.click(screen.getByRole('button', { name: 'fast' }))

    resolveFast(okJson({ path: '/home/u/fast', parent: '/home/u', dirs: ['winner'] }))
    expect(await screen.findByRole('button', { name: 'winner' })).toBeInTheDocument()
    expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/fast')

    resolveSlow(okJson({ path: '/home/u/slow', parent: '/home/u', dirs: ['stale'] }))
    await waitFor(() => expect(screen.getByTestId('folder-browser-select')).toBeEnabled())
    expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/home/u/fast')
    expect(screen.queryByRole('button', { name: 'stale' })).toBeNull()
  })

  it('closes on Escape without posting and decrements modalCount back to 0', async () => {
    render(<SettingsPanel />)
    await screen.findByText('/team/a')
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await screen.findByTestId('folder-browser-modal')
    expect(useStore.getState().modalCount).toBe(1)

    fireEvent.keyDown(window, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByTestId('folder-browser-modal')).toBeNull())
    expect(useStore.getState().modalCount).toBe(0)
    expect(posts).toHaveLength(0)
  })

  it('treats /team/a/ and /team/a as already added when comparing duplicates', async () => {
    state = { agent_dirs: { ...DEFAULTS }, extra_dirs: ['/team/a/'], disabled_dirs: [] }
    render(<SettingsPanel />)
    await screen.findByText('/team/a/')

    fireEvent.change(screen.getByPlaceholderText('/path/to/agent-profiles'), { target: { value: '/team/a' } })
    fireEvent.click(screen.getByTestId('browse-dirs-button'))

    await waitFor(() =>
      expect(screen.getByTestId('folder-browser-path')).toHaveTextContent('/team/a')
    )
    expect(screen.getByTestId('folder-browser-already-added')).toHaveTextContent('Already in profile directories')
    expect(screen.getByTestId('folder-browser-select')).toBeDisabled()
  })

  it('prevents synchronous double-submit from firing two POSTs', async () => {
    let resolvePost!: (res: any) => void
    let postCalls = 0
    vi.stubGlobal('fetch', vi.fn(async (url: string, opts?: any) => {
      const method = opts?.method || 'GET'
      if (url.includes('/settings/agent-dirs') && method === 'POST') {
        postCalls++
        return new Promise(resolve => { resolvePost = resolve })
      }
      if (url.includes('/settings/agent-dirs')) return okJson(state)
      if (url.includes('/agents/profiles')) return okJson([])
      return okJson({})
    }))

    render(<SettingsPanel />)
    await screen.findByText('/team/a')

    const input = screen.getByPlaceholderText('/path/to/agent-profiles')
    fireEvent.change(input, { target: { value: '/home/u/new-dir' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    fireEvent.keyDown(input, { key: 'Enter' })

    expect(postCalls).toBe(1)
    state = { ...state, extra_dirs: [...state.extra_dirs, '/home/u/new-dir'] }
    resolvePost(okJson(state))
    expect(await screen.findByText('/home/u/new-dir')).toBeInTheDocument()
  })
})
