import { client, toPage } from './http'
import type {
  Paginated,
  RadiusAuditLog,
  RadiusNasClient,
  RadiusPolicy,
  RadiusBuiltinConfig,
  RadiusFailoverConfig,
  RadiusRuntimeStatus,
  RadiusExternalServer,
  RadiusSession,
} from '../types'

// ---------- 服务器管理 - 内置 RADIUS 与外部 RADIUS 对接 ----------
export async function getRadiusBuiltinConfig(): Promise<RadiusBuiltinConfig> {
  const { data } = await client.get('/server-manage/radius/builtin-config')
  return data
}

export async function updateRadiusBuiltinConfig(payload: Record<string, unknown>): Promise<RadiusBuiltinConfig> {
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

export async function updateRadiusFailoverConfig(payload: Record<string, unknown>): Promise<RadiusFailoverConfig> {
  const { data } = await client.put('/server-manage/radius/failover-config', payload)
  return data
}

export async function getRadiusExternalServers(): Promise<{ items: RadiusExternalServer[] }> {
  const { data } = await client.get('/server-manage/radius/external-servers')
  return data
}

export async function createRadiusExternalServer(payload: Record<string, unknown>): Promise<RadiusExternalServer> {
  const { data } = await client.post('/server-manage/radius/external-servers', payload)
  return data
}

export async function updateRadiusExternalServer(id: number, payload: Record<string, unknown>): Promise<RadiusExternalServer> {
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

export async function createRadiusNasClient(payload: Record<string, unknown>): Promise<RadiusNasClient> {
  const { data } = await client.post('/server-manage/radius/nas-clients', payload)
  return data
}

export async function updateRadiusNasClient(id: number, payload: Record<string, unknown>): Promise<RadiusNasClient> {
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

export async function createRadiusPolicy(payload: Record<string, unknown>): Promise<RadiusPolicy> {
  const { data } = await client.post('/server-manage/radius/policies', payload)
  return data
}

export async function updateRadiusPolicy(id: number, payload: Record<string, unknown>): Promise<RadiusPolicy> {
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
