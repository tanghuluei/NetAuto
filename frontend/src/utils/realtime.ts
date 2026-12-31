import { onBeforeUnmount, ref } from 'vue'
import { refreshAccessToken } from './authSession'
import { getToken } from './tokenStorage'

/**
 * 平台实时推送客户端（SSE over fetch）。
 *
 * 为什么不用浏览器原生 EventSource：
 * - EventSource 无法设置 Authorization 请求头，只能把令牌放进 URL（会进入代理 / 访问日志，存在泄漏风险）；
 * - 这里使用 fetch 流式读取 + 手动解析 SSE 帧，继续沿用现有 Bearer Access Token 与刷新机制。
 *
 * 行为约定：
 * - 全局每个标签页仅保持一条连接，各页面通过 useRealtime 注册主题订阅；
 * - 收到事件后在订阅内按 debounceMs 合并刷新，避免后台任务逐台设备提交时打爆查询接口；
 * - 断线自动指数退避重连；重连成功或标签页从隐藏恢复可见时触发一次 resync 让当前页补齐遗漏数据；
 * - 服务端心跳中的 server_time 用于校准服务器时钟，页面可每秒钟本地递增显示而无需额外请求。
 */

export interface RealtimeEvent {
  topic: string
  data: any
  at?: string
  resync?: boolean
}

type RealtimeHandler = (event: RealtimeEvent) => void

interface InternalSubscription {
  topics: string[]
  handler: RealtimeHandler
  debounceMs: number
  timer: number | null
}

const SSE_URL = '/api/realtime/events'
const subscribers = new Set<InternalSubscription>()

let shouldRun = false
let connecting = false
let streaming = false
let controller: AbortController | null = null
let reconnectTimer: number | null = null
let reconnectAttempts = 0
let connectionGeneration = 0
let hadDisconnect = false
let wasHidden = false
let listenersBound = false
// 待改密账号会被后端拒绝建立 SSE 连接（403），此时暂停自动重连，避免持续轮询
let passwordChangeBlocked = false

// 服务器时钟偏移：serverClockOffsetMs = 服务器时间戳 - 浏览器 Date.now()
let serverClockOffsetMs: number | null = null
const serverClockListeners = new Set<(offsetMs: number) => void>()

/** 使用服务端下发的时间校准本地时钟偏移；心跳与 system-info 响应都会调用。 */
export function syncServerClock(serverTime: string | number): void {
  const parsed = typeof serverTime === 'number' ? serverTime : Date.parse(serverTime)
  if (!Number.isFinite(parsed)) return
  serverClockOffsetMs = parsed - Date.now()
  for (const listener of serverClockListeners) {
    try {
      listener(serverClockOffsetMs)
    } catch {
      /* 单个时钟监听异常不影响其他页面 */
    }
  }
}

/** 返回按最近一次服务器时间校准后的当前时间戳（毫秒）。 */
export function getServerNow(): number {
  return Date.now() + (serverClockOffsetMs ?? 0)
}

/**
 * 页面级服务器时钟：每秒本地推进一次显示，同时监听 SSE 心跳校准偏移。
 * 不产生额外接口请求；服务器时间与已运行时长等可推算字段据此实时展示。
 */
export function useServerClock() {
  const now = ref(getServerNow())
  const onOffset = () => {
    now.value = getServerNow()
  }
  serverClockListeners.add(onOffset)
  const timer = window.setInterval(() => {
    now.value = getServerNow()
  }, 1000)
  onBeforeUnmount(() => {
    window.clearInterval(timer)
    serverClockListeners.delete(onOffset)
  })
  return { now, syncFromServer: syncServerClock }
}

function safeInvoke(sub: InternalSubscription, event: RealtimeEvent): void {
  try {
    sub.handler(event)
  } catch (error) {
    console.error('[realtime] 页面刷新回调执行失败', error)
  }
}

function scheduleInvoke(sub: InternalSubscription, event: RealtimeEvent): void {
  if (sub.debounceMs <= 0) {
    safeInvoke(sub, event)
    return
  }
  if (sub.timer !== null) window.clearTimeout(sub.timer)
  sub.timer = window.setTimeout(() => {
    sub.timer = null
    safeInvoke(sub, event)
  }, sub.debounceMs)
}

