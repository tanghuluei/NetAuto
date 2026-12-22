import type { NetworkModule, NetworkRequest } from '../types'

export type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

/** MAC 输入框完整格式提示（与后端 mac_utils 支持的全部格式保持一致） */
export const MAC_FORMAT_PLACEHOLDER =
  '支持格式：AA:BB:CC:DD:EE:FF、AA-BB-CC-DD-EE-FF、AA.BB.CC.DD.EE.FF、AABB-CCDD-EEFF、AABB:CCDD:EEFF、AABB.CCDD.EEFF、AABBCCDDEEFF'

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

/** 列表状态展示：独立撤销状态优先显示「已撤销 / 撤销中」 */
export function networkRowStatusLabel(
  row: Pick<NetworkRequest, 'status' | 'undo_status'>
): string {
  if (row.undo_status === 'undone') return '已撤销'
  if (row.undo_status === 'undoing') return '撤销中'
  return networkStatusLabel(row.status)
}

/** 列表状态标签颜色：撤销中为警告色，已撤销为灰色 */
export function networkRowStatusType(
  row: Pick<NetworkRequest, 'status' | 'undo_status'>
): TagType {
  if (row.undo_status === 'undone') return 'info'
  if (row.undo_status === 'undoing') return 'warning'
  return networkStatusType(row.status)
}

/** 工单申请页跳转路由（仪表盘待办/我的申请使用），按标签页定位到对应模块 */
export function networkModuleRoute(module: NetworkModule): string {
  return `/network/apply?tab=${module}`
}
