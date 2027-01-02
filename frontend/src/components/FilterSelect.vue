<script setup lang="ts">
/**
 * 列表筛选栏通用自适应下拉框
 *
 * 统一全站筛选栏下拉框的宽度计算与外观：
 * - 按占位文案、全部选项文案与当前选中值估算最大文本宽度（中文 14px / ASCII 7.5px），
 *   另加下拉框左右内边距、下拉箭头与清空图标预留宽度，最终限制在 110~260px
 * - 宽度以 CSS 变量 --na-select-width 交给全局样式消费，选中项变化时宽度保持稳定，
 *   下拉选项与已选文案都不会被截断
 * - 透传 Element Plus el-select 的全部属性与事件（clearable / filterable / change / clear 等），
 *   选项通过 options 统一声明，支持字符串 / 数字数组或 { label, value, disabled } 结构
 */
import { computed } from 'vue'
import { clampWidth, estimateTextWidth } from '../utils/uiWidth'

defineOptions({ name: 'FilterSelect', inheritAttrs: false })

interface FilterSelectOption {
  label: string
  value: string | number | boolean | null | undefined
  disabled?: boolean
}

type SelectValue = string | number | boolean | null | undefined
type RawOption = string | number | FilterSelectOption

const props = withDefaults(
  defineProps<{
    /** 当前选中值（v-model） */
    modelValue?: SelectValue
    /** 下拉选项：字符串 / 数字数组，或 { label, value, disabled } 对象数组 */
    options?: readonly RawOption[]
    /** 未选中时的占位文案 */
    placeholder?: string
    /** 是否可清空，用于预留清空图标宽度 */
    clearable?: boolean
  }>(),
  {
    modelValue: undefined,
    options: () => [],
    placeholder: '',
    clearable: false
  }
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: SelectValue): void
}>()

/** 将字符串 / 数字选项归一化为统一的对象结构，便于统一渲染与宽度计算 */
const normalizedOptions = computed<FilterSelectOption[]>(() =>
  props.options.map((item) =>
    typeof item === 'object' && item !== null ? item : { label: String(item), value: item }
  )
)

/**
 * 自适应宽度（110~260px）：
 * - 取占位文案、全部选项文案与当前选中值中的最大估算文本宽度，保证选中项切换时宽度稳定
 * - 非清空下拉预留 48px（左右内边距 24px + 间隙 6px + 箭头 18px），
 *   可清空下拉再预留 20px 给清空图标，避免已选文案被省略号截断
 */
const selectWidth = computed(() => {
  const labels = normalizedOptions.value.map((item) => item.label)
  const currentOption = normalizedOptions.value.find((item) => item.value === props.modelValue)
  if (currentOption) {
    labels.push(currentOption.label)
  } else if (props.modelValue !== undefined && props.modelValue !== null && props.modelValue !== '') {
    // 选项尚未加载或当前值不在选项内时，按实际展示值兜底，避免选中文案被截断
    labels.push(String(props.modelValue))
  }
  const maxTextWidth = labels.reduce(
    (max, label) => Math.max(max, estimateTextWidth(label)),
    estimateTextWidth(props.placeholder || '')
  )
  const chromeWidth = props.clearable ? 68 : 48
  return clampWidth(maxTextWidth + chromeWidth, 110, 260)
})
</script>

<template>
  <el-select
    v-bind="$attrs"
    :model-value="modelValue"
    :placeholder="placeholder"
    :clearable="clearable"
    :style="{ '--na-select-width': `${selectWidth}px` }"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <el-option
      v-for="(item, index) in normalizedOptions"
      :key="`${index}-${String(item.value)}`"
      :label="item.label"
      :value="item.value"
      :disabled="item.disabled"
    />
  </el-select>
</template>
