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

/** 业务工单与后台任务涉及的全部中文状态（含系统日志业务日志状态列兜底） */
const ALL_STATUS_LABELS: Record<string, string> = {
  ...STATUS_LABELS,
  undoing: '撤销中',
  undone: '已撤销',
  undo_failed: '撤销失败',
  queued: '排队中',
  running: '执行中',
  success: '成功',
  partial: '部分成功',
  cancelled: '已取消',
  skipped: '已跳过'
}

/** 业务工单列表状态筛选下拉选项（与后端状态码及中文展示保持一致） */
export const NETWORK_REQUEST_STATUS_OPTIONS = [
  { label: '待审批', value: 'pending' },
  { label: '待下发', value: 'approved' },
  { label: '下发中', value: 'deploying' },
  { label: '已生效', value: 'deployed' },
  { label: '已撤销', value: 'undone' },
  { label: '撤销失败', value: 'undo_failed' },
  { label: '下发失败', value: 'failed' },
  { label: '已驳回', value: 'rejected' }
] as const

const STATUS_TYPES: Record<string, TagType> = {
  pending: 'warning',
  approved: 'primary',
  deploying: 'warning',
  deployed: 'success',
  failed: 'danger',
  rejected: 'info'
}

function networkStatusLabel(status: string): string {
  return STATUS_LABELS[status] || status || '-'
}

/** 通用状态中文展示：兼容工单状态、撤销状态与任务 / 业务日志执行结果状态 */
export function formatNetworkStatusText(status?: string): string {
  if (!status) return '-'
  return ALL_STATUS_LABELS[status] || status
}

/**
 * 兼容历史系统日志详情中仍包含英文状态码的文案，例如“状态: approved”。
 * 新日志后端已统一输出中文，此处只对历史数据做展示层兜底。
 */
export function localizeNetworkLogText(text: string): string {
  if (!text) return text
  const codes = Object.keys(ALL_STATUS_LABELS).join('|')
  const pattern = new RegExp(
    `(状态(?:为|\\s*[:：]\\s*|\\s+))(${codes})(?![A-Za-z0-9_])`,
    'g'
  )
  return text.replace(pattern, (_match, prefix: string, code: string) => {
    return `${prefix}${ALL_STATUS_LABELS[code] || code}`
  })
}

function networkStatusType(status: string): TagType {
  return STATUS_TYPES[status] || 'info'
}

/** 列表状态展示：独立撤销状态优先显示「已撤销 / 撤销中」 */
export function networkRowStatusLabel(
  row: Pick<NetworkRequest, 'status' | 'undo_status'>
): string {
  if (row.undo_status === 'undone') return '已撤销'
  if (row.undo_status === 'undoing') return '撤销中'
  if (row.undo_status === 'undo_failed') return '撤销失败'
  return networkStatusLabel(row.status)
}

/** 列表状态标签颜色：撤销中为警告色，已撤销为灰色 */
export function networkRowStatusType(
  row: Pick<NetworkRequest, 'status' | 'undo_status'>
): TagType {
  if (row.undo_status === 'undone') return 'info'
  if (row.undo_status === 'undoing') return 'warning'
  if (row.undo_status === 'undo_failed') return 'danger'
  return networkStatusType(row.status)
}

/** 工单申请页跳转路由（仪表盘待办/我的申请使用），按标签页定位到对应模块 */
export function networkModuleRoute(module: NetworkModule): string {
  return `/network/apply?tab=${module}`
}
