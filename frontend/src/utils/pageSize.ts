import { ref, type Ref } from 'vue'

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

/**
 * 统一分页状态：读取持久化的每页条数，并在 el-pagination @size-change 时保存。
 * 需配合 :page-sizes 使用对应 options。
 */
export function usePersistedPageSize(
  key: string,
  fallback: number,
  options: readonly number[] = PAGE_SIZE_OPTIONS
): { pageSize: Ref<number>; onSizeChange: (value: number) => void } {
  const pageSize = ref(readPageSize(key, fallback, options))
  function onSizeChange(value: number) {
    pageSize.value = value
    savePageSize(key, value)
  }
  return { pageSize, onSizeChange }
}
