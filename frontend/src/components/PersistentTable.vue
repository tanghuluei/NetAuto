<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElTable as ElementTable } from 'element-plus'
import { readTableColumnWidths, saveTableColumnWidths } from '../utils/tableColumnWidth'

// 全局替换 el-table：拖拽表头调整列宽后按「路由 + 表格列结构」保存到 localStorage，重新进入页面时恢复。
// 所有列宽按精确像素恢复，并让整张表始终铺满容器：左右外边框固定，只有列与列之间的分隔线可拖动。
// Element Plus 仅在 border=true 时启用表头列宽拖拽，因此全局统一开启 border，
// 使系统日志及其他页面（含弹窗、展开子表）的所有 el-table 都具备相同的拖拽列宽能力；
// 全站统一为带边框、无斑马纹的表格风格，各表原有的高度 / 列定义保持不变。
defineOptions({ name: 'ElTable', inheritAttrs: false })

type TableColumnLike = {
  id?: string
  type?: string
  property?: string
  label?: string
  width?: string | number
  minWidth?: string | number
  realWidth?: number | null
}

type ColumnMeta = {
  column: TableColumnLike
  baseWidth: number
  wasFlex: boolean
  width: number
}

const MIN_COLUMN_WIDTH = 40

// 同一路由下可能同时挂载多张列结构相同的表格（例如同页分组或弹窗表格）：
// 按路由为每个实例分配稳定序号，第一个实例沿用旧缓存键兼容既有本地数据，
// 后续实例追加 #2 / #3 区分，避免共享列宽缓存互相覆盖。
const routeInstanceOrdinals = new Map<string, Set<number>>()

function allocateInstanceOrdinal(scope: string): number {
  let used = routeInstanceOrdinals.get(scope)
  if (!used) {
    used = new Set<number>()
    routeInstanceOrdinals.set(scope, used)
  }
  let ordinal = 1
  while (used.has(ordinal)) ordinal += 1
  used.add(ordinal)
  return ordinal
}

function releaseInstanceOrdinal(scope: string, ordinal: number): void {
  const used = routeInstanceOrdinals.get(scope)
  if (!used) return
  used.delete(ordinal)
  if (!used.size) routeInstanceOrdinals.delete(scope)
}

const route = useRoute()
const routeScope = route.name ? String(route.name) : route.path
const instanceOrdinal = allocateInstanceOrdinal(routeScope)
// el-table 的组件类型为泛型函数组件，这里使用 any 保存内部实例以读取列配置
const tableRef = ref<any>(null)
// 记录列首次渲染时的原始宽度与是否为自适应列，避免恢复后重复计算基准值
const columnOriginals = new WeakMap<TableColumnLike, { baseWidth: number; wasFlex: boolean }>()
let lastAvailableWidth = 0
let pendingRestore = false
let resizeObserver: ResizeObserver | null = null
let restoreFrame: number | null = null

/** 读取 el-table 内部当前渲染的扁平列配置 */
function getColumns(): TableColumnLike[] {
  const table = tableRef.value as any
  return table?.store?.states?.columns?.value || []
}

/** 表格根节点：Element Plus 通过 expose 暴露了 layout / store / $el，优先用公开的 $el */
function getTableEl(): HTMLElement | null {
  const table = tableRef.value as any
  return table?.$el || table?.vnode?.el || null
}

/** 表格容器当前可用宽度，隐藏的标签页 / 弹窗返回 0，等容器可见后由 ResizeObserver 触发恢复 */
function getAvailableWidth(): number {
  const el = getTableEl()
  const width = Number(el?.clientWidth || 0)
  return Number.isFinite(width) && width > 0 ? width : 0
}

/** 列的唯一标识：优先字段名，其次表头文案；不依赖每次挂载都会变化的内部 id */
function baseColumnKey(column: TableColumnLike): string {
  const type = column.type || 'default'
  const prop = column.property || ''
  const label = typeof column.label === 'string' ? column.label : ''
  return `${type}:${prop || label || 'column'}`
}

