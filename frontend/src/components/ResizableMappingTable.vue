<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { readTableColumnWidths, saveTableColumnWidths } from '../utils/tableColumnWidth'

export type MappingCell = { header: string; cn: string; empty?: boolean }

const PAIRS = 5
const COLUMN_COUNT = PAIRS * 2
const MIN_COLUMN_WIDTH = 60
const DEFAULT_FIELD_WIDTH = 138
const DEFAULT_CN_WIDTH = 100

const props = defineProps<{
  items: MappingCell[]
  loading?: boolean
  emptyText?: string
  tableKey?: string
}>()

const emit = defineEmits<{
  (event: 'update-cn', item: MappingCell, value: string): void
}>()

const frameRef = ref<HTMLElement | null>(null)
const scrollRef = ref<HTMLElement | null>(null)
const widths = ref<number[]>(defaultWidths())
let initialized = false
let lastAvailable = 0
let resizeObserver: ResizeObserver | null = null

function defaultWidths(): number[] {
  const result: number[] = []
  for (let index = 0; index < PAIRS; index += 1) {
    result.push(DEFAULT_FIELD_WIDTH, DEFAULT_CN_WIDTH)
  }
  return result
}

function columnKey(index: number): string {
  const pairIndex = Math.floor(index / 2) + 1
  return index % 2 === 0 ? `field_${pairIndex}` : `cn_${pairIndex}`
}

const paddedRows = computed(() => {
  const rows: MappingCell[][] = []
  for (let index = 0; index < props.items.length; index += PAIRS) {
    const cells: MappingCell[] = []
    for (let slot = 0; slot < PAIRS; slot += 1) {
      cells.push(props.items[index + slot] || { header: '', cn: '', empty: true })
    }
    rows.push(cells)
  }
  return rows
})

const totalWidth = computed(() => widths.value.reduce((sum, width) => sum + width, 0))

/** 将列宽按比例铺满容器，同时保证每列不小于最小宽度 */
function fitWidths(source: number[], available: number): number[] {
  const target = Math.max(available, COLUMN_COUNT * MIN_COLUMN_WIDTH)
  const baseSum = source.reduce((sum, width) => sum + width, 0) || 1
  const scale = target / baseSum
  const next = source.map((width) => Math.max(MIN_COLUMN_WIDTH, Math.round(width * scale)))
  const sum = next.reduce((total, width) => total + width, 0)
  if (sum !== target) {
    const widestIndex = next.indexOf(Math.max(...next))
    next[widestIndex] = Math.max(MIN_COLUMN_WIDTH, next[widestIndex] + (target - sum))
  }
  return next
}

function updateLayout() {
  const available = scrollRef.value?.clientWidth || 0
  if (available <= 0) return
  if (!initialized) {
    const saved = props.tableKey ? readTableColumnWidths(props.tableKey) : {}
    const base = defaultWidths()
    const hasSaved = base.some((_, index) => (saved[columnKey(index)] || 0) > 0)
    const source = base.map((fallback, index) => {
      const savedWidth = saved[columnKey(index)] || 0
      return savedWidth > 0 ? savedWidth : fallback
    })
    widths.value = hasSaved ? fitWidths(source, available) : fitWidths(base, available)
    initialized = true
  } else if (available !== lastAvailable) {
    widths.value = fitWidths(widths.value, available)
  }
  lastAvailable = available
}

function handleLeft(index: number): number {
  let left = 0
  for (let i = 0; i <= index; i += 1) left += widths.value[i] || 0
  return left - 4
}

let resizeState:
  | {
      index: number
      startX: number
      startWidths: number[]
      pairSum: number
    }
  | null = null

function cleanupResize() {
  window.removeEventListener('mousemove', onResizeMove)
  window.removeEventListener('mouseup', onResizeEnd)
  document.body.style.userSelect = ''
  document.body.style.cursor = ''
}

function startResize(event: MouseEvent, index: number) {
  if (event.button !== 0) return
  resizeState = {
    index,
    startX: event.clientX,
    startWidths: widths.value.slice(),
    pairSum: (widths.value[index] || 0) + (widths.value[index + 1] || 0)
  }
  document.body.style.userSelect = 'none'
  document.body.style.cursor = 'col-resize'
  window.addEventListener('mousemove', onResizeMove)
  window.addEventListener('mouseup', onResizeEnd)
}

function onResizeMove(event: MouseEvent) {
  if (!resizeState) return
  const { index, startX, startWidths, pairSum } = resizeState
  const delta = event.clientX - startX
  const minWidth = MIN_COLUMN_WIDTH
  const leftWidth = Math.min(
    Math.max(minWidth, Math.round(startWidths[index] + delta)),
    Math.max(minWidth, pairSum - minWidth)
  )
  const next = startWidths.slice()
  next[index] = leftWidth
  next[index + 1] = pairSum - leftWidth
  widths.value = next
}

