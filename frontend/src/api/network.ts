import { client, toPage, downloadBlob } from './http'
import type {
  NetworkBusinessLogResult,
  NetworkDeployPreview,
  NetworkDeploySubmitResponse,
  NetworkDeployTask,
  NetworkDevice,
  NetworkImportResult,
  NetworkModule,
  NetworkRequest,
  NetworkStats,
  Paginated,
  CommandTemplateItem,
  DhcpServer,
} from '../types'

// ---------- 业务工单 ----------


/** 三类工单共用的 REST 前缀，页面按模块复用同一套接口 */
const NETWORK_MODULE_PATHS: Record<NetworkModule, string> = {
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

export async function createNetworkDevice(payload: Record<string, unknown>): Promise<{ id: number }> {
  const { data } = await client.post('/network/devices', payload)
  return data
}

export async function updateNetworkDevice(
  id: number,
  payload: Record<string, unknown>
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

export async function createDhcpServer(payload: Record<string, unknown>): Promise<{ id: number }> {
  const { data } = await client.post('/network/dhcp-servers', payload)
  return data
}

export async function updateDhcpServer(
  id: number,
  payload: Record<string, unknown>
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
  payload: Record<string, unknown>
): Promise<{ id: number }> {
  const { data } = await client.post('/network/command-templates', payload)
  return data
}

export async function updateCommandTemplate(
  id: number,
  payload: Record<string, unknown>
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
  payload: Record<string, unknown>
): Promise<Record<string, unknown>> {
  const { data } = await client.post(NETWORK_MODULE_PATHS[module], payload)
  return data
}

export async function updateNetworkRequest(
  module: NetworkModule,
  id: number,
  payload: Record<string, unknown>
): Promise<Record<string, unknown>> {
  const { data } = await client.put(`${NETWORK_MODULE_PATHS[module]}/${id}`, payload)
  return data
}

export async function approveNetworkRequest(
  module: NetworkModule,
  id: number,
  payload: { approved: boolean; comment?: string }
): Promise<Record<string, unknown>> {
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
