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

export function toPage<T>(data: any): Paginated<T> {
  if (Array.isArray(data)) {
    return { items: data, total: data.length }
  }
  if (data && Array.isArray(data.items)) {
    return { items: data.items, total: Number(data.total ?? data.items.length) }
  }
  return { items: [], total: 0 }
}

export function getErrorMessage(error: any): string {
  if (error?.response) {
    const data = error.response.data
    const detail = data?.detail ?? data?.message
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail)) {
      return detail.map((item: any) => item?.msg || JSON.stringify(item)).join('；')
    }
    if (data && typeof data === 'object') {
      try {
        return JSON.stringify(data)
      } catch {
        // ignore
      }
    }
    return `请求失败（HTTP ${error.response.status}）`
  }
  if (error?.code === 'ECONNABORTED') return '请求超时，请稍后重试'
  if (error?.request) return '网络异常，请检查后端服务是否已启动'
  return error?.message || '请求失败'
}

export async function downloadBlob(
  url: string,
  fallbackName: string,
  params?: Record<string, any>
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
