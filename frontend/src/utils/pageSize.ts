export const PAGE_SIZE_STORAGE_PREFIX = 'netauto.page_size.'

// 分页预设：主列表 30/100/200、弹窗 10/20/50/100、抽屉 50/100/200/500、日志 30/100/200/500
export const PAGE_SIZE_OPTIONS = [30, 100, 200]
export const DIALOG_PAGE_SIZE_OPTIONS = [10, 20, 50, 100]
export const DRAWER_PAGE_SIZE_OPTIONS = [50, 100, 200, 500]
export const LOG_PAGE_SIZE_OPTIONS = [30, 100, 200, 500]

export type PageSizePreset = 'list' | 'dialog' | 'drawer' | 'log'

/** 预设名称到选项列表的统一映射，供分页组件复用，避免组件与页面各维护一份 */
export const PAGE_SIZE_OPTIONS_BY_PRESET: Record<PageSizePreset, number[]> = {
  list: PAGE_SIZE_OPTIONS,
  dialog: DIALOG_PAGE_SIZE_OPTIONS,
  drawer: DRAWER_PAGE_SIZE_OPTIONS,
  log: LOG_PAGE_SIZE_OPTIONS
}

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
      return options && !options.includes(value) ? fallback : value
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
