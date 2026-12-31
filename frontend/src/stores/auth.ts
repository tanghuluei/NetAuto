import { defineStore } from 'pinia'
import {
  changePassword as changePasswordApi,
  getMe,
  login as loginApi,
  logout as logoutApi,
  updateProfile as updateProfileApi
} from '../api'
import { getToken } from '../utils/tokenStorage'
import {
  activateAuthSession,
  clearAuthSession,
  restoreAccessTokenFromCookie,
  resumeAuthSession,
  setAuthSessionListeners
} from '../utils/authSession'
import { invalidateLayoutDefaultsCache } from '../utils/uiLayoutDefaults'
import type { User } from '../types'

interface AuthState {
  token: string
  user: User | null
}

// 全局只注册一次刷新 / 失效监听：其他标签页刷新或退出时同步当前页面 store
let sessionListenersRegistered = false
let routerNavigator: (() => void) | null = null

/** 由路由模块注入跳转登录页的回调，避免 store 与 router 循环依赖 */
export function setAuthExpiredNavigator(navigator: (() => void) | null) {
  routerNavigator = navigator
}

export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({
    token: getToken(),
    user: null
  }),
  getters: {
    isLoggedIn: (state) => !!state.token,
    isAdmin: (state) => state.user?.role === 'admin',
    /** 非管理员只能访问各自唯一的工单菜单，登录后与越权访问都跳到这里 */
    homePath: (state) => {
      if (state.user?.role === 'approver') return '/network/approval'
      if (state.user?.role === 'viewer') return '/network/apply'
      return '/'
    }
  },
  actions: {
    /** 注册刷新 / 失效事件监听：定时刷新、其他标签页同步与登录过期都通过这里更新 store */
    ensureSessionListeners() {
      if (sessionListenersRegistered) return
      sessionListenersRegistered = true
      setAuthSessionListeners({
        onToken: (token, user) => {
          if (token) {
            this.token = token
            // 其他标签页刷新时若后端返回了用户信息，可顺带同步角色 / 状态
            if (user) this.user = user
            return
          }
          this.token = ''
          this.user = null
        },
        onSessionExpired: () => {
          this.token = ''
          this.user = null
          // 会话失效后清空布局默认值缓存，避免下个登录用户沿用旧缓存
          invalidateLayoutDefaultsCache()
          if (routerNavigator) routerNavigator()
        }
      })
    },
    /** 应用启动 / 路由初始化时恢复本地 Access Token 的跨标签页同步与活跃保活 */
    restoreSession() {
      this.ensureSessionListeners()
      const token = getToken()
      this.token = token
      if (token) resumeAuthSession()
    },
    /**
     * 本地没有 Access Token 时尝试用 HttpOnly Refresh Cookie 静默恢复登录态
     * （浏览器关闭重开或仅保留 Cookie 的场景），失败返回 false 由路由守卫走登录页。
     */
    async restoreSessionFromCookie(): Promise<boolean> {
      this.ensureSessionListeners()
      if (this.token) return true
      const token = await restoreAccessTokenFromCookie()
      if (!token) return false
      this.token = getToken() || token
      return true
    },
    async login(username: string, password: string) {
      this.ensureSessionListeners()
      const result = await loginApi(username, password)
      this.token = result.access_token
      this.user = result.user
      // 登录成功同步开启 HttpOnly Refresh Cookie 对应的活跃保活
      activateAuthSession(result.access_token, result.user)
    },
    async fetchMe() {
      this.user = await getMe()
      return this.user
    },
    async updateProfile(payload: { full_name?: string }) {
      this.user = await updateProfileApi(payload)
      return this.user
    },
    async changePassword(oldPassword: string, newPassword: string) {
      const result = await changePasswordApi({
        old_password: oldPassword,
        new_password: newPassword
      })
      this.token = result.access_token
      this.user = result.user
      // 改密后后端已轮换 Refresh Cookie，前端同步新 Access Token 并恢复保活
      activateAuthSession(result.access_token, result.user)
      return result
    },
    /** 退出登录：通知后端撤销 Refresh 会话并清理 HttpOnly Cookie，同时同步其他标签页 */
    async logout() {
      await logoutApi()
      this.token = ''
      this.user = null
      // 由调用方（菜单退出 / 路由守卫）决定跳转，避免与 sessionExpiredHandler 重复 router.replace
      clearAuthSession({ navigate: false })
      // 退出后清空布局默认值缓存，保证下次登录重新拉取全局默认布局
      invalidateLayoutDefaultsCache()
    },
    /** 无需请求后端的本地清理（如路由守卫发现 token 失效时）：不主动跳转，由当前守卫决定去向 */
    clearLocalSession() {
      this.token = ''
      this.user = null
      clearAuthSession({ navigate: false })
      invalidateLayoutDefaultsCache()
    }
  }
})
