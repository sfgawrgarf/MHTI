import axios, { AxiosError, type InternalAxiosRequestConfig } from 'axios'

const DEFAULT_API_BASE_URL = import.meta.env.VITE_API_BASE_URL?.trim() || '/api'

const api = axios.create({
  baseURL: DEFAULT_API_BASE_URL,
  timeout: 60000, // 60秒，兼容长时间刮削操作
  headers: {
    'Content-Type': 'application/json',
  },
})

// Token 存储键（与 auth store 保持一致）
const ACCESS_TOKEN_KEY = 'access_token'
const REFRESH_TOKEN_KEY = 'refresh_token'
const SESSION_ID_KEY = 'session_id'
const EXPIRES_AT_KEY = 'expires_at'

// 所有并发请求共享同一次刷新，并且无论成功或失败都会被 settle。
export interface AccessTokenRefreshResult {
  accessToken: string
  expiresIn: number
}

let refreshPromise: Promise<AccessTokenRefreshResult | null> | null = null
const tokenRefreshListeners = new Set<() => void>()

export function onAccessTokenRefreshed(listener: () => void): () => void {
  tokenRefreshListeners.add(listener)
  return () => {
    tokenRefreshListeners.delete(listener)
  }
}

function notifyAccessTokenRefreshed(): void {
  tokenRefreshListeners.forEach((listener) => {
    try {
      listener()
    } catch (e) {
      console.error('[API] Token 刷新监听回调失败:', e)
    }
  })
}

function normalizeBaseUrl(value: string): string {
  const normalized = value.trim().replace(/\/+$/, '')
  return normalized || DEFAULT_API_BASE_URL
}

export function getApiBaseUrl(): string {
  return normalizeBaseUrl(api.defaults.baseURL || DEFAULT_API_BASE_URL)
}

export async function initializeApiBaseUrl(): Promise<void> {
  try {
    // This bootstrap endpoint is always served by the page origin so it can
    // tell the already-built frontend where the API is exposed at runtime.
    const response = await axios.get<{ apiBaseUrl?: string }>(
      `${normalizeBaseUrl(DEFAULT_API_BASE_URL)}/config/frontend`,
      { timeout: 5000 }
    )
    if (response.data.apiBaseUrl?.trim()) {
      api.defaults.baseURL = normalizeBaseUrl(response.data.apiBaseUrl)
    }
  } catch (error) {
    console.warn('[API] 无法读取运行时配置，继续使用默认地址', error)
  }
}

// 获取 token
function getToken(): string | null {
  return localStorage.getItem(ACCESS_TOKEN_KEY)
}

// 获取 refresh token
function getRefreshToken(): string | null {
  return localStorage.getItem(REFRESH_TOKEN_KEY)
}

// 获取过期时间
function getExpiresAt(): number | null {
  const expires = localStorage.getItem(EXPIRES_AT_KEY)
  return expires ? parseInt(expires, 10) : null
}

// 检查 token 是否即将过期（提前 2 分钟）
function isTokenExpiringSoon(): boolean {
  const expiresAt = getExpiresAt()
  if (!expiresAt) return false
  // 提前 2 分钟刷新
  return Date.now() > expiresAt - 2 * 60 * 1000
}

// 更新 token
function updateTokens(accessToken: string, refreshToken: string, expiresIn: number) {
  localStorage.setItem(ACCESS_TOKEN_KEY, accessToken)
  localStorage.setItem(REFRESH_TOKEN_KEY, refreshToken)
  const expireTime = Date.now() + expiresIn * 1000
  localStorage.setItem(EXPIRES_AT_KEY, expireTime.toString())
}

// 清除 token
export function clearStoredAuthTokens() {
  localStorage.removeItem(ACCESS_TOKEN_KEY)
  localStorage.removeItem(REFRESH_TOKEN_KEY)
  localStorage.removeItem(SESSION_ID_KEY)
  localStorage.removeItem(EXPIRES_AT_KEY)
}

// 刷新 token
async function refreshAccessToken(): Promise<AccessTokenRefreshResult | null> {
  const refreshToken = getRefreshToken()
  if (!refreshToken) {
    console.log('[API] 没有 Refresh Token，无法刷新')
    return null
  }

  try {
    console.log('[API] 开始刷新 Token')
    // 使用原始 axios 避免拦截器循环
    const response = await axios.post(`${getApiBaseUrl()}/auth/refresh`, {
      refresh_token: refreshToken,
    }, { timeout: 15000 })

    const { access_token, refresh_token, expires_in } = response.data
    if (!access_token || !refresh_token || !expires_in) {
      throw new Error('刷新响应缺少令牌')
    }
    // Do not resurrect a session after logout or overwrite a newer login.
    if (getRefreshToken() !== refreshToken) return null
    updateTokens(access_token, refresh_token, expires_in)
    console.log('[API] Token 刷新成功，有效期', expires_in, '秒')
    return { accessToken: access_token, expiresIn: expires_in }
  } catch (error) {
    const status = (error as { response?: { status?: number } }).response?.status
    if (status === 401 || status === 403) return null
    throw error
  }
}

export function refreshStoredAccessToken(): Promise<AccessTokenRefreshResult | null> {
  if (!refreshPromise) {
    refreshPromise = refreshAcrossTabs()
      .then((result) => {
        if (result?.accessToken) {
          notifyAccessTokenRefreshed()
        }
        return result
      })
      .finally(() => {
        refreshPromise = null
      })
  }
  return refreshPromise
}

