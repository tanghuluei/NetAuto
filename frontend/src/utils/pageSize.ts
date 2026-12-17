export const PAGE_SIZE_STORAGE_PREFIX = 'netauto.page_size.'

const PREFIX = PAGE_SIZE_STORAGE_PREFIX

/** 读取用户上次选择的分页大小，读不到时回退默认值 */
export function readPageSize(key: string, fallback: number): number {
  try {
    const raw = window.localStorage.getItem(PREFIX + key)
    const value = Number(raw)
    return Number.isFinite(value) && value > 0 ? value : fallback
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
