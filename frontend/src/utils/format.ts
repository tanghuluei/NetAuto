/**
 * 前端通用格式化工具：时间、JSON 与文件大小展示。
 * 纯函数无副作用，供各页面与组件复用，避免相同格式逻辑分散在多处。
 */

/** 统一时间展示，空值或非法时间显示为 '-' */
export function formatTime(value?: string | null): string {
  if (!value) return '-'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '-' : date.toLocaleString()
}

/** 将对象 / 数组格式化为 JSON 文本，已是字符串时原样展示 */
export function formatJson(value: unknown): string {
  if (value === null || value === undefined || value === '') return '-'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

/** 将字节数格式化为 B / KB / MB / GB / TB 文本，空值或非法值显示为 0 B */
export function formatBytes(value?: number | null): string {
  const size = Number(value ?? 0)
  if (!Number.isFinite(size) || size <= 0) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let current = size
  let index = 0
  while (current >= 1024 && index < units.length - 1) {
    current /= 1024
    index += 1
  }
  return `${current.toFixed(index === 0 ? 0 : 1)} ${units[index]}`
}