function onResizeEnd() {
  cleanupResize()
  resizeState = null
  if (!props.tableKey) return
  const saved: Record<string, number> = {}
  widths.value.forEach((width, index) => {
    saved[columnKey(index)] = width
  })
  saveTableColumnWidths(props.tableKey, saved)
}

function onInput(item: MappingCell, value: string) {
  emit('update-cn', item, value)
}

watch(
  () => props.tableKey,
  () => {
    initialized = false
    nextTick(updateLayout)
  }
)

onMounted(() => {
  nextTick(updateLayout)
  if (typeof ResizeObserver !== 'undefined') {
    resizeObserver = new ResizeObserver(() => {
      const available = scrollRef.value?.clientWidth || 0
      if (available > 0 && available !== lastAvailable) updateLayout()
    })
    if (frameRef.value) resizeObserver.observe(frameRef.value)
  }
})

onBeforeUnmount(() => {
  cleanupResize()
  resizeObserver?.disconnect()
  resizeObserver = null
})
</script>

<template>
  <div ref="frameRef" v-loading="loading" class="mapping-grid-frame">
    <div ref="scrollRef" class="mapping-grid-scroll">
      <div class="mapping-grid-canvas" :style="{ width: `${totalWidth}px` }">
        <table class="mapping-grid-table">
          <colgroup>
            <col
              v-for="(width, index) in widths"
              :key="index"
              :style="{ width: `${width}px` }"
            />
          </colgroup>
          <tbody>
            <tr v-for="(row, rowIndex) in paddedRows" :key="rowIndex">
              <template v-for="slot in PAIRS" :key="slot">
                <td class="mapping-grid-cell mapping-grid-cell--field">
                  <span
                    v-if="!row[slot - 1].empty"
                    class="mapping-field-name"
                    :title="row[slot - 1].header"
                  >
                    {{ row[slot - 1].header }}
                  </span>
                </td>
                <td class="mapping-grid-cell mapping-grid-cell--input">
                  <el-input
                    v-if="!row[slot - 1].empty"
                    :model-value="row[slot - 1].cn"
                    :placeholder="`请输入 ${row[slot - 1].header} 对应的中文名称`"
                    maxlength="64"
                    clearable
                    @update:model-value="onInput(row[slot - 1], $event)"
                  />
                </td>
              </template>
            </tr>
          </tbody>
        </table>
        <div v-if="!paddedRows.length && !loading" class="mapping-grid-empty">
          {{ emptyText || '暂无数据' }}
        </div>
        <div v-if="paddedRows.length" class="mapping-grid-resizers">
          <span
            v-for="index in widths.length - 1"
            :key="index"
            class="mapping-grid-resizer"
            :style="{ left: `${handleLeft(index - 1)}px` }"
            @mousedown.prevent="startResize($event, index - 1)"
          />
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 固定外框 + 可拖拽列宽的无表头映射表格，视觉与 Element 表格保持一致 */
.mapping-grid-frame {
  position: relative;
  width: 100%;
  height: 100%;
  overflow: hidden;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  background: var(--el-bg-color);
}

.mapping-grid-scroll {
  width: 100%;
  height: 100%;
  overflow: auto;
}

.mapping-grid-canvas {
  position: relative;
  min-height: 100%;
}

.mapping-grid-table {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  table-layout: fixed;
}

.mapping-grid-cell {
  height: 44px;
  padding: 5px 8px;
  border-right: 1px solid var(--el-border-color-lighter);
  border-bottom: 1px solid var(--el-border-color-lighter);
  vertical-align: middle;
  background: var(--el-bg-color);
}

tr:nth-child(even) .mapping-grid-cell {
  background: var(--el-fill-color-lighter);
}

tr:hover .mapping-grid-cell {
  background: var(--el-fill-color-light);
}

.mapping-grid-cell:last-child {
  border-right: none;
}

tbody tr:last-child .mapping-grid-cell {
  border-bottom: none;
}

.mapping-grid-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--el-text-color-secondary);
  font-size: 14px;
}

/* 英文 TextFSM 表头字段右对齐，贴近右侧中文名称输入框 */
.mapping-field-name {
  display: block;
  overflow: hidden;
  font-family: Consolas, Monaco, 'Courier New', monospace;
  font-size: 13px;
  line-height: 32px;
  color: var(--el-text-color-regular);
  text-align: right;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mapping-grid-cell--input :deep(.el-input) {
  width: 100%;
}

.mapping-grid-resizers {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

/* 列边界拖拽热区：覆盖表格整高，不依赖表头 */
.mapping-grid-resizer {
  position: absolute;
  top: 0;
  bottom: 0;
  z-index: 2;
  width: 8px;
  cursor: col-resize;
  pointer-events: auto;
}

.mapping-grid-resizer:hover {
  background: rgba(64, 158, 255, 0.12);
}
</style>
