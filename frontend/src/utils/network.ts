import type { NetworkModule } from '../types'

export type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

/** 三类业务工单的状态展示（后端存储英文状态，前端统一中文与颜色） */
const STATUS_LABELS: Record<string, string> = {
  pending: '待审批',
  approved: '待下发',
  deploying: '下发中',
  deployed: '已生效',
  failed: '下发失败',
  rejected: '已驳回'
}

const STATUS_TYPES: Record<string, TagType> = {
  pending: 'warning',
  approved: 'primary',
  deploying: 'warning',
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

/** 工单申请页跳转路由（仪表盘待办/我的申请使用），按标签页定位到对应模块 */
export function networkModuleRoute(module: NetworkModule): string {
  return `/network/apply?tab=${module}`
}
