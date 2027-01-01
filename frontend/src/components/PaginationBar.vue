<script setup lang="ts">
/**
 * 列表 / 标签页 / 弹窗 / 抽屉统一分页组件
 *
 * 全站统一封装 Element Plus 分页器的分页选项（50/100/200/500）、布局、样式与双向绑定：
 * - variant="footer"：主列表底部 wb-footer 栏，可选左侧统计文案（info 属性或 info 插槽）
 * - variant="plain"：标签页内普通右对齐分页
 * - variant="dialog"：弹窗 / 右侧抽屉内分页，统一顶部间距与右对齐；
 *   配合 .pagination-drawer / .pagination-layout / .pagination-table-wrap 固定在底部一行
 *
 * 业务页面只需绑定 page / pageSize / total 并监听 page-change / size-change，
 * 不再重复书写 el-pagination 模板、分页选项、分页布局与零散样式。
 */
import { computed } from 'vue'
import { PAGE_SIZE_OPTIONS } from '../utils/pageSize'

type PaginationVariant = 'footer' | 'plain' | 'dialog'

const props = withDefaults(
  defineProps<{
    /** 当前页码（v-model:page） */
    page: number
    /** 每页条数（v-model:page-size） */
    pageSize: number
    /** 总条数 */
    total: number
    /** 外框样式：底栏 / 普通右对齐 / 弹窗抽屉 */
    variant?: PaginationVariant
    /** 底栏左侧统计文案（variant="footer" 时生效） */
    info?: string
  }>(),
  {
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

/** 按外框样式映射容器类名：底栏 / 普通右对齐 / 弹窗抽屉 */
const wrapperClass = computed(() => {
  if (props.variant === 'footer') return 'wb-footer'
  return props.variant === 'dialog' ? 'dialog-pagination' : 'pagination'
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
  <div :class="wrapperClass">
    <span v-if="variant === 'footer' && (info || $slots.info)" class="wb-footer-info">
      <slot name="info">{{ info }}</slot>
    </span>
    <el-pagination
      :current-page="page"
      :page-size="pageSize"
      :page-sizes="PAGE_SIZE_OPTIONS"
      :total="total"
      layout="total, sizes, prev, pager, next, jumper"
      @current-change="onPageChange"
      @size-change="onSizeChange"
    />
  </div>
</template>