/** 同名列追加序号区分 */
function buildColumnKeys(columns: TableColumnLike[]): string[] {
  const seen = new Map<string, number>()
  return columns.map((column) => {
    const base = baseColumnKey(column)
    const times = seen.get(base) || 0
    seen.set(base, times + 1)
    return times > 0 ? `${base}#${times}` : base
  })
}

/** 表格标识：路由 + 非选择 / 展开列的结构，兼容权限列显隐 */
function resolveTableMeta(columns: TableColumnLike[]): { key: string; keys: string[] } | null {
  if (!columns.length) return null
  const keys = buildColumnKeys(columns)
  const structure = keys
    .filter((_, index) => {
      const type = columns[index]?.type
      return type !== 'selection' && type !== 'expand'
    })
    .join('|')
  if (!structure) return null
  // 第一个实例保持旧键 route::columns 以兼容既有本地保存数据；同页后续实例追加实例序号
  const instanceSuffix = instanceOrdinal > 1 ? `#${instanceOrdinal}` : ''
  return { key: `${routeScope}${instanceSuffix}::${structure}`, keys }
}

function getColumnOriginal(column: TableColumnLike): { baseWidth: number; wasFlex: boolean } {
  const cached = columnOriginals.get(column)
  if (cached) return cached
  const numericWidth = Number(column.width)
  const hasFixedWidth = typeof column.width === 'number' && Number.isFinite(numericWidth) && numericWidth > 0
  const minWidth = Number(column.minWidth) || 80
  const baseWidth = Math.max(MIN_COLUMN_WIDTH, Math.round(hasFixedWidth ? numericWidth : minWidth))
  const original = { baseWidth, wasFlex: !hasFixedWidth }
  columnOriginals.set(column, original)
  return original
}

function sumWidths(entries: ColumnMeta[]): number {
  return entries.reduce((total, item) => total + item.width, 0)
}

/** 将列宽归一化到容器宽度，确保左右外边框对齐且表格始终铺满 */
function normalizeEntries(entries: ColumnMeta[], available: number, hasSaved: boolean): void {
  if (!entries.length || available <= 0) return
  let total = sumWidths(entries)
  if (total < available) {
    const extra = available - total
    if (!hasSaved) {
      const flexEntries = entries.filter((item) => item.wasFlex)
      if (flexEntries.length) {
        const weight = flexEntries.reduce((sum, item) => sum + item.baseWidth, 0) || flexEntries.length
        let assigned = 0
        flexEntries.forEach((entry, index) => {
          const part =
            index === flexEntries.length - 1
              ? extra - assigned
              : Math.floor((extra * entry.baseWidth) / weight)
          entry.width += part
          assigned += part
        })
      } else {
        entries[entries.length - 1].width += extra
      }
    } else {
      // 已保存布局按精确宽度恢复，窗口变宽时只让最后一列自适应列吸收差额
      const fillEntry =
        [...entries].reverse().find((item) => item.wasFlex) || entries[entries.length - 1]
      fillEntry.width += extra
    }
    total = sumWidths(entries)
  } else if (total > available) {
    // 宽度超出容器时不再把列一味压缩到 40px（会导致日期 / 操作列竖排折行）：
    // 先按比例回收“已保存列宽相对模板声明基准宽度”的额外部分，使总宽度回到可用宽度；
    // 若模板声明的基准宽度之和本身仍超出容器，则保留各列基准宽度，由 el-table 自身横向滚动展示。
    const excess = total - available
    const extraEntries = entries
      .map((entry) => ({ entry, extra: entry.width - entry.baseWidth }))
      .filter((item) => item.extra > 0)
    const totalExtra = extraEntries.reduce((sum, item) => sum + item.extra, 0)
    if (totalExtra > 0) {
      const take = Math.min(excess, totalExtra)
      if (take >= totalExtra) {
        extraEntries.forEach((item) => {
          item.entry.width = item.entry.baseWidth
        })
      } else {
        let assigned = 0
        extraEntries.forEach((item, index) => {
          const isLast = index === extraEntries.length - 1
          const cut = isLast ? take - assigned : Math.floor((take * item.extra) / totalExtra)
          item.entry.width -= Math.min(item.extra, cut)
          assigned += cut
        })
      }
      total = sumWidths(entries)
    }
    // 仍超出可用宽度：保持模板基准宽度不压缩，由 Element Plus 表格横向滚动承载
  }
  // 兜底：整数取整后仍可能差 1~2px，仅在总宽度小于容器时补给最后一个可拉伸列
  if (total < available) {
    const fillEntry =
      [...entries].reverse().find((item) => item.wasFlex) || entries[entries.length - 1]
    fillEntry.width = Math.max(MIN_COLUMN_WIDTH, fillEntry.width + (available - total))
  }
  // 防止出现低于最小宽度的异常值
  entries.forEach((entry) => {
    entry.width = Math.max(MIN_COLUMN_WIDTH, Math.round(entry.width))
  })
}

