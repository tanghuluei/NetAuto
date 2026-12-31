import { createHttpClient } from '../utils/http'
import { getToken, TOKEN_KEY } from '../utils/tokenStorage'
import {
  clearAuthSession,
  logoutRequest,
  retryRequestAfterRefresh,
  type AuthRetryConfig
} from '../utils/authSession'
import type {
  SystemLog,
  Backup,
  BackupDiff,
  BatchDeployDetail,
  BatchDeployTask,
  CollectionTask,
  CollectionTaskDetail,
  Collector,
  CollectorRun,
  ConfigCheckRule,
  ConfigCheckRun,
  ConfigCheckRunDetail,
  DangerCheckResult,
  DashboardSummary,
  Device,
  DeviceExecResult,
  DeviceImportResult,
  DeviceOptions,
  DiscoverPolicy,
  DiscoverPolicyPreviewResult,
  FileServerStatus,
  LdapBrowseResult,
  LdapConfig,
  LdapSyncRun,
  LdapSyncRunResult,
  LoginResponse,
  LogInfo,
  NetworkBusinessLogResult,
  NetworkDeployPreview,
  NetworkDeploySubmitResponse,
  NetworkDeployTask,
  NetworkDevice,
  NetworkImportResult,
  NetworkModule,
  NetworkRequest,
  NetworkStats,
  NetworkTaskItem,
  NotificationChannel,
  NotificationLog,
  Paginated,
  PublicSettings,
  RadiusAuditLog,
  RadiusNasClient,
  RadiusPolicy,
  RadiusBuiltinConfig,
  RadiusFailoverConfig,
  RadiusRuntimeStatus,
  RadiusExternalServer,
  RadiusSession,
  ReportRecord,
  Role,
  RuntimeLogItem,
  ScheduledTask,
  ScheduledTaskRun,
  SystemInfo,
  CommandTemplateItem,
  DhcpServer,
  SystemSettingItem,
  TemplateDetail,
  TemplateItem,
  TransferDetail,
  TransferJob,
  UiLayoutDefaults,
  UiLayoutDefaultsPayload,
  User,
  Vendor
} from '../types'

export { TOKEN_KEY }

// 跨源部署（CORS 白名单）时也携带 HttpOnly Refresh Cookie 与 Authorization
const client = createHttpClient()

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

