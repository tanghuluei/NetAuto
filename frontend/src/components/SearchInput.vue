<script setup lang="ts">
/**
 * 列表 / 弹窗通用搜索输入框
 *
 * 统一全站搜索框的交互与外观：
 * - 统一 Search 前缀图标与 clearable 清空按钮
 * - 回车触发 search 事件；点击清空时同步触发 search 事件（列表页清空即查）
 * - 宽度由调用方通过 class / style 控制，列表筛选优先使用 .wb-filter-search
 *
 * 这样各页面不再重复书写 el-input + prefix-icon + keyup.enter + clear 的模板，
 * 后续统一调整搜索框行为只需修改本组件。
 */
import { Search } from '@element-plus/icons-vue'

defineOptions({ name: 'SearchInput' })

withDefaults(
  defineProps<{
    /** 搜索关键词（v-model） */
    modelValue: string
    /** 占位提示文案 */
    placeholder?: string
    /** 是否可一键清空，默认开启 */
    clearable?: boolean
  }>(),
  {
    placeholder: '',
    clearable: true
  }
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
  (event: 'search'): void
}>()
</script>

<template>
  <el-input
    :model-value="modelValue"
    :placeholder="placeholder"
    :clearable="clearable"
    :prefix-icon="Search"
    @update:model-value="emit('update:modelValue', $event)"
    @keyup.enter="emit('search')"
    @clear="emit('search')"
  />
</template>
