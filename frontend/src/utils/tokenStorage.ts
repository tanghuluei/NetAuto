// 登录令牌统一读写入口：Access Token 存 localStorage，Refresh Token 仅保存在服务端下发的 HttpOnly Cookie 中。
// 集中处理浏览器禁用 localStorage 时的异常，并兼容旧 key 清理。
export const TOKEN_KEY = 'netauto_token'

export function getToken(): string {
  try {
    return window.localStorage.getItem(TOKEN_KEY) || ''
  } catch {
    return ''
  }
}

export function setToken(token: string): void {
  try {
    if (token) {
      window.localStorage.setItem(TOKEN_KEY, token)
    } else {
      window.localStorage.removeItem(TOKEN_KEY)
    }
  } catch {
    /* 浏览器禁用存储时静默忽略 */
  }
}

export function clearToken(): void {
  try {
    window.localStorage.removeItem(TOKEN_KEY)
  } catch {
    /* ignore */
  }
}
