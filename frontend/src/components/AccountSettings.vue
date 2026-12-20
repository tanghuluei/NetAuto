<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { getErrorMessage } from '../api'
import { useAppSettingsStore } from '../stores/appSettings'
import { useAuthStore } from '../stores/auth'
import MaskedPasswordInput from './MaskedPasswordInput.vue'
import { validatePasswordPolicy } from '../utils/password'

const props = defineProps<{
  modelValue: boolean
  force?: boolean
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', value: boolean): void
  (event: 'saved'): void
}>()

const auth = useAuthStore()
const appSettings = useAppSettingsStore()
const activeTab = ref('profile')
const savingProfile = ref(false)
const savingPassword = ref(false)

const profileForm = reactive({
  full_name: '',
  email: ''
})

const passwordForm = reactive({
  old_password: '',
  new_password: '',
  confirm_password: ''
})

const dialogVisible = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value)
})

// AD 域同步用户在域控修改密码，账号设置中不显示修改密码页签，也不允许强制改密
const isLdapUser = computed(() => auth.user?.source === 'ldap')
const effectiveForce = computed(() => !!props.force && !isLdapUser.value)

const title = computed(() =>
  effectiveForce.value ? '请先修改初始密码' : '账号设置'
)

function resetForms() {
  void appSettings.load()
  profileForm.full_name = auth.user?.full_name || ''
  profileForm.email = auth.user?.email || ''
  passwordForm.old_password = ''
  passwordForm.new_password = ''
  passwordForm.confirm_password = ''
  activeTab.value = effectiveForce.value ? 'password' : 'profile'
}

watch(
  () => props.modelValue,
  (visible) => {
    if (visible) resetForms()
  }
)

watch(effectiveForce, (force) => {
  if (force && props.modelValue) activeTab.value = 'password'
})

async function saveProfile() {
  if (savingProfile.value) return
  if (isLdapUser.value) {
    ElMessage.warning('AD 域同步用户资料由 AD 域同步，不允许在平台修改')
    return
  }
  savingProfile.value = true
  try {
    await auth.updateProfile({
      full_name: profileForm.full_name.trim(),
      email: profileForm.email.trim()
    })
    ElMessage.success('资料已更新')
    emit('saved')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    savingProfile.value = false
  }
}

async function savePassword() {
  if (savingPassword.value) return
  if (isLdapUser.value) {
    ElMessage.warning('AD 域同步用户请在 AD 域中修改密码')
    return
  }
  if (!passwordForm.old_password) {
    ElMessage.warning('请输入原密码')
    return
  }
  const passwordError = validatePasswordPolicy(
    passwordForm.new_password,
    appSettings.passwordMinLength
  )
  if (passwordError) {
    ElMessage.warning(passwordError)
    return
  }
  if (passwordForm.new_password !== passwordForm.confirm_password) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }

  savingPassword.value = true
  try {
    await auth.changePassword(passwordForm.old_password, passwordForm.new_password)
    ElMessage.success('密码已修改，其他设备上的登录已失效')
    dialogVisible.value = false
    emit('saved')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    savingPassword.value = false
  }
}
</script>

<template>
  <el-dialog
    v-model="dialogVisible"
    :title="title"
    width="520px"
    :show-close="!effectiveForce"
    :close-on-click-modal="!effectiveForce"
    :close-on-press-escape="!effectiveForce"
    destroy-on-close
  >
    <el-alert
      v-if="effectiveForce"
      title="当前账号使用的是初始密码或被管理员重置过密码，请先设置新密码。"
      type="warning"
      :closable="false"
      class="mb-16"
    />
    <el-alert
      v-else-if="isLdapUser"
      title="当前为 AD 域同步账号，密码及姓名、邮箱等资料以 AD 域同步结果为准，仅支持查看，不允许在平台修改。"
      type="info"
      :closable="false"
      class="mb-16"
    />

    <el-tabs v-if="!effectiveForce" v-model="activeTab">
      <el-tab-pane label="基本资料" name="profile">
        <el-form label-width="86px">
          <el-form-item label="用户名">
            <el-input :model-value="auth.user?.username" disabled />
          </el-form-item>
          <el-form-item label="姓名">
            <!-- AD 域同步用户资料只读，与用户名一样以禁用输入框展示 -->
            <el-input
              v-if="isLdapUser"
              :model-value="auth.user?.full_name || ''"
              disabled
            />
            <el-input v-else v-model="profileForm.full_name" placeholder="真实姓名" />
          </el-form-item>
          <el-form-item label="邮箱">
            <el-input
              v-if="isLdapUser"
              :model-value="auth.user?.email || ''"
              disabled
            />
            <el-input v-else v-model="profileForm.email" placeholder="name@example.com" />
          </el-form-item>
        </el-form>
        <div v-if="!isLdapUser" class="dialog-actions">
          <el-button type="primary" :loading="savingProfile" @click="saveProfile">
            保存资料
          </el-button>
        </div>
      </el-tab-pane>

      <el-tab-pane v-if="!isLdapUser" label="修改密码" name="password">
        <el-form label-width="86px">
          <el-form-item label="原密码">
            <MaskedPasswordInput
              v-model="passwordForm.old_password"
              autocomplete="current-password"
            />
          </el-form-item>
          <el-form-item label="新密码">
            <MaskedPasswordInput
              v-model="passwordForm.new_password"
              autocomplete="new-password"
            />
          </el-form-item>
          <el-form-item label="确认密码">
            <MaskedPasswordInput
              v-model="passwordForm.confirm_password"
              autocomplete="new-password"
            />
          </el-form-item>
        </el-form>
        <div class="password-hint">
          密码不少于 {{ appSettings.passwordMinLength }} 位，且至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型。
        </div>
        <div class="dialog-actions">
          <el-button type="primary" :loading="savingPassword" @click="savePassword">
            修改密码
          </el-button>
        </div>
      </el-tab-pane>
    </el-tabs>

    <el-form v-else label-width="86px">
      <el-form-item label="原密码">
        <MaskedPasswordInput
          v-model="passwordForm.old_password"
          autocomplete="current-password"
        />
      </el-form-item>
      <el-form-item label="新密码">
        <MaskedPasswordInput
          v-model="passwordForm.new_password"
          autocomplete="new-password"
        />
      </el-form-item>
      <el-form-item label="确认密码">
        <MaskedPasswordInput
          v-model="passwordForm.confirm_password"
          autocomplete="new-password"
        />
      </el-form-item>
      <div class="password-hint">
        密码不少于 {{ appSettings.passwordMinLength }} 位，且至少包含大写字母、小写字母、数字、特殊符号中的 2 种类型。
      </div>
    </el-form>

    <template v-if="effectiveForce" #footer>
      <el-button type="primary" :loading="savingPassword" @click="savePassword">
        设置新密码
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
/* 弹窗内间距复用全局 .mb-16 */

.dialog-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 6px;
}

.password-hint {
  margin-top: -4px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
}
</style>
