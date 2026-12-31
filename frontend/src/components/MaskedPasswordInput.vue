<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from 'vue'
import { Hide, View } from '@element-plus/icons-vue'

defineOptions({ inheritAttrs: false })

const props = withDefaults(
  defineProps<{
    modelValue?: string
    /** 仅 FTP 密码使用：按住眼睛显示明文，松开恢复为浏览器原生密码掩码 */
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
// 使用原生 type="password"：浏览器与密码管理器可识别为密码框（自动填充 / 保存密码 /
// 不启用输入法），同时不启用 Element Plus 的 show-password 眼睛按钮。
// 仅 FTP 密码按住眼睛时临时切换为 text 显示明文。
const inputType = computed(() => (revealing.value ? 'text' : 'password'))

function onUpdate(value: string | number) {
  emit('update:modelValue', String(value ?? ''))
}

function removeRevealListeners() {
  window.removeEventListener('pointerup', releaseReveal)
  window.removeEventListener('pointercancel', releaseReveal)
  window.removeEventListener('blur', releaseReveal)
}

function releaseReveal() {
  if (!revealing.value) return
  revealing.value = false
  removeRevealListeners()
  inputRef.value?.focus?.()
}

/** 鼠标 / 触摸按住显隐按钮时开始显示明文，松开或指针取消时恢复掩码 */
function startReveal() {
  if (!props.holdReveal || revealing.value) return
  revealing.value = true
  window.addEventListener('pointerup', releaseReveal)
  window.addEventListener('pointercancel', releaseReveal)
  window.addEventListener('blur', releaseReveal)
}

/** 键盘操作：空格 / 回车按住显示明文，松开恢复，与鼠标长按行为一致 */
function handleRevealKeydown(event: KeyboardEvent) {
  if (event.key !== ' ' && event.key !== 'Enter') return
  event.preventDefault()
  if (!event.repeat) startReveal()
}

function handleRevealKeyup(event: KeyboardEvent) {
  if (event.key !== ' ' && event.key !== 'Enter') return
  event.preventDefault()
  releaseReveal()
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
    :model-value="actualValue"
    :type="inputType"
    :show-password="false"
    @update:model-value="onUpdate"
  >
    <template v-if="holdReveal" #suffix>
      <button
        type="button"
        class="password-hold-eye"
        :aria-label="revealing ? '松开隐藏密码' : '按住查看密码'"
        :aria-pressed="revealing"
        :title="revealing ? '松开隐藏密码' : '按住查看密码'"
        @pointerdown.prevent="startReveal"
        @keydown="handleRevealKeydown"
        @keyup="handleRevealKeyup"
        @blur="releaseReveal"
      >
        <el-icon>
          <View v-if="revealing" />
          <Hide v-else />
        </el-icon>
      </button>
    </template>
  </el-input>
</template>

<style scoped>
/* 隐藏部分浏览器（如 Edge）在原生密码框上自带的查看/清除按钮，保持“不显示查看按钮”约定 */
:deep(input[type='password']::-ms-reveal),
:deep(input[type='password']::-ms-clear) {
  display: none;
}

.password-hold-eye {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  background: transparent;
  font: inherit;
  cursor: pointer;
  color: var(--el-text-color-secondary);
  user-select: none;
  touch-action: none;
}

.password-hold-eye:hover {
  color: var(--el-color-primary);
}

.password-hold-eye:focus-visible {
  outline: 2px solid var(--el-color-primary);
  outline-offset: 2px;
  border-radius: 4px;
}
</style>
