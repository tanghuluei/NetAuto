<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Monitor } from '@element-plus/icons-vue'
import {
  deployNetworkRequest,
  getErrorMessage,
  getNetworkDeployTask,
  previewNetworkDeploy,
  undoNetworkRequest
} from '../../api'
import type {
  NetworkDeployPreview,
  NetworkDeployResult,
  NetworkDeployTask,
  NetworkModule
} from '../../types'

// action=deploy 为下发确认；action=undo 为独立撤销确认（成功后工单才允许删除）
const props = withDefaults(
  defineProps<{ module: NetworkModule; action?: 'deploy' | 'undo' }>(),
  { action: 'deploy' }
)
const visible = defineModel<boolean>({ default: false })
const emit = defineEmits<{ (e: 'success'): void }>()

// 任务终态：轮询到终态后停止并提示最终结果
const TERMINAL_STATUSES = ['success', 'partial', 'failed', 'cancelled']
// 任务状态中文映射（与后端任务表状态保持一致）
const TASK_STATUS_LABELS: Record<string, string> = {
  pending: '等待执行',
  queued: '排队中',
  running: '执行中',
  success: '成功',
  partial: '部分成功',
  failed: '失败',
  cancelled: '已取消'
}

const recordId = ref<number | null>(null)
const loading = ref(false)
const deploying = ref(false)
const preview = ref<NetworkDeployPreview | null>(null)
const results = ref<NetworkDeployResult[]>([])
const error = ref('')
const taskStatus = ref('')
const taskMessage = ref('')
const taskId = ref<number | null>(null)

// 轮询保护：连续失败达到上限或遇到鉴权/资源类 4xx 时停止，避免无限请求
const MAX_POLL_FAILURES = 5
const STOP_POLL_STATUSES = [400, 401, 403, 404, 405, 409, 410, 422]

let pollTimer: number | undefined
let pollToken = 0
let pollFailures = 0

const moduleLabel = computed(() => {
  if (props.module === 'mac_whitelist') return 'MAC白名单'
  if (props.module === 'ip_binding') return 'IP-MAC绑定'
  return '国际网权限'
})

const isUndo = computed(() => props.action === 'undo')
const actionLabel = computed(() => (isUndo.value ? '撤销' : '下发'))
const dialogTitle = computed(() =>
  isUndo.value
    ? `撤销确认 - ${moduleLabel.value}命令预览`
    : `下发确认 - ${moduleLabel.value}命令预览`
)

function taskStatusLabel(status: string): string {
  return TASK_STATUS_LABELS[status] || status || '-'
}

function isTerminal(status: string): boolean {
  return TERMINAL_STATUSES.includes(status)
}

