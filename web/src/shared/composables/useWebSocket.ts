/**
 * WebSocket 客户端 - 实时接收刮削进度
 */
import { ref, reactive, onUnmounted, computed } from 'vue'
import { STORAGE_KEYS } from '@/config/constants'
import { onAccessTokenRefreshed, refreshStoredAccessToken } from '@/shared/api/client'
import type {
  JobProgress,
  NeedActionInfo,
  WSMessage,
  MessageHandler,
} from './wsTypes'
import { createProgressThrottle, createHandlerThrottle } from './wsThrottle'

// 消息类型与处理器类型见 ./wsTypes（对外 API 经下方 re-export 保持稳定）
export type {
  WSMessage,
  JobProgress,
  NeedActionInfo,
  HistoryUpdate,
  HistoryDetailUpdate,
  HistoryDetailLogStep,
} from './wsTypes'

// 使用 window 存储全局单例，防止 HMR 导致多实例
interface WebSocketGlobalState {
  ws: WebSocket | null
  clientId: string | null
  reconnectTimer: ReturnType<typeof setTimeout> | null
  heartbeatTimer: ReturnType<typeof setInterval> | null
  isConnected: ReturnType<typeof ref<boolean>>
  jobProgress: Map<string, JobProgress>
  pendingActions: Map<string, NeedActionInfo>
  handlers: Set<MessageHandler>
  intentionalClose: boolean
  authRefreshRetried: boolean
  authRefreshInProgress: boolean
  disconnectedDueToAuth: boolean
  unsubscribeTokenRefresh?: () => void
}

declare global {
  interface Window {
    __WS_STATE__?: WebSocketGlobalState
  }
}

function createInitialState(): WebSocketGlobalState {
  return {
    ws: null,
    clientId: null,
    reconnectTimer: null,
    heartbeatTimer: null,
    isConnected: ref(false),
    jobProgress: reactive(new Map()),
    pendingActions: reactive(new Map()),
    handlers: new Set(),
    intentionalClose: false,
    authRefreshRetried: false,
    authRefreshInProgress: false,
    disconnectedDueToAuth: false,
  }
}

let fallbackState: WebSocketGlobalState | null = null

// 初始化或获取全局状态（兼容无 window 的测试/SSR 环境）
function getGlobalState(): WebSocketGlobalState {
  if (typeof window === 'undefined') {
    if (!fallbackState) {
      fallbackState = createInitialState()
    }
    return fallbackState
  }
  if (!window.__WS_STATE__) {
    window.__WS_STATE__ = createInitialState()
  }
  return window.__WS_STATE__
}

// WebSocket 服务器地址 - 通过反向代理连接，自动适配协议和端口
function getWsUrl(): string {
  if (typeof window === 'undefined' || !window.location) {
    return 'ws://localhost/ws'
  }
  return `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}/ws`
}

// 重连配置
const RECONNECT_DELAY = 3000
const HEARTBEAT_INTERVAL = 30000

/**
 * 通知所有处理器
 */
function notifyHandlers(msg: WSMessage): void {
  getGlobalState().handlers.forEach((handler) => {
    try {
      handler(msg)
    } catch (e) {
      console.error('[WS] 处理器错误:', e)
    }
  })
}

// 进度节流（写入 state.jobProgress）与 handler 通知节流（实现见 wsThrottle）
const { throttledProgressUpdate, discardProgress } = createProgressThrottle((jobId, progress) => {
  getGlobalState().jobProgress.set(jobId, progress)
})
const { scheduleHandlerNotification, discardHandlerNotifications } = createHandlerThrottle(notifyHandlers)

/**
 * 建立 WebSocket 连接（内部实现，可保留 4401 单次刷新重试状态）
 */
