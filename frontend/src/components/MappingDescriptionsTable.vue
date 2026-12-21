<script setup lang="ts">
import { computed } from 'vue'

/** 中英映射单元格：header 为 TextFSM 英文表头，cn 为中文名称，empty 用于补齐末行空位 */
export type MappingCell = { header: string; cn: string; empty?: boolean }

// 每行固定 4 组「英文表头 + 中文输入」，与系统信息分组表格每行 4 组的布局保持一致
const PAIRS = 4

const props = defineProps<{
  items: MappingCell[]
  loading?: boolean
  emptyText?: string
}>()

const emit = defineEmits<{
  (event: 'update-cn', item: MappingCell, value: string): void
}>()

// 把当前页字段按每行 4 组补齐为二维行，末行不足 4 组时用 empty 占位保证列线对齐
const rows = computed<MappingCell[][]>(() => {
  const result: MappingCell[][] = []
  for (let index = 0; index < props.items.length; index += PAIRS) {
    const cells: MappingCell[] = []
    for (let slot = 0; slot < PAIRS; slot += 1) {
      cells.push(props.items[index + slot] || { header: '', cn: '', empty: true })
    }
    result.push(cells)
  }
  return result
})

function onInput(item: MappingCell, value: string) {
  emit('update-cn', item, value)
}
</script>

<template>
  <!-- 复用系统信息表格样式：浅灰标签列 + 白色值列 + 细边框 + 紧凑行高 + 固定列宽 -->
  <div v-loading="loading" class="mapping-info-frame">
    <table v-if="rows.length" class="mapping-info-table">
      <colgroup>
        <!-- 每组由 2 列组成：标签列（英文表头）定宽，值列（中文输入）等宽 -->
        <template v-for="slot in PAIRS" :key="slot">
          <col class="mapping-info-col-label" />
          <col class="mapping-info-col-value" />
        </template>
      </colgroup>
      <tbody>
        <tr v-for="(row, rowIndex) in rows" :key="rowIndex">
          <template v-for="slot in PAIRS" :key="slot">
            <template v-if="!row[slot - 1].empty">
              <td class="mapping-info-cell mapping-info-label">
                <span
                  class="mapping-field-name"
                  :title="row[slot - 1].header"
                >
                  {{ row[slot - 1].header }}
                </span>
              </td>
              <td class="mapping-info-cell mapping-info-value">
                <el-input
                  :model-value="row[slot - 1].cn"
                  :placeholder="`请输入 ${row[slot - 1].header} 对应的中文名称`"
                  maxlength="64"
                  clearable
                  size="small"
                  @update:model-value="onInput(row[slot - 1], $event)"
                />
              </td>
            </template>
            <!-- 末行不足 4 组时仍渲染空单元格，保持边框与列宽完整 -->
            <template v-else>
              <td class="mapping-info-cell mapping-info-label"></td>
              <td class="mapping-info-cell mapping-info-value"></td>
            </template>
          </template>
        </tr>
      </tbody>
    </table>
    <div v-else-if="!loading" class="mapping-info-empty">
      {{ emptyText || '暂无数据' }}
    </div>
  </div>
</template>

<style scoped>
/* 外框紧贴表格，视觉与系统信息卡片内的描述表一致 */
.mapping-info-frame {
  position: relative;
  width: 100%;
  overflow: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  background: var(--el-bg-color);
}

/* 固定列宽：首列标签 150px（与系统信息标签列一致）、其余值列等宽，table-layout: fixed 保证纵向对齐 */
.mapping-info-table {
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
}

.mapping-info-col-label {
  width: 150px;
}

.mapping-info-cell {
  padding: 3px 10px;
  line-height: 20px;
  border: 1px solid var(--el-border-color-lighter);
  vertical-align: middle;
  overflow-wrap: anywhere;
}

.mapping-info-cell:first-child {
  border-left: none;
}

.mapping-info-cell:last-child {
  border-right: none;
}

.mapping-info-table tbody tr:first-child .mapping-info-cell {
  border-top: none;
}

.mapping-info-table tbody tr:last-child .mapping-info-cell {
  border-bottom: none;
}

/* 标签列沿用系统信息描述表的浅灰底色 */
.mapping-info-label {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-regular);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.mapping-info-value {
  background: var(--el-bg-color);
}

/* 英文 TextFSM 表头字段右对齐贴近中文输入框，超长省略并悬停看全文 */
.mapping-field-name {
  display: block;
  overflow: hidden;
  font-family: Consolas, Monaco, 'Courier New', monospace;
  font-size: 12px;
  line-height: 20px;
  color: var(--el-text-color-regular);
  text-align: right;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mapping-info-value :deep(.el-input) {
  width: 100%;
}

.mapping-info-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px 0;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
</style>
