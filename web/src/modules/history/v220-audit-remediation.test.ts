import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createRenderer, defineComponent, nextTick, type Component } from 'vue'
import type { HistoryRecord } from './types'

const mocks = vi.hoisted(() => ({
  retryRecord: vi.fn(),
  listRecords: vi.fn(),
  getSummary: vi.fn(),
  getRecord: vi.fn(),
  getLogs: vi.fn(),
  getLogStats: vi.fn(),
  route: { params: { id: 'rec-42' } as Record<string, string>, query: {} as Record<string, unknown> },
}))

vi.mock('@/modules/history/api', () => ({
  historyApi: {
    retryRecord: mocks.retryRecord,
    listRecords: mocks.listRecords,
    getSummary: mocks.getSummary,
    getRecord: mocks.getRecord,
  },
}))
vi.mock('@/modules/history', () => ({
  historyApi: {
    listRecords: mocks.listRecords,
    getSummary: mocks.getSummary,
  },
}))
vi.mock('@/shared/api/logs', () => ({
  getLogs: mocks.getLogs,
  getLogStats: mocks.getLogStats,
}))
vi.mock('vue-router', () => ({
  useRoute: () => mocks.route,
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
}))
vi.mock('naive-ui', () => ({
  useMessage: () => ({
    info: vi.fn(),
    warning: vi.fn(),
    success: vi.fn(),
    error: vi.fn(),
  }),
}))

interface TestNode {
  tag: string
  children: TestNode[]
  parent: TestNode | null
}
const createNode = (tag: string): TestNode => ({ tag, children: [], parent: null })
const renderer = createRenderer<TestNode, TestNode>({
  patchProp: () => {},
  insert: (child, parent, anchor = null) => {
    child.parent = parent
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
  },
  remove: (el) => {
    if (!el.parent) return
    const idx = el.parent.children.indexOf(el)
    if (idx >= 0) el.parent.children.splice(idx, 1)
    el.parent = null
  },
  createElement: createNode,
  createText: () => createNode('text'),
  createComment: () => createNode('comment'),
  setText: () => {},
  setElementText: () => {},
  parentNode: (el) => el.parent,
  nextSibling: () => null,
})

function mountComponent(component: Component) {
  const root = createNode('root')
  const app = renderer.createApp(component)
  app.mount(root)
  return { unmount: () => app.unmount() }
}

const flush = async () => {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
}

