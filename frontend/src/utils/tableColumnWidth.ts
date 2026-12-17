export const TABLE_COLUMN_WIDTH_PREFIX = 'netauto.table_column_widths.'

const PREFIX = TABLE_COLUMN_WIDTH_PREFIX

export type TableColumnWidths = Record<string, number>

function storageKey(tableKey: string): string {
  return PREFIX + tableKey
}

/** 读取表格各列的拖拽宽度（存于浏览器 localStorage），读不到时返回空对象 */
export function readTableColumnWidths(tableKey: string): TableColumnWidths {
  try {
    const raw = window.localStorage.getItem(storageKey(tableKey))
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return {}
    const result: TableColumnWidths = {}
    for (const [key, value] of Object.entries(parsed)) {
      const width = Number(value)
      if (key && Number.isFinite(width) && width > 0) {
        result[key] = Math.round(width)
      }
    }
    return result
  } catch {
    return {}
  }
}

/** 一次性保存整张表的列宽；拖拽列宽时会同步保存相邻补偿列，保证恢复后仍然铺满容器 */
export function saveTableColumnWidths(
  tableKey: string,
  widths: Record<string, number>
): void {
  if (!tableKey) return
  try {
    const next: TableColumnWidths = {}
    for (const [columnKey, rawWidth] of Object.entries(widths)) {
      const width = Math.round(Number(rawWidth))
      if (columnKey && Number.isFinite(width) && width > 0) {
        next[columnKey] = width
      }
    }
    if (!Object.keys(next).length) return
    window.localStorage.setItem(storageKey(tableKey), JSON.stringify(next))
  } catch {
    /* 浏览器禁用本地存储时静默忽略 */
  }
}

/** 保存单列拖拽后的宽度，与分页大小一样仅保存于当前浏览器 */
export function saveTableColumnWidth(tableKey: string, columnKey: string, width: number): void {
  if (!tableKey || !columnKey || !Number.isFinite(width) || width <= 0) return
  try {
    const widths = readTableColumnWidths(tableKey)
    const next = Math.round(width)
    if (widths[columnKey] === next) return
    widths[columnKey] = next
    window.localStorage.setItem(storageKey(tableKey), JSON.stringify(widths))
  } catch {
    /* 浏览器禁用本地存储时静默忽略 */
  }
}