function toPage<T>(data: any): Paginated<T> {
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

// ---------- 设备 ----------
export async function getDevices(params: {
  page?: number
  page_size?: number
  q?: string
  vendor?: string
  status?: string
  region?: string
  device_type?: string
  ids?: string
} = {}): Promise<Paginated<Device>> {
  const { data } = await client.get('/automation/devices', { params })
  return toPage<Device>(data)
}

/** 按页拉取全部设备（用于备份比对等需要设备地址映射的场景），避免固定 page_size 被截断。 */
export async function getAllDevices(pageSize = 1000): Promise<Device[]> {
  const size = Math.min(Math.max(1, pageSize), 1000)
  const items: Device[] = []
  let page = 1
  while (true) {
    const result = await getDevices({ page, page_size: size })
    items.push(...result.items)
    if (items.length >= result.total || result.items.length < size) break
    page += 1
    if (page > 1000) break
  }
  return items
}

export async function getDeviceIds(params: {
  q?: string
  vendor?: string
  status?: string
  region?: string
  device_type?: string
} = {}): Promise<number[]> {
  const { data } = await client.get('/automation/devices/ids', { params })
  return Array.isArray(data?.ids) ? data.ids : []
}

export async function getDeviceOptions(): Promise<DeviceOptions> {
  const { data } = await client.get('/automation/devices/options')
  return {
    regions: Array.isArray(data?.regions) ? data.regions : [],
    device_types: Array.isArray(data?.device_types) ? data.device_types : []
  }
}

export async function exportDevices(
  params: {
    q?: string
    vendor?: string
    status?: string
    region?: string
    device_type?: string
    ids?: string
  },
  mode: 'merge' | 'region' = 'merge'
): Promise<void> {
  // 合并导出为「设备清单.xlsx」，分区域导出按区域打包为 zip
  const fallbackName = mode === 'merge' ? '设备清单.xlsx' : '设备清单_分区域.zip'
  return downloadBlob('/automation/devices/export', fallbackName, { ...params, mode })
}

export async function downloadDeviceImportTemplate(): Promise<void> {
  return downloadBlob('/automation/devices/import-template', 'device_import_template.xlsx')
}

export async function importDevices(file: File): Promise<DeviceImportResult> {
  const form = new FormData()
  form.append('file', file)
  const { data } = await client.post('/automation/devices/import', form, { timeout: 190000 })
  return data
}

export async function checkDeviceCommands(commands: string[]): Promise<DangerCheckResult> {
  const { data } = await client.post('/automation/devices/danger-check', { commands })
  return data
}

export async function getVendors(): Promise<Vendor[]> {
  const { data } = await client.get('/automation/devices/vendors')
  if (Array.isArray(data)) return data
  return Array.isArray(data?.items) ? data.items : []
}

export async function createDevice(payload: Record<string, any>): Promise<Device> {
  const { data } = await client.post('/automation/devices', payload)
  return data
}

export async function updateDevice(id: number, payload: Record<string, any>): Promise<Device> {
  const { data } = await client.put(`/automation/devices/${id}`, payload)
  return data
}

export async function deleteDevice(id: number): Promise<void> {
  await client.delete(`/automation/devices/${id}`)
}

export async function batchDeleteDevices(ids: number[]): Promise<{ deleted: number }> {
  const { data } = await client.post('/automation/devices/batch-delete', { ids })
  return data
}

export async function batchUpdateDevices(payload: {
  ids: number[]
  region?: string
  device_type?: string
  username?: string
  password?: string
  enable_password?: string
}): Promise<{ updated: number }> {
  const { data } = await client.post('/automation/devices/batch-update', payload)
  return data
}

export async function execDevice(
  id: number,
  payload: { commands: string[]; allow_dangerous?: boolean }
): Promise<DeviceExecResult> {
  const { data } = await client.post(`/automation/devices/${id}/exec`, payload, {
    timeout: 190000
  })
  return data
}

export async function backupDevice(id: number): Promise<Backup> {
  const { data } = await client.post(`/automation/devices/${id}/backup`, undefined, {
    timeout: 190000
  })
  return data
}

export async function getDeviceConfig(id: number): Promise<{ content: string }> {
  const { data } = await client.get(`/automation/devices/${id}/config`, {
    timeout: 190000
  })
  return data
}

// ---------- 配置生成 ----------
export async function getTemplates(params: {
  q?: string
  page?: number
  page_size?: number
} = {}): Promise<Paginated<TemplateItem>> {
  const { data } = await client.get('/config/templates', { params })
  return toPage<TemplateItem>(data)
}

export async function createTemplate(payload: Record<string, any>): Promise<TemplateItem> {
  const { data } = await client.post('/config/templates', payload)
  return data
}

export async function getTemplate(id: number): Promise<TemplateDetail> {
  const { data } = await client.get(`/config/templates/${id}`)
  return data
}

export async function updateTemplate(id: number, payload: Record<string, any>): Promise<TemplateItem> {
  const { data } = await client.put(`/config/templates/${id}`, payload)
  return data
}

export async function createTemplateVersion(id: number, payload: Record<string, any>): Promise<any> {
  const { data } = await client.post(`/config/templates/${id}/versions`, payload)
  return data
}

export async function renderTemplate(
  id: number,
  payload: { version_id: number; variables: any }
): Promise<{ rendered: string }> {
  const { data } = await client.post(`/config/templates/${id}/render`, payload)
  return data
}

export async function deleteTemplate(id: number): Promise<void> {
  await client.delete(`/config/templates/${id}`)
}

// ---------- 批量下发 ----------
export async function checkBatchDeploy(payload: {
  raw_config?: string
}): Promise<DangerCheckResult> {
  const { data } = await client.post('/config/batch-deploy/check', payload)
  return data
}

export async function createBatchDeploy(payload: Record<string, any>): Promise<BatchDeployTask> {
  const { data } = await client.post('/config/batch-deploy', payload)
  return data
}

export async function getBatchDeploys(params: {
  page?: number
  page_size?: number
  status?: string
} = {}): Promise<Paginated<BatchDeployTask>> {
  const { data } = await client.get('/config/batch-deploy', { params })
  return toPage<BatchDeployTask>(data)
}

export async function getBatchDeploy(id: number): Promise<BatchDeployDetail> {
  const { data } = await client.get(`/config/batch-deploy/${id}`)
  return data
}

export async function deleteBatchDeploy(id: number): Promise<void> {
  await client.delete(`/config/batch-deploy/${id}`)
}

export async function updateBatchDeploy(
  id: number,
  payload: Record<string, any>
): Promise<BatchDeployTask> {
  const { data } = await client.put(`/config/batch-deploy/${id}`, payload)
  return data
}

// ---------- 文件传输 ----------
interface TransferPayload {
  name?: string
  protocol: 'ftp' | 'scp' | 'sftp' | 'tftp'
  direction: 'upload' | 'download'
  device_ids: number[]
  remote_path: string
  port?: number | null
  concurrency?: number
  username?: string
  password?: string
  files?: File[]
}

function buildTransferForm(payload: TransferPayload): FormData {
  // 上传文件必须走 multipart/form-data，浏览器会自动带 boundary
  const form = new FormData()
  form.append('name', payload.name || '')
  form.append('protocol', payload.protocol)
  form.append('direction', payload.direction)
  form.append('device_ids', JSON.stringify(payload.device_ids))
  form.append('remote_path', payload.remote_path)
  if (payload.port != null) form.append('port', String(payload.port))
  form.append('concurrency', String(payload.concurrency ?? 5))
  form.append('username', payload.username || '')
  form.append('password', payload.password || '')
  for (const file of payload.files || []) {
    form.append('files', file, file.name)
  }
  return form
}

export async function createTransfer(payload: TransferPayload): Promise<TransferJob> {
  const form = buildTransferForm(payload)
  const { data } = await client.post('/config/transfers', form, { timeout: 190000 })
  return data
}

export async function updateTransfer(id: number, payload: TransferPayload): Promise<TransferJob> {
  const form = buildTransferForm(payload)
  const { data } = await client.put(`/config/transfers/${id}`, form, { timeout: 190000 })
  return data
}

export async function deleteTransfer(id: number): Promise<void> {
  await client.delete(`/config/transfers/${id}`)
}

export async function getTransfers(params: {
  page?: number
  page_size?: number
  q?: string
  status?: string
} = {}): Promise<Paginated<TransferJob>> {
  const { data } = await client.get('/config/transfers', { params })
  return toPage<TransferJob>(data)
}

export async function getTransfer(id: number): Promise<TransferDetail> {
  const { data } = await client.get(`/config/transfers/${id}`)
  return data
}

export async function downloadTransferTarget(
  jobId: number,
  targetId: number,
  fallbackName?: string
): Promise<void> {
  return downloadBlob(
    `/config/transfers/${jobId}/targets/${targetId}/download`,
    fallbackName || `transfer_${jobId}_${targetId}.bin`
  )
}

// ---------- 采集模板 ----------
export async function getCollectors(): Promise<Paginated<Collector>> {
  const { data } = await client.get('/config/collectors')
  return toPage<Collector>(data)
}

export async function createCollector(payload: Record<string, any>): Promise<Collector> {
  const { data } = await client.post('/config/collectors', payload)
  return data
}

export async function updateCollector(id: number, payload: Record<string, any>): Promise<Collector> {
  const { data } = await client.put(`/config/collectors/${id}`, payload)
  return data
}

export async function validateCollectorTextfsm(
  textfsm_template: string
): Promise<{ valid: boolean }> {
  const { data } = await client.post('/config/collectors/validate-textfsm', {
    textfsm_template
  })
  return data
}

/** 解析 TextFSM 模板表头字段。 */
export async function extractTextfsmHeaders(
  textfsm_template: string
): Promise<{ headers: string[] }> {
  const { data } = await client.post('/config/collectors/extract-textfsm-headers', {
    textfsm_template
  })
  return data
}

/** 读取所有采集模板的 TextFSM 表头字段与已保存的中文映射（「中英映射表」）。 */
export async function getCollectorHeaderMapping(): Promise<{
  headers: string[]
  textfsm_header_cn: Record<string, string>
}> {
  const { data } = await client.get('/config/collectors/header-mapping')
  return data
}

/** 保存中英映射，后端同步写入所有包含对应表头字段的厂商变体。 */
export async function updateCollectorHeaderMapping(
  textfsm_header_cn: Record<string, string>
): Promise<{ headers: string[]; textfsm_header_cn: Record<string, string> }> {
  const { data } = await client.put('/config/collectors/header-mapping', {
    textfsm_header_cn
  })
  return data
}

export async function deleteCollector(id: number): Promise<void> {
  await client.delete(`/config/collectors/${id}`)
}

export async function runCollector(
  id: number,
  payload: { device_ids: number[] }
): Promise<{ run_ids: number[]; count: number }> {
  const { data } = await client.post(`/config/collectors/${id}/run`, payload)
  return data
}

export async function runCollectors(payload: {
  collector_ids: number[]
  device_ids: number[]
}): Promise<{ run_ids: number[]; count: number }> {
  const { data } = await client.post('/config/collectors/run', payload)
  return data
}

export async function getCollectorVendors(): Promise<string[]> {
  const { data } = await client.get('/config/collectors/vendors')
  return Array.isArray(data?.items) ? data.items : []
}

export async function exportCollectionTask(id: number): Promise<void> {
  return downloadBlob(`/config/collectors/tasks/${id}/export`, `collect_${id}.xlsx`)
}

export async function getCollectorRuns(
  id: number,
  params: { page?: number; page_size?: number } = {}
): Promise<Paginated<CollectorRun>> {
  const { data } = await client.get(`/config/collectors/${id}/runs`, { params })
  return toPage<CollectorRun>(data)
}

export async function createCollectionTask(payload: {
  name?: string
  collector_ids: number[]
  device_ids: number[]
  max_concurrency?: number
}): Promise<CollectionTask> {
  const { data } = await client.post('/config/collectors/tasks', payload)
  return data
}

export async function getCollectionTasks(params: {
  page?: number
  page_size?: number
  status?: string
} = {}): Promise<Paginated<CollectionTask>> {
  const { data } = await client.get('/config/collectors/tasks', { params })
  return toPage<CollectionTask>(data)
}

export async function getCollectionTask(id: number): Promise<CollectionTaskDetail> {
  const { data } = await client.get(`/config/collectors/tasks/${id}`)
  return data
}

export async function updateCollectionTask(
  id: number,
  payload: {
    name?: string
    collector_ids: number[]
    device_ids: number[]
    max_concurrency?: number
  }
): Promise<CollectionTask> {
  const { data } = await client.put(`/config/collectors/tasks/${id}`, payload)
  return data
}

export async function deleteCollectionTask(id: number): Promise<void> {
  await client.delete(`/config/collectors/tasks/${id}`)
}

export async function getAllCollectorRuns(params: {
  collector_id?: number
  device_id?: number
  status?: string
  page?: number
  page_size?: number
} = {}): Promise<Paginated<CollectorRun>> {
  const { data } = await client.get('/config/collectors/runs', { params })
  return toPage<CollectorRun>(data)
}

// ---------- 备份 ----------
export async function getBackups(params: {
  device_id?: number
  page?: number
  page_size?: number
} = {}): Promise<Paginated<Backup>> {
  const { data } = await client.get('/automation/backups', { params })
  return toPage<Backup>(data)
}

/** 按页拉取全部备份记录（可按设备过滤），避免备份弹窗与比对列表固定分页被截断。 */
export async function getAllBackups(
  params: { device_id?: number } = {},
  pageSize = 500
): Promise<Backup[]> {
  const size = Math.min(Math.max(1, pageSize), 500)
  const items: Backup[] = []
  let page = 1
  while (true) {
    const result = await getBackups({ ...params, page, page_size: size })
    items.push(...result.items)
    if (items.length >= result.total || result.items.length < size) break
    page += 1
    if (page > 1000) break
  }
  return items
}

export async function getBackupDiff(leftId: number, rightId: number): Promise<BackupDiff> {
  const { data } = await client.get('/automation/backups/diff', {
    params: { left_id: leftId, right_id: rightId }
  })
  return data
}

export async function downloadBackup(id: number, fallbackName?: string): Promise<void> {
  return downloadBlob(`/automation/backups/${id}/download`, fallbackName || `backup_${id}.cfg`)
}

async function downloadBlob(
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

export async function downloadBatchDeployTargetLog(
  taskId: number,
  targetId: number
): Promise<void> {
  return downloadBlob(
    `/config/batch-deploy/${taskId}/targets/${targetId}/log`,
    `batch_deploy_${taskId}_target_${targetId}.log`
  )
}

/** 按需读取批量下发单个目标执行日志文本（详情接口不再内联日志）。 */
export async function getBatchDeployTargetLog(
  taskId: number,
  targetId: number
): Promise<string> {
  const { data } = await client.get(
    `/config/batch-deploy/${taskId}/targets/${targetId}/log`,
    {
      responseType: 'text',
      transformResponse: [(value) => value]
    }
  )
  return typeof data === 'string' ? data : ''
}

export async function downloadCollectorRunLog(
  collectorId: number,
  runId: number
): Promise<void> {
  return downloadBlob(
    `/config/collectors/${collectorId}/runs/${runId}/log`,
    `collector_${collectorId}_run_${runId}.log`
  )
}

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
  values: Record<string, any>
): Promise<{ items: SystemSettingItem[] }> {
  const { data } = await client.put('/system/settings', { values })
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
  values: Record<string, any>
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

export async function createLocalUser(payload: Record<string, any>): Promise<User> {
  const { data } = await client.post('/users/local', payload)
  return data
}

export async function updateLocalUser(
  id: number,
  payload: Record<string, any>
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

export async function saveLdapConfig(payload: Record<string, any>): Promise<LdapConfig> {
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
  payload: Record<string, any>
): Promise<ScheduledTask> {
  const { data } = await client.post('/system/scheduled-tasks', payload)
  return data
}

export async function updateScheduledTask(
  id: number,
  payload: Record<string, any>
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

// ---------- 业务工单 ----------

export const NETWORK_MODULE_LABELS: Record<NetworkModule, string> = {
  mac_whitelist: 'MAC白名单',
  ip_binding: 'IP-MAC绑定',
  international: '国际网权限'
}

/** 三类工单共用的 REST 前缀，页面按模块复用同一套接口 */
export const NETWORK_MODULE_PATHS: Record<NetworkModule, string> = {
  mac_whitelist: '/network/mac-whitelist',
  ip_binding: '/network/ip-binding',
  international: '/network/international'
}

export async function getNetworkDevices(params: {
  keyword?: string
  device_type?: string
  location?: string
  wifi_name?: string
} = {}): Promise<NetworkDevice[]> {
  const { data } = await client.get('/network/devices', { params })
  return Array.isArray(data) ? data : []
}

export async function getNetworkLocations(): Promise<string[]> {
  const { data } = await client.get('/network/devices/locations')
  return Array.isArray(data) ? data : []
}

export async function getNetworkWifiNames(): Promise<string[]> {
  // 工单申请的 WiFi 名称下拉选项来自设备清单中已填写的全部非空 wifi_names
  const { data } = await client.get('/network/devices/wifi-names')
  return Array.isArray(data) ? data : []
}

export async function getNetworkDeviceBusinessTypes(): Promise<string[]> {
  const { data } = await client.get('/network/devices/business-types')
  return Array.isArray(data?.business_types) ? data.business_types : []
}

export async function createNetworkDevice(payload: Record<string, any>): Promise<{ id: number }> {
  const { data } = await client.post('/network/devices', payload)
  return data
}

export async function updateNetworkDevice(
  id: number,
  payload: Record<string, any>
): Promise<void> {
  await client.put(`/network/devices/${id}`, payload)
}

export async function deleteNetworkDevice(id: number): Promise<void> {
  await client.delete(`/network/devices/${id}`)
}

export async function getDhcpServers(params: {
  keyword?: string
  campus?: string
} = {}): Promise<DhcpServer[]> {
  const { data } = await client.get('/network/dhcp-servers', { params })
  return Array.isArray(data) ? data : []
}

export async function getDhcpCampuses(): Promise<string[]> {
  const { data } = await client.get('/network/dhcp-servers/campuses')
  return Array.isArray(data?.campuses) ? data.campuses : []
}

export async function getDhcpBusinessTypes(): Promise<string[]> {
  const { data } = await client.get('/network/dhcp-servers/business-types')
  return Array.isArray(data?.business_types) ? data.business_types : []
}

export async function createDhcpServer(payload: Record<string, any>): Promise<{ id: number }> {
  const { data } = await client.post('/network/dhcp-servers', payload)
  return data
}

export async function updateDhcpServer(
  id: number,
  payload: Record<string, any>
): Promise<void> {
  await client.put(`/network/dhcp-servers/${id}`, payload)
}

export async function deleteDhcpServer(id: number): Promise<void> {
  await client.delete(`/network/dhcp-servers/${id}`)
}

export async function getCommandTemplates(params: {
  device_type?: string
  business_type?: string
  q?: string
} = {}): Promise<CommandTemplateItem[]> {
  const { data } = await client.get('/network/command-templates', { params })
  return Array.isArray(data) ? data : []
}

export async function createCommandTemplate(
  payload: Record<string, any>
): Promise<{ id: number }> {
  const { data } = await client.post('/network/command-templates', payload)
  return data
}

export async function updateCommandTemplate(
  id: number,
  payload: Record<string, any>
): Promise<void> {
  await client.put(`/network/command-templates/${id}`, payload)
}

export async function deleteCommandTemplate(id: number): Promise<void> {
  await client.delete(`/network/command-templates/${id}`)
}

export async function getNetworkRequests(
  module: NetworkModule,
  params: {
    status?: string
    keyword?: string
    location?: string
    campus?: string
    page?: number
    page_size?: number
  } = {}
): Promise<Paginated<NetworkRequest>> {
  const { data } = await client.get(NETWORK_MODULE_PATHS[module], { params })
  return toPage<NetworkRequest>(data)
}

export async function getPendingNetworkRequests(
  module: NetworkModule,
  params: { keyword?: string; page?: number; page_size?: number } = {}
): Promise<Paginated<NetworkRequest>> {
  const { data } = await client.get(`${NETWORK_MODULE_PATHS[module]}/pending-approval`, {
    params
  })
  return toPage<NetworkRequest>(data)
}

export async function createNetworkRequest(
  module: NetworkModule,
  payload: Record<string, any>
): Promise<Record<string, any>> {
  const { data } = await client.post(NETWORK_MODULE_PATHS[module], payload)
  return data
}

export async function updateNetworkRequest(
  module: NetworkModule,
  id: number,
  payload: Record<string, any>
): Promise<Record<string, any>> {
  const { data } = await client.put(`${NETWORK_MODULE_PATHS[module]}/${id}`, payload)
  return data
}

export async function approveNetworkRequest(
  module: NetworkModule,
  id: number,
  payload: { approved: boolean; comment?: string }
): Promise<Record<string, any>> {
  const { data } = await client.post(
    `${NETWORK_MODULE_PATHS[module]}/${id}/approve`,
    payload
  )
  return data
}

export async function previewNetworkDeploy(
  module: NetworkModule,
  id: number,
  action: 'deploy' | 'undo' = 'deploy'
): Promise<NetworkDeployPreview> {
  const { data } = await client.get(`${NETWORK_MODULE_PATHS[module]}/deploy-preview/${id}`, {
    params: action === 'undo' ? { action } : undefined
  })
  return data
}

export async function deployNetworkRequest(
  module: NetworkModule,
  id: number
): Promise<NetworkDeploySubmitResponse> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/deploy/${id}`)
  return data
}

export async function retryNetworkDeploy(
  module: NetworkModule,
  id: number
): Promise<NetworkDeploySubmitResponse> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/retry/${id}`)
  return data
}

export async function undoNetworkRequest(
  module: NetworkModule,
  id: number
): Promise<NetworkDeploySubmitResponse> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/undo/${id}`)
  return data
}

export async function getNetworkDeployTask(taskId: number): Promise<NetworkDeployTask> {
  const { data } = await client.get(`/network/deploy-tasks/${taskId}`)
  return data
}

export async function deleteNetworkRequest(
  module: NetworkModule,
  id: number
): Promise<{ message: string }> {
  const { data } = await client.delete(`${NETWORK_MODULE_PATHS[module]}/${id}`)
  return data
}

export async function batchDeleteNetworkRequests(
  module: NetworkModule,
  ids: number[]
): Promise<{ message: string; deleted: number }> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/batch-delete`, { ids })
  return data
}