describe('v2.2.0 audit frontend remediations', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.route.params.id = 'rec-42'
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('B6: normalizes AppException error.message into response.data.detail and vice versa', async () => {
    vi.stubGlobal('localStorage', {
      getItem: () => null,
      setItem: () => {},
      removeItem: () => {},
    })
    vi.stubGlobal('window', { location: { pathname: '/' } })

    const { default: api } = await import('@/shared/api/client')
    const rejectedError = {
      message: 'Request failed with status code 400',
      config: { url: '/files/browse' },
      response: {
        status: 400,
        data: { error: { code: 'INVALID_FOLDER', message: '目录不存在或无访问权限' } },
      },
    }
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      const handlers = (api.interceptors.response as unknown as {
        handlers: Array<{ rejected?: (err: unknown) => Promise<unknown> }>
      }).handlers
      const rejectHandler = handlers.find((h) => typeof h?.rejected === 'function')?.rejected
      expect(rejectHandler).toBeDefined()

      await expect(rejectHandler!(rejectedError)).rejects.toBe(rejectedError)
      expect((rejectedError.response.data as { detail?: string }).detail).toBe('目录不存在或无访问权限')

      const detailOnlyError = {
        message: 'Request failed with status code 403',
        config: { url: '/files/browse' },
        response: {
          status: 403,
          data: { detail: '越界访问已被拦截' },
        },
      }
      await expect(rejectHandler!(detailOnlyError)).rejects.toBe(detailOnlyError)
      expect((detailOnlyError.response.data as { error?: { message?: string } }).error?.message).toBe('越界访问已被拦截')
    } finally {
      errSpy.mockRestore()
    }
  })

  it('B14: replies with pong when receiving server ping frames', async () => {
    const sent: string[] = []
    class FakeSocket {
      static instances: FakeSocket[] = []
      static OPEN = 1
      static CONNECTING = 0
      readyState = FakeSocket.OPEN
      onopen?: () => void
      onclose?: (event: { code: number }) => void
      onerror?: (error: unknown) => void
      onmessage?: (event: { data: string }) => void
      send = (data: string) => {
        sent.push(data)
      }
      close = vi.fn()
      constructor(_url: string) {
        FakeSocket.instances.push(this)
      }
    }

    vi.stubGlobal('window', {
      location: { protocol: 'http:', host: '127.0.0.1:8080' },
      __WS_STATE__: undefined,
    })
    vi.stubGlobal('localStorage', { getItem: () => 'jwt-token' })
    vi.stubGlobal('WebSocket', FakeSocket)

    const { useWebSocket } = await import('@/shared/composables/useWebSocket')
    let ws!: ReturnType<typeof useWebSocket>
    const mounted = mountComponent(defineComponent({
      setup: () => {
        ws = useWebSocket()
        return () => null
      },
    }))
    ws.connect()
    const socket = FakeSocket.instances[0]
    expect(socket).toBeDefined()
    socket!.onmessage?.({ data: JSON.stringify({ type: 'ping', timestamp: 12345 }) })
    expect(sent).toEqual([JSON.stringify({ type: 'pong' })])
    ws.disconnect()
    mounted.unmount()
  })

  it('O7: reloads the history list once after batch retrying multiple records', async () => {
    const { useHistoryBatchRetry } = await import('@/modules/history/hooks/useHistoryBatchRetry')
    mocks.retryRecord.mockResolvedValue({ queued: true })
    const reload = vi.fn().mockResolvedValue(undefined)
    const clearSelection = vi.fn()
    const records: HistoryRecord[] = ['r1', 'r2', 'r3'].map((id) => ({
      id,
      display_id: 1,
      task_name: 'task',
      folder_path: `/media/${id}.mkv`,
      executed_at: '2026-01-01T00:00:00',
      status: 'failed',
      source: 'manual',
      total_files: 1,
      success_count: 0,
      failed_count: 1,
      duration_seconds: 1,
      started_at: null,
      error_message: null,
      manual_job_id: null,
      scrape_job_id: null,
      title: null,
      tmdb_id: 100,
      season_number: 1,
      episode_number: 1,
    }))

    let batch!: ReturnType<typeof useHistoryBatchRetry>
    const mounted = mountComponent(defineComponent({
      setup: () => {
        batch = useHistoryBatchRetry({
          records: () => records,
          reload,
          clearSelection,
        })
        return () => null
      },
    }))

    const completed = await batch.run(['r1', 'r2', 'r3'])
    expect(completed).toBe(true)
    expect(mocks.retryRecord).toHaveBeenCalledTimes(3)
    expect(reload).toHaveBeenCalledTimes(1)
    expect(clearSelection).toHaveBeenCalledTimes(1)
    mounted.unmount()
  })

  it('O8: respects autoStart=false and pauses/resumes polling on visibilitychange', async () => {
    vi.useFakeTimers()
    mocks.getLogs.mockResolvedValue({ items: [], total: 0 })

    const listeners = new Map<string, Set<() => void>>()
    const fakeDocument = {
      visibilityState: 'visible' as 'visible' | 'hidden',
      addEventListener: (name: string, fn: () => void) => {
        if (!listeners.has(name)) listeners.set(name, new Set())
        listeners.get(name)!.add(fn)
      },
      removeEventListener: (name: string, fn: () => void) => {
        listeners.get(name)?.delete(fn)
      },
    }
    vi.stubGlobal('document', fakeDocument)
    vi.stubGlobal('window', {
      setInterval: globalThis.setInterval.bind(globalThis),
      clearInterval: globalThis.clearInterval.bind(globalThis),
    })

    const { useLogFeed } = await import('@/shared/composables/useLogFeed')
    let feed!: ReturnType<typeof useLogFeed>
    const mounted = mountComponent(defineComponent({
      setup: () => {
        feed = useLogFeed({ autoRefreshInterval: 1000, autoStart: false })
        return () => null
      },
    }))

    // autoStart=false should not trigger background polling on mount
    await vi.advanceTimersByTimeAsync(3500)
    expect(mocks.getLogs).not.toHaveBeenCalled()

    // Enabling auto-refresh polls while visible
    feed.startAutoRefresh()
    await vi.advanceTimersByTimeAsync(1100)
    expect(mocks.getLogs).toHaveBeenCalledTimes(1)

    // Hiding the document pauses polling
    fakeDocument.visibilityState = 'hidden'
    listeners.get('visibilitychange')?.forEach((fn) => fn())
    await vi.advanceTimersByTimeAsync(3500)
    expect(mocks.getLogs).toHaveBeenCalledTimes(1)

    // Returning to visible resumes polling
    fakeDocument.visibilityState = 'visible'
    listeners.get('visibilitychange')?.forEach((fn) => fn())
    await vi.advanceTimersByTimeAsync(1100)
    expect(mocks.getLogs).toHaveBeenCalledTimes(2)

    mounted.unmount()
    await vi.advanceTimersByTimeAsync(3500)
    expect(mocks.getLogs).toHaveBeenCalledTimes(2)
  })

  it('O9: refreshes useHomeStats on history WS events and applies history_updated without job_id in detail hook', async () => {
    vi.useFakeTimers()
    class FakeSocket {
      static instances: FakeSocket[] = []
      static OPEN = 1
      static CONNECTING = 0
      readyState = FakeSocket.OPEN
      onopen?: () => void
      onmessage?: (event: { data: string }) => void
      send = vi.fn()
      close = vi.fn()
      constructor(_url: string) {
        FakeSocket.instances.push(this)
      }
    }
    vi.stubGlobal('window', {
      location: { protocol: 'http:', host: '127.0.0.1:8080' },
      __WS_STATE__: undefined,
    })
    vi.stubGlobal('localStorage', { getItem: () => 'jwt-token' })
    vi.stubGlobal('WebSocket', FakeSocket)

    mocks.listRecords.mockResolvedValue({ records: [], total: 1 })
    mocks.getSummary.mockResolvedValue({ total: 1, success: 1, failed: 0, weekly: [{ date: '2026-12-26', count: 1 }] })
    mocks.getRecord.mockResolvedValue({
      id: 'rec-42',
      display_id: 42,
      task_name: 'task',
      folder_path: '/media/show.mkv',
      executed_at: '2026-12-26T00:00:00',
      status: 'running',
      source: 'manual',
      total_files: 1,
      success_count: 0,
      failed_count: 0,
      duration_seconds: 0,
      title: 'Old Title',
      scrape_logs: [],
    })

    const { useWebSocket } = await import('@/shared/composables/useWebSocket')
    const { useHomeStats } = await import('@/modules/home/hooks/useHomeStats')
    const { useHistoryRecordDetail } = await import('@/modules/history/hooks/useHistoryRecordDetail')

    const ws = useWebSocket()
    ws.connect()
    const socket = FakeSocket.instances[0]!
    socket.onopen?.()

    let detail!: ReturnType<typeof useHistoryRecordDetail>
    const mounted = mountComponent(defineComponent({
      setup: () => {
        useHomeStats()
        detail = useHistoryRecordDetail()
        return () => null
      },
    }))

    await flush()
    expect(mocks.getSummary).toHaveBeenCalledTimes(1)
    expect(detail.record.value?.status).toBe('running')

    // Emit history_updated with payload.id and NO job_id (matching server notify_history_updated)
    socket.onmessage?.({
      data: JSON.stringify({
        type: 'history_updated',
        payload: {
          id: 'rec-42',
          updates: { status: 'success', title: 'Updated Title', season_number: 2, episode_number: 5 },
        },
        timestamp: '2026-12-26T00:00:01',
      }),
    })

    expect(detail.record.value?.status).toBe('success')
    expect(detail.record.value?.title).toBe('Updated Title')
    expect(detail.record.value?.season_number).toBe(2)
    expect(detail.record.value?.episode_number).toBe(5)

    // Debounced home stats refresh fires after 300ms
    await vi.advanceTimersByTimeAsync(350)
    await flush()
    expect(mocks.getSummary).toHaveBeenCalledTimes(2)

    ws.disconnect()
    mounted.unmount()
  })
})
