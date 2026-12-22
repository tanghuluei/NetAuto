<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { Connection, Lock, User } from '@element-plus/icons-vue'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { getErrorMessage } from '../api'
import { useAuthStore } from '../stores/auth'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()

const formRef = ref<FormInstance>()
const loading = ref(false)
const form = reactive({
  username: '',
  password: ''
})

const rules: FormRules = {
  username: [{ required: true, message: '请输入用户名', trigger: [] }],
  password: [{ required: true, message: '请输入密码', trigger: [] }]
}

/** 解析登录前记录的跳转地址：仅接受站内路径，避免跳回登录页或外链 */
function resolveRedirectTarget(raw: unknown): string {
  if (typeof raw !== 'string') return auth.homePath
  const redirect = raw.trim()
  if (
    !redirect ||
    redirect === '/' ||
    !redirect.startsWith('/') ||
    redirect.startsWith('//') ||
    redirect.includes('\\')
  ) {
    return auth.homePath
  }
  const resolved = router.resolve(redirect)
  // 目标仍是登录页或不存在路径时，登录后直接回到当前角色首页
  if (resolved.name === 'login' || resolved.name === 'not-found') return auth.homePath
  return resolved.fullPath
}

async function submit() {
  if (!formRef.value || loading.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }

  loading.value = true
  try {
    await auth.login(form.username.trim(), form.password)
    ElMessage.success('登录成功')
    // 登录成功后由路由守卫再按角色判断目标路径是否可访问；这里先过滤外链、登录页自身与非法地址
    const target = resolveRedirectTarget(route.query.redirect)
    await router.replace(target)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="login-page">
    <div class="orb orb-1"></div>
    <div class="orb orb-2"></div>

    <div class="login-card">
      <div class="brand">
        <div class="brand-icon">
          <el-icon :size="34"><Connection /></el-icon>
        </div>
        <h1>NetAuto</h1>
        <p>网络自动化平台</p>
      </div>

      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        size="large"
        @keyup.enter="submit"
        @focusin="formRef?.clearValidate()"
      >
        <el-form-item prop="username">
          <el-input
            v-model="form.username"
            placeholder="请输入用户名"
            :prefix-icon="User"
            autocomplete="username"
          />
        </el-form-item>
        <el-form-item prop="password">
          <MaskedPasswordInput
            v-model="form.password"
            placeholder="请输入密码"
            :prefix-icon="Lock"
            autocomplete="current-password"
          />
        </el-form-item>
        <el-button type="primary" class="login-button" :loading="loading" @click="submit">
          登 录
        </el-button>
      </el-form>

      <div class="login-footer">设备配置 · 模板渲染 · 批量下发 · 自动备份</div>
    </div>
  </div>
</template>

<style scoped>
.login-page {
  position: relative;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  padding: 20px;
  background: linear-gradient(135deg, #10233f 0%, #1b3a68 45%, #2563a8 100%);
}

.orb {
  position: absolute;
  border-radius: 50%;
  filter: blur(2px);
  opacity: 0.5;
}

.orb-1 {
  width: 420px;
  height: 420px;
  top: -140px;
  right: -100px;
  background: radial-gradient(circle, rgba(64, 158, 255, 0.55), transparent 68%);
}

.orb-2 {
  width: 520px;
  height: 520px;
  bottom: -220px;
  left: -160px;
  background: radial-gradient(circle, rgba(0, 210, 180, 0.28), transparent 68%);
}

.login-card {
  position: relative;
  z-index: 1;
  width: 400px;
  max-width: 100%;
  padding: 40px 38px 30px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.97);
  box-shadow: 0 24px 60px rgba(3, 18, 40, 0.42);
}

.brand {
  text-align: center;
  margin-bottom: 28px;
}

.brand-icon {
  width: 64px;
  height: 64px;
  margin: 0 auto 14px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 16px;
  color: #fff;
  background: linear-gradient(135deg, #2563eb, #38bdf8);
  box-shadow: 0 8px 20px rgba(37, 99, 235, 0.35);
}

.brand h1 {
  margin: 0;
  font-size: 28px;
  letter-spacing: 2px;
  color: #12263f;
}

.brand p {
  margin: 6px 0 0;
  font-size: 13px;
  color: #8492a6;
  letter-spacing: 1px;
}

.login-button {
  width: 100%;
  margin-top: 6px;
  letter-spacing: 6px;
}

.login-footer {
  margin-top: 22px;
  text-align: center;
  font-size: 12px;
  color: #a6adb8;
}
</style>
