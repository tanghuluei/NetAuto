import { createHttpClient } from '../utils/http'
import { getToken, TOKEN_KEY } from '../utils/tokenStorage'
import {
  clearAuthSession,
  retryRequestAfterRefresh,
  type AuthRetryConfig
} from '../utils/authSession'
import type { Paginated } from '../types'

export { TOKEN_KEY }

// 跨源部署（CORS 白名单）时也携带 HttpOnly Refresh Cookie 与 Authorization
export const client = createHttpClient()

client.interceptors.request.use((config) => {
  const token = getToken()
  if (token) {
    config.headers.set('Authorization', `Bearer ${token}`)
  }
  return config
})

client.interceptors.response.use(
  (response) => response,
  async (error) => {
    const status = error?.response?.status
    const original = error?.config as AuthRetryConfig | undefined
    const url = String(original?.url || '')
    // 排除登录 / 刷新 / 登出接口与已重放过的请求，防止死循环
    const isAuthCall =
      url.includes('/auth/login') || url.includes('/auth/refresh') || url.includes('/auth/logout')
    if (status === 401 && !isAuthCall && !original?._authRetried) {
      // Access Token 过期：用 HttpOnly Refresh Cookie 单飞续期后重放原请求
      const result = await retryRequestAfterRefresh(error)
      if (result.status === 'retried') return result.response
      if (result.status === 'expired') {
        // 会话已失效：refreshAccessToken 已清理登录态并通知路由跳转登录页
        return Promise.reject(error)
      }
      // 临时网络错误：保留本地会话与令牌，交由调用方提示并允许稍后重试
      return Promise.reject(result.error)
    }
    if (status === 401 && !isAuthCall) {
      // 刷新后重放仍返回 401 等兜底：统一清理本地登录态并 SPA 跳转登录页（不做整页刷新）
      clearAuthSession()
    }
    return Promise.reject(error)
  }
)

/** 把后端分页响应或数组响应归一化为 { items, total }，对未知结构做安全兜底 */
export function toPage<T>(data: unknown): Paginated<T> {
  if (Array.isArray(data)) {
    return { items: data as T[], total: data.length }
  }
  if (data && typeof data === 'object') {
    const record = data as { items?: unknown; total?: unknown }
    if (Array.isArray(record.items)) {
      return {
        items: record.items as T[],
        total: Number(record.total ?? record.items.length)
      }
    }
  }
  return { items: [], total: 0 }
}

/** 从 Axios 错误或普通异常中提取可展示的中文错误信息 */
export function getErrorMessage(error: unknown): string {
  if (!error || typeof error !== 'object') return '请求失败'
  const candidate = error as {
    response?: {
      status?: number
      data?: { detail?: unknown; message?: unknown }
    }
    code?: string
    request?: unknown
    message?: string
  }
  if (candidate.response) {
    const data = candidate.response.data
    const detail = data?.detail ?? data?.message
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
      return detail
        .map((item) => {
          if (item && typeof item === 'object' && 'msg' in item) {
            const msg = (item as { msg?: unknown }).msg
            if (msg) return String(msg)
          }
          return JSON.stringify(item)
        })
        .join('；')
    }
    if (data && typeof data === 'object') {
      try {
        return JSON.stringify(data)
      } catch {
        // 不可序列化响应体时回退到 HTTP 状态提示
      }
    }
    return `请求失败（HTTP ${candidate.response.status}）`
  }
  if (candidate.code === 'ECONNABORTED') return '请求超时，请稍后重试'
  if (candidate.request) return '网络异常，请检查后端服务是否已启动'
  return candidate.message || '请求失败'
}

export async function downloadBlob(
  url: string,
  fallbackName: string,
  params?: Record<string, unknown>
): Promise<void> {
  const response = await client.get(url, {
    params,
    responseType: 'blob',
    timeout: 190000
  })
  const disposition = String(response.headers['content-disposition'] || '')
  let filename = fallbackName
  const utf8Match = /filename\*=UTF-8''([^;]+)/i.exec(disposition)
  if (utf8Match) {
    try {
      filename = decodeURIComponent(utf8Match[1])
    } catch {
      // keep fallback
    }
  }
  const blob = new Blob([response.data], {
    type: String(response.headers['content-type'] || 'text/plain;charset=utf-8')
  })
  const objectUrl = URL.createObjectURL(blob)
  const link = document.createElement('a')
  link.href = objectUrl
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  // 部分浏览器在 click 事件同步撤销 blob URL 会中断下载，延迟释放更稳妥
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000)
}
