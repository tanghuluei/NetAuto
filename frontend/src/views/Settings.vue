<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import { Hide, Refresh, View } from '@element-plus/icons-vue'
import {
  getErrorMessage,
  getFileServerStatus,
  getLogInfo,
  getSystemInfo,
  getSystemSettings,
  saveSystemSettings
} from '../api'
import { useAppSettingsStore } from '../stores/appSettings'
import {
  formatTime,
  type FileServerServiceStatus,
  type FileServerStatus,
  type LogInfo,
  type SystemInfo,
  type SystemSettingItem
} from '../types'

const appSettings = useAppSettingsStore()
const route = useRoute()
const router = useRouter()
const loading = ref(false)
const saving = ref(false)
const items = ref<SystemSettingItem[]>([])
const systemInfo = ref<SystemInfo | null>(null)
const logInfo = ref<LogInfo | null>(null)
const fileServerStatus = ref<FileServerStatus | null>(null)
// 记录「恢复默认」后待清空的密钥字段，保存时传 null 清除
const clearedSecrets = reactive<Record<string, boolean>>({})
// 密码类配置默认用 * 掩码展示，点击眼睛图标切换明文查看；留空保存时保持原密码
const passwordVisible = reactive<Record<string, boolean>>({})
type PasswordInputExpose = { input?: HTMLInputElement | null; focus?: () => void }
const passwordInputRefs = new Map<string, PasswordInputExpose>()
// 标签页从空值开始，待分组加载完成后按 ?tab= 或默认分组赋值，避免覆盖 URL 中的标签
const activeTab = ref('')
const form = reactive<Record<string, any>>({})

const rotationMode = computed(() => form['log.rotation'] || 'time')

const SELECT_OPTION_LABELS: Record<string, string> = {
  time: '时间',
  size: '大小',
  'time+size': '时间和大小',
  weekly: '每周',
  monthly: '每月'
}

function optionLabel(value: string): string {
  return SELECT_OPTION_LABELS[value] || value
}

function visibleLogItems(items: SystemSettingItem[]): SystemSettingItem[] {
  if (rotationMode.value === 'time') {
    return items.filter((item) => item.key !== 'log.max_bytes')
  }
  if (rotationMode.value === 'size') {
    return items.filter((item) => item.key !== 'log.when')
  }
  return items
}

const groups = computed(() => {
  const map = new Map<string, { label: string; items: SystemSettingItem[] }>()
  for (const item of items.value) {
    if (!map.has(item.group)) {
      map.set(item.group, { label: item.group_label, items: [] })
    }
    map.get(item.group)!.items.push(item)
  }
  return Array.from(map.entries()).map(([key, value]) => ({
    key,
    label: value.label,
    items: key === 'log' ? visibleLogItems(value.items) : value.items
  }))
})

