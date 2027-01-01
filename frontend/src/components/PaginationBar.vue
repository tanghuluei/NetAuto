<script setup lang="ts">
/**
 * 列表 / 弹窗 / 抽屉统一分页组件
 *
 * 统一封装 Element Plus 分页器的分页选项预设、布局、页面样式与双向绑定：
 * - variant="footer"：主列表底部 wb-footer 栏，可选左侧统计文案（info 属性或 info 插槽）
 * - variant="plain"：标签页内普通右对齐分页
 * - variant="dialog"：弹窗 / 右侧抽屉内分页，统一顶部间距与右对齐
 *
 * 业务页面只需绑定 page / pageSize / total 并监听 page-change / size-change，
 * 不再重复书写 el-pagination 模板、分页布局与零散样式。
 */
import { computed } from 'vue'
import { DIALOG_PAGE_SIZE_OPTIONS, LOG_PAGE_SIZE_OPTIONS, PAGE_SIZE_OPTIONS } from '../utils/pageSize'

type PaginationPreset = 'list' | 'dialog' | 'log'
type PaginationVariant = 'footer' | 'plain' | 'dialog'

const props = withDefaults(
  defineProps<{
    /** 当前页码（v-model:page） */
    page: number
    /** 每页条数（v-model:page-size） */
    pageSize: number
    /** 总条数 */
    total: number
    /** 每页条数预设：列表 / 弹窗抽屉 / 日志 */
    preset?: PaginationPreset
    /** 外框样式：底栏 / 普通右对齐 / 弹窗抽屉 */
    variant?: PaginationVariant
    /** 底栏左侧统计文案（variant="footer" 时生效） */
    info?: string
  }>(),
  {
    preset: 'list',
    variant: 'footer',
    info: ''
  }
)

const emit = defineEmits<{
  (event: 'update:page', value: number): void
  (event: 'update:pageSize', value: number): void
  (event: 'page-change', value: number): void
  (event: 'size-change', value: number): void
}>()

/** 按预设映射统一分页选项与默认布局 */
const pageSizes = computed(() => {
  if (props.preset === 'dialog') return DIALOG_PAGE_SIZE_OPTIONS
  if (props.preset === 'log') return LOG_PAGE_SIZE_OPTIONS
  return PAGE_SIZE_OPTIONS
})

function onPageChange(value: number) {
  emit('update:page', value)
  emit('page-change', value)
}

function onSizeChange(value: number) {
  emit('update:pageSize', value)
  emit('size-change', value)
}
</script>

<template>
  <div v-if="variant === 'footer'" class="wb-footer">
    <span v-if="info || $slots.info" class="wb-footer-info">
      <slot name="info">{{ info }}</slot>
    </span>
    <el-pagination
      :current-page="page"
      :page-size="pageSize"
      :page-sizes="pageSizes"
      :total="total"
      layout="total, sizes, prev, pager, next, jumper"
      @current-change="onPageChange"
      @size-change="onSizeChange"
    />
  </div>
  <div v-else :class="variant === 'dialog' ? 'dialog-pagination' : 'pagination'">
    <el-pagination
      :current-page="page"
      :page-size="pageSize"
      :page-sizes="pageSizes"
      :total="total"
      layout="total, sizes, prev, pager, next, jumper"
      @current-change="onPageChange"
      @size-change="onSizeChange"
    />
  </div>
</template>