export async function resolveNetworkScope(payload: {
  ip_address: string
  campus: string
  biz_type?: string
}): Promise<{ scope_id: string; server_name: string; server_ip: string; matched: boolean }> {
  const { data } = await client.post('/network/ip-binding/resolve-scope', payload)
  return data
}

export async function getNetworkStats(): Promise<NetworkStats> {
  const { data } = await client.get('/network/stats')
  return data
}

export async function getNetworkMyRequests(limit = 20): Promise<NetworkTaskItem[]> {
  const { data } = await client.get('/network/my-requests', { params: { limit } })
  return Array.isArray(data) ? data : []
}

export async function getNetworkPendingTasks(limit = 50): Promise<NetworkTaskItem[]> {
  const { data } = await client.get('/network/pending-tasks', { params: { limit } })
  return Array.isArray(data) ? data : []
}

export async function getNetworkBusinessLogs(params: {
  page?: number
  page_size?: number
  q?: string
  level?: string
} = {}): Promise<NetworkBusinessLogResult> {
  const { data } = await client.get('/network/business-logs', { params })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total: Number(data?.total ?? 0)
  }
}


/** 设备 / DHCP 台账支持导入，三类工单仅支持导出 */
export type NetworkImportKind = 'devices' | 'dhcp-servers'
export type NetworkExportKind =
  | NetworkImportKind
  | 'mac-whitelist'
  | 'ip-binding'
  | 'international'

