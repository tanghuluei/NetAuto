import axios from 'axios'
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
  DeviceTestResult,
  LoginResponse,
  LogInfo,
  NetworkDeployLogResult,
  NetworkDeployPreview,
  NetworkDevice,
  NetworkImportResult,
  NetworkModule,
  NetworkRequest,
  NetworkStats,
  NetworkTaskItem,
  Paginated,
  PublicSettings,
  Schedule,
  ScheduleRun,
  SystemInfo,
  CommandTemplateItem,
  DhcpServer,
  SystemSettingItem,
  TemplateDetail,
  TemplateItem,
  TransferDetail,
  TransferJob,
  User,
  Vendor
} from '../types'

export const TOKEN_KEY = 'netauto_token'

const client = axios.create({
  baseURL: '/api',
  timeout: 30000
})

client.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_KEY)
  if (token) {
    config.headers.set('Authorization', `Bearer ${token}`)
  }
  return config
})

client.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error?.response?.status === 401) {
      localStorage.removeItem(TOKEN_KEY)
      if (window.location.pathname !== '/login') {
        window.location.href = '/login'
      }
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
  const { data } = await client.post('/auth/login', body, {
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' }
  })
  return data
}

export async function getMe(): Promise<User> {
  const { data } = await client.get('/auth/me')
  return data
}

export async function updateProfile(payload: {
  full_name?: string
  email?: string
}): Promise<User> {
  const { data } = await client.put('/auth/profile', payload)
  return data
}

export async function changePassword(payload: {
  old_password: string
  new_password: string
}): Promise<{ access_token: string; user: User }> {
  const { data } = await client.post('/auth/change-password', payload)
  return data
}

// ---------- 设备 ----------
export async function getDevices(params: {
  page?: number
  page_size?: number
  q?: string
  vendor?: string
  status?: string
  ids?: string
} = {}): Promise<Paginated<Device>> {
  const { data } = await client.get('/automation/devices', { params })
  return toPage<Device>(data)
}

export async function getDeviceIds(params: {
  q?: string
  vendor?: string
  status?: string
} = {}): Promise<number[]> {
  const { data } = await client.get('/automation/devices/ids', { params })
  return Array.isArray(data?.ids) ? data.ids : []
}

export async function exportDevices(
  params: {
    q?: string
    vendor?: string
    status?: string
    ids?: string
  },
  format: 'xlsx' | 'csv' = 'xlsx'
): Promise<void> {
  return downloadBlob('/automation/devices/export', `devices.${format}`, { ...params, format })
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

export async function testDevice(id: number): Promise<DeviceTestResult> {
  const { data } = await client.post(`/automation/devices/${id}/test`, undefined, {
    timeout: 60000
  })
  return data
}

export async function execDevice(
  id: number,
  payload: { commands: string[]; save: boolean }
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
  vendor?: string
  page?: number
  page_size?: number
} = {}): Promise<Paginated<TemplateItem>> {
  const { data } = await client.get('/automation/templates', { params })
  return toPage<TemplateItem>(data)
}

export async function createTemplate(payload: Record<string, any>): Promise<TemplateItem> {
  const { data } = await client.post('/automation/templates', payload)
  return data
}

export async function getTemplate(id: number): Promise<TemplateDetail> {
  const { data } = await client.get(`/automation/templates/${id}`)
  return data
}

export async function updateTemplate(id: number, payload: Record<string, any>): Promise<TemplateItem> {
  const { data } = await client.put(`/automation/templates/${id}`, payload)
  return data
}

export async function createTemplateVersion(id: number, payload: Record<string, any>): Promise<any> {
  const { data } = await client.post(`/automation/templates/${id}/versions`, payload)
  return data
}

export async function renderTemplate(
  id: number,
  payload: { version_id: number; variables: any }
): Promise<{ rendered: string }> {
  const { data } = await client.post(`/automation/templates/${id}/render`, payload)
  return data
}

export async function generateTemplate(
  id: number,
  payload: { version_id?: number; variables: Record<string, any> }
): Promise<TemplateDetail> {
  const { data } = await client.post(`/automation/templates/${id}/generate`, payload)
  return data
}

export async function deleteTemplate(id: number): Promise<void> {
  await client.delete(`/automation/templates/${id}`)
}