function dispatchEnvelope(envelope: any): void {
  if (!envelope || typeof envelope.topic !== 'string') return
  // 心跳携带的服务器时间只用于校准时钟，不触发页面重新拉取数据
  if (envelope.topic === 'server_time') {
    const raw = envelope.data?.server_time
    if (raw) syncServerClock(raw)
    return
  }
  for (const sub of subscribers) {
    if (!sub.topics.includes(envelope.topic)) continue
    scheduleInvoke(sub, {
      topic: envelope.topic,
      data: envelope.data,
      at: envelope.at
    })
  }
}

function resyncAll(): void {
  // 断线重连 / 标签页恢复可见后触发：按当前页订阅执行一次全量刷新，补齐遗漏事件
  for (const sub of subscribers) {
    scheduleInvoke(sub, {
      topic: sub.topics[0] || '',
      data: null,
      resync: true
    })
  }
}

function clearReconnectTimer(): void {
  if (reconnectTimer !== null) {
    window.clearTimeout(reconnectTimer)
    reconnectTimer = null
  }
}

function scheduleReconnect(): void {
  clearReconnectTimer()
  if (!shouldRun) return
  // 待改密账号后端返回 403：停止自动重连，等待改密后令牌变化重新调用 connectRealtime
  if (passwordChangeBlocked) return
  // 会话已失效（令牌被清理）时停止自动重连，待重新登录后由布局组件重新连接
  if (!getToken()) return
  const delay = Math.min(15000, 1000 * Math.pow(2, Math.min(reconnectAttempts, 4)))
  reconnectAttempts += 1
  reconnectTimer = window.setTimeout(() => {
    reconnectTimer = null
    void connectNow()
  }, delay)
}

async function consumeStream(response: Response, generation: number): Promise<void> {
  const reader = response.body?.getReader()
  if (!reader) throw new Error('浏览器不支持流式响应')
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let dataLines: string[] = []

  const flushFrame = () => {
    if (!dataLines.length) return
    const raw = dataLines.join('\n')
    dataLines = []
    try {
      dispatchEnvelope(JSON.parse(raw))
    } catch {
      /* 忽略无法解析的心跳 / 非 JSON 数据帧 */
    }
  }

  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) {
        buffer += decoder.decode()
        break
      }
      if (generation !== connectionGeneration) return
      buffer += decoder.decode(value, { stream: true })
      let newline = buffer.indexOf('\n')
      while (newline >= 0) {
        let line = buffer.slice(0, newline)
        buffer = buffer.slice(newline + 1)
        if (line.endsWith('\r')) line = line.slice(0, -1)
        if (line === '') {
          flushFrame()
        } else if (!line.startsWith(':')) {
          if (line.startsWith('data:')) {
            dataLines.push(line.slice(5).replace(/^ /, ''))
          }
        }
        newline = buffer.indexOf('\n')
      }
    }
    // 处理流结束时缓冲区中最后一个未带换行符的数据行
    if (buffer && !buffer.startsWith(':') && buffer.startsWith('data:')) {
      dataLines.push(buffer.slice(5).replace(/^ /, ''))
    }
    flushFrame()
  } finally {
    try {
      reader.releaseLock()
    } catch {
      /* ignore */
    }
  }
}

