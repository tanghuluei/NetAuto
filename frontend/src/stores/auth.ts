import { defineStore } from 'pinia'
import {
  changePassword as changePasswordApi,
  getMe,
  login as loginApi,
  TOKEN_KEY,
  updateProfile as updateProfileApi
} from '../api'
import type { User } from '../types'

interface AuthState {
  token: string
  user: User | null
}

export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({
    token: localStorage.getItem(TOKEN_KEY) || '',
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
    async login(username: string, password: string) {
      const result = await loginApi(username, password)
      this.token = result.access_token
      this.user = result.user
      localStorage.setItem(TOKEN_KEY, result.access_token)
    },
    async fetchMe() {
      this.user = await getMe()
      return this.user
    },
    async updateProfile(payload: { full_name?: string; email?: string }) {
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
      localStorage.setItem(TOKEN_KEY, result.access_token)
      return result
    },
    logout() {
      this.token = ''
      this.user = null
      localStorage.removeItem(TOKEN_KEY)
    }
  }
})