export async function importNetworkData(
  kind: NetworkImportKind,
  file: File
): Promise<NetworkImportResult> {
  const form = new FormData()
  form.append('file', file)
  const { data } = await client.post(`/network/import/${kind}`, form, {
    timeout: 190000
  })
  return data
}

export async function exportNetworkData(
  kind: NetworkExportKind,
  params: { status?: string; keyword?: string; device_type?: string } = {}
): Promise<void> {
  return downloadBlob(`/network/export/${kind}`, `network_${kind}.xlsx`, params)
}

// ---------- 配置检查 ----------
export async function getConfigCheckRules(): Promise<Paginated<ConfigCheckRule>> {
  const { data } = await client.get('/config/config-check/rules')
  return toPage<ConfigCheckRule>(data)
}

export async function createConfigCheckRule(payload: Record<string, any>): Promise<ConfigCheckRule> {
  const { data } = await client.post('/config/config-check/rules', payload)
  return data
}

export async function updateConfigCheckRule(
  id: number,
  payload: Record<string, any>
): Promise<ConfigCheckRule> {
  const { data } = await client.put('/config/config-check/rules/' + id, payload)
  return data
}

export async function deleteConfigCheckRule(id: number): Promise<void> {
  await client.delete('/config/config-check/rules/' + id)
}