// ---------- 批量下发 ----------
export async function previewBatchDeploy(payload: {
  version_id: number
  variables: any
}): Promise<{ rendered: string }> {
  const { data } = await client.post('/automation/batch-deploy/preview', payload)
  return data
}

export async function checkBatchDeploy(payload: {
  template_id?: number | null
  version_id?: number | null
  variables?: Record<string, any>
  raw_config?: string
}): Promise<DangerCheckResult> {
  const { data } = await client.post('/automation/batch-deploy/check', payload)
  return data
}

export async function createBatchDeploy(payload: Record<string, any>): Promise<BatchDeployTask> {
  const { data } = await client.post('/automation/batch-deploy', payload)
  return data
}

export async function getBatchDeploys(params: {
  page?: number
  page_size?: number
  status?: string
} = {}): Promise<Paginated<BatchDeployTask>> {
  const { data } = await client.get('/automation/batch-deploy', { params })
  return toPage<BatchDeployTask>(data)
}

export async function getBatchDeploy(id: number): Promise<BatchDeployDetail> {
  const { data } = await client.get(`/automation/batch-deploy/${id}`)
  return data
}

export async function cancelBatchDeploy(id: number): Promise<BatchDeployTask> {
  const { data } = await client.post(`/automation/batch-deploy/${id}/cancel`)
  return data
}

export async function retryBatchDeploy(id: number): Promise<BatchDeployTask> {
  const { data } = await client.post(`/automation/batch-deploy/${id}/retry`)
  return data
}

export async function updateBatchDeploy(
  id: number,
  payload: Record<string, any>
): Promise<BatchDeployTask> {
  const { data } = await client.put(`/automation/batch-deploy/${id}`, payload)
  return data
}

// ---------- 文件传输 ----------
export async function createTransfer(payload: {
  name?: string
  protocol: 'ftp' | 'scp' | 'sftp' | 'tftp'
  direction: 'upload' | 'download'
  device_ids: number[]
  remote_path: string
  port?: number | null
  concurrency?: number
  files?: File[]
}): Promise<TransferJob> {
  // 上传文件必须走 multipart/form-data，浏览器会自动带 boundary
  const form = new FormData()
  form.append('name', payload.name || '')
  form.append('protocol', payload.protocol)
  form.append('direction', payload.direction)
  form.append('device_ids', JSON.stringify(payload.device_ids))
  form.append('remote_path', payload.remote_path)
  if (payload.port != null) form.append('port', String(payload.port))
  form.append('concurrency', String(payload.concurrency ?? 5))
  for (const file of payload.files || []) {
    form.append('files', file, file.name)
  }
  const { data } = await client.post('/automation/transfers', form, { timeout: 190000 })
  return data
}

export async function getTransfers(params: {
  page?: number
  page_size?: number
  q?: string
  status?: string
} = {}): Promise<Paginated<TransferJob>> {
  const { data } = await client.get('/automation/transfers', { params })
  return toPage<TransferJob>(data)
}

export async function getTransfer(id: number): Promise<TransferDetail> {
  const { data } = await client.get(`/automation/transfers/${id}`)
  return data
}

export async function cancelTransfer(id: number): Promise<TransferJob> {
  const { data } = await client.post(`/automation/transfers/${id}/cancel`)
  return data
}

export async function downloadTransferTarget(
  jobId: number,
  targetId: number,
  fallbackName?: string
): Promise<void> {
  return downloadBlob(
    `/automation/transfers/${jobId}/targets/${targetId}/download`,
    fallbackName || `transfer_${jobId}_${targetId}.bin`
  )
}

// ---------- 采集模板 ----------
export async function getCollectors(): Promise<Paginated<Collector>> {
  const { data } = await client.get('/automation/collectors')
  return toPage<Collector>(data)
}

export async function createCollector(payload: Record<string, any>): Promise<Collector> {
  const { data } = await client.post('/automation/collectors', payload)
  return data
}

export async function updateCollector(id: number, payload: Record<string, any>): Promise<Collector> {
  const { data } = await client.put(`/automation/collectors/${id}`, payload)
  return data
}

export async function deleteCollector(id: number): Promise<void> {
  await client.delete(`/automation/collectors/${id}`)
}

