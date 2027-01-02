<script setup lang="ts">
/**
 * 列表 / 弹窗通用搜索输入框
 *
 * 统一全站搜索框的交互与外观：
 * - 统一 Search 前缀图标与 clearable 清空按钮
 * - 回车触发 search 事件；点击清空时同步触发 search 事件（列表页清空即查）
 * - 按占位文案长度自适应宽度（150~300px），通过 CSS 变量 --na-search-width 交给全局样式消费，
 *   列表筛选（.wb-filter-search）与弹窗工具栏可直接使用，中屏断点再按视口逐级压缩
 *
 * 这样各页面不再重复书写 el-input + prefix-icon + keyup.enter + clear 的模板，
 * 后续统一调整搜索框行为只需修改本组件。
 */
import { computed } from 'vue'
import { Search } from '@element-plus/icons-vue'

defineOptions({ name: 'SearchInput' })

const props = withDefaults(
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

/**
 * 按占位文案估算搜索框宽度：中文字符按 14px、ASCII 字符按 7.5px 估算，
 * 另加 54px 用于前缀图标与左右内边距，最终限制在 150~300px，
 * 避免短文案搜索框过宽留白、长文案被截断。
 */
const searchWidth = computed(() => {
  let textWidth = 0
  for (const char of props.placeholder || '') {
    textWidth += /[\u0000-\u00ff]/.test(char) ? 7.5 : 14
  }
  return Math.min(300, Math.max(150, Math.ceil(textWidth + 54)))
})
</script>

<template>
  <el-input
    :model-value="modelValue"
    :placeholder="placeholder"
    :clearable="clearable"
    :prefix-icon="Search"
    :style="`--na-search-width: ${searchWidth}px`"
    @update:model-value="emit('update:modelValue', $event)"
    @keyup.enter="emit('search')"
    @clear="emit('search')"
  />
</template>