export async function createConfigCheckRun(payload: {
  rule_id: number
  device_ids: number[]
  source: 'live' | 'backup'
  max_concurrency?: number
}): Promise<ConfigCheckRun> {
  const { data } = await client.post('/config/config-check/runs', payload)
  return data
}

export async function getConfigCheckRuns(params: {
  page?: number
  page_size?: number
  status?: string
  keyword?: string
} = {}): Promise<Paginated<ConfigCheckRun>> {
  const { data } = await client.get('/config/config-check/runs', { params })
  return toPage<ConfigCheckRun>(data)
}

export async function getConfigCheckRun(id: number): Promise<ConfigCheckRunDetail> {
  const { data } = await client.get('/config/config-check/runs/' + id)
  return data
}

export async function deleteConfigCheckRun(id: number): Promise<void> {
  await client.delete('/config/config-check/runs/' + id)
}

export async function updateConfigCheckRun(
  id: number,
  payload: {
    rule_id: number
    device_ids: number[]
    source: 'live' | 'backup'
    max_concurrency?: number
  }
): Promise<ConfigCheckRun> {
  const { data } = await client.put('/config/config-check/runs/' + id, payload)
  return data
}


// ---------- 服务器管理 - 内置 RADIUS 与外部 RADIUS 对接 ----------
export async function getRadiusBuiltinConfig(): Promise<RadiusBuiltinConfig> {
  const { data } = await client.get('/server-manage/radius/builtin-config')
  return data
}