async function load() {
  loading.value = true
  try {
    const [settingResult, info, log, serverStatus] = await Promise.all([
      getSystemSettings(),
      getSystemInfo(),
      getLogInfo(),
      getFileServerStatus().catch(() => null)
    ])
    items.value = settingResult.items
    systemInfo.value = info
    logInfo.value = log
    fileServerStatus.value = serverStatus
    for (const item of settingResult.items) {
      form[item.key] = settingToFormValue(item, item.value)
      if (item.type === 'password') {
        clearedSecrets[item.key] = false
        passwordVisible[item.key] = false
      }
    }
    const requested = typeof route.query.tab === 'string' ? route.query.tab : ''
    if (groups.value.length) {
      activeTab.value = groups.value.some((group) => group.key === requested)
        ? requested
        : groups.value[0].key
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

function fileServerErrors(status: FileServerStatus | null | undefined): string[] {
  if (!status) return []
  return [
    status.ftp?.error ? `FTP：${status.ftp.error}` : '',
    status.tftp?.error ? `TFTP：${status.tftp.error}` : ''
  ].filter(Boolean)
}

function serverStatusLabel(info?: FileServerServiceStatus): string {
  if (!info) return '未知'
  if (info.running) return '运行中'
  if (info.error) return '启动失败'
  if (info.enabled) return '未运行'
  return '已关闭'
}

function serverStatusTagType(
  info?: FileServerServiceStatus
): 'success' | 'danger' | 'warning' | 'info' {
  if (!info) return 'info'
  if (info.running) return 'success'
  if (info.error) return 'danger'
  if (info.enabled) return 'warning'
  return 'info'
}

async function save() {
  if (saving.value) return
  saving.value = true
  try {
    const payload: Record<string, any> = {}
    for (const item of items.value) {
      if (item.type === 'password') {
        const rawValue = form[item.key]
        if (rawValue) {
          payload[item.key] = String(rawValue)
        } else if (clearedSecrets[item.key]) {
          payload[item.key] = null
        }
        // 留空且未点击「恢复默认」时不下发该字段，后端保持原密码
        continue
      }
      payload[item.key] = formToSettingValue(item, form[item.key])
    }
    const result = await saveSystemSettings(payload)
    items.value = result.items
    for (const item of result.items) {
      form[item.key] = settingToFormValue(item, item.value)
      if (item.type === 'password') {
        clearedSecrets[item.key] = false
        passwordVisible[item.key] = false
      }
    }
    if (result.file_server) {
      fileServerStatus.value = result.file_server
    } else if (items.value.some((item) => item.group === 'file_server')) {
      fileServerStatus.value = await getFileServerStatus().catch(() => fileServerStatus.value)
    }
    await appSettings.load(true)
    const errors = fileServerErrors(fileServerStatus.value)
    if (errors.length) {
      ElMessage.warning(`设置已保存，但文件服务未全部启动：${errors.join('；')}`)
    } else {
      ElMessage.success('系统设置已保存，新的任务会立即使用这些配置')
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

// 多选设置后端按逗号分隔字符串存储，前端表单使用数组以便 el-select 多选
function parseMultiValue(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((item) => String(item)).filter(Boolean)
  return String(value ?? '')
    .replace(/，/g, ',')
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function maskPassword(value: unknown): string {
  return '*'.repeat(String(value ?? '').length)
}

function setPasswordInputRef(key: string, el: unknown) {
  if (el) passwordInputRefs.set(key, el as PasswordInputExpose)
  else passwordInputRefs.delete(key)
}

function togglePasswordVisible(key: string) {
  passwordVisible[key] = !passwordVisible[key]
  nextTick(() => passwordInputRefs.get(key)?.focus?.())
}

// 掩码输入时根据实际输入内容回写真实密码，并把输入框恢复为等长 * 展示
function applyMaskedPasswordEdit(previous: string, displayed: string, cursor: number): string {
  const previousMask = maskPassword(previous)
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
  while (start < previousMask.length && start < displayed.length && previousMask[start] === displayed[start]) {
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

function onPasswordInput(item: SystemSettingItem, value: string) {
  const key = item.key
  clearedSecrets[key] = false
  if (passwordVisible[key]) {
    form[key] = value
    return
  }
  const input = passwordInputRefs.get(key)?.input
  const cursor = input?.selectionStart ?? value.length
  form[key] = applyMaskedPasswordEdit(String(form[key] ?? ''), value, cursor)
  nextTick(() => {
    const nextInput = passwordInputRefs.get(key)?.input
    const position = Math.min(cursor, String(form[key] ?? '').length)
    nextInput?.setSelectionRange(position, position)
  })
}

function settingToFormValue(item: SystemSettingItem, value: unknown): unknown {
  // 密码类配置由管理员设置接口返回明文，页面默认以 * 掩码展示，点击眼睛图标查看明文
  if (item.type === 'password') return value == null ? '' : String(value)
  if (item.type !== 'multi_select') return value
  const allowed = new Set(item.options || [])
  // 历史配置中若包含非审批角色账号，下拉框不展示也不保留
  return parseMultiValue(value).filter((name) => allowed.has(name))
}

function formToSettingValue(item: SystemSettingItem, value: unknown): unknown {
  if (item.type !== 'multi_select') return value
  return parseMultiValue(value).join(',')
}

function resetItem(item: SystemSettingItem) {
  if (item.type === 'password') {
    // 密码默认值为空，点击恢复默认后保存会清空已配置密码
    form[item.key] = ''
    clearedSecrets[item.key] = true
    passwordVisible[item.key] = false
    return
  }
  form[item.key] = settingToFormValue(item, item.default)
}

function formatBytes(value?: number): string {
  if (!value) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB']
  let size = value
  let index = 0
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024
    index += 1
  }
  return `${size.toFixed(index === 0 ? 0 : 1)} ${units[index]}`
}

// 切换设置分组时同步到 URL，刷新或分享后仍停留在同一分组
watch(activeTab, (tab) => {
  if (!tab || route.query.tab === tab) return
  router.replace({ path: route.path, query: { ...route.query, tab } })
})

onMounted(load)
</script>

<template>
  <div class="page" v-loading="loading">
    <div class="page-header">
      <div class="header-actions">
        <el-button :icon="Refresh" @click="load">刷新</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存设置</el-button>
      </div>
    </div>

    <el-card v-if="systemInfo" shadow="never" class="mb-16">
      <template #header>
        <span class="card-header">系统信息</span>
      </template>
      <el-descriptions :column="4" border size="small">
        <el-descriptions-item label="服务">{{ systemInfo.app_name }}</el-descriptions-item>
        <el-descriptions-item label="版本">{{ systemInfo.version }}</el-descriptions-item>
        <el-descriptions-item label="环境">{{ systemInfo.app_env }}</el-descriptions-item>
        <el-descriptions-item label="任务模式">{{ systemInfo.task_mode }}</el-descriptions-item>
        <el-descriptions-item label="数据库">{{ systemInfo.database }}</el-descriptions-item>
        <el-descriptions-item label="时区">{{ systemInfo.timezone }}</el-descriptions-item>
        <el-descriptions-item label="设备数">{{ systemInfo.device_count }}</el-descriptions-item>
        <el-descriptions-item label="备份数">{{ systemInfo.backup_count }}</el-descriptions-item>
        <el-descriptions-item label="Mock 驱动">
          {{ systemInfo.mock_driver_enabled ? '已启用' : '已关闭' }}
        </el-descriptions-item>
        <el-descriptions-item label="日志目录" :span="2">
          {{ logInfo?.log_dir || '-' }}
        </el-descriptions-item>
        <el-descriptions-item label="应用日志">
          {{
            logInfo
              ? logInfo.app_log_exists
                ? formatBytes(logInfo.app_log_size)
                : '未生成'
              : '-'
          }}
        </el-descriptions-item>
        <el-descriptions-item label="服务器时间" :span="4">
          {{ formatTime(systemInfo.server_time) }}
        </el-descriptions-item>
      </el-descriptions>
    </el-card>

    <el-card shadow="never">
      <el-tabs v-model="activeTab">
        <el-tab-pane
          v-for="group in groups"
          :key="group.key"
          :label="group.label"
          :name="group.key"
        >
          <div v-if="group.key === 'file_server'" class="server-status-panel">
            <div class="mb-8">
              <span class="card-header">服务运行状态</span>
            </div>
            <el-descriptions
              v-if="fileServerStatus"
              :column="2"
              border
              size="small"
              class="mb-16"
            >
              <el-descriptions-item label="共享根目录" :span="2">
                {{ fileServerStatus.root_dir || '-' }}
              </el-descriptions-item>
              <el-descriptions-item label="FTP 服务">
                <div class="server-status-row">
                  <el-tag
                    :type="serverStatusTagType(fileServerStatus.ftp)"
                    size="small"
                  >
                    {{ serverStatusLabel(fileServerStatus.ftp) }}
                  </el-tag>
                  <span class="muted">
                    账号 {{ fileServerStatus.ftp.username || '-' }} · TCP
                    {{ fileServerStatus.ftp.port }} · 被动端口
                    {{ fileServerStatus.ftp.passive_ports || '-' }}
                  </span>
                </div>
                <div v-if="fileServerStatus.ftp.error" class="server-error">
                  {{ fileServerStatus.ftp.error }}
                </div>
              </el-descriptions-item>
              <el-descriptions-item label="TFTP 服务">
                <div class="server-status-row">
                  <el-tag
                    :type="serverStatusTagType(fileServerStatus.tftp)"
                    size="small"
                  >
                    {{ serverStatusLabel(fileServerStatus.tftp) }}
                  </el-tag>
                  <span class="muted">UDP {{ fileServerStatus.tftp.port }}</span>
                </div>
                <div v-if="fileServerStatus.tftp.error" class="server-error">
                  {{ fileServerStatus.tftp.error }}
                </div>
              </el-descriptions-item>
            </el-descriptions>
            <el-alert
              v-else
              type="info"
              :closable="false"
              title="暂未获取到服务状态，请刷新页面重试。"
              class="mb-16"
            />
          </div>

          <el-form label-width="180px" class="setting-form">
            <el-form-item
              v-for="item in group.items"
              :key="item.key"
              :label="item.label"
            >
              <div class="setting-row">
                <el-switch
                  v-if="item.type === 'bool'"
                  v-model="form[item.key]"
                />
                <el-input-number
                  v-else-if="item.type === 'int'"
                  v-model="form[item.key]"
                  :min="item.min"
                  :max="item.max"
                  controls-position="right"
                  style="width: 120px"
                />
                <el-select
                  v-else-if="item.type === 'multi_select'"
                  v-model="form[item.key]"
                  multiple
                  filterable
                  clearable
                  collapse-tags
                  collapse-tags-tooltip
                  placeholder="留空表示全部审批用户可审批"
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
                  v-model="form[item.key]"
                  style="width: 160px"
                >
                  <el-option
                    v-for="opt in item.options || []"
                    :key="opt"
                    :label="optionLabel(opt)"
                    :value="opt"
                  />
                </el-select>
                <el-input
                  v-else-if="item.type === 'password'"
                  :ref="(el) => setPasswordInputRef(item.key, el)"
                  :model-value="
                    passwordVisible[item.key]
                      ? form[item.key]
                      : maskPassword(form[item.key])
                  "
                  type="text"
                  autocomplete="new-password"
                  :placeholder="item.has_value ? '留空保持原密码' : '请输入密码'"
                  style="width: 260px"
                  @update:model-value="onPasswordInput(item, $event)"
                >
                  <template #suffix>
                    <el-icon
                      class="password-toggle"
                      :title="passwordVisible[item.key] ? '隐藏密码' : '查看密码'"
                      @mousedown.prevent
                      @click="togglePasswordVisible(item.key)"
                    >
                      <Hide v-if="passwordVisible[item.key]" />
                      <View v-else />
                    </el-icon>
                  </template>
                </el-input>
                <el-input
                  v-else
                  v-model="form[item.key]"
                  style="width: 260px"
                />
                <el-button link type="primary" @click="resetItem(item)">
                  恢复默认
                </el-button>
                <span class="setting-tip" :title="item.description">
                  {{ item.description }}
                  <span v-if="item.type !== 'password'" class="muted">
                    （默认 {{ item.default }}）
                  </span>
                  <span v-else class="muted">（默认未设置）</span>
                </span>
              </div>
            </el-form-item>
          </el-form>
        </el-tab-pane>
      </el-tabs>

      <el-alert
        title="SECRET_KEY、CREDENTIAL_KEY、数据库地址等启动级配置仍由 .env 管理，页面不提供修改。"
        type="info"
        :closable="false"
        class="mt-8"
      />
    </el-card>
  </div>
</template>

<style scoped>
.mb-8 {
  margin-bottom: 8px;
}

.mb-16 {
  margin-bottom: 10px;
}

.server-status-panel {
  margin-bottom: 16px;
}

.server-status-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.server-error {
  margin-top: 6px;
  color: #f56c6c;
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
}

.card-header {
  font-weight: 600;
}

.header-actions {
  display: flex;
  gap: 8px;
}

.setting-form {
  max-width: none;
}

.setting-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: nowrap;
}

/* 所有设置分组的说明文字均单行展示，避免换行挤占垂直空间；超出时省略并通过 title 查看全文 */
.setting-tip {
  flex: 1;
  min-width: 0;
  color: #909399;
  font-size: 12px;
  line-height: 1.5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.password-toggle {
  cursor: pointer;
  color: #909399;
}

.password-toggle:hover {
  color: var(--el-color-primary);
}
</style>