function connectInternal(isAuthRetry = false): void {
  const state = getGlobalState()
  // 防止重复连接：检查 OPEN 和 CONNECTING 状态
  if (state.ws?.readyState === WebSocket.OPEN || state.ws?.readyState === WebSocket.CONNECTING) {
    return
  }

  state.intentionalClose = false
  if (!isAuthRetry) {
    state.authRefreshRetried = false
    state.disconnectedDueToAuth = false
  }

  // 无登录态不连接（服务端 token 鉴权必拒），避免未登录页反复重连；
  // 登录成功后由 auth store 再次调用 connect()
  const token = localStorage.getItem(STORAGE_KEYS.ACCESS_TOKEN)
  if (!token) {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer)
      state.reconnectTimer = null
    }
    return
  }

  try {
    // 浏览器 WebSocket 无法携带 Authorization 头，token 经查询参数传递
    const url = `${getWsUrl()}?token=${encodeURIComponent(token)}`
    const ws = new WebSocket(url)
    state.ws = ws

    ws.onopen = () => {
      if (state.ws !== ws) return
      console.log('[WS] 连接成功')
      state.isConnected.value = true
      state.authRefreshRetried = false
      state.disconnectedDueToAuth = false
      startHeartbeat()
    }

    ws.onclose = (event) => {
      if (state.ws !== ws) return
      console.log('[WS] 连接关闭', event.code)
      state.ws = null
      state.isConnected.value = false
      state.clientId = null
      stopHeartbeat()
      if (state.intentionalClose) {
        return
      }
      if (event.code === 4401) {
        if (state.authRefreshRetried) {
          console.warn('[WS] 鉴权刷新重试后仍失败，停止重连')
          state.disconnectedDueToAuth = true
          return
        }
        state.authRefreshRetried = true
        state.disconnectedDueToAuth = true
        state.authRefreshInProgress = true
        console.warn('[WS] 鉴权失败，尝试刷新 Token 后重连')
        void refreshStoredAccessToken()
          .then((refreshed) => {
            state.authRefreshInProgress = false
            if (state.intentionalClose) return
            if (refreshed?.accessToken) {
              state.disconnectedDueToAuth = false
              connectInternal(true)
            } else {
              console.warn('[WS] 鉴权刷新失败，停止重连')
            }
          })
          .catch((error) => {
            state.authRefreshInProgress = false
            console.warn('[WS] 鉴权刷新异常，停止重连:', error)
          })
        return
      }
      scheduleReconnect()
    }

    ws.onerror = (error) => {
      if (state.ws !== ws) return
      console.error('[WS] 连接错误:', error)
    }

    ws.onmessage = (event) => {
      if (state.ws !== ws) return
      try {
        const msg: WSMessage = JSON.parse(event.data)
        handleMessage(msg)
      } catch (e) {
        console.error('[WS] 解析消息失败:', e)
      }
    }
  } catch (e) {
    console.error('[WS] 创建连接失败:', e)
    scheduleReconnect()
  }
}

/**
 * 连接 WebSocket
 */
function connect(): void {
  connectInternal(false)
}

/**
 * 外部 Token 刷新成功后触发：若此前因鉴权断开，则立即恢复实时通道
 */
export function reconnectOnTokenRefresh(): void {
  const state = getGlobalState()
  if (state.intentionalClose || state.authRefreshInProgress || !state.disconnectedDueToAuth) {
    return
  }
  connect()
}

if (typeof onAccessTokenRefreshed === 'function') {
  const state = getGlobalState()
  state.unsubscribeTokenRefresh?.()
  state.unsubscribeTokenRefresh = onAccessTokenRefreshed(reconnectOnTokenRefresh)
}

/**
 * 处理收到的消息
 */
function handleMessage(msg: WSMessage): void {
  const state = getGlobalState()
  const { type, job_id, payload } = msg

  switch (type) {
    case 'connected':
      state.clientId = payload?.client_id || msg.client_id
      console.log('[WS] 客户端已连接')
      break

    case 'ping':
      // 响应服务端心跳探测，维持连接活跃（服务端对 pong 不再回发）
      send({ type: 'pong' })
      break

    case 'pong':
      // 心跳响应，忽略
      break

    case 'job_created':
      console.log('[WS] 任务已创建')
      break

    case 'job_progress':
      if (job_id && payload) {
        // 使用节流更新，避免频繁触发 Vue 响应式更新导致 UI 卡死
        throttledProgressUpdate(job_id, payload as JobProgress)
      }
      break

    case 'job_completed':
      if (job_id) {
        state.jobProgress.delete(job_id)
        state.pendingActions.delete(job_id)
      }
      break

    case 'job_failed':
      if (job_id) {
        discardProgress(job_id)
        state.jobProgress.delete(job_id)
        state.pendingActions.delete(job_id)
      }
      break

    case 'job_cancelled':
      if (job_id) {
        discardProgress(job_id)
        state.jobProgress.delete(job_id)
        state.pendingActions.delete(job_id)
        discardHandlerNotifications(job_id)
      }
      break

    case 'need_action':
      if (job_id && payload) {
        state.pendingActions.set(job_id, {
          job_id,
          action_type: payload.action_type,
          options: payload.options,
        })
      }
      break

    case 'log':
      // 日志消息，可以在控制台输出或存储
      if (job_id && payload) {
        console.log('[WS] 收到任务日志')
      }
      break

    // 历史记录详情页实时更新（由注册的 handler 处理，这里只做日志）
    case 'history_detail_update':
      console.log('[WS] 收到历史记录详情更新')
      break

    case 'history_detail_log':
      console.log('[WS] 收到历史记录详情日志')
      break
  }

  // 通知所有注册的处理器（对 job_progress 消息进行节流）
  if (type === 'job_progress') {
    // job_progress 消息已通过 throttledProgressUpdate 处理，
    // 对 handlers 也进行节流，避免频繁调用
    scheduleHandlerNotification(msg)
  } else {
    if (job_id && (type === 'job_completed' || type === 'job_failed' || type === 'job_cancelled')) {
      discardProgress(job_id)
      discardHandlerNotifications(job_id)
    }
    // 其他消息立即通知
    notifyHandlers(msg)
  }
}

