import type { Ref } from 'vue'

interface ExpandableTable {
  toggleRowExpansion: (row: any, expanded?: boolean) => void
}

/**
 * 展开型表格同时只允许展开一行：展开新行时自动收起其他已展开的行。
 * 用法：表格加 ref="tableRef" 与 @expand-change="handleExpandChange"。
 */
export function useSingleExpand<T extends Record<string, any>>(
  tableRef: Ref<ExpandableTable | undefined>,
  rowKey = 'id'
) {
  return (row: T, expandedRows: T[]) => {
    if (!Array.isArray(expandedRows) || expandedRows.length <= 1) return
    const currentKey = row?.[rowKey]
    for (const item of expandedRows) {
      if (item?.[rowKey] !== currentKey) {
        tableRef.value?.toggleRowExpansion(item, false)
      }
    }
  }
}
