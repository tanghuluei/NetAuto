import { client, toPage, downloadBlob } from './http'
import type {
  NotificationChannel,
  NotificationLog,
  Paginated,
  ReportRecord,
} from '../types'

// ---------- 外部通知 ----------
export async function getNotificationChannels(): Promise<{ items: NotificationChannel[] }> {
  const { data } = await client.get('/notifications/channels')
  return data
}

export async function createNotificationChannel(payload: Record<string, unknown>): Promise<NotificationChannel> {
  const { data } = await client.post('/notifications/channels', payload)
  return data
}

export async function updateNotificationChannel(id: number, payload: Record<string, unknown>): Promise<NotificationChannel> {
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
  params?: Record<string, unknown>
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
