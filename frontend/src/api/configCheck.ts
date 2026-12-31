import { client, toPage } from './http'
import type {
  ConfigCheckRule,
  ConfigCheckRun,
  ConfigCheckRunDetail,
  Paginated,
} from '../types'

// ---------- 配置检查 ----------
export async function getConfigCheckRules(): Promise<Paginated<ConfigCheckRule>> {
  const { data } = await client.get('/config/config-check/rules')
  return toPage<ConfigCheckRule>(data)
}

export async function createConfigCheckRule(payload: Record<string, unknown>): Promise<ConfigCheckRule> {
  const { data } = await client.post('/config/config-check/rules', payload)
  return data
}

export async function updateConfigCheckRule(
  id: number,
  payload: Record<string, unknown>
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
