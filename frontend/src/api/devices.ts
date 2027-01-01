import { client, toPage, downloadBlob } from './http'
import type {
  Backup,
  BackupDiff,
  BatchDeployDetail,
  BatchDeployTask,
  CollectionTask,
  CollectionTaskDetail,
  Collector,
  DangerCheckResult,
  Device,
  DeviceExecResult,
  DeviceImportResult,
  DeviceOptions,
  Paginated,
  TemplateDetail,
  TemplateItem,
  TransferDetail,
  TransferJob,
  Vendor,
} from '../types'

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

export async function createDevice(payload: Record<string, unknown>): Promise<Device> {
  const { data } = await client.post('/automation/devices', payload)
  return data
}

export async function updateDevice(id: number, payload: Record<string, unknown>): Promise<Device> {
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

export async function createTemplate(payload: Record<string, unknown>): Promise<TemplateItem> {
  const { data } = await client.post('/config/templates', payload)
  return data
}

export async function getTemplate(id: number): Promise<TemplateDetail> {
  const { data } = await client.get(`/config/templates/${id}`)
  return data
}

export async function updateTemplate(id: number, payload: Record<string, unknown>): Promise<TemplateItem> {
  const { data } = await client.put(`/config/templates/${id}`, payload)
  return data
}

export async function renderTemplate(
  id: number,
  payload: { version_id: number; variables: Record<string, unknown> }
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

export async function createBatchDeploy(payload: Record<string, unknown>): Promise<BatchDeployTask> {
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
  payload: Record<string, unknown>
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

export async function createTransfer(payload: TransferPayload): Promise<TransferDetail> {
  const form = buildTransferForm(payload)
  const { data } = await client.post('/config/transfers', form, { timeout: 190000 })
  return data
}

export async function updateTransfer(id: number, payload: TransferPayload): Promise<TransferDetail> {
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

/** 下载下载方向的目标文件（前端在目标传输成功后自动调用） */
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

export async function createCollector(payload: Record<string, unknown>): Promise<Collector> {
  const { data } = await client.post('/config/collectors', payload)
  return data
}

export async function updateCollector(id: number, payload: Record<string, unknown>): Promise<Collector> {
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

export async function exportCollectionTask(id: number): Promise<void> {
  return downloadBlob(`/config/collectors/tasks/${id}/export`, `collect_${id}.xlsx`)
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
      transformResponse: [(value: unknown) => value]
    }
  )
  return typeof data === 'string' ? data : ''
}
