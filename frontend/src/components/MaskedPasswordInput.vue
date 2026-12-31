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
  window.removeEventListener('mouseup', releaseReveal)
  window.removeEventListener('touchend', releaseReveal)
  window.removeEventListener('touchcancel', releaseReveal)
  window.removeEventListener('blur', releaseReveal)
}

function releaseReveal() {
  if (!revealing.value) return
  revealing.value = false
  removeRevealListeners()
  inputRef.value?.focus?.()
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
    :model-value="actualValue"
    :type="inputType"
    :show-password="false"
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
/* 隐藏部分浏览器（如 Edge）在原生密码框上自带的查看/清除按钮，保持“不显示查看按钮”约定 */
:deep(input[type='password']::-ms-reveal),
:deep(input[type='password']::-ms-clear) {
  display: none;
}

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
