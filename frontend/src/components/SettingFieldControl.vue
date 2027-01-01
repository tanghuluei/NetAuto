<script setup lang="ts">
import { computed } from 'vue'
import MaskedPasswordInput from './MaskedPasswordInput.vue'
import type { SystemSettingItem } from '../types'

defineOptions({ name: 'SettingFieldControl' })

// 系统设置表单项的统一控件渲染：普通分组与业务工单两列卡片分组共用，
// 保证开关 / 数字 / 多选 / 下拉 / 密码 / 文本控件的宽度、占位与更新行为一致。
const props = defineProps<{
  item: SystemSettingItem
  modelValue: any
  /** 控件框内占位说明文字：业务工单分组将配置项说明直接放进输入 / 下拉框，节省行内空间 */
  placeholder?: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: any): void
}>()

// 将 v-model 转发给对应类型的 Element Plus 控件 / 自定义密码输入组件
const value = computed({
  get: () => props.modelValue,
  set: (next: any) => emit('update:modelValue', next)
})

// 密码类字段沿用系统设置接口约定：已保存过值时留空表示保持原密码
const passwordPlaceholder = computed(() =>
  props.item.has_value ? '留空保持原密码' : '请输入密码'
)
</script>

<template>
  <el-switch v-if="item.type === 'bool'" v-model="value" />
  <el-input-number
    v-else-if="item.type === 'int'"
    v-model="value"
    :min="item.min"
    :max="item.max"
    controls-position="right"
    :placeholder="placeholder"
    class="setting-control"
    style="width: 120px"
  />
  <el-select
    v-else-if="item.type === 'multi_select'"
    v-model="value"
    multiple
    filterable
    clearable
    collapse-tags
    collapse-tags-tooltip
    :placeholder="placeholder || '留空表示全部审批用户可审批'"
    class="setting-control"
    style="width: 240px"
  >
    <el-option
      v-for="opt in item.options || []"
      :key="opt"
      :label="opt"
      :value="opt"
    />
  </el-select>
  <el-select
    v-else-if="item.type === 'select'"
    v-model="value"
    :placeholder="placeholder"
    class="setting-control"
    style="width: 160px"
  >
    <el-option
      v-for="opt in item.options || []"
      :key="opt"
      :label="opt"
      :value="opt"
    />
  </el-select>
  <MaskedPasswordInput
    v-else-if="item.type === 'password'"
    v-model="value"
    hold-reveal
    autocomplete="new-password"
    :placeholder="passwordPlaceholder"
    class="setting-control"
    style="width: 260px"
  />
  <el-input
    v-else
    v-model="value"
    :placeholder="placeholder"
    class="setting-control"
    style="width: 260px"
  />
</template>