async function connectNow(): Promise<void> {
  if (!shouldRun || connecting || streaming) return
  clearReconnectTimer()
  const token = getToken()
  if (!token) return
  connecting = true
  const generation = ++connectionGeneration
  const ctrl = new AbortController()
  controller = ctrl
  let openedThisAttempt = false
  try {
    const response = await fetch(SSE_URL, {
      method: 'GET',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'text/event-stream'
      },
      credentials: 'include',
      cache: 'no-store',
      signal: ctrl.signal
    })
    if (generation !== connectionGeneration || !shouldRun) return
    if (!response.ok) {
      if (response.status === 401) {
        // Access Token 到期或已被其他标签页轮换：单飞刷新后使用新令牌重连
        try {
          await refreshAccessToken({ silent: true })
        } catch {
          /* 会话失效由 authSession 统一清理并跳转登录页 */
        }
      } else if (response.status === 403) {
        // 待改密账号后端拒绝实时推送：暂停重连，改密成功后由布局重新建立连接
        passwordChangeBlocked = true
      }
      throw new Error(`SSE HTTP ${response.status}`)
    }
    if (!response.body) throw new Error('SSE 响应为空')
    openedThisAttempt = true
    streaming = true
    reconnectAttempts = 0
    if (hadDisconnect) {
      // 非首次连接成功：说明此前连接中断过，主动刷新当前页数据补齐遗漏事件
      hadDisconnect = false
      resyncAll()
    }
    await consumeStream(response, generation)
    if (generation === connectionGeneration && shouldRun) {
      // 服务端主动结束流（如访问令牌到期）：标记断线并按退避策略重连
      hadDisconnect = true
      scheduleReconnect()
    }
  } catch (error) {
    if (generation !== connectionGeneration || !shouldRun || ctrl.signal.aborted) return
    if (openedThisAttempt) hadDisconnect = true
    scheduleReconnect()
  } finally {
    if (generation === connectionGeneration) {
      connecting = false
      streaming = false
      if (controller === ctrl) controller = null
    }
  }
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'hidden') {
    wasHidden = true
    return
  }
  if (!wasHidden) return
  wasHidden = false
  if (!shouldRun) return
  if (!streaming) {
    // 页面重新可见且连接未建立（浏览器休眠 / 网络切换）：立即尝试重连
    clearReconnectTimer()
    reconnectAttempts = 0
    void connectNow()
  } else {
    // 连接仍在但隐藏期间事件处理可能被浏览器节流，恢复可见时主动补齐一次当前页数据
    resyncAll()
  }
}

function onOnline(): void {
  if (!shouldRun || streaming) return
  clearReconnectTimer()
  reconnectAttempts = 0
  void connectNow()
}

function bindGlobalListeners(): void {
  if (listenersBound) return
  listenersBound = true
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('online', onOnline)
}

function unbindGlobalListeners(): void {
  if (!listenersBound) return
  listenersBound = false
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('online', onOnline)
}

/** 登录后在主布局中调用：建立全局 SSE 连接（重复调用幂等）。 */
export function connectRealtime(): void {
  // 改密成功或重新登录后再次调用时解除 403 暂停标记
  passwordChangeBlocked = false
  if (!shouldRun) {
    shouldRun = true
    bindGlobalListeners()
  }
  if (!connecting && !streaming && reconnectTimer === null) {
    void connectNow()
  }
}

/** 退出登录 / 主布局卸载时调用：关闭连接、清理订阅与定时器。 */
export function disconnectRealtime(): void {
  shouldRun = false
  passwordChangeBlocked = false
  connectionGeneration += 1
  clearReconnectTimer()
  if (controller) {
    controller.abort()
    controller = null
  }
  connecting = false
  streaming = false
  hadDisconnect = false
  wasHidden = false
  reconnectAttempts = 0
  serverClockOffsetMs = null
  for (const sub of subscribers) {
    if (sub.timer !== null) {
      window.clearTimeout(sub.timer)
      sub.timer = null
    }
  }
  subscribers.clear()
  unbindGlobalListeners()
}

/**
 * 页面订阅实时主题：页面 setup 中调用，组件卸载时自动退订。
 * handler 可忽略 event 直接刷新当前页数据；重连补齐时 event.resync 为 true。
 */
export function useRealtime(
  topics: string | string[],
  handler: RealtimeHandler,
  options: { debounceMs?: number } = {}
): () => void {
  const list = (Array.isArray(topics) ? topics : [topics]).filter(Boolean)
  const sub: InternalSubscription = {
    topics: list,
    handler,
    debounceMs: options.debounceMs ?? 350,
    timer: null
  }
  subscribers.add(sub)
  const dispose = () => {
    if (sub.timer !== null) {
      window.clearTimeout(sub.timer)
      sub.timer = null
    }
    subscribers.delete(sub)
  }
  onBeforeUnmount(dispose)
  return dispose
}
