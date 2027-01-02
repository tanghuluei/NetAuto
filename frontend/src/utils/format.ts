/**
 * 前端通用格式化工具：时间、JSON 与文件大小展示。
 * 纯函数无副作用，供各页面与组件复用，避免相同格式逻辑分散在多处。
 */

/** 统一时间展示，空值或非法时间显示为 '-'。
 *
 * 接口时间统一为带时区的 ISO 8601（UTC 或配置时区偏移）；为兼容历史无时区数据，
 * 若字符串缺少时区后缀则按 UTC 补全（与后端数据库 / to_local 的 UTC 解释保持一致），
 * 避免浏览器把无时区时间误当本地时间解析造成显示偏移。
 */
export function formatTime(value?: string | null): string {
  if (!value) return '-'
  let normalized = String(value).trim()
  // 兼容 "YYYY-MM-DD HH:mm:ss" 形式并统一为 ISO 的 T 分隔
  normalized = normalized.replace(/^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})/, '$1T$2')
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(normalized)) {
    normalized += 'Z'
  } else {
    // 兼容 +0800 紧凑偏移写法，Date 规范要求 +08:00
    normalized = normalized.replace(/([+-]\d{2})(\d{2})$/, '$1:$2')
  }
  const date = new Date(normalized)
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