function stopPolling() {
  pollToken += 1
  pollFailures = 0
  if (pollTimer !== undefined) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

/** 提取后端返回的 HTTP 状态码（网络异常 / 超时返回 undefined） */
function errorStatus(error: unknown): number | undefined {
  const status = (error as { response?: { status?: unknown } } | null)?.response?.status
  return typeof status === 'number' ? status : undefined
}

/** 打开弹窗并加载预览；父页面通过 ref.open(id) 调用 */
function open(id: number) {
  stopPolling()
  recordId.value = id
  preview.value = null
  results.value = []
  error.value = ''
  taskStatus.value = ''
  taskMessage.value = ''
  taskId.value = null
  deploying.value = false
  visible.value = true
}

async function loadPreview() {
  if (!recordId.value) return
  loading.value = true
  error.value = ''
  try {
    preview.value = await previewNetworkDeploy(props.module, recordId.value, props.action)
  } catch (e) {
    error.value = getErrorMessage(e)
  } finally {
    loading.value = false
  }
}

function applyTask(task: NetworkDeployTask) {
  taskStatus.value = task.status || ''
  taskMessage.value = task.message || ''
  results.value = task.results || []
}

function finishTask(task: NetworkDeployTask) {
  stopPolling()
  deploying.value = false
  applyTask(task)
  if (task.status === 'success') {
    ElMessage.success(task.message || `${actionLabel.value}成功`)
  } else {
    ElMessage.error(task.message || `${actionLabel.value}失败`)
  }
  emit('success')
}

async function pollTask(token: number, currentTaskId: number) {
  try {
    const task = await getNetworkDeployTask(currentTaskId)
    if (token !== pollToken) return
    pollFailures = 0
    // 轮询恢复成功时清除上一次瞬时失败留下的错误提示
    error.value = ''
    applyTask(task)
    if (isTerminal(task.status)) {
      finishTask(task)
      return
    }
  } catch (e) {
    if (token !== pollToken) return
    error.value = getErrorMessage(e)
    const status = errorStatus(e)
    if (status && STOP_POLL_STATUSES.includes(status)) {
      // 401/403/404 等错误重试也不会恢复，立即停止轮询并提示
      stopPolling()
      deploying.value = false
      ElMessage.error(error.value)
      return
    }
    pollFailures += 1
    if (pollFailures >= MAX_POLL_FAILURES) {
      stopPolling()
      deploying.value = false
      ElMessage.error(`查询任务状态连续失败 ${MAX_POLL_FAILURES} 次，已停止轮询：${error.value}`)
      return
    }
  }
  if (token !== pollToken) return
  pollTimer = window.setTimeout(() => pollTask(token, currentTaskId), 1500)
}

async function doDeploy() {
  if (!recordId.value || deploying.value) return
  deploying.value = true
  error.value = ''
  results.value = []
  taskStatus.value = ''
  taskMessage.value = ''
  stopPolling()
  try {
    const data = isUndo.value
      ? await undoNetworkRequest(props.module, recordId.value)
      : await deployNetworkRequest(props.module, recordId.value)
    taskMessage.value = data.message || ''
    taskStatus.value = data.task?.status || data.status || ''
    if (data.task) applyTask(data.task)
    if (!data.task_id) {
      // 未返回任务信息时按兼容逻辑直接展示结果
      results.value = data.results || []
      deploying.value = false
      ElMessage.success(data.message || `${actionLabel.value}完成`)
      emit('success')
      return
    }
    taskId.value = data.task_id
    const current = data.task
    if (current && isTerminal(current.status)) {
      finishTask(current)
      return
    }
    // 后台任务已提交：轮询任务状态与目标结果，不阻塞弹窗
    const token = pollToken
    pollTimer = window.setTimeout(() => pollTask(token, data.task_id as number), 800)
  } catch (e) {
    error.value = getErrorMessage(e)
    ElMessage.error(error.value)
    deploying.value = false
  }
}

watch(visible, (value) => {
  if (!value) stopPolling()
})

onBeforeUnmount(stopPolling)

defineExpose({ open })
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="dialogTitle"
    width="760px"
    top="6vh"
    destroy-on-close
    :close-on-click-modal="false"
    @open="loadPreview"
  >
    <div v-loading="loading">
      <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" class="mb12" />
      <template v-if="preview">
        <el-descriptions :column="2" size="small" border class="mb12">
          <el-descriptions-item label="工单ID">#{{ preview.item.id }}</el-descriptions-item>
          <el-descriptions-item label="目标设备数">{{ preview.commands?.length || 0 }}</el-descriptions-item>
          <template v-if="module === 'ip_binding'">
            <el-descriptions-item label="IP / MAC">
              {{ preview.item.ip_address }} / {{ preview.item.mac_address }}
            </el-descriptions-item>
            <el-descriptions-item label="DHCP服务器">
              {{ preview.dhcp_config?.server_name || '-' }} (Scope: {{ preview.dhcp_config?.scope_id || '-' }})
            </el-descriptions-item>
          </template>
          <template v-else>
            <el-descriptions-item label="MAC">{{ preview.item.mac_address }}</el-descriptions-item>
            <el-descriptions-item label="WiFi">{{ preview.item.wifi_name }}</el-descriptions-item>
          </template>
        </el-descriptions>

        <div v-for="devCmds in preview.commands" :key="devCmds.device_id" class="dev-cmd-block">
          <div class="dev-cmd-title">
            <el-icon><Monitor /></el-icon>
            {{ devCmds.device_name }} ({{ devCmds.management_ip }})
          </div>
          <div
            v-for="(c, cmdIndex) in devCmds.commands"
            :key="`${c.template_name}-${cmdIndex}`"
            class="cmd-block"
          >
            <div class="cmd-tpl">{{ c.template_name }}</div>
            <pre class="cmd-content">{{ c.command }}</pre>
          </div>
        </div>
      </template>

      <el-alert
        v-if="deploying"
        type="info"
        show-icon
        :closable="false"
        class="mb12"
        :title="`${actionLabel}任务 #${taskId ?? '-'} 已提交后台执行，当前状态：${taskStatusLabel(taskStatus || 'pending')}`"
      />
      <el-alert
        v-else-if="taskMessage"
        :type="taskStatus === 'success' ? 'success' : taskStatus === 'partial' ? 'warning' : 'error'"
        show-icon
        :closable="false"
        class="mb12"
        :title="taskMessage"
      />

      <div v-if="results.length" class="result-block">
        <el-divider content-position="left">{{ actionLabel }}结果</el-divider>
        <el-table :data="results" size="small" border>
          <el-table-column prop="device_name" label="设备" min-width="150" show-overflow-tooltip />
          <el-table-column prop="template_name" label="模板" min-width="110" show-overflow-tooltip />
          <el-table-column label="结果" width="90" align="center">
            <template #default="{ row }">
              <el-tag :type="row.status === 'success' ? 'success' : 'danger'" size="small">
                {{ row.status === 'success' ? '成功' : '失败' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="message" label="回显/错误" min-width="220" show-overflow-tooltip />
        </el-table>
      </div>
    </div>
    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button type="primary" :loading="deploying" :disabled="!preview || deploying" @click="doDeploy">
        {{ deploying ? `${actionLabel}中...` : `确认${actionLabel}` }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mb12 {
  margin-bottom: 12px;
}

.dev-cmd-block {
  margin-bottom: 14px;
}

.dev-cmd-title {
  font-weight: 600;
  color: var(--el-text-color-primary);
  margin-bottom: 6px;
  display: flex;
  align-items: center;
  gap: 6px;
}

.cmd-block {
  margin-bottom: 8px;
}

.cmd-tpl {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  margin-bottom: 2px;
}

.cmd-content {
  background: #1e1e28;
  color: #d4d4d4;
  padding: 10px 12px;
  border-radius: 6px;
  font-size: 12px;
  line-height: 1.6;
  margin: 0;
  white-space: pre-wrap;
  word-break: break-all;
}

.result-block {
  margin-top: 8px;
}
</style>