export async function updateRadiusBuiltinConfig(payload: Record<string, any>): Promise<RadiusBuiltinConfig> {
  const { data } = await client.put('/server-manage/radius/builtin-config', payload)
  return data
}

export async function getRadiusRuntimeStatus(): Promise<RadiusRuntimeStatus> {
  const { data } = await client.get('/server-manage/radius/runtime-status')
  return data
}

export async function getRadiusFailoverConfig(): Promise<RadiusFailoverConfig> {
  const { data } = await client.get('/server-manage/radius/failover-config')
  return data
}

export async function updateRadiusFailoverConfig(payload: Record<string, any>): Promise<RadiusFailoverConfig> {
  const { data } = await client.put('/server-manage/radius/failover-config', payload)
  return data
}

export async function getRadiusExternalServers(): Promise<{ items: RadiusExternalServer[] }> {
  const { data } = await client.get('/server-manage/radius/external-servers')
  return data
}

export async function createRadiusExternalServer(payload: Record<string, any>): Promise<RadiusExternalServer> {
  const { data } = await client.post('/server-manage/radius/external-servers', payload)
  return data
}

export async function updateRadiusExternalServer(id: number, payload: Record<string, any>): Promise<RadiusExternalServer> {
  const { data } = await client.put('/server-manage/radius/external-servers/' + id, payload)
  return data
}

