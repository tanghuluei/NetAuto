import { client, toPage } from './http'
import type {
  SystemLog,
  DashboardSummary,
  DiscoverPolicy,
  DiscoverPolicyPreviewResult,
  FileServerStatus,
  LdapBrowseResult,
  LdapConfig,
  LdapSyncRun,
  LdapSyncRunResult,
  LogInfo,
  Paginated,
  PublicSettings,
  RestartServicesResult,
  Role,
  RuntimeLogItem,
  ScheduledTask,
  ScheduledTaskRun,
  SystemInfo,
  SystemSettingItem,
  UiLayoutDefaults,
  UiLayoutDefaultsPayload,
  User,
} from '../types'

// ---------- 看板 ----------
export async function getDashboardSummary(): Promise<DashboardSummary> {
  const { data } = await client.get('/dashboard/summary')
  return data
}

// ---------- 系统设置 ----------
export async function getPublicSettings(): Promise<PublicSettings> {
  const { data } = await client.get('/system/settings/public')
  return data
}

export async function getSystemSettings(): Promise<{
  items: SystemSettingItem[]
}> {
  const { data } = await client.get('/system/settings')
  return data
}

export async function saveSystemSettings(
  values: Record<string, unknown>
): Promise<{ items: SystemSettingItem[] }> {
  const { data } = await client.put('/system/settings', { values })
  return data
}

/** 管理员提交重启 Web 与 API 服务请求（仅本地看门狗托管模式支持，接口立即返回 202） */
export async function restartSystemServices(): Promise<RestartServicesResult> {
  const { data } = await client.post('/system/settings/restart-services', undefined, {
    timeout: 10000
  })
  return data
}

// ---------- 服务器管理 - 文件服务器 ----------
export async function getFileServerConfig(): Promise<{
  items: SystemSettingItem[]
}> {
  const { data } = await client.get('/server-manage/file-server/config')
  return data
}

export async function saveFileServerConfig(
  values: Record<string, unknown>
): Promise<{ items: SystemSettingItem[]; status: FileServerStatus }> {
  const { data } = await client.put('/server-manage/file-server/config', { values })
  return data
}

export async function getFileServerStatus(): Promise<FileServerStatus> {
  const { data } = await client.get('/server-manage/file-server/status')
  return data
}

/** 读取全局默认布局；每次路由切换会轻量拉取以同步默认值版本 */
export async function getLayoutDefaults(): Promise<UiLayoutDefaults> {
  const { data } = await client.get('/system/settings/layout-defaults', { timeout: 5000 })
  return data
}

/** 管理员保存当前布局为全局默认值（一般由隐藏地址页面自动调用） */
export async function saveLayoutDefaults(
  payload: UiLayoutDefaultsPayload
): Promise<UiLayoutDefaults> {
  const { data } = await client.put('/system/settings/layout-defaults', payload)
  return data
}

export async function getSystemInfo(): Promise<SystemInfo> {
  const { data } = await client.get('/system/settings/system-info')
  return data
}

// ---------- 日志 ----------
export async function getLogInfo(): Promise<LogInfo> {
  const { data } = await client.get('/system/log-files/info')
  return data
}

// ---------- 系统日志 ----------
export async function getSystemLogs(params: {
  page?: number
  page_size?: number
  q?: string
  action?: string
  username?: string
  /** 逗号分隔的动作码白名单，由后端在分页前过滤，保证 total 与列表展示口径一致 */
  actions?: string
} = {}): Promise<Paginated<SystemLog>> {
  const { data } = await client.get('/system/logs', { params })
  return toPage<SystemLog>(data)
}

// ---------- 运行日志（只读转换 backend.log，不访问数据库） ----------
export async function getRuntimeLogs(params: {
  page?: number
  page_size?: number
  q?: string
  service?: string
  level?: string
} = {}): Promise<Paginated<RuntimeLogItem>> {
  const { data } = await client.get('/system/runtime-logs', { params })
  return toPage<RuntimeLogItem>(data)
}

// ---------- 用户管理（本地用户 / AD 域同步用户） ----------
export async function getLocalUsers(params: {
  page?: number
  page_size?: number
  q?: string
} = {}): Promise<Paginated<User>> {
  const { data } = await client.get('/users/local', { params })
  return toPage<User>(data)
}