/**
 * 发送消息
 */
function send(data: object): boolean {
  const state = getGlobalState()
  if (state.ws?.readyState !== WebSocket.OPEN) {
    console.warn('[WS] 连接未就绪，无法发送消息')
    return false
  }
  state.ws.send(JSON.stringify(data))
  return true
}

/**
 * 订阅任务进度
 */
function subscribe(jobIds: string[]): void {
  send({ type: 'subscribe', job_ids: jobIds })
}

/**
 * 取消订阅
 */
function unsubscribe(jobIds: string[]): void {
  send({ type: 'unsubscribe', job_ids: jobIds })
}

/**
 * 发送用户操作响应
 */
function sendUserAction(jobId: string, actionType: string, selection: any): void {
  send({
    type: 'user_action',
    job_id: jobId,
    action_type: actionType,
    selection,
  })
  // 清除待处理操作
  getGlobalState().pendingActions.delete(jobId)
}

/**
 * 启动心跳
 */
function startHeartbeat(): void {
  stopHeartbeat()
  const state = getGlobalState()
  state.heartbeatTimer = setInterval(() => {
    send({ type: 'ping' })
  }, HEARTBEAT_INTERVAL)
}

/**
 * 停止心跳
 */
function stopHeartbeat(): void {
  const state = getGlobalState()
  if (state.heartbeatTimer) {
    clearInterval(state.heartbeatTimer)
    state.heartbeatTimer = null
  }
}

/**
 * 安排重连
 */
function scheduleReconnect(): void {
  const state = getGlobalState()
  if (state.intentionalClose || state.reconnectTimer) return
  state.reconnectTimer = setTimeout(() => {
    state.reconnectTimer = null
    if (state.intentionalClose) return
    console.log('[WS] 尝试重连...')
    connect()
  }, RECONNECT_DELAY)
}

/**
 * 断开连接
 */
function disconnect(): void {
  const state = getGlobalState()
  state.intentionalClose = true
  state.authRefreshRetried = false
  state.authRefreshInProgress = false
  state.disconnectedDueToAuth = false
  if (state.reconnectTimer) {
    clearTimeout(state.reconnectTimer)
    state.reconnectTimer = null
  }
  stopHeartbeat()
  if (state.ws) {
    state.ws.onopen = null
    state.ws.onclose = null
    state.ws.onerror = null
    state.ws.onmessage = null
    state.ws.close()
    state.ws = null
  }
  state.isConnected.value = false
  state.clientId = null
}

/**
 * WebSocket Composable
 */
export function useWebSocket() {
  const state = getGlobalState()

  // 注册消息处理器
  const registerHandler = (handler: MessageHandler) => {
    getGlobalState().handlers.add(handler)
  }

  // 注销消息处理器
  const unregisterHandler = (handler: MessageHandler) => {
    getGlobalState().handlers.delete(handler)
  }

  // 组件卸载时自动清理
  onUnmounted(() => {
    // 不断开全局连接，只清理当前组件的处理器
  })

  // 获取任务进度
  const getJobProgress = (jobId: string): JobProgress | undefined => {
    return getGlobalState().jobProgress.get(jobId)
  }

  // 获取待处理操作
  const getPendingAction = (jobId: string): NeedActionInfo | undefined => {
    return getGlobalState().pendingActions.get(jobId)
  }

  return {
    // 状态
    isConnected: state.isConnected,
    clientId: computed(() => getGlobalState().clientId),
    jobProgress: state.jobProgress,
    pendingActions: state.pendingActions,

    // 方法
    connect,
    disconnect,
    reconnectOnTokenRefresh,
    subscribe,
    unsubscribe,
    sendUserAction,
    send,

    // 处理器管理
    registerHandler,
    unregisterHandler,

    // 辅助方法
    getJobProgress,
    getPendingAction,
  }
}