export async function deleteRadiusExternalServer(id: number): Promise<void> {
  await client.delete('/server-manage/radius/external-servers/' + id)
}

export async function probeRadiusExternalServer(id: number): Promise<{ ok: boolean; pending: boolean; message: string }> {
  const { data } = await client.post('/server-manage/radius/external-servers/' + id + '/probe')
  return data
}

export async function getRadiusNasClients(): Promise<{ items: RadiusNasClient[] }> {
  const { data } = await client.get('/server-manage/radius/nas-clients')
  return data
}

export async function createRadiusNasClient(payload: Record<string, any>): Promise<RadiusNasClient> {
  const { data } = await client.post('/server-manage/radius/nas-clients', payload)
  return data
}

export async function updateRadiusNasClient(id: number, payload: Record<string, any>): Promise<RadiusNasClient> {
  const { data } = await client.put(`/server-manage/radius/nas-clients/${id}`, payload)
  return data
}

export async function deleteRadiusNasClient(id: number): Promise<void> {
  await client.delete(`/server-manage/radius/nas-clients/${id}`)
}

export async function testRadiusAuth(payload: {
  username: string
  password: string
  nas_client_id?: number | null
  nas_ip?: string
  nas_identifier?: string
  calling_station_id?: string
  called_station_id?: string
  groups?: string
  test_mode?: 'simulate' | 'udp'
}): Promise<{ ok: boolean; pending: boolean; log_id: number; test_mode?: string; message: string }> {
  const { data } = await client.post('/server-manage/radius/auth-test', payload)
  return data
}

