import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import axios, { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import api from '@/shared/api/client'
import { fsApi } from '@/shared/api/fs'
import { useFolderBrowser } from '@/shared/composables/useFolderBrowser'
import { historyApi } from '@/modules/history/api'
import { useConflictSubmit } from '@/modules/history/hooks/useConflictSubmit'
import type { HistoryRecordDetail } from '@/modules/history/types'
import type { BrowseResponse } from '@/shared/types/common'

const { messageMocks } = vi.hoisted(() => ({
  messageMocks: {
    success: vi.fn(),
    warning: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
  },
}))

vi.mock('naive-ui', async () => {
  const actual = await vi.importActual<typeof import('naive-ui')>('naive-ui')
  return {
    ...actual,
    useMessage: () => messageMocks,
  }
})

function createMemoryStorage(initial: Record<string, string> = {}) {
  const store = new Map<string, string>(Object.entries(initial))
  return {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value)
    },
    removeItem: (key: string) => {
      store.delete(key)
    },
    clear: () => {
      store.clear()
    },
  }
}

class MockWebSocket {
  static readonly CONNECTING = 0
  static readonly OPEN = 1
  static readonly CLOSING = 2
  static readonly CLOSED = 3
  static instances: MockWebSocket[] = []

  readonly url: string
  readyState: number = MockWebSocket.CONNECTING
  onopen: ((event: Event) => void) | null = null
  onclose: ((event: { code: number }) => void) | null = null
  onerror: ((event: Event) => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  sent: string[] = []
  closed = false

  constructor(url: string) {
    this.url = url
    MockWebSocket.instances.push(this)
  }

  send(data: string) {
    this.sent.push(data)
  }

  close() {
    this.closed = true
    this.readyState = MockWebSocket.CLOSED
  }

  triggerOpen() {
    this.readyState = MockWebSocket.OPEN
    this.onopen?.(new Event('open'))
  }

  triggerClose(code: number) {
    this.readyState = MockWebSocket.CLOSED
    this.onclose?.({ code })
  }
}

function makeDetailRecord(overrides: Partial<HistoryRecordDetail> = {}): HistoryRecordDetail {
  return {
    id: 'rec-1',
    display_id: 1,
    manual_job_id: null,
    scrape_job_id: 'job-1',
    source: 'manual',
    task_name: 'Sample Show',
    folder_path: '/media/Sample/ep1.mkv',
    title: 'Sample Show',
    original_title: null,
    season_number: 1,
    episode_number: 1,
    episode_title: null,
    episode_overview: null,
    episode_air_date: null,
    episode_still_url: null,
    poster_url: null,
    cover_url: null,
    thumb_url: null,
    plot: null,
    rating: null,
    votes: null,
    release_date: null,
    tags: [],
    status: 'pending_action',
    total_files: 1,
    success_count: 0,
    failed_count: 0,
    error_message: null,
    executed_at: '2026-11-29T00:00:00Z',
    started_at: '2026-11-29T00:00:00Z',
    duration_seconds: 0,
    conflict_type: null,
    conflict_data: null,
    tmdb_id: 100,
    timeout_step: null,
    translator: null,
    scrape_logs: [],
    ...overrides,
  }
}

describe('audit 2026-11-29 frontend fixes', () => {
  const originalAdapter = api.defaults.adapter

  beforeEach(() => {
    vi.clearAllMocks()
    MockWebSocket.instances = []
    api.defaults.adapter = originalAdapter
  })

  afterEach(() => {
    api.defaults.adapter = originalAdapter
    vi.restoreAllMocks()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('buildCommandEntries includes hidden routes (menu: false) with titles like /security', async () => {
    vi.stubGlobal('window', {
      location: { protocol: 'http:', host: 'localhost', pathname: '/', href: 'http://localhost/' },
    })
    const { buildCommandEntries, buildMenuEntries } = await import('@/router/menu')
    const commandEntries = buildCommandEntries()
    const menuEntries = buildMenuEntries()

    const securityEntry = commandEntries.find((entry) => entry.path === '/security')
    expect(securityEntry).toBeDefined()
    expect(securityEntry?.title).toBe('安全设置')
    expect(menuEntries.some((entry) => entry.path === '/security')).toBe(false)
  })

  it('Axios 401 interceptor exempts /auth/login and /auth/register without refresh, retry, or clearing tokens', async () => {
    const storage = createMemoryStorage({
      access_token: 'existing-access',
      refresh_token: 'existing-refresh',
      session_id: 'session-1',
      expires_at: String(Date.now() + 3600_000),
    })
    const fakeLocation = {
      pathname: '/dashboard',
      href: 'http://localhost/dashboard',
      protocol: 'http:',
      host: 'localhost',
    }
    vi.stubGlobal('localStorage', storage)
    vi.stubGlobal('window', { location: fakeLocation })
    vi.stubGlobal('navigator', {
      locks: {
        request: async (_name: string, _opts: unknown, cb: () => Promise<unknown>) => cb(),
      },
    })

    const refreshSpy = vi.spyOn(axios, 'post')
    const adapterSpy = vi.fn(async (config: InternalAxiosRequestConfig) => {
      throw new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        null,
        {
          status: 401,
          statusText: 'Unauthorized',
          headers: new AxiosHeaders(),
          config,
          data: { detail: '用户名或密码错误' },
        },
      )
    })
    api.defaults.adapter = adapterSpy

    await expect(api.post('/auth/login', { username: 'u', password: 'wrong' })).rejects.toMatchObject({
      response: { status: 401 },
    })
    await expect(api.post('/auth/register', { username: 'u', password: 'pw' })).rejects.toMatchObject({
      response: { status: 401 },
    })

    expect(adapterSpy).toHaveBeenCalledTimes(2)
    expect(refreshSpy).not.toHaveBeenCalled()
    expect(storage.getItem('access_token')).toBe('existing-access')
    expect(storage.getItem('refresh_token')).toBe('existing-refresh')
    expect(storage.getItem('session_id')).toBe('session-1')
    expect(fakeLocation.href).toBe('http://localhost/dashboard')
  })

  it('useWebSocket disconnect() does not trigger reconnect and 4401 attempts token refresh once', async () => {
    vi.useFakeTimers()
    const storage = createMemoryStorage({
      access_token: 'expired-token',
      refresh_token: 'refresh-1',
      session_id: 'session-1',
      expires_at: String(Date.now() + 3600_000),
    })
    const fakeWindow: Record<string, unknown> = {
      location: {
        protocol: 'http:',
        host: 'localhost',
        pathname: '/',
        href: 'http://localhost/',
      },
    }
    vi.stubGlobal('localStorage', storage)
    vi.stubGlobal('window', fakeWindow)
    vi.stubGlobal('WebSocket', MockWebSocket)
    vi.stubGlobal('navigator', {
      locks: {
        request: async (_name: string, _opts: unknown, cb: () => Promise<unknown>) => cb(),
      },
    })

    const refreshPostSpy = vi.spyOn(axios, 'post').mockResolvedValue({
      data: {
        access_token: 'refreshed-token',
        refresh_token: 'refresh-2',
        expires_in: 3600,
      },
    })

    const { useWebSocket } = await import('@/shared/composables/useWebSocket')
    const wsClient = useWebSocket()

    // 1. disconnect() cancels reconnect and does not trigger a new connection
    wsClient.connect()
    expect(MockWebSocket.instances).toHaveLength(1)
    MockWebSocket.instances[0]!.triggerClose(1006)
    wsClient.disconnect()
    await vi.advanceTimersByTimeAsync(10_000)
    expect(MockWebSocket.instances).toHaveLength(1)

    // 2. 4401 triggers refreshStoredAccessToken once, reconnects with refreshed token,
    // and stops retrying if the refreshed socket also closes with 4401
    wsClient.connect()
    expect(MockWebSocket.instances).toHaveLength(2)
    expect(MockWebSocket.instances[1]!.url).toContain('token=expired-token')

    MockWebSocket.instances[1]!.triggerClose(4401)
    await vi.advanceTimersByTimeAsync(0)

    expect(refreshPostSpy).toHaveBeenCalledTimes(1)
    expect(MockWebSocket.instances).toHaveLength(3)
    expect(MockWebSocket.instances[2]!.url).toContain('token=refreshed-token')

    // Second 4401 on the retried socket must not trigger another refresh or reconnect
    MockWebSocket.instances[2]!.triggerClose(4401)
    await vi.advanceTimersByTimeAsync(10_000)

    expect(refreshPostSpy).toHaveBeenCalledTimes(1)
    expect(MockWebSocket.instances).toHaveLength(3)

    wsClient.disconnect()
  })

  it('useConflictSubmit sends resolution_action rematch on series change and force for emby force-continue', async () => {
    const resolveSpy = vi.spyOn(historyApi, 'resolveConflict').mockResolvedValue({
      success: true,
      message: '已处理',
    })
    const onSuccess = vi.fn()

    // Case 1: need_season_episode selecting a different TMDB series -> resolution_action: 'rematch'
    const needSeasonRecord = makeDetailRecord({
      id: 'rec-season',
      conflict_type: 'need_season_episode',
      conflict_data: { tmdb_id: 100 },
    })
    const seasonSubmit = useConflictSubmit({
      record: () => needSeasonRecord,
      isRetryMode: () => false,
      needManualInput: () => false,
      selectedTmdbId: { value: 200 },
      selectedSeason: { value: 2 },
      selectedEpisode: { value: 5 },
      embyStep: { value: 1 },
      fileAction: { value: 'overwrite' },
      embyAction: { value: 'skip' },
      onSuccess,
    })
    await seasonSubmit.handleSubmit()
    expect(resolveSpy).toHaveBeenLastCalledWith('rec-season', {
      conflict_type: 'need_season_episode',
      tmdb_id: 200,
      season: 2,
      episode: 5,
      file_action: null,
      resolution_action: 'rematch',
    })

    // Case 2: emby_conflict selecting a different TMDB series -> resolution_action: 'rematch'
    const embyRecord = makeDetailRecord({
      id: 'rec-emby',
      conflict_type: 'emby_conflict',
      conflict_data: { tmdb_id: 100, season: 1, episode: 3 },
    })
    const embyRematchSubmit = useConflictSubmit({
      record: () => embyRecord,
      isRetryMode: () => false,
      needManualInput: () => false,
      selectedTmdbId: { value: 300 },
      selectedSeason: { value: 1 },
      selectedEpisode: { value: 4 },
      embyStep: { value: 2 },
      fileAction: { value: 'overwrite' },
      embyAction: { value: 'change' },
      onSuccess,
    })
    await embyRematchSubmit.handleSubmit()
    expect(resolveSpy).toHaveBeenLastCalledWith('rec-emby', {
      conflict_type: 'emby_conflict',
      tmdb_id: 300,
      season: 1,
      episode: 4,
      file_action: null,
      resolution_action: 'rematch',
    })

    // Case 3: emby_conflict force-continue -> file_action: 'force' with original conflict season/episode
    const embyForceSubmit = useConflictSubmit({
      record: () => embyRecord,
      isRetryMode: () => false,
      needManualInput: () => false,
      selectedTmdbId: { value: 100 },
      selectedSeason: { value: 9 },
      selectedEpisode: { value: 9 },
      embyStep: { value: 1 },
      fileAction: { value: 'overwrite' },
      embyAction: { value: 'force' },
      embyConflictInfo: () => ({ season: 1, episode: 3 }),
      onSuccess,
    })
    await embyForceSubmit.handleSubmit()
    expect(resolveSpy).toHaveBeenLastCalledWith('rec-emby', {
      conflict_type: 'emby_conflict',
      tmdb_id: 100,
      season: 1,
      episode: 3,
      file_action: 'force',
    })
    expect(onSuccess).toHaveBeenCalledTimes(3)
  })

  it('useFolderBrowser tracks 115 ancestor file_ids for breadcrumb navigation and handles reset(/115网盘/...) safely', async () => {
    const responses: Record<string, BrowseResponse> = {
      '/115网盘': {
        current_path: '/115网盘',
        parent_path: null,
        current_file_id: '0',
        parent_file_id: null,
        total: 1,
        page: 1,
        page_size: 100,
        entries: [
          {
            name: 'Anime',
            path: '/115网盘/Anime',
            is_dir: true,
            size: null,
            mtime: null,
            provider: '115',
            file_id: 'cid-anime',
          },
        ],
      },
      '/115网盘/Anime': {
        current_path: '/115网盘/Anime',
        parent_path: '/115网盘',
        current_file_id: 'cid-anime',
        parent_file_id: '0',
        total: 1,
        page: 1,
        page_size: 100,
        entries: [
          {
            name: '2026',
            path: '/115网盘/Anime/2026',
            is_dir: true,
            size: null,
            mtime: null,
            provider: '115',
            file_id: 'cid-2026',
          },
        ],
      },
      '/115网盘/Anime/2026': {
        current_path: '/115网盘/Anime/2026',
        parent_path: '/115网盘/Anime',
        current_file_id: 'cid-2026',
        parent_file_id: 'cid-anime',
        total: 1,
        page: 1,
        page_size: 100,
        entries: [
          {
            name: 'ShowA',
            path: '/115网盘/Anime/2026/ShowA',
            is_dir: true,
            size: null,
            mtime: null,
            provider: '115',
            file_id: 'cid-show',
          },
        ],
      },
      '/115网盘/Anime/2026/ShowA': {
        current_path: '/115网盘/Anime/2026/ShowA',
        parent_path: '/115网盘/Anime/2026',
        current_file_id: 'cid-show',
        parent_file_id: 'cid-2026',
        total: 0,
        page: 1,
        page_size: 100,
        entries: [],
      },
    }

    const browseSpy = vi.spyOn(fsApi, 'browse').mockImplementation(async (path = '') => {
      return responses[path] ?? responses['/115网盘']!
    })

    const browser = useFolderBrowser()

    // Enter 115 root -> Anime -> 2026 -> ShowA
    browser.enterDirectory({
      name: '115网盘',
      path: '/115网盘',
      is_dir: true,
      size: null,
      mtime: null,
      provider: '115',
      file_id: '0',
      is_virtual: true,
    })
    await Promise.resolve()
    browser.enterDirectory(browser.entries.value[0]!)
    await Promise.resolve()
    browser.enterDirectory(browser.entries.value[0]!)
    await Promise.resolve()
    browser.enterDirectory(browser.entries.value[0]!)
    await Promise.resolve()

    expect(browser.currentPath.value).toBe('/115网盘/Anime/2026/ShowA')
    expect(browser.currentFileId.value).toBe('cid-show')

    // Breadcrumb jump directly to ancestor /115网盘/Anime must send its tracked file_id
    browseSpy.mockClear()
    browser.navigateTo('/115网盘/Anime')
    await Promise.resolve()
    expect(browseSpy).toHaveBeenCalledWith('/115网盘/Anime', 1, 100, '115', 'cid-anime')
    expect(browser.currentPath.value).toBe('/115网盘/Anime')
    expect(browser.currentFileId.value).toBe('cid-anime')

    // reset('/115网盘/...') must safely enter 115 root via provider '115' and file_id '0' (not local FS)
    browseSpy.mockClear()
    browser.reset('/115网盘/Anime/2026')
    await Promise.resolve()
    expect(browser.currentProvider.value).toBe('115')
    expect(browseSpy).toHaveBeenCalledWith('/115网盘', 1, 100, '115', '0')
    expect(browser.currentPath.value).toBe('/115网盘')
    expect(browser.currentFileId.value).toBe('0')
  })
})
