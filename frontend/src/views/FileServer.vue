<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh } from '@element-plus/icons-vue'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import {
  getErrorMessage,
  getFileServerConfig,
  getFileServerStatus,
  saveFileServerConfig
} from '../api'
import { useRealtime } from '../utils/realtime'
import {
  type FileServerServiceStatus,
  type FileServerStatus,
  type SystemSettingItem
} from '../types'

const loading = ref(false)
const saving = ref(false)
const items = ref<SystemSettingItem[]>([])
const fileServerStatus = ref<FileServerStatus | null>(null)
// 记录「恢复默认」后待清空的密钥字段，保存时传 null 清除
const clearedSecrets = reactive<Record<string, boolean>>({})
const form = reactive<Record<string, any>>({})

function applySettingsToForm(list: SystemSettingItem[]) {
  for (const item of list) {
    form[item.key] = settingToFormValue(item, item.value)
    if (item.type === 'password') {
      clearedSecrets[item.key] = false
    }
  }
}

function settingToFormValue(item: SystemSettingItem, value: unknown): unknown {
  // 密码类配置由管理员接口返回明文，页面默认以 * 掩码展示，按住眼睛图标查看明文
  if (item.type === 'password') return value == null ? '' : String(value)
  return value
}

async function load(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const [configResult, status] = await Promise.all([
      getFileServerConfig(),
      getFileServerStatus().catch(() => null)
    ])
    items.value = configResult.items
    fileServerStatus.value = status
    applySettingsToForm(configResult.items)
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) loading.value = false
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
    const payload: Record<string, unknown> = {}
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
      payload[item.key] = form[item.key]
    }
    const result = await saveFileServerConfig(payload)
    items.value = result.items
    fileServerStatus.value = result.status
    applySettingsToForm(result.items)
    const errors = fileServerErrors(result.status)
    if (result.status.online === false) {
      ElMessage.warning(`配置已保存，但${result.status.message || '文件服务器进程未运行'}`)
    } else if (errors.length) {
      ElMessage.warning(`配置已保存，但文件服务未全部启动：${errors.join('；')}`)
    } else {
      ElMessage.success('文件服务器配置已保存并已应用到独立服务进程')
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

function onPasswordModelUpdate(item: SystemSettingItem, value: string) {
  clearedSecrets[item.key] = false
  form[item.key] = value
}

function resetItem(item: SystemSettingItem) {
  if (item.type === 'password') {
    // 非空默认密码（如 FTP 默认 ftp）直接回填默认值，保存后写入数据库；默认值为空时按清空处理
    if (item.default) {
      form[item.key] = String(item.default)
      clearedSecrets[item.key] = false
    } else {
      form[item.key] = ''
      clearedSecrets[item.key] = true
    }
    return
  }
  form[item.key] = item.default
}

// 文件服务器进程状态变化时由 SSE 推送静默刷新状态卡；不重新覆盖正在编辑的表单配置
useRealtime(
  'file_server',
  async () => {
    try {
      fileServerStatus.value = await getFileServerStatus()
    } catch {
      // 状态查询失败保留上一次快照
    }
  },
  { debounceMs: 800 }
)

onMounted(() => {
  load()
})
</script>

<template>
  <!-- 根节点：非列表配置页采用单卡一体化工作台布局 -->
  <div class="page page-fill workbench-page" v-loading="loading">
    <div class="wb-panel">
      <!-- 工具栏：左侧说明、右侧刷新 / 保存配置按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <span class="muted">FTP / TFTP 独立进程运行参数，保存后自动应用</span>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="load()">刷新</el-button>
          <el-button type="primary" :loading="saving" @click="save">保存配置</el-button>
        </div>
      </div>

      <!-- 内容区：保留服务运行状态卡片与配置表单卡片，统一在面板内滚动 -->
      <div class="wb-body">
        <el-card shadow="never" class="mb-16 file-server-status-card">
          <template #header>
            <span class="card-header">服务运行状态</span>
          </template>
          <el-descriptions v-if="fileServerStatus" :column="2" border size="small">
            <el-descriptions-item label="共享根目录" :span="2">
              {{ fileServerStatus.root_dir || '-' }}
            </el-descriptions-item>
            <el-descriptions-item label="服务器进程" :span="2">
              <div class="server-status-row">
                <el-tag :type="fileServerStatus.online ? 'success' : 'danger'" size="small">
                  {{ fileServerStatus.online ? '在线' : '离线' }}
                </el-tag>
                <span class="muted">{{ fileServerStatus.message || '-' }}</span>
                <span v-if="fileServerStatus.online" class="muted">
                  主机 {{ fileServerStatus.hostname || '-' }} · PID {{ fileServerStatus.pid || '-' }}
                </span>
              </div>
            </el-descriptions-item>
            <el-descriptions-item label="FTP 服务">
              <div class="server-status-row">
                <el-tag :type="serverStatusTagType(fileServerStatus.ftp)" size="small">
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
                <el-tag :type="serverStatusTagType(fileServerStatus.tftp)" size="small">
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
          />
        </el-card>

        <el-card shadow="never">
          <template #header>
            <span class="card-header">FTP / TFTP 配置</span>
          </template>
          <el-form label-width="180px" class="setting-form">
            <el-form-item v-for="item in items" :key="item.key" :label="item.label">
              <div class="setting-row">
                <el-switch v-if="item.type === 'bool'" v-model="form[item.key]" />
                <el-input-number
                  v-else-if="item.type === 'int'"
                  v-model="form[item.key]"
                  :min="item.min"
                  :max="item.max"
                  controls-position="right"
                  style="width: 120px"
                />
                <MaskedPasswordInput
                  v-else-if="item.type === 'password'"
                  :model-value="form[item.key]"
                  hold-reveal
                  autocomplete="new-password"
                  :placeholder="item.has_value ? '留空保持原密码' : '请输入密码'"
                  style="width: 260px"
                  @update:model-value="onPasswordModelUpdate(item, $event)"
                />
                <el-input v-else v-model="form[item.key]" style="width: 260px" />
                <el-button link type="primary" @click="resetItem(item)">恢复默认</el-button>
                <span class="setting-tip" :title="item.description">
                  {{ item.description }}
                  <span v-if="item.type !== 'password' || item.default" class="muted">
                    （默认 {{ item.default }}）
                  </span>
                  <span v-else class="muted">（默认未设置）</span>
                </span>
              </div>
            </el-form-item>
          </el-form>
        </el-card>
      </div>
    </div>
  </div>
</template>

<style scoped>
.server-status-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.server-error {
  margin-top: 6px;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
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

/* 配置说明文字单行展示，超出时省略并通过 title 查看全文 */
.setting-tip {
  flex: 1;
  min-width: 0;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>
