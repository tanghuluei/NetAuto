import { client } from './http'
import { logoutRequest } from '../utils/authSession'
import type {
  LoginResponse,
  User,
} from '../types'

// ---------- 认证 ----------
export async function login(username: string, password: string): Promise<LoginResponse> {
  const body = new URLSearchParams({ username, password })
  // 登录需携带 HttpOnly Refresh Cookie，withCredentials 保证同源与跨源部署都接收 / 发送 Cookie
  const { data } = await client.post('/auth/login', body, {
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    withCredentials: true
  })
  return data
}

/** 退出登录：撤销服务端 Refresh 会话并清除 HttpOnly Cookie */
export async function logout(): Promise<void> {
  await logoutRequest()
}

export async function getMe(): Promise<User> {
  const { data } = await client.get('/auth/me')
  return data
}

export async function updateProfile(payload: {
  full_name?: string
}): Promise<User> {
  const { data } = await client.put('/auth/profile', payload)
  return data
}

export async function changePassword(payload: {
  old_password: string
  new_password: string
}): Promise<LoginResponse> {
  const { data } = await client.post('/auth/change-password', payload, {
    withCredentials: true
  })
  return data
}