async function refreshAcrossTabs(): Promise<AccessTokenRefreshResult | null> {
  const previousToken = getRefreshToken()
  if (!previousToken) return null
  // Without an origin-wide lock (e.g. plain HTTP), rotating a shared token is
  // unsafe. Require a fresh login instead of risking revocation in other tabs.
  if (typeof navigator === 'undefined' || !navigator.locks) return null
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 20000)
  try {
    return await navigator.locks.request('mhti-auth-refresh', { signal: controller.signal }, async () => {
      clearTimeout(timer)
      if (getRefreshToken() !== previousToken) {
        const accessToken = getToken()
        const expiresIn = Math.floor(((getExpiresAt() || 0) - Date.now()) / 1000)
        return accessToken && expiresIn > 0 ? { accessToken, expiresIn } : null
      }
      return refreshAccessToken()
    })
  } finally {
    clearTimeout(timer)
  }
}

type SessionRequest = InternalAxiosRequestConfig & { _retry?: boolean; authSession?: string | null }

// 跳过认证相关接口
const AUTH_PATHS = ['/auth/login', '/auth/register', '/auth/refresh', '/auth/status']
const AUTH_LOGIN_REGISTER_PATHS = ['/auth/login', '/auth/register']

// 请求拦截器
api.interceptors.request.use(
  async (config: SessionRequest) => {
    const session = localStorage.getItem(SESSION_ID_KEY)
    if (config.authSession !== undefined && config.authSession !== session) {
      throw new Error('登录会话已变更，请重新操作')
    }
    config.authSession = session
    if (AUTH_PATHS.some((path) => config.url?.includes(path))) {
      const token = getToken()
      if (token && !config.url?.includes('/auth/refresh')) {
        config.headers.Authorization = `Bearer ${token}`
      }
      return config
    }

    const token = getToken()
    if (!token) {
      return config
    }

    // 检查 token 是否即将过期
    if (isTokenExpiringSoon()) {
      console.log('[API] Token 即将过期，尝试刷新')
      const refreshed = await refreshStoredAccessToken().catch(() => null)
      // 刷新失败时使用旧 token 继续，让响应拦截器统一完成登出。
      if (localStorage.getItem(SESSION_ID_KEY) !== session) throw new Error('登录会话已变更，请重新操作')
      config.headers.Authorization = `Bearer ${refreshed?.accessToken || token}`
    } else {
      config.headers.Authorization = `Bearer ${token}`
    }

    return config
  },
  (error) => {
    return Promise.reject(error)
  }
)

function normalizeErrorPayload(error: AxiosError): string {
  const data = error.response?.data as
    | { detail?: string; error?: { message?: string } }
    | undefined
  if (data && typeof data === 'object') {
    if (!data.detail && data.error?.message) {
      data.detail = data.error.message
    } else if (data.detail && !data.error) {
      data.error = { message: data.detail }
    }
  }
  return data?.detail || data?.error?.message || error.message || '请求失败'
}

// 响应拦截器
api.interceptors.response.use(
  (response) => {
    return response
  },
  async (error: AxiosError) => {
    const normalizedMessage = normalizeErrorPayload(error)
    const originalRequest = error.config as SessionRequest

    // 401 未授权处理
    if (error.response?.status === 401 && originalRequest && !originalRequest._retry) {
      // 登录 / 注册接口本身的 401 不触发刷新、重试或清空当前会话
      if (AUTH_LOGIN_REGISTER_PATHS.some((path) => originalRequest.url?.includes(path))) {
        return Promise.reject(error)
      }
      if (originalRequest.authSession !== localStorage.getItem(SESSION_ID_KEY)) return Promise.reject(error)
      // 如果是 refresh 接口失败，清除 token 并跳转登录
      if (originalRequest.url?.includes('/auth/refresh')) {
        console.log('[API] Refresh Token 失效，跳转登录')
        clearStoredAuthTokens()
        if (window.location.pathname !== '/login') {
          window.location.href = '/login'
        }
        return Promise.reject(error)
      }

      originalRequest._retry = true
      const accessToken = getToken()
      const refreshToken = getRefreshToken()
      const session = localStorage.getItem(SESSION_ID_KEY)
      const credentialsChanged = () => getToken() !== accessToken
        || getRefreshToken() !== refreshToken || localStorage.getItem(SESSION_ID_KEY) !== session

      // A delayed 401 from the previous login cannot invalidate the current one.
      const authorization = originalRequest.headers.Authorization
      if (accessToken && authorization && authorization !== `Bearer ${accessToken}`) {
        if (!originalRequest.authSession) return Promise.reject(error)
        originalRequest.headers.Authorization = `Bearer ${accessToken}`
        return api(originalRequest)
      }

      try {
        const refreshed = await refreshStoredAccessToken()
        if (refreshed && getToken() === refreshed.accessToken) {
          originalRequest.headers.Authorization = `Bearer ${refreshed.accessToken}`
          return api(originalRequest)
        } else {
          if (credentialsChanged()) return Promise.reject(error)
          // 刷新失败，跳转登录
          console.log('[API] 无法刷新 Token，跳转登录')
          clearStoredAuthTokens()
          if (window.location.pathname !== '/login') {
            window.location.href = '/login'
          }
          return Promise.reject(error)
        }
      } catch (refreshError) {
        console.error('[API] 暂时无法刷新', refreshError)
        return Promise.reject(error)
      }
    }

    // 其他错误处理
    console.error('[API] 请求错误:', normalizedMessage)
    return Promise.reject(error)
  }
)

export default api
