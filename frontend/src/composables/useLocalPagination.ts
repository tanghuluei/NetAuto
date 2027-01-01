/**
 * 前端本地分页逻辑（数据已一次性加载，按页切片展示）
 *
 * 与 useListPagination 对应（后者用于后端分页列表），统一处理：
 * - 页码 / 每页条数状态与 localStorage 持久化
 * - 当前页数据切片
 * - 总数或每页条数变化后页码越界自动回退到最后一页
 * - 翻页、修改每页条数、筛选重置回第一页
 *
 * 供采集模板 / 详情结果、配置检查结果、设备备份、批量下发目标、传输目标等
 * 弹窗与抽屉内的明细表复用，避免每个页面重复编写 slice 与越界校正。
 */
import { computed, ref, watch } from 'vue'
import { readPageSize, savePageSize } from '../utils/pageSize'

export interface UseLocalPaginationOptions<T> {
  /** localStorage 中保存分页大小的 key */
  storageKey: string
  /** 数据来源（响应式数组 getter），分页结果随数据变化自动更新 */
  source: () => readonly T[] | null | undefined
  /** 读不到已保存值或保存值不在可选范围内时的默认每页条数 */
  defaultPageSize?: number
  /** 可选每页条数范围；不传表示不校验范围 */
  pageSizeOptions?: readonly number[]
}

export function useLocalPagination<T>(options: UseLocalPaginationOptions<T>) {
  const page = ref(1)
  const pageSize = ref(
    readPageSize(options.storageKey, options.defaultPageSize ?? 30, options.pageSizeOptions)
  )

  /** 规范化数据来源，避免空值导致切片异常 */
  const list = computed<readonly T[]>(() => options.source() || [])

  /** 当前筛选条件下的总条数 */
  const total = computed(() => list.value.length)

  /** 当前页数据切片 */
  const items = computed(() => {
    const start = (page.value - 1) * pageSize.value
    return list.value.slice(start, start + pageSize.value)
  })

  // 数据总量减少或每页条数变化时自动收敛页码，避免停留在空白页
  watch([total, pageSize], () => {
    const maxPage = Math.max(1, Math.ceil(total.value / pageSize.value))
    if (page.value > maxPage) page.value = maxPage
    if (page.value < 1) page.value = 1
  })

  /** 回到第一页（本地数据无需重新请求） */
  function reloadFirstPage() {
    page.value = 1
  }

  /** 页码变化：仅更新当前页 */
  function handlePageChange(value: number) {
    page.value = value
  }

  /** 每页条数变化：持久化选择，回到第一页 */
  function handleSizeChange(value: number) {
    pageSize.value = value
    savePageSize(options.storageKey, value)
    page.value = 1
  }

  return { page, pageSize, total, items, reloadFirstPage, handlePageChange, handleSizeChange }
}
