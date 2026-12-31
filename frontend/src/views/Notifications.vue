<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createNotificationChannel,
  deleteNotificationChannel,
  getErrorMessage,
  getNotificationChannels,
  getNotificationLogs,
  sendNotificationChannel,
  updateNotificationChannel
} from '../api'
import { formatTime, type NotificationChannel, type NotificationLog } from '../types'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useRealtime } from '../utils/realtime'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'
type ChannelType = 'email' | 'webhook' | 'wecom' | 'dingtalk' | 'feishu'

const activeTab = ref('channels')

const channelTypeOptions: Array<{ value: ChannelType; label: string }> = [
  { value: 'email', label: '邮件 SMTP' },
  { value: 'webhook', label: 'Webhook' },
  { value: 'wecom', label: '企业微信机器人' },
  { value: 'dingtalk', label: '钉钉机器人' },
  { value: 'feishu', label: '飞书机器人' }
]

function channelTypeLabel(value: string) {
  return channelTypeOptions.find((item) => item.value === value)?.label || value || '-'
}

function defaultConfig(type: ChannelType): Record<string, any> {
  if (type === 'email') {
    return {
      smtp_host: '',
      smtp_port: 25,
      encryption: 'none',
      username: '',
      password: '',
      sender: '',
      recipients: '',
      subject_prefix: '[NetAuto]'
    }
  }
  if (type === 'webhook') {
    return { url: '', secret: '', headers: '', method: 'POST' }
  }
  if (type === 'wecom') {
    return { webhook_url: '' }
  }
  if (type === 'dingtalk') {
    return { webhook_url: '', secret: '', at_mobiles: '' }
  }
  return { webhook_url: '', secret: '' }
}

// ---------- 通知渠道 ----------
const channels = ref<NotificationChannel[]>([])
const channelsLoading = ref(false)
const channelDialogVisible = ref(false)
const channelSaving = ref(false)
const channelFormRef = ref<FormInstance>()
const channelHasSecrets = ref<Record<string, boolean>>({})
const channelForm = reactive({
  id: null as number | null,
  name: '',
  channel_type: 'email' as ChannelType,
  enabled: true,
  description: '',
  config: defaultConfig('email') as Record<string, any>
})
const channelRules: FormRules = {
  name: [{ required: true, message: '请输入渠道名称', trigger: 'blur' }]
}

async function loadChannels(showLoading = true) {
  if (showLoading) channelsLoading.value = true
  try {
    const result = await getNotificationChannels()
    channels.value = result.items || []
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) channelsLoading.value = false
  }
}

function openCreateChannel() {
  channelHasSecrets.value = {}
  Object.assign(channelForm, {
    id: null,
    name: '',
    channel_type: 'email',
    enabled: true,
    description: '',
    config: defaultConfig('email')
  })
  channelDialogVisible.value = true
}

function handleChannelTypeChange(type: ChannelType) {
  channelHasSecrets.value = {}
  channelForm.config = defaultConfig(type)
}

function openEditChannel(row: NotificationChannel) {
  channelHasSecrets.value = { ...(row.secret_flags || {}) }
  Object.assign(channelForm, {
    id: row.id,
    name: row.name,
    channel_type: row.channel_type,
    enabled: row.enabled,
    description: row.description || '',
    config: { ...defaultConfig(row.channel_type), ...(row.config || {}) }
  })
  // 敏感字段接口不返回明文，留空表示保持原值
  for (const key of Object.keys(channelHasSecrets.value)) {
    if (key in channelForm.config) channelForm.config[key] = ''
  }
  channelDialogVisible.value = true
}