export async function getRadiusPolicies(): Promise<{ items: RadiusPolicy[] }> {
  const { data } = await client.get('/server-manage/radius/policies')
  return data
}

export async function createRadiusPolicy(payload: Record<string, any>): Promise<RadiusPolicy> {
  const { data } = await client.post('/server-manage/radius/policies', payload)
  return data
}

export async function updateRadiusPolicy(id: number, payload: Record<string, any>): Promise<RadiusPolicy> {
  const { data } = await client.put(`/server-manage/radius/policies/${id}`, payload)
  return data
}

export async function deleteRadiusPolicy(id: number): Promise<void> {
  await client.delete(`/server-manage/radius/policies/${id}`)
}

export async function getRadiusSessions(params: {
  page?: number
  page_size?: number
  q?: string
  status?: string
} = {}): Promise<Paginated<RadiusSession>> {
  const { data } = await client.get('/server-manage/radius/sessions', { params })
  return toPage<RadiusSession>(data)
}

export async function getRadiusAuditLogs(params: {
  page?: number
  page_size?: number
  q?: string
  event_type?: string
  status?: string
} = {}): Promise<Paginated<RadiusAuditLog>> {
  const { data } = await client.get('/server-manage/radius/audit-logs', { params })
  return toPage<RadiusAuditLog>(data)
}

// ---------- 外部通知 ----------
export async function getNotificationChannels(): Promise<{ items: NotificationChannel[] }> {
  const { data } = await client.get('/notifications/channels')
  return data
}

export async function createNotificationChannel(payload: Record<string, any>): Promise<NotificationChannel> {
  const { data } = await client.post('/notifications/channels', payload)
  return data
}

export async function updateNotificationChannel(id: number, payload: Record<string, any>): Promise<NotificationChannel> {
  const { data } = await client.put(`/notifications/channels/${id}`, payload)
  return data
}

export async function deleteNotificationChannel(id: number): Promise<void> {
  await client.delete(`/notifications/channels/${id}`)
}

export async function sendNotificationChannel(
  id: number,
  payload: { title: string; content: string }
): Promise<{ ok: boolean; pending: boolean; log_id: number; message: string }> {
  const { data } = await client.post(`/notifications/channels/${id}/send`, payload)
  return data
}

export async function getNotificationLogs(params: {
  page?: number
  page_size?: number
  q?: string
  channel_id?: number
  status?: string
} = {}): Promise<Paginated<NotificationLog>> {
  const { data } = await client.get('/notifications/logs', { params })
  return toPage<NotificationLog>(data)
}

// ---------- 报表中心 ----------
export async function getReports(params: {
  page?: number
  page_size?: number
  q?: string
  report_type?: string
  status?: string
} = {}): Promise<Paginated<ReportRecord>> {
  const { data } = await client.get('/reports', { params })
  return toPage<ReportRecord>(data)
}

export async function createReport(payload: {
  name?: string
  report_type: 'config' | 'compliance' | 'audit' | 'inspection'
  params?: Record<string, any>
}): Promise<ReportRecord> {
  const { data } = await client.post('/reports', payload)
  return data
}

export async function getReport(id: number): Promise<ReportRecord> {
  const { data } = await client.get(`/reports/${id}`)
  return data
}

export async function deleteReport(id: number): Promise<void> {
  await client.delete(`/reports/${id}`)
}

export async function exportReport(id: number, fallbackName = 'report.xlsx'): Promise<void> {
  return downloadBlob(`/reports/${id}/export`, fallbackName)
}
