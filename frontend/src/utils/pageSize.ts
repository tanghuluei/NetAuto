export const PAGE_SIZE_STORAGE_PREFIX = 'netauto.page_size.'

// 主列表统一分页选项与默认值；弹窗内明细表沿用 DIALOG_PAGE_SIZE_OPTIONS，日志表使用 LOG_PAGE_SIZE_OPTIONS
export const PAGE_SIZE_OPTIONS = [30, 100, 200]
export const DIALOG_PAGE_SIZE_OPTIONS = [10, 20, 50, 100]
export const LOG_PAGE_SIZE_OPTIONS = [30, 100, 200, 500]

const PREFIX = PAGE_SIZE_STORAGE_PREFIX

/** 读取用户上次选择的分页大小，读不到或不在可选范围时回退默认值 */
export function readPageSize(
  key: string,
  fallback: number,
  options?: readonly number[]
): number {
  try {
    const raw = window.localStorage.getItem(PREFIX + key)
    const value = Number(raw)
    if (Number.isFinite(value) && value > 0) {
      if (!options || options.includes(value)) return value
      return fallback
    }
    return fallback
  } catch {
    return fallback
  }
}

/** 记录用户选择的分页大小，浏览器禁用存储时静默忽略 */
export function savePageSize(key: string, value: number): void {
  try {
    window.localStorage.setItem(PREFIX + key, String(value))
  } catch {
    /* ignore */
  }
}