async function submitChannel() {
  if (!channelFormRef.value || channelSaving.value) return
  try {
    await channelFormRef.value.validate()
  } catch {
    return
  }
  channelSaving.value = true
  const config: Record<string, any> = {}
  const fieldsByType: Record<ChannelType, string[]> = {
    email: ['smtp_host', 'smtp_port', 'encryption', 'username', 'password', 'sender', 'recipients', 'subject_prefix'],
    webhook: ['url', 'method', 'secret', 'headers'],
    wecom: ['webhook_url'],
    dingtalk: ['webhook_url', 'secret', 'at_mobiles'],
    feishu: ['webhook_url', 'secret']
  }
  for (const field of fieldsByType[channelForm.channel_type]) {
    config[field] = channelForm.config[field] ?? ''
  }
  const payload = {
    name: channelForm.name.trim(),
    channel_type: channelForm.channel_type,
    enabled: channelForm.enabled,
    description: channelForm.description.trim(),
    config
  }
  try {
    if (channelForm.id) {
      await updateNotificationChannel(channelForm.id, payload)
      ElMessage.success('通知渠道已更新')
    } else {
      await createNotificationChannel(payload)
      ElMessage.success('通知渠道已创建')
    }
    channelDialogVisible.value = false
    await loadChannels()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    channelSaving.value = false
  }
}