function applyWidths(columns: TableColumnLike[], widths: number[]): void {
  columns.forEach((column, index) => {
    const width = Math.max(MIN_COLUMN_WIDTH, Math.round(widths[index] || 0))
    column.width = width
    column.realWidth = width
  })
  const table = tableRef.value as any
  table?.layout?.updateColumnsWidth?.()
  table?.doLayout?.()
}

/** 恢复已保存的列宽，未拖拽过的列按原始宽度 / 最小宽度铺满容器 */
async function restoreWidths(): Promise<void> {
  await nextTick()
  const table = tableRef.value as any
  if (!table) return
  const columns = getColumns()
  const meta = resolveTableMeta(columns)
  if (!meta) return
  const available = getAvailableWidth()
  if (available <= 0) {
    // 标签页 / 弹窗尚未显示时容器宽度为 0，等待 ResizeObserver 再次触发
    pendingRestore = true
    return
  }
  const saved = readTableColumnWidths(meta.key)
  const hasSaved = meta.keys.some((key) => saved[key] > 0)
  const entries: ColumnMeta[] = columns.map((column, index) => {
    const original = getColumnOriginal(column)
    const savedWidth = saved[meta.keys[index]]
    const width = savedWidth > 0 ? savedWidth : original.baseWidth
    return {
      column,
      baseWidth: original.baseWidth,
      wasFlex: original.wasFlex,
      width
    }
  })
  normalizeEntries(entries, available, hasSaved)
  applyWidths(columns, entries.map((entry) => entry.width))
  lastAvailableWidth = available
  pendingRestore = false
}

function handleHeaderDragend(newWidth: number, oldWidth: number, column: TableColumnLike): void {
  const table = tableRef.value as any
  const columns = getColumns()
  const meta = resolveTableMeta(columns)
  if (!meta || !columns.length) return
  let index = columns.findIndex(
    (item) => item === column || (!!column.id && item.id === column.id),
  )
  if (index < 0) {
    const base = baseColumnKey(column)
    index = meta.keys.findIndex((key) => key === base || key.startsWith(base + '#'))
  }
  if (index < 0) return

  const available = getAvailableWidth()
  const currentWidths = columns.map((item) => {
    const numeric = Number(item.width)
    return Number.isFinite(numeric) && numeric > 0 ? Math.round(numeric) : getColumnOriginal(item).baseWidth
  })
  const previous = Math.max(MIN_COLUMN_WIDTH, Number(oldWidth) || currentWidths[index] || 0)
  const targetWidth = Math.max(MIN_COLUMN_WIDTH, Math.round(Number(newWidth) || previous))
  const beforeTotal = currentWidths.reduce((total, width) => total + width, 0)
  // 拖拽前表格总宽度保持容器宽度；保留该总宽度以便左右外边框不动
  const desiredTotal =
    available > 0
      ? Math.max(available, columns.length * MIN_COLUMN_WIDTH)
      : Math.max(beforeTotal, columns.length * MIN_COLUMN_WIDTH)
  const widths = currentWidths.slice()
  widths[index] = targetWidth

  let delta = targetWidth - previous
  if (delta > 0) {
    // 向右拖宽：优先压缩右侧列，不够时再压缩左侧列，最后才限制当前列最大宽度
    let need = delta
    const order: number[] = []
    for (let i = index + 1; i < widths.length; i += 1) order.push(i)
    for (let i = index - 1; i >= 0; i -= 1) order.push(i)
    for (const otherIndex of order) {
      if (need <= 0) break
      const reducible = widths[otherIndex] - MIN_COLUMN_WIDTH
      if (reducible <= 0) continue
      const take = Math.min(reducible, need)
      widths[otherIndex] -= take
      need -= take
    }
    if (need > 0) {
      widths[index] = Math.max(MIN_COLUMN_WIDTH, widths[index] - need)
      delta = targetWidth - widths[index]
      need = 0
    }
  } else if (delta < 0) {
    // 向左拖窄：差额补给相邻列，保持总宽度不变
    const recipient = index + 1 < widths.length ? index + 1 : index - 1
    if (recipient >= 0) {
      widths[recipient] += -delta
    }
  }

  const total = widths.reduce((sum, width) => sum + width, 0)
  if (total !== desiredTotal && desiredTotal >= widths.length * MIN_COLUMN_WIDTH) {
    const recipient = index + 1 < widths.length ? index + 1 : index - 1
    if (recipient >= 0 && widths[recipient] + (desiredTotal - total) >= MIN_COLUMN_WIDTH) {
      widths[recipient] += desiredTotal - total
    }
  }

  // 兜底确保所有列宽度合法
  const normalized = widths.map((width) => Math.max(MIN_COLUMN_WIDTH, Math.round(width)))
  const sum = normalized.reduce((total, width) => total + width, 0)
  if (sum !== desiredTotal && normalized.length) {
    normalized[normalized.length - 1] = Math.max(
      MIN_COLUMN_WIDTH,
      normalized[normalized.length - 1] + (desiredTotal - sum)
    )
  }
  applyWidths(columns, normalized)
  const savedMap: Record<string, number> = {}
  meta.keys.forEach((key, columnIndex) => {
    if (normalized[columnIndex] > 0) savedMap[key] = normalized[columnIndex]
  })
  saveTableColumnWidths(meta.key, savedMap)
}