export async function runCollector(
  id: number,
  payload: { device_ids: number[] }
): Promise<{ run_ids: number[]; count: number }> {
  const { data } = await client.post(`/automation/collectors/${id}/run`, payload)
  return data
}

export async function runCollectors(payload: {
  collector_ids: number[]
  device_ids: number[]
}): Promise<{ run_ids: number[]; count: number }> {
  const { data } = await client.post('/automation/collectors/run', payload)
  return data
}

export async function getCollectorVendors(): Promise<string[]> {
  const { data } = await client.get('/automation/collectors/vendors')
  return Array.isArray(data?.items) ? data.items : []
}

export async function exportCollectionTask(
  id: number,
  format: 'xlsx' | 'csv' = 'xlsx'
): Promise<void> {
  return downloadBlob(`/automation/collectors/tasks/${id}/export`, `collect_${id}.${format}`, {
    format
  })
}

export async function getCollectorRuns(
  id: number,
  params: { page?: number; page_size?: number } = {}
): Promise<Paginated<CollectorRun>> {
  const { data } = await client.get(`/automation/collectors/${id}/runs`, { params })
  return toPage<CollectorRun>(data)
}

export async function createCollectionTask(payload: {
  name?: string
  collector_ids: number[]
  device_ids: number[]
  max_concurrency?: number
}): Promise<CollectionTask> {
  const { data } = await client.post('/automation/collectors/tasks', payload)
  return data
}

export async function getCollectionTasks(params: {
  page?: number
  page_size?: number
  status?: string
} = {}): Promise<Paginated<CollectionTask>> {
  const { data } = await client.get('/automation/collectors/tasks', { params })
  return toPage<CollectionTask>(data)
}

export async function getCollectionTask(id: number): Promise<CollectionTaskDetail> {
  const { data } = await client.get(`/automation/collectors/tasks/${id}`)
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
  const { data } = await client.put(`/automation/collectors/tasks/${id}`, payload)
  return data
}

export async function retryCollectionTask(id: number): Promise<CollectionTask> {
  const { data } = await client.post(`/automation/collectors/tasks/${id}/retry`)
  return data
}

export async function cancelCollectionTask(id: number): Promise<CollectionTask> {
  const { data } = await client.post(`/automation/collectors/tasks/${id}/cancel`)
  return data
}

export async function getAllCollectorRuns(params: {
  collector_id?: number
  device_id?: number
  status?: string
  page?: number
  page_size?: number
} = {}): Promise<Paginated<CollectorRun>> {
  const { data } = await client.get('/automation/collectors/runs', { params })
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
  URL.revokeObjectURL(objectUrl)
}

export async function downloadBatchDeployTargetLog(
  taskId: number,
  targetId: number
): Promise<void> {
  return downloadBlob(
    `/automation/batch-deploy/${taskId}/targets/${targetId}/log`,
    `batch_deploy_${taskId}_target_${targetId}.log`
  )
}

export async function downloadCollectorRunLog(
  collectorId: number,
  runId: number
): Promise<void> {
  return downloadBlob(
    `/automation/collectors/${collectorId}/runs/${runId}/log`,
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
  action?: string
  username?: string
} = {}): Promise<Paginated<SystemLog>> {
  const { data } = await client.get('/system/logs', { params })
  return toPage<SystemLog>(data)
}

// ---------- 用户 ----------
export async function getUsers(params: {
  page?: number
  page_size?: number
  q?: string
} = {}): Promise<Paginated<User>> {
  const { data } = await client.get('/system/users', { params })
  return toPage<User>(data)
}

export async function createUser(payload: Record<string, any>): Promise<User> {
  const { data } = await client.post('/system/users', payload)
  return data
}

export async function updateUser(id: number, payload: Record<string, any>): Promise<User> {
  const { data } = await client.put(`/system/users/${id}`, payload)
  return data
}

export async function deleteUser(id: number): Promise<void> {
  await client.delete(`/system/users/${id}`)
}

// ---------- 自动任务 ----------
export async function getSchedules(): Promise<Paginated<Schedule>> {
  const { data } = await client.get('/automation/schedules')
  return toPage<Schedule>(data)
}

