import type { NetworkModule } from '../types'

export type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

/** 三类网络工单的状态展示（后端存储英文状态，前端统一中文与颜色） */
const STATUS_LABELS: Record<string, string> = {
  pending: '待审批',
  approved: '待下发',
  deployed: '已生效',
  failed: '下发失败',
  rejected: '已驳回'
}

const STATUS_TYPES: Record<string, TagType> = {
  pending: 'warning',
  approved: 'primary',
  deployed: 'success',
  failed: 'danger',
  rejected: 'info'
}

export function networkStatusLabel(status: string): string {
  return STATUS_LABELS[status] || status || '-'
}

export function networkStatusType(status: string): TagType {
  return STATUS_TYPES[status] || 'info'
}

/** 工单详情页跳转路由（仪表盘待办/我的申请使用） */
export function networkModuleRoute(module: NetworkModule): string {
  if (module === 'mac_whitelist') return '/network/mac-whitelist'
  if (module === 'ip_binding') return '/network/ip-binding'
  return '/network/international'
}
