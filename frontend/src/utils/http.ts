import axios, { type AxiosInstance } from 'axios'

/** API 统一前缀：业务请求与认证刷新共用，避免两处维护漂移。 */
export const API_BASE_URL = '/api'
/** 普通业务请求默认超时（毫秒）。 */
export const API_REQUEST_TIMEOUT_MS = 30_000

/**
 * 创建统一基础配置的 axios 实例。
 * 业务客户端与认证刷新客户端仍需各自挂载拦截器/保持无拦截器，
 * 但 baseURL、超时与跨源 Cookie 配置在这里统一维护。
 */
export function createHttpClient(): AxiosInstance {
  return axios.create({
    baseURL: API_BASE_URL,
    timeout: API_REQUEST_TIMEOUT_MS,
    withCredentials: true
  })
}
