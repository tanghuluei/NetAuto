/**
 * 列表页统一分页逻辑（页码 / 每页条数持久化 / 搜索重置 / 翻页与改页大小触发加载）。
 * 每页条数选项与默认值统一由 utils/pageSize.ts 维护（50/100/200/500，默认 50）。
 */
import { ref } from 'vue'
import { readPageSize, savePageSize } from '../utils/pageSize'

export interface UseListPaginationOptions {
  /** localStorage 中保存分页大小的 key */
  storageKey: string
  /** 列表加载函数；翻页、修改每页条数或清空筛选回到第一页后调用 */
  load: () => void | Promise<void>
}

/**
 * 每页条数状态（读取 / 持久化 localStorage）。
 * 供 useListPagination 内部复用，也供多页签共享同一 pageSize 的页面单独使用。
 */
export function usePaginationSize(storageKey: string) {
  const pageSize = ref(readPageSize(storageKey))

  /** 更新每页条数并写回 localStorage */
  function setPageSize(value: number) {
    pageSize.value = value
    savePageSize(storageKey, value)
  }

  return { pageSize, setPageSize }
}

export function useListPagination(options: UseListPaginationOptions) {
  const page = ref(1)
  const { pageSize, setPageSize } = usePaginationSize(options.storageKey)

  /** 回到第一页并加载列表：用于筛选查询与重置筛选 */
  function reloadFirstPage() {
    page.value = 1
    void options.load()
  }

  /** 页码变化：更新页码并加载当前页 */
  function handlePageChange(value: number) {
    page.value = value
    void options.load()
  }

  /** 每页条数变化：持久化选择，回到第一页并重新加载 */
  function handleSizeChange(value: number) {
    setPageSize(value)
    page.value = 1
    void options.load()
  }

  return { page, pageSize, reloadFirstPage, handlePageChange, handleSizeChange }
}