export async function createSchedule(payload: Record<string, any>): Promise<Schedule> {
  const { data } = await client.post('/automation/schedules', payload)
  return data
}

export async function updateSchedule(
  id: number,
  payload: Record<string, any>
): Promise<Schedule> {
  const { data } = await client.put(`/automation/schedules/${id}`, payload)
  return data
}

export async function deleteSchedule(id: number): Promise<void> {
  await client.delete(`/automation/schedules/${id}`)
}

export async function runSchedule(
  id: number
): Promise<{ schedule: Schedule; run: ScheduleRun }> {
  const { data } = await client.post(`/automation/schedules/${id}/run`)
  return data
}

export async function getScheduleRuns(
  id: number,
  params: { page?: number; page_size?: number } = {}
): Promise<Paginated<ScheduleRun>> {
  const { data } = await client.get(`/automation/schedules/${id}/runs`, { params })
  return toPage<ScheduleRun>(data)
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
} = {}): Promise<NetworkDevice[]> {
  const { data } = await client.get('/network/devices', { params })
  return Array.isArray(data) ? data : []
}

export async function getNetworkLocations(): Promise<string[]> {
  const { data } = await client.get('/network/devices/locations')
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
  module: NetworkModule
): Promise<NetworkRequest[]> {
  const { data } = await client.get(`${NETWORK_MODULE_PATHS[module]}/pending-approval`)
  return Array.isArray(data) ? data : []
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
  id: number
): Promise<NetworkDeployPreview> {
  const { data } = await client.get(`${NETWORK_MODULE_PATHS[module]}/deploy-preview/${id}`)
  return data
}

export async function deployNetworkRequest(
  module: NetworkModule,
  id: number
): Promise<{ status: string; results: Array<Record<string, any>> }> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/deploy/${id}`)
  return data
}

export async function retryNetworkDeploy(
  module: NetworkModule,
  id: number
): Promise<{ status: string; results: Array<Record<string, any>> }> {
  const { data } = await client.post(`${NETWORK_MODULE_PATHS[module]}/retry/${id}`)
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

export async function getNetworkDeployLogs(params: {
  lines?: number
  keyword?: string
  level?: string
} = {}): Promise<NetworkDeployLogResult> {
  const { data } = await client.get('/network/deploy-logs', { params })
  return {
    items: Array.isArray(data?.items) ? data.items : [],
    total_lines: Number(data?.total_lines ?? 0),
    matched_lines: Number(data?.matched_lines ?? 0)
  }
}

export async function clearNetworkDeployLogs(
  beforeDays = 0
): Promise<{ message: string; deleted: number }> {
  const { data } = await client.delete('/network/deploy-logs', {
    params: { before_days: beforeDays }
  })
  return data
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
  const { data } = await client.get('/automation/config-check/rules')
  return toPage<ConfigCheckRule>(data)
}

export async function createConfigCheckRule(payload: Record<string, any>): Promise<ConfigCheckRule> {
  const { data } = await client.post('/automation/config-check/rules', payload)
  return data
}

export async function updateConfigCheckRule(
  id: number,
  payload: Record<string, any>
): Promise<ConfigCheckRule> {
  const { data } = await client.put('/automation/config-check/rules/' + id, payload)
  return data
}

export async function deleteConfigCheckRule(id: number): Promise<void> {
  await client.delete('/automation/config-check/rules/' + id)
}

export async function createConfigCheckRun(payload: {
  rule_id: number
  device_ids: number[]
  source: 'live' | 'backup'
}): Promise<ConfigCheckRun> {
  const { data } = await client.post('/automation/config-check/runs', payload)
  return data
}

export async function getConfigCheckRuns(params: {
  page?: number
  page_size?: number
  status?: string
  keyword?: string
} = {}): Promise<Paginated<ConfigCheckRun>> {
  const { data } = await client.get('/automation/config-check/runs', { params })
  return toPage<ConfigCheckRun>(data)
}

export async function getConfigCheckRun(id: number): Promise<ConfigCheckRunDetail> {
  const { data } = await client.get('/automation/config-check/runs/' + id)
  return data
}

export async function deleteConfigCheckRun(id: number): Promise<void> {
  await client.delete('/automation/config-check/runs/' + id)
}
