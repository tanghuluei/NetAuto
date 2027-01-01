export const PAGE_SIZE_STORAGE_PREFIX = 'netauto.page_size.'

// 全站统一分页选项与默认值：主列表、标签页、弹窗、抽屉、日志均使用同一套选项
export const PAGE_SIZE_OPTIONS = [50, 100, 200, 500]
export const DEFAULT_PAGE_SIZE = 50

const PREFIX = PAGE_SIZE_STORAGE_PREFIX

/** 读取用户上次选择的分页大小；读不到或不在统一可选范围时回退默认值 50 */
export function readPageSize(key: string): number {
  try {
    const raw = window.localStorage.getItem(PREFIX + key)
    const value = Number(raw)
    if (Number.isFinite(value) && value > 0 && PAGE_SIZE_OPTIONS.includes(value)) return value
  } catch {
    /* 浏览器禁用存储时回退默认值 */
  }
  return DEFAULT_PAGE_SIZE
}

/** 记录用户选择的分页大小，浏览器禁用存储时静默忽略 */
export function savePageSize(key: string, value: number): void {
  try {
    window.localStorage.setItem(PREFIX + key, String(value))
  } catch {
    /* ignore */
  }
}