export async function createLocalUser(payload: Record<string, unknown>): Promise<User> {
  const { data } = await client.post('/users/local', payload)
  return data
}

export async function updateLocalUser(
  id: number,
  payload: Record<string, unknown>
): Promise<User> {
  const { data } = await client.put(`/users/local/${id}`, payload)
  return data
}

export async function deleteLocalUser(id: number): Promise<void> {
  await client.delete(`/users/local/${id}`)
}

export async function getSyncUsers(params: {
  page?: number
  page_size?: number
  q?: string
} = {}): Promise<Paginated<User>> {
  const { data } = await client.get('/users/sync', { params })
  return toPage<User>(data)
}

export async function getLdapConfig(): Promise<LdapConfig> {
  const { data } = await client.get('/users/sync/config')
  return data
}

export async function saveLdapConfig(payload: Record<string, unknown>): Promise<LdapConfig> {
  const { data } = await client.put('/users/sync/config', payload)
  return data
}

export async function runLdapSync(): Promise<LdapSyncRunResult> {
  // 手动同步已改为后台执行：接口立即返回 run_id，页面轮询 getLdapSyncRun 获取结果
  const { data } = await client.post('/users/sync/run')
  return data
}

export async function getLdapSyncRun(runId: number): Promise<LdapSyncRun> {
  const { data } = await client.get(`/users/sync/runs/${runId}`)
  return data
}

// 只读浏览 AD 目录（OU / 容器 / 组 / 用户明细），用于选择同步范围
export async function browseLdapDirectory(dn = '', q = ''): Promise<LdapBrowseResult> {
  const { data } = await client.get('/users/sync/browse', { params: { dn, q } })
  return data
}

// 批量修改平台同步用户（仅本地平台记录，不修改 AD 域）
export async function batchUpdateSyncUsers(payload: {
  ids: number[]
  role?: Role
  is_active?: boolean
}): Promise<{ updated: number }> {
  const { data } = await client.post('/users/sync/batch-update', payload)
  return data
}

// 批量删除平台同步用户记录（仅本地平台记录，不影响 AD 域账号）
export async function batchDeleteSyncUsers(ids: number[]): Promise<{ deleted: number }> {
  const { data } = await client.post('/users/sync/batch-delete', { ids })
  return data
}

// ---------- 定时任务 ----------
export async function previewDiscoverPolicies(payload: {
  policies: DiscoverPolicy[]
  host?: string
  device_name?: string
  vendor?: string
  model?: string
}): Promise<DiscoverPolicyPreviewResult> {
  // 策略匹配测试只做模拟匹配，不执行真实扫描也不写入设备
  const { data } = await client.post('/system/scheduled-tasks/discover-policies/preview', payload)
  return data
}

export async function getScheduledTasks(
  params: { page?: number; page_size?: number } = {}
): Promise<Paginated<ScheduledTask>> {
  const { data } = await client.get('/system/scheduled-tasks', { params })
  return toPage<ScheduledTask>(data)
}

export async function createScheduledTask(
  payload: Record<string, unknown>
): Promise<ScheduledTask> {
  const { data } = await client.post('/system/scheduled-tasks', payload)
  return data
}

export async function updateScheduledTask(
  id: number,
  payload: Record<string, unknown>
): Promise<ScheduledTask> {
  const { data } = await client.put(`/system/scheduled-tasks/${id}`, payload)
  return data
}

export async function deleteScheduledTask(id: number): Promise<void> {
  await client.delete(`/system/scheduled-tasks/${id}`)
}

export async function runScheduledTask(
  id: number
): Promise<{ scheduled_task: ScheduledTask; run: ScheduledTaskRun }> {
  const { data } = await client.post(`/system/scheduled-tasks/${id}/run`)
  return data
}

export async function getScheduledTaskRuns(
  id: number,
  params: { page?: number; page_size?: number } = {}
): Promise<Paginated<ScheduledTaskRun>> {
  const { data } = await client.get(`/system/scheduled-tasks/${id}/runs`, { params })
  return toPage<ScheduledTaskRun>(data)
}
