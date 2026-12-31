<script setup lang="ts">
import { ref } from 'vue'
import type { DiffRow, DiffStats } from '../types'

defineProps<{
  rows: DiffRow[]
  stats: DiffStats
  leftLabel: string
  rightLabel: string
  truncated?: boolean
}>()

const wrap = ref(false)

function segments(row: DiffRow, side: 'left' | 'right') {
  return side === 'left' ? row.left_segments : row.right_segments
}

function scrollToRow(index: number) {
  const el = document.getElementById(`diff-row-${index}`)
  el?.scrollIntoView({ block: 'nearest' })
}
</script>

<template>
  <div class="diff-view">
    <div class="diff-toolbar">
      <div class="diff-stats">
        <span class="stat add">+{{ stats.added }}</span>
        <span class="stat del">-{{ stats.removed }}</span>
        <span class="stat chg">~{{ stats.changed }}</span>
        <span class="muted">相同 {{ stats.unchanged }} 行</span>
      </div>
      <el-checkbox v-model="wrap" size="small">自动换行</el-checkbox>
    </div>

    <el-alert
      v-if="truncated"
      title="差异行数过多，仅展示前 20000 行"
      type="warning"
      :closable="false"
      class="mb-8"
    />

    <div v-if="!rows.length" class="diff-empty">两份配置完全一致</div>

    <div v-else class="diff-body">
      <div class="diff-head">
        <div class="head-cell">{{ leftLabel }}</div>
        <div class="head-cell">{{ rightLabel }}</div>
      </div>
      <div
        v-for="(row, index) in rows"
        :key="`${row.left_no ?? 'x'}-${row.right_no ?? 'x'}-${index}`"
        class="diff-row"
        :class="[row.type, { wrap }]"
        :id="`diff-row-${index}`"
      >
        <div
          class="diff-gutter"
          :class="{ 'diff-gutter-diff': row.type !== 'equal' }"
          @click="scrollToRow(index)"
        ></div>
        <div class="line-no left">{{ row.left_no ?? '' }}</div>
        <div class="line-cell left">
          <template v-if="segments(row, 'left')?.length">
            <span
              v-for="(segment, segIndex) in segments(row, 'left')"
              :key="`${index}-left-${segIndex}`"
              :class="{ 'seg-changed': segment.changed }"
            >{{ segment.text }}</span>
          </template>
          <template v-else>{{ row.left_text }}</template>
        </div>
        <div class="line-no right">{{ row.right_no ?? '' }}</div>
        <div class="line-cell right">
          <template v-if="segments(row, 'right')?.length">
            <span
              v-for="(segment, segIndex) in segments(row, 'right')"
              :key="`${index}-right-${segIndex}`"
              :class="{ 'seg-changed': segment.changed }"
            >{{ segment.text }}</span>
          </template>
          <template v-else>{{ row.right_text }}</template>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.diff-view {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  border: 1px solid var(--el-border-color);
  border-radius: 4px;
  overflow: hidden;
  background: var(--el-bg-color);
}

.diff-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 4px 8px;
  border-bottom: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-lighter);
}

.diff-stats {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.stat {
  font-family: Consolas, Monaco, monospace;
  font-size: 12px;
  font-weight: 600;
}

.stat.add {
  color: #16a34a;
}

.stat.del {
  color: #dc2626;
}

.stat.chg {
  color: #d97706;
}

.diff-body {
  flex: 1;
  min-height: 0;
  overflow: auto;
  font-family: Consolas, Monaco, 'Courier New', monospace;
  font-size: 12px;
  line-height: 1.4;
}

.diff-head {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  position: sticky;
  top: 0;
  z-index: 2;
  background: var(--el-fill-color-light);
  border-bottom: 1px solid var(--el-border-color);
}

.head-cell {
  padding: 2px 8px;
  color: var(--el-text-color-regular);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.head-cell + .head-cell {
  border-left: 1px solid var(--el-border-color);
}

.diff-row {
  display: grid;
  grid-template-columns: 8px 48px minmax(0, 1fr) 48px minmax(0, 1fr);
  border-bottom: 1px solid var(--el-border-color-extra-light);
}

.diff-gutter {
  width: 8px;
  cursor: pointer;
}

.line-no {
  padding: 0 4px;
  text-align: right;
  color: var(--el-text-color-placeholder);
  background: var(--el-fill-color-lighter);
  user-select: none;
  border-right: 1px solid var(--el-border-color-lighter);
}

.line-no.right {
  border-left: 1px solid var(--el-border-color-lighter);
}

.line-cell {
  padding: 0 4px;
  white-space: pre;
  overflow-x: auto;
  overflow-y: hidden;
  min-height: 16px;
}

.diff-row.wrap .line-cell {
  white-space: pre-wrap;
  word-break: break-all;
}

.diff-row.insert .line-cell.right,
.diff-row.insert .line-no.right {
  background: #d9f2d9;
}

.diff-row.delete .line-cell.left,
.diff-row.delete .line-no.left {
  background: #fddcdc;
}

.diff-row.replace .line-cell.left,
.diff-row.replace .line-cell.right,
.diff-row.replace .line-no.left,
.diff-row.replace .line-no.right {
  background: #fff9db;
}

.diff-gutter.diff-gutter-diff {
  background: #fca5a5;
}

.seg-changed {
  background: #fca5a5;
  border-radius: 2px;
}

.diff-row.insert .line-cell.right .seg-changed {
  background: #86efac;
}

.diff-empty {
  flex: 1;
  padding: 40px;
  text-align: center;
  color: var(--el-text-color-secondary);
}

.mb-8 {
  margin: 6px;
}
</style>
