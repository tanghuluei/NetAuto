import axios, { type AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { clearToken, getToken, setToken, TOKEN_KEY } from './tokenStorage'
import type { LoginResponse } from '../types'

/**
 * 认证刷新协调器：集中处理 Access Token 到期后的单飞刷新、多标签页同步与活跃保活。
 *
 * 设计：
 * - 短效 Access Token 由业务请求 Authorization 携带，过期（401）时调用 /auth/refresh；
 * - Refresh Token 仅存在服务端下发的 HttpOnly Cookie 中，JS 不读取；每次刷新后端轮换并滑动顺延；
 * - 同一页面内并发 401 只发一次 /auth/refresh（single-flight），其余请求等待同一结果；
 * - 多标签页并发刷新由后端轮换宽限窗口兜底，冲突标签页通过 BroadcastChannel / localStorage 同步新令牌；
 * - 只有页面打开或发生用户操作/业务请求时才视为活跃，并提前刷新 Access Token 顺延 12 小时；
 *   连续 12 小时无活动（页面未操作、业务请求）Refresh Cookie 过期，需要重新登录。
 */

// 认证接口独立实例：不经过业务拦截器，避免递归与 401 循环
const authClient = axios.create({
  baseURL: '/api',
  timeout: 30000,
  withCredentials: true
})

const REFRESH_ENDPOINT = '/auth/refresh'
// 提前于 Access Token 过期时间前刷新（毫秒）
const PROACTIVE_REFRESH_LEAD_MS = 60_000
// 保活检查周期（毫秒）
const HEARTBEAT_INTERVAL_MS = 30_000
// 最近一次用户活跃后视为「正在使用」的时间窗：窗口内才允许定时主动刷新，避免页面挂着无人操作也永久续期
const ACTIVE_WINDOW_MS = 5 * 60_000
const MAX_REFRESH_RETRY = 2
const RETRY_DELAY_MS = 600

// 跨标签页同步新 Access Token / 退出事件的广播频道与 localStorage 兜底键
// （storage 事件只在同源其他标签页触发，sessionStorage 变更不会跨标签页通知，因此使用 localStorage）
const TOKEN_SYNC_CHANNEL = 'netauto_auth_token_sync'

type RefreshListener = (accessToken: string | null, user?: LoginResponse['user']) => void

let refreshPromise: Promise<string> | null = null
let refreshListeners: RefreshListener[] = []
let sessionExpiredHandler: (() => void) | null = null
let heartbeatTimer: number | null = null
let tokenSync: BroadcastChannel | null = null
let tokenChangedAt = 0
let lastActivityAt = 0
let listenersBound = false

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

function markTokenChanged() {
  tokenChangedAt = Date.now()
}

function markActivity() {
  lastActivityAt = Date.now()
}

/** 读取 JWT 的 iat 与 exp（毫秒），解析失败返回 null；仅用于前端定时保活，后端仍严格校验。 */
export function getTokenExpiry(token: string): { iat: number; exp: number } | null {
  if (!token) return null
  try {
    const parts = token.split('.')
    if (parts.length !== 3) return null
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/')
    const padded = base64 + '='.repeat((4 - (base64.length % 4)) % 4)
    const payload = JSON.parse(window.atob(padded))
    const iat = Number(payload?.iat) * 1000
    const exp = Number(payload?.exp) * 1000
    if (!Number.isFinite(iat) || !Number.isFinite(exp)) return null
    return { iat, exp }
  } catch {
    return null
  }
}

function notifyToken(token: string | null, user?: LoginResponse['user']) {
  for (const listener of refreshListeners) {
    try {
      listener(token, user)
    } catch {
      /* 单个监听器异常不影响其他监听器 */
    }
  }
}

function broadcastToken(token: string, user?: LoginResponse['user']) {
  if (tokenSync) {
    try {
      tokenSync.postMessage({ type: 'token', token, user })
    } catch {
      /* ignore */
    }
  }
  // 写入 localStorage 触发同源其他标签页的 storage 事件（BroadcastChannel 不可用时兜底）
  try {
    window.localStorage.setItem(
      TOKEN_SYNC_CHANNEL,
      JSON.stringify({ type: 'token', token, user, at: Date.now() })
    )
  } catch {
    /* ignore */
  }
}

function applyToken(token: string, user?: LoginResponse['user']) {
  if (!token) return
  setToken(token)
  markTokenChanged()
  broadcastToken(token, user)
}

function applyTokenFromPeer(token: string, user?: LoginResponse['user']) {
  // 其他标签页已刷新出新令牌：同步本页存储与 store，不重复广播
  if (!token) return
  if (token !== getToken()) {
    setToken(token)
  }
  markTokenChanged()
  notifyToken(token, user)
  ensureTokenSyncChannel()
  scheduleHeartbeat()
}

/**
 * 结束当前标签页登录态：
 * - 清理本地 Access Token、停止心跳并通知 Pinia store；
 * - 广播给其他标签页（避免旧令牌在已撤销 / 已禁用后继续被使用）；
 * - navigate=false 用于路由守卫内部清理，由守卫自行跳转登录页，避免重复 router.replace。
 */
function endAuthSession(options: { broadcast?: boolean; navigate?: boolean } = {}) {
  const { broadcast = true, navigate = true } = options
  const hadToken = Boolean(getToken())
  stopProactiveRefresh()
  clearToken()
  markTokenChanged()
  notifyToken(null)
  if (!hadToken) return
  if (broadcast) broadcastLogout()
  if (navigate && sessionExpiredHandler) sessionExpiredHandler()
}

function handlePeerLogout() {
  const hadToken = Boolean(getToken())
  stopProactiveRefresh()
  clearToken()
  markTokenChanged()
  notifyToken(null)
  if (hadToken && sessionExpiredHandler) sessionExpiredHandler()
}

export function setAuthSessionListeners(options: {
  onToken?: RefreshListener
  onSessionExpired?: () => void
}) {
  refreshListeners = options.onToken ? [options.onToken] : []
  sessionExpiredHandler = options.onSessionExpired || null
}

/** 登录 / 改密后写入新的 Access Token 并启动活跃保活。 */
export function activateAuthSession(token: string, user?: LoginResponse['user']) {
  markActivity()
  ensureTokenSyncChannel()
  bindActivityListeners()
  applyToken(token, user)
  scheduleHeartbeat()
}

/** 主动退出或会话失效：清空登录态、通知其他标签页并停止保活。 */
export function expireAuthSession() {
  endAuthSession()
}

/** 本地退出（不发请求）：清空令牌、通知其他标签页并停止保活；默认回到登录页。 */
export function clearAuthSession(options: { navigate?: boolean } = {}) {
  endAuthSession({ broadcast: true, navigate: options.navigate !== false })
}

export function broadcastLogout() {
  if (tokenSync) {
    try {
      tokenSync.postMessage({ type: 'logout' })
    } catch {
      /* ignore */
    }
  }
  try {
    window.localStorage.setItem(
      TOKEN_SYNC_CHANNEL,
      JSON.stringify({ type: 'logout', at: Date.now() })
    )
  } catch {
    /* ignore */
  }
}

function ensureTokenSyncChannel() {
  if (tokenSync || typeof window === 'undefined' || typeof BroadcastChannel === 'undefined') {
    return
  }
  try {
    tokenSync = new BroadcastChannel(TOKEN_SYNC_CHANNEL)
    tokenSync.onmessage = (event) => {
      const data = event.data || {}
      if (data.type === 'token' && typeof data.token === 'string' && data.token) {
        applyTokenFromPeer(data.token, data.user)
      } else if (data.type === 'logout') {
        handlePeerLogout()
      }
    }
  } catch {
    tokenSync = null
  }
}

function onStorageTokenSync(event: StorageEvent) {
  if (event.key === TOKEN_KEY) {
    // 其他标签页写入 / 清除了 Access Token：同步更新本页 Pinia store、保活心跳与路由
    if (event.newValue) {
      applyTokenFromPeer(event.newValue)
    } else {
      handlePeerLogout()
    }
    return
  }
  if (event.key !== TOKEN_SYNC_CHANNEL || !event.newValue) return
  try {
    const data = JSON.parse(event.newValue)
    if (data?.type === 'token' && typeof data.token === 'string' && data.token) {
      applyTokenFromPeer(data.token, data.user)
    } else if (data?.type === 'logout') {
      handlePeerLogout()
    }
  } catch {
    /* 忽略非本应用写入的值 */
  }
}

/**
 * 单飞刷新：并发调用共用同一个 Promise，返回新的 Access Token。
 * silent=true 用于应用启动且本地无 Access Token 时探测 HttpOnly Refresh Cookie：
 * 探测失败不广播退出、不主动跳转，由路由守卫继续走未登录流程。
 */
export async function refreshAccessToken(options: { silent?: boolean } = {}): Promise<string> {
  if (refreshPromise) return refreshPromise
  const silent = options.silent === true && !getToken()
  const beforeToken = getToken()
  const beforeChangedAt = tokenChangedAt
  refreshPromise = (async () => {
    let lastError: unknown = null
    for (let attempt = 0; attempt <= MAX_REFRESH_RETRY; attempt += 1) {
      try {
        const { data } = await authClient.post<LoginResponse>(REFRESH_ENDPOINT)
        if (!data?.access_token) throw new Error('刷新响应缺少 access_token')
        markActivity()
        applyToken(data.access_token, data.user)
        notifyToken(data.access_token, data.user)
        scheduleHeartbeat()
        return data.access_token
      } catch (error) {
        const status = (error as AxiosError)?.response?.status
        if (status === 409) {
          // 其他标签页并发轮换同一 Refresh Cookie：稍候重试，期间检查是否已有新令牌
          await sleep(RETRY_DELAY_MS * (attempt + 1))
          const peerToken = getToken()
          if (peerToken && (peerToken !== beforeToken || tokenChangedAt !== beforeChangedAt)) {
            scheduleHeartbeat()
            return peerToken
          }
          lastError = error
          continue
        }
        if (status === 401 || status === 403) {
          // 会话真正失效（闲置超时 / 已撤销 / 账号禁用）：清理登录态并回到登录页
          // 标记为认证失败，供 401 重放逻辑与临时网络错误区分
          if (!silent) endAuthSession()
          const authError = new Error('登录状态已失效') as Error & {
            isAuthFailure?: boolean
            status?: number
          }
          authError.isAuthFailure = true
          authError.status = status
          throw authError
        }
        lastError = error
        if (attempt < MAX_REFRESH_RETRY) {
          await sleep(RETRY_DELAY_MS * (attempt + 1))
          continue
        }
      }
    }
    throw lastError || new Error('刷新登录状态失败')
  })()
  try {
    return await refreshPromise
  } finally {
    refreshPromise = null
  }
}

/**
 * 应用启动 / 页面刷新时本地没有 Access Token，但浏览器可能仍持有有效的 HttpOnly Refresh Cookie：
 * 尝试静默换发 Access Token 并恢复登录态；失败返回 null（不视为会话异常）。
 */
export async function restoreAccessTokenFromCookie(): Promise<string | null> {
  if (getToken()) return getToken()
  ensureTokenSyncChannel()
  bindActivityListeners()
  try {
    const token = await refreshAccessToken({ silent: true })
    markActivity()
    scheduleHeartbeat()
    return token
  } catch {
    return null
  }
}

/** 用户操作 / 打开页面时触发：更新活跃时间；若 Access Token 已临近过期则立即刷新。 */
export function noteUserActivity() {
  markActivity()
  if (!getToken()) return
  void ensureFreshAccessToken(true).catch(() => {
    /* 失败处理已由 refreshAccessToken 完成 */
  })
}

/** 若当前 Access Token 已临近过期则主动刷新；force 用于用户操作事件即时检查。 */
export async function ensureFreshAccessToken(force = false): Promise<string | null> {
  const token = getToken()
  if (!token) return null
  const payload = getTokenExpiry(token)
  if (!payload) {
    // 非标准 JWT（测试桩）时退化为不主动刷新，等待业务请求 401 再刷新
    return token
  }
  const remaining = payload.exp - Date.now()
  if (remaining <= PROACTIVE_REFRESH_LEAD_MS) {
    return refreshAccessToken()
  }
  if (!force) return token
  return token
}

function onVisibilityChange() {
  if (document.visibilityState === 'visible') {
    // 切回页面视为打开页面 / 活跃，立即检查是否需要续期
    noteUserActivity()
  }
}

function onUserInput() {
  markActivity()
}

function onWindowFocus() {
  if (document.visibilityState === 'visible') {
    markActivity()
    void ensureFreshAccessToken(true).catch(() => {
      /* ignore */
    })
  }
}

function bindActivityListeners() {
  if (listenersBound || typeof window === 'undefined') return
  listenersBound = true
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('focus', onWindowFocus)
  window.addEventListener('pointerdown', onUserInput, { passive: true })
  window.addEventListener('keydown', onUserInput, { passive: true })
  window.addEventListener('wheel', onUserInput, { passive: true })
  window.addEventListener('touchstart', onUserInput, { passive: true })
  window.addEventListener('storage', onStorageTokenSync)
}

/** 定时保活：仅在页面可见且最近有用户活跃时刷新；用户持续操作时在 Access Token 到期前顺延 Refresh Cookie。 */
function scheduleHeartbeat() {
  if (heartbeatTimer !== null) return
  bindActivityListeners()
  heartbeatTimer = window.setInterval(() => {
    if (document.visibilityState !== 'visible') return
    if (!getToken()) return
    if (Date.now() - lastActivityAt > ACTIVE_WINDOW_MS) return
    void ensureFreshAccessToken().catch(() => {
      /* ignore */
    })
  }, HEARTBEAT_INTERVAL_MS)
  // 首次进入也检查一次（打开页面即视为活跃）
  if (Date.now() - lastActivityAt <= ACTIVE_WINDOW_MS) {
    void ensureFreshAccessToken().catch(() => {
      /* ignore */
    })
  }
}

function stopProactiveRefresh() {
  if (heartbeatTimer !== null) {
    window.clearInterval(heartbeatTimer)
    heartbeatTimer = null
  }
  if (!listenersBound) return
  listenersBound = false
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('focus', onWindowFocus)
  window.removeEventListener('pointerdown', onUserInput)
  window.removeEventListener('keydown', onUserInput)
  window.removeEventListener('wheel', onUserInput)
  window.removeEventListener('touchstart', onUserInput)
  window.removeEventListener('storage', onStorageTokenSync)
}

/** 应用启动时若本地已有 Access Token，恢复跨标签页同步与活跃保活。 */
export function resumeAuthSession() {
  if (!getToken()) return
  ensureTokenSyncChannel()
  bindActivityListeners()
  markActivity()
  scheduleHeartbeat()
}

// ---------- axios 辅助：由 api/index.ts 注册到业务客户端 ----------

export interface AuthRetryConfig extends InternalAxiosRequestConfig {
  _authRetried?: boolean
}

export type AuthRetryResult =
  | { status: 'retried'; response: AxiosResponse }
  | { status: 'expired' }
  | { status: 'transient'; error: unknown }

function isAuthEndpoint(url: string): boolean {
  return (
    url.includes('/auth/login') ||
    url.includes('/auth/refresh') ||
    url.includes('/auth/logout')
  )
}

function readAuthorization(headers: any): string {
  if (!headers) return ''
  if (typeof headers.get === 'function') {
    const value = headers.get('Authorization') ?? headers.get('authorization')
    return typeof value === 'string' ? value : ''
  }
  return String(headers.Authorization ?? headers.authorization ?? '')
}

function setAuthorizationHeader(config: AuthRetryConfig, value: string) {
  const headers = (config.headers || (config.headers = {} as any)) as any
  if (typeof headers.set === 'function') {
    headers.set('Authorization', value)
  } else {
    headers.Authorization = value
  }
}

function isAuthFailureError(error: unknown): boolean {
  return Boolean(error && (error as { isAuthFailure?: boolean }).isAuthFailure)
}

/**
 * 401 时尝试刷新并重放原请求：
 * - 若本地令牌已被其他请求 / 标签页更新，直接用新令牌重放，避免重复刷新；
 * - 刷新得到 401/403（会话失效）返回 expired，由 refreshAccessToken 统一清理并跳转；
 * - 刷新遇到超时 / 断网等临时错误返回 transient，保留本地登录态，不误清会话。
 */
export async function retryRequestAfterRefresh(error: AxiosError): Promise<AuthRetryResult> {
  const original = error.config as AuthRetryConfig | undefined
  if (!original || original._authRetried) {
    return { status: 'transient', error }
  }
  const url = original.url || ''
  if (isAuthEndpoint(url)) return { status: 'transient', error }
  try {
    const originalAuth = readAuthorization(original.headers)
    const currentToken = getToken()
    let token: string
    if (currentToken && originalAuth !== `Bearer ${currentToken}`) {
      // 该请求发出的旧令牌已被其他并发请求 / 标签页刷新替换，直接复用当前新令牌
      token = currentToken
    } else {
      token = await refreshAccessToken()
    }
    original._authRetried = true
    setAuthorizationHeader(original, `Bearer ${token}`)
    // 使用无拦截器的认证客户端重放，避免再次进入 401 拦截器形成循环
    const response = await authClient.request(original)
    return { status: 'retried', response }
  } catch (retryError) {
    if (isAuthFailureError(retryError)) {
      // refreshAccessToken 已结束会话并导航
      return { status: 'expired' }
    }
    const retryStatus = (retryError as AxiosError)?.response?.status
    if (retryStatus === 401 || retryStatus === 403) {
      // 新令牌仍被拒绝（账号被禁用 / token_version 变化）：结束本次会话
      endAuthSession()
      return { status: 'expired' }
    }
    // 刷新 / 重放临时失败：保留登录态，交由调用方提示并允许稍后重试
    return { status: 'transient', error: retryError }
  }
}

export async function logoutRequest(): Promise<void> {
  try {
    await authClient.post('/auth/logout')
  } catch {
    /* 网络异常或会话已失效时仍允许本地退出 */
  }
}

export { authClient }