function scheduleRestore(): void {
  if (restoreFrame !== null) return
  restoreFrame = window.requestAnimationFrame(() => {
    restoreFrame = null
    const available = getAvailableWidth()
    if (available > 0 && (available !== lastAvailableWidth || pendingRestore)) {
      void restoreWidths()
    }
  })
}

// 列结构变化（如权限控制列出现 / 动态列切换）后再次恢复
const columnIdentity = computed(() => resolveTableMeta(getColumns())?.key || '')
watch(
  columnIdentity,
  (key) => {
    if (key) void restoreWidths()
  },
  { flush: 'post' },
)

// 只用一个 post watcher 观察根节点：挂载、卸载与根节点替换时自动重建 ResizeObserver，
// 避免与 onMounted 重复创建 observer
watch(
  () => getTableEl(),
  (el) => {
    resizeObserver?.disconnect()
    resizeObserver = null
    if (typeof ResizeObserver === 'undefined' || !el) return
    resizeObserver = new ResizeObserver(() => scheduleRestore())
    resizeObserver.observe(el)
  },
  { immediate: true, flush: 'post' }
)

onMounted(() => {
  void restoreWidths()
})

onBeforeUnmount(() => {
  releaseInstanceOrdinal(routeScope, instanceOrdinal)
  resizeObserver?.disconnect()
  resizeObserver = null
  if (restoreFrame !== null) {
    window.cancelAnimationFrame(restoreFrame)
    restoreFrame = null
  }
})

// 转发 el-table 暴露的全部方法与属性，兼容页面通过 ref 调用 clearSelection / doLayout 等
const exposed = new Proxy({} as Record<string, unknown>, {
  get(_target, prop) {
    const table = tableRef.value as any
    const value = table?.[prop]
    return typeof value === 'function' ? value.bind(table) : value
  },
  has(_target, prop) {
    return !!tableRef.value && prop in (tableRef.value as any)
  },
})
defineExpose(exposed)
</script>

<template>
  <ElementTable
    ref="tableRef"
    v-bind="$attrs"
    :border="true"
    :allow-drag-last-column="false"
    @header-dragend="handleHeaderDragend"
  >
    <template v-for="(_, slotName) in $slots" :key="slotName" #[slotName]="slotProps">
      <slot :name="slotName" v-bind="slotProps || {}" />
    </template>
  </ElementTable>
</template>
