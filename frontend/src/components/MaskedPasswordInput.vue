<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { Hide, View } from '@element-plus/icons-vue'

defineOptions({ inheritAttrs: false })

const props = withDefaults(
  defineProps<{
    modelValue?: string
    /** 仅 FTP 密码使用：按住眼睛显示明文，松开恢复为 * 掩码 */
    holdReveal?: boolean
  }>(),
  {
    modelValue: '',
    holdReveal: false
  }
)
const emit = defineEmits<{
  (event: 'update:modelValue', value: string): void
}>()

type PasswordInputExpose = { input?: HTMLInputElement | null; focus?: () => void }

const inputRef = ref<PasswordInputExpose | null>(null)
const revealing = ref(false)

const actualValue = computed(() => String(props.modelValue ?? ''))
const displayValue = computed(() =>
  revealing.value ? actualValue.value : '*'.repeat(actualValue.value.length)
)

function maskValue(value: string): string {
  return '*'.repeat(value.length)
}

// 掩码输入时根据显示值、旧明文和光标位置回写真实密码，并把输入框恢复为等长 * 展示
function applyMaskedEdit(previous: string, displayed: string, cursor: number): string {
  const previousMask = maskValue(previous)
  if (displayed === previousMask) return previous
  if (/^\*+$/.test(displayed)) {
    if (displayed.length > previousMask.length) {
      const insertedCount = displayed.length - previousMask.length
      const start = Math.max(0, Math.min(cursor - insertedCount, previous.length))
      return previous.slice(0, start) + '*'.repeat(insertedCount) + previous.slice(start)
    }
    const removedCount = previousMask.length - displayed.length
    const start = Math.max(0, Math.min(cursor, previous.length))
    return previous.slice(0, start) + previous.slice(start + removedCount)
  }
  let start = 0
  while (
    start < previousMask.length &&
    start < displayed.length &&
    previousMask[start] === displayed[start]
  ) {
    start += 1
  }
  let previousEnd = previousMask.length
  let displayedEnd = displayed.length
  while (
    previousEnd > start &&
    displayedEnd > start &&
    previousMask[previousEnd - 1] === displayed[displayedEnd - 1]
  ) {
    previousEnd -= 1
    displayedEnd -= 1
  }
  return previous.slice(0, start) + displayed.slice(start, displayedEnd) + previous.slice(previousEnd)
}

function onUpdate(value: string) {
  const displayed = String(value ?? '')
  const cursor = inputRef.value?.input?.selectionStart ?? displayed.length
  const next = revealing.value
    ? displayed
    : applyMaskedEdit(actualValue.value, displayed, cursor)
  if (next !== actualValue.value) {
    emit('update:modelValue', next)
  }
  // 密码长度不变时模型值不变，需主动把原生输入框恢复为掩码，避免短暂露出明文
  const targetDisplay = revealing.value ? next : maskValue(next)
  nextTick(() => {
    const input = inputRef.value?.input
    if (!input) return
    if (input.value !== targetDisplay) input.value = targetDisplay
    const position = Math.min(cursor, targetDisplay.length)
    input.setSelectionRange(position, position)
  })
}

function removeRevealListeners() {
  window.removeEventListener('mouseup', releaseReveal)
  window.removeEventListener('touchend', releaseReveal)
  window.removeEventListener('touchcancel', releaseReveal)
  window.removeEventListener('blur', releaseReveal)
}

function releaseReveal() {
  if (!revealing.value) return
  revealing.value = false
  removeRevealListeners()
  nextTick(() => inputRef.value?.focus?.())
}

function startReveal() {
  if (!props.holdReveal || revealing.value) return
  revealing.value = true
  window.addEventListener('mouseup', releaseReveal)
  window.addEventListener('touchend', releaseReveal)
  window.addEventListener('touchcancel', releaseReveal)
  window.addEventListener('blur', releaseReveal)
}

onBeforeUnmount(() => {
  revealing.value = false
  removeRevealListeners()
})
</script>

<template>
  <el-input
    ref="inputRef"
    v-bind="$attrs"
    :model-value="displayValue"
    type="text"
    @update:model-value="onUpdate"
  >
    <template v-if="holdReveal" #suffix>
      <el-icon
        class="password-hold-eye"
        :title="revealing ? '松开隐藏密码' : '按住查看密码'"
        @mousedown.prevent="startReveal"
        @touchstart.prevent="startReveal"
      >
        <View v-if="revealing" />
        <Hide v-else />
      </el-icon>
    </template>
  </el-input>
</template>

<style scoped>
.password-hold-eye {
  cursor: pointer;
  color: var(--el-text-color-secondary);
  user-select: none;
  touch-action: none;
}

.password-hold-eye:hover {
  color: var(--el-color-primary);
}
</style>