async function handleDeleteChannel(row: NotificationChannel) {
  try {
    await ElMessageBox.confirm(
      `确定删除通知渠道「${row.name}」吗？历史发送记录会保留。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteNotificationChannel(row.id)
    ElMessage.success('删除成功')
    await loadChannels()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') ElMessage.error(getErrorMessage(error))
  }
}

function channelSummary(row: NotificationChannel) {
  const config = row.config || {}
  if (row.channel_type === 'email') {
    return `${config.smtp_host || '-'} → ${config.recipients || '-'}`
  }
  if (row.channel_type === 'webhook') {
    return config.url || '-'
  }
  return row.secret_flags?.webhook_url ? '已配置机器人 Webhook 地址' : '未配置机器人 Webhook 地址'
}

// ---------- 测试发送 ----------
const sendDialogVisible = ref(false)
const sendSaving = ref(false)
const sendFormRef = ref<FormInstance>()
const sendForm = reactive({
  channel_id: null as number | null,
  channel_name: '',
  title: '',
  content: ''
})
const sendRules: FormRules = {
  channel_id: [{ required: true, message: '请选择通知渠道', trigger: 'change' }],
  title: [{ required: true, message: '请输入通知标题', trigger: 'blur' }],
  content: [{ required: true, message: '请输入通知内容', trigger: 'blur' }]
}

function openSendDialog(row?: NotificationChannel) {
  Object.assign(sendForm, {
    channel_id: row?.id ?? null,
    channel_name: row?.name || '',
    title: '',
    content: ''
  })
  sendDialogVisible.value = true
}

async function submitSend() {
  if (!sendFormRef.value || sendSaving.value) return
  try {
    await sendFormRef.value.validate()
  } catch {
    return
  }
  if (!sendForm.channel_id) return
  sendSaving.value = true
  try {
    const result = await sendNotificationChannel(sendForm.channel_id, {
      title: sendForm.title.trim(),
      content: sendForm.content.trim()
    })
    ElMessage.success(result.message || '已提交后台发送')
    sendDialogVisible.value = false
    await loadLogs()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    sendSaving.value = false
  }
}

// ---------- 发送记录 ----------
const logs = ref<NotificationLog[]>([])
const logsLoading = ref(false)
const logsTotal = ref(0)
const logsPage = ref(1)
const logsPageSize = ref(readPageSize('notifications.logs', 30, PAGE_SIZE_OPTIONS))
const logFilters = reactive({
  q: '',
  channel_id: null as number | null,
  status: ''
})

async function loadLogs(showLoading = true) {
  if (showLoading) logsLoading.value = true
  try {
    const result = await getNotificationLogs({
      page: logsPage.value,
      page_size: logsPageSize.value,
      q: logFilters.q || undefined,
      channel_id: logFilters.channel_id ?? undefined,
      status: logFilters.status || undefined
    })
    logs.value = result.items
    logsTotal.value = result.total
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) logsLoading.value = false
  }
}

function searchLogs() {
  logsPage.value = 1
  loadLogs()
}

function resetLogFilters() {
  logFilters.q = ''
  logFilters.channel_id = null
  logFilters.status = ''
  logsPage.value = 1
  loadLogs()
}

function handleLogPageChange(value: number) {
  logsPage.value = value
  loadLogs()
}

function handleLogSizeChange(value: number) {
  logsPageSize.value = value
  savePageSize('notifications.logs', value)
  logsPage.value = 1
  loadLogs()
}

function statusTagType(value: string): TagType {
  if (value === 'success') return 'success'
  if (value === 'failed') return 'danger'
  if (value === 'pending') return 'warning'
  return 'info'
}

function statusLabel(value: string) {
  return { success: '发送成功', failed: '发送失败', pending: '发送中' }[value] || value || '-'
}

watch(activeTab, (tab) => {
  if (tab === 'channels') loadChannels()
  if (tab === 'logs') loadLogs()
})

// 通知渠道与发送记录变化时由 SSE 推送静默刷新当前标签页（发送中的记录随后续事件更新）
useRealtime(
  'notifications',
  () => {
    if (activeTab.value === 'channels') loadChannels(false)
    else loadLogs(false)
  },
  { debounceMs: 600 }
)

onMounted(() => {
  loadChannels()
  loadLogs()
})
</script>

<template>
  <!-- 根节点：标签页列表页采用单卡一体化工作台布局 -->
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 全局工具栏：左侧说明、右侧刷新按钮（各页签内保留独立筛选/操作） -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <span class="muted">支持邮件、Webhook、企业微信、钉钉、飞书等外部通知渠道，发送任务全部后台执行</span>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="() => { loadChannels(); loadLogs() }">刷新</el-button>
        </div>
      </div>

      <!-- 标签页：通知渠道 / 发送记录，内容区按工具栏 → 表格 → 底栏组织 -->
      <el-tabs v-model="activeTab" class="page-tabs">
        <el-tab-pane label="通知渠道" name="channels">
          <!-- 页签工具栏：新增渠道操作 -->
          <div class="wb-toolbar">
            <div class="wb-actions">
              <el-button type="primary" :icon="Plus" @click="openCreateChannel">新增渠道</el-button>
            </div>
          </div>
          <!-- 页签数据区：单卡内直线型表格，去掉外框与斑马纹 -->
          <div class="wb-table-wrap">
            <el-table v-loading="channelsLoading" :data="channels" height="100%">
              <el-table-column prop="name" label="渠道名称" min-width="150" />
              <el-table-column label="渠道类型" width="130">
                <template #default="{ row }">
                  <el-tag size="small" type="primary" effect="plain">{{ channelTypeLabel(row.channel_type) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="目标 / 配置" min-width="240" show-overflow-tooltip>
                <template #default="{ row }">{{ channelSummary(row) }}</template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="描述" min-width="160">
                <template #default="{ row }">{{ row.description || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="210">
                <template #default="{ row }">
                  <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
                  <div class="row-actions">
                    <el-button link type="primary" :disabled="!row.enabled" @click="openSendDialog(row)">发送消息</el-button>
                    <el-button link type="primary" @click="openEditChannel(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDeleteChannel(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无通知渠道" :image-size="72" />
              </template>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane label="发送记录" name="logs">
          <!-- 页签工具栏：筛选条件与查询 / 重置（统计文字移至底栏） -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <el-input v-model="logFilters.q" class="wb-filter-search" placeholder="搜索标题 / 渠道 / 内容" clearable :prefix-icon="Search" @keyup.enter="searchLogs" @clear="searchLogs" />
              <el-select v-model="logFilters.channel_id" placeholder="通知渠道" clearable @change="searchLogs">
                <el-option v-for="item in channels" :key="item.id" :label="item.name" :value="item.id" />
              </el-select>
              <el-select v-model="logFilters.status" placeholder="发送状态" clearable @change="searchLogs">
                <el-option label="发送成功" value="success" />
                <el-option label="发送失败" value="failed" />
                <el-option label="发送中" value="pending" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="searchLogs">查询</el-button>
              <el-button :icon="Refresh" @click="resetLogFilters">重置</el-button>
            </div>
          </div>
          <!-- 页签数据区：发送记录表格 -->
          <div class="wb-table-wrap">
            <el-table v-loading="logsLoading" :data="logs" height="100%">
              <el-table-column type="expand">
                <template #default="{ row }">
                  <div class="log-detail">
                    <div><strong>内容：</strong>{{ row.content }}</div>
                    <div v-if="row.response"><strong>响应：</strong>{{ row.response }}</div>
                    <div v-if="row.error" class="error-text"><strong>错误：</strong>{{ row.error }}</div>
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="发送时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column prop="channel_name" label="通知渠道" min-width="140" />
              <el-table-column label="渠道类型" width="120">
                <template #default="{ row }">{{ channelTypeLabel(row.channel_type) }}</template>
              </el-table-column>
              <el-table-column prop="title" label="标题" min-width="180" show-overflow-tooltip />
              <el-table-column label="状态" width="100">
                <template #default="{ row }">
                  <el-tag :type="statusTagType(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="created_by" label="发起人" width="100">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
              <el-table-column label="完成时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.finished_at) }}</template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无发送记录" :image-size="72" />
              </template>
            </el-table>
          </div>
          <!-- 底栏：左侧总数统计（原统计文字）、右侧分页保持原绑定 -->
          <div class="wb-footer">
            <span class="wb-footer-info">共 {{ logsTotal }} 条</span>
            <el-pagination
              v-model:current-page="logsPage"
              v-model:page-size="logsPageSize"
              :page-sizes="PAGE_SIZE_OPTIONS"
              :total="logsTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="handleLogPageChange"
              @size-change="handleLogSizeChange"
            />
          </div>
        </el-tab-pane>
      </el-tabs>
    </div>

    <el-dialog
      v-model="channelDialogVisible"
      :title="channelForm.id ? '编辑通知渠道' : '新增通知渠道'"
      width="640px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="channelFormRef" :model="channelForm" :rules="channelRules" label-width="120px">
        <el-form-item label="渠道名称" prop="name">
          <el-input v-model="channelForm.name" placeholder="请输入渠道名称" />
        </el-form-item>
        <el-form-item label="渠道类型">
          <el-select
            v-model="channelForm.channel_type"
            :disabled="!!channelForm.id"
            style="width: 100%"
            @change="handleChannelTypeChange"
          >
            <el-option v-for="item in channelTypeOptions" :key="item.value" :label="item.label" :value="item.value" />
          </el-select>
        </el-form-item>

        <template v-if="channelForm.channel_type === 'email'">
          <el-form-item label="SMTP 服务器">
            <el-input v-model="channelForm.config.smtp_host" placeholder="smtp.example.com" />
          </el-form-item>
          <el-form-item label="SMTP 端口">
            <el-input-number v-model="channelForm.config.smtp_port" :min="1" :max="65535" />
          </el-form-item>
          <el-form-item label="加密方式">
            <el-select v-model="channelForm.config.encryption" style="width: 100%">
              <el-option label="不加密" value="none" />
              <el-option label="SSL / TLS" value="ssl" />
              <el-option label="STARTTLS" value="starttls" />
            </el-select>
          </el-form-item>
          <el-form-item label="登录账号">
            <el-input v-model="channelForm.config.username" placeholder="可选" />
          </el-form-item>
          <el-form-item label="登录密码">
            <!-- 统一使用 MaskedPasswordInput：原生密码框语义且不显示查看按钮 -->
            <MaskedPasswordInput
              v-model="channelForm.config.password"
              :placeholder="channelHasSecrets.password ? '留空表示保持原密码' : '请输入 SMTP 密码'"
            />
          </el-form-item>
          <el-form-item label="发件人">
            <el-input v-model="channelForm.config.sender" placeholder="sender@example.com" />
          </el-form-item>
          <el-form-item label="收件人">
            <el-input v-model="channelForm.config.recipients" type="textarea" :rows="2" placeholder="多个邮箱用逗号分隔" />
          </el-form-item>
          <el-form-item label="主题前缀">
            <el-input v-model="channelForm.config.subject_prefix" placeholder="[NetAuto]" />
          </el-form-item>
        </template>

        <template v-else-if="channelForm.channel_type === 'webhook'">
          <el-form-item label="Webhook 地址">
            <el-input v-model="channelForm.config.url" placeholder="https://example.com/webhook" />
          </el-form-item>
          <el-form-item label="请求方法">
            <el-select v-model="channelForm.config.method" style="width: 100%">
              <el-option label="POST" value="POST" />
              <el-option label="PUT" value="PUT" />
            </el-select>
          </el-form-item>
          <el-form-item label="签名密钥">
            <MaskedPasswordInput
              v-model="channelForm.config.secret"
              :placeholder="channelHasSecrets.secret ? '留空表示保持原密钥' : '可选，用于请求签名'"
            />
          </el-form-item>
          <el-form-item label="自定义请求头">
            <el-input v-model="channelForm.config.headers" type="textarea" :rows="3" placeholder='JSON 对象，例如 {"X-Token": "abc"}' />
          </el-form-item>
        </template>

        <template v-else>
          <el-form-item label="机器人 Webhook">
            <el-input v-model="channelForm.config.webhook_url" :placeholder="channelHasSecrets.webhook_url ? '留空表示保持原地址' : '请输入机器人 Webhook 地址'" />
          </el-form-item>
          <template v-if="channelForm.channel_type === 'dingtalk' || channelForm.channel_type === 'feishu'">
            <el-form-item label="加签密钥">
              <MaskedPasswordInput
                v-model="channelForm.config.secret"
                :placeholder="channelHasSecrets.secret ? '留空表示保持原密钥' : '可选，机器人加签密钥'"
              />
            </el-form-item>
          </template>
          <el-form-item v-if="channelForm.channel_type === 'dingtalk'" label="@ 手机号">
            <el-input v-model="channelForm.config.at_mobiles" placeholder="多个手机号用逗号分隔，可选" />
          </el-form-item>
        </template>

        <el-form-item label="启用">
          <el-switch v-model="channelForm.enabled" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="channelForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="channelDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="channelSaving" @click="submitChannel">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="sendDialogVisible"
      title="发送通知消息"
      width="560px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="sendFormRef" :model="sendForm" :rules="sendRules" label-width="90px">
        <el-form-item label="通知渠道" prop="channel_id">
          <el-select v-model="sendForm.channel_id" placeholder="请选择通知渠道" style="width: 100%">
            <el-option
              v-for="item in channels.filter((c) => c.enabled)"
              :key="item.id"
              :label="item.name + '（' + channelTypeLabel(item.channel_type) + '）'"
              :value="item.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="标题" prop="title">
          <el-input v-model="sendForm.title" placeholder="请输入通知标题" />
        </el-form-item>
        <el-form-item label="内容" prop="content">
          <el-input v-model="sendForm.content" type="textarea" :rows="5" placeholder="请输入通知内容" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="sendDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="sendSaving" @click="submitSend">提交发送</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* 行操作按钮紧凑排列，统一由 gap 控制间距，避免相邻按钮 margin 叠加撑宽操作列 */
.row-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.row-actions .el-button {
  height: auto;
  margin-left: 0 !important;
  padding: 0;
  font-size: 13px;
}

.log-detail {
  padding: 8px 16px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  line-height: 1.6;
  word-break: break-all;
}

.error-text {
  color: var(--el-color-danger);
}
</style>
