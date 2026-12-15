<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  cancelBatchDeploy,
  checkBatchDeploy,
  createBatchDeploy,
  downloadBatchDeployTargetLog,
  getBatchDeploy,
  getBatchDeploys,
  getErrorMessage,
  getTemplate,
  getTemplates,
  retryBatchDeploy,
  updateBatchDeploy
} from '../api'
import {
  formatJson,
  formatTime,
  type BatchDeployDetail,
  type BatchDeployTask,
  type DangerFinding,
  type TemplateDetail,
  type TemplateItem
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import { useAppSettingsStore } from '../stores/appSettings'
import { readPageSize, savePageSize } from '../utils/pageSize'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const appSettings = useAppSettingsStore()

const tasks = ref<BatchDeployTask[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('batch-deploy', 20))
const statusFilter = ref('')
const loading = ref(false)
let refreshTimer: number | undefined

const templates = ref<TemplateItem[]>([])
const optionsLoading = ref(false)
const templateDetail = ref<TemplateDetail | null>(null)
const generatedConfig = ref('')
const versionLoading = ref(false)

const formRef = ref<FormInstance>()
const submitting = ref(false)
const editTaskId = ref<number | null>(null)
const formVisible = ref(false)
const form = reactive({
  name: '',
  mode: 'template' as 'template' | 'raw',
  template_id: undefined as number | undefined,
  device_ids: [] as number[],
  rawConfig: '',
  max_concurrency: 20,
  stop_on_error: true
})

const rules = computed<FormRules>(() => ({
  name: [{ required: true, message: '请输入下发名称', trigger: [] }],
  device_ids: [{ type: 'array', required: true, message: '请选择目标设备', trigger: [] }]
}))

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<BatchDeployDetail | null>(null)

const statusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  queued: { label: '排队中', type: 'info' },
  running: { label: '执行中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  failed: { label: '失败', type: 'danger' },
  partial: { label: '部分成功', type: 'warning' },
  cancelled: { label: '已取消', type: 'info' },
  skipped: { label: '已跳过', type: 'info' }
}

function statusInfo(status: string) {
  return statusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function taskPercent(task: BatchDeployTask) {
  if (!task.total) return 0
  return Math.min(
    100,
    Math.round(((task.succeeded || 0) + (task.failed || 0)) / task.total * 100)
  )
}

function clearRefreshTimer() {
  if (refreshTimer) {
    window.clearInterval(refreshTimer)
    refreshTimer = undefined
  }
}

function scheduleRefresh() {
  clearRefreshTimer()
  if (tasks.value.some((task) => ['pending', 'running'].includes(task.status))) {
    refreshTimer = window.setInterval(
      () => loadTasks(false),
      Math.max(1, appSettings.batchDeployPollInterval) * 1000
    )
  }
}

async function loadTasks(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const params: Record<string, any> = { page: page.value, page_size: pageSize.value }
    if (statusFilter.value) params.status = statusFilter.value
    const result = await getBatchDeploys(params)
    tasks.value = result.items
    total.value = result.total
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
    else clearRefreshTimer()
  } finally {
    if (showLoading) loading.value = false
    scheduleRefresh()
  }
}

function search() {
  page.value = 1
  loadTasks()
}

function resetFilters() {
  statusFilter.value = ''
  page.value = 1
  loadTasks()
}

function handlePageChange(value: number) {
  page.value = value
  loadTasks()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('batch-deploy', value)
  page.value = 1
  loadTasks()
}

async function loadOptions() {
  optionsLoading.value = true
  try {
    const templatePage = await getTemplates({ page_size: 500 })
    templates.value = templatePage.items
  } catch (error) {
    ElMessage.error(`模板列表加载失败：${getErrorMessage(error)}`)
  } finally {
    optionsLoading.value = false
  }
}

function resetForm() {
  editTaskId.value = null
  const now = new Date()
  Object.assign(form, {
    name: `批量下发 ${now.toLocaleString()}`,
    mode: 'template',
    template_id: undefined,
    device_ids: [],
    rawConfig: '',
    max_concurrency: appSettings.taskDefaultMaxConcurrency || 20,
    stop_on_error: appSettings.taskDefaultStopOnError
  })
  templateDetail.value = null
  generatedConfig.value = ''
  formRef.value?.clearValidate()
}

function openCreate() {
  resetForm()
  formVisible.value = true
}

async function handleTemplateChange(templateId: number | undefined) {
  templateDetail.value = null
  generatedConfig.value = ''
  if (!templateId) return
  versionLoading.value = true
  try {
    const result = await getTemplate(templateId)
    templateDetail.value = result
    generatedConfig.value = result.generated_config || ''
    if (!generatedConfig.value.trim()) {
      ElMessage.warning('该模板尚未生成配置，请先到配置生成页面生成配置')
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    versionLoading.value = false
  }
}

function dangerMessage(findings: DangerFinding[]) {
  const lines = findings
    .slice(0, 10)
    .map((item) => `第 ${item.line} 行 [${item.reason}] ${item.content}`)
  if (findings.length > 10) lines.push(`... 共 ${findings.length} 处`)
  return lines.join('\n')
}

async function submit() {
  if (!formRef.value || submitting.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }
  if (!form.device_ids.length) {
    ElMessage.warning('请至少选择一台目标设备')
    return
  }

  const payload: Record<string, any> = {
    name: form.name.trim(),
    device_ids: form.device_ids,
    max_concurrency: form.max_concurrency,
    stop_on_error: form.stop_on_error
  }
  let checkPayload: Record<string, any>

  if (form.mode === 'template') {
    if (!form.template_id) {
      if (!generatedConfig.value.trim()) {
        ElMessage.warning('请选择配置模板')
        return
      }
      checkPayload = { raw_config: generatedConfig.value }
      payload.raw_config = generatedConfig.value
    } else {
      if (!generatedConfig.value.trim()) {
        ElMessage.error('该模板尚未生成配置，请先到配置生成页面生成配置')
        return
      }
      checkPayload = { template_id: form.template_id }
      payload.template_id = form.template_id
      payload.raw_config = ''
    }
  } else {
    if (!form.rawConfig.trim()) {
      ElMessage.warning('请输入要下发的原始配置')
      return
    }
    checkPayload = { raw_config: form.rawConfig }
    payload.raw_config = form.rawConfig
    payload.version_id = null
    payload.variables = {}
  }

  submitting.value = true
  try {
    if (appSettings.dangerCheckEnabled) {
      const result = await checkBatchDeploy(checkPayload)
      if (result.findings?.length) {
        try {
          await ElMessageBox.confirm(
            `检测到以下高危命令：\n\n${dangerMessage(result.findings)}\n\n确认继续下发？`,
            '高危命令确认',
            { type: 'warning', confirmButtonText: '确认下发', cancelButtonText: '取消' }
          )
        } catch {
          return
        }
      }
    }

    if (editTaskId.value != null) {
      await updateBatchDeploy(editTaskId.value, payload)
      ElMessage.success('已保存并重新开始下发')
    } else {
      await createBatchDeploy(payload)
      ElMessage.success('已开始下发')
    }
    resetForm()
    formVisible.value = false
    page.value = 1
    await loadTasks()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    submitting.value = false
  }
}

async function openEdit(row: BatchDeployTask) {
  if (['pending', 'running', 'queued'].includes(row.status)) {
    ElMessage.warning('正在执行中的记录不允许编辑，请等待结束或先取消')
    return
  }
  try {
    const record = await getBatchDeploy(row.id)
    editTaskId.value = record.id
    Object.assign(form, {
      name: record.name,
      mode: 'raw',
      template_id: undefined,
      device_ids: (record.targets || [])
        .map((target) => target.device_id)
        .filter((value): value is number => value != null),
      rawConfig: record.raw_config || '',
      max_concurrency: record.max_concurrency,
      stop_on_error: record.stop_on_error
    })
    templateDetail.value = null
    generatedConfig.value = record.raw_config || ''
    formRef.value?.clearValidate()
    formVisible.value = true
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function openDetail(row: BatchDeployTask) {
  detailVisible.value = true
  detailLoading.value = true
  detail.value = null
  try {
    detail.value = await getBatchDeploy(row.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    detailLoading.value = false
  }
}

async function refreshDetail(id: number) {
  try {
    detail.value = await getBatchDeploy(id)
  } catch {
    // 轮询期间的静默失败不打断页面
  }
}

async function handleCancel(row: BatchDeployTask) {
  try {
    await ElMessageBox.confirm(
      `确定取消下发「${row.name}」吗？正在执行的目标可能无法立即停止。`,
      '取消下发',
      { type: 'warning', confirmButtonText: '取消下发', cancelButtonText: '返回' }
    )
    await cancelBatchDeploy(row.id)
    ElMessage.success('已发送取消请求')
    loadTasks(false)
    if (detail.value?.id === row.id) refreshDetail(row.id)
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function handleRetry(row: BatchDeployTask) {
  try {
    await ElMessageBox.confirm(
      `确定重试「${row.name}」吗？将重新下发到失败或跳过的目标设备。`,
      '重试下发',
      { type: 'warning', confirmButtonText: '重试', cancelButtonText: '取消' }
    )
    await retryBatchDeploy(row.id)
    ElMessage.success('已提交重试')
    loadTasks(false)
    if (detail.value?.id === row.id) refreshDetail(row.id)
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function downloadTargetLog(row: { id: number }) {
  if (!detail.value) return
  try {
    await downloadBatchDeployTargetLog(detail.value.id, row.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

onMounted(async () => {
  await appSettings.load()
  loadOptions()
  resetForm()
  loadTasks()
})

onUnmounted(clearRefreshTimer)
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div class="header-filters">
        <el-select
          v-model="statusFilter"
          placeholder="下发状态"
          clearable
          @change="search"
          @clear="search"
        >
          <el-option label="等待中" value="pending" />
          <el-option label="执行中" value="running" />
          <el-option label="成功" value="success" />
          <el-option label="失败" value="failed" />
          <el-option label="部分成功" value="partial" />
          <el-option label="已取消" value="cancelled" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadTasks()">刷新</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreate">新建下发</el-button>
      </div>
    </div>

        <el-dialog
      v-model="formVisible"
      :title="editTaskId != null ? `编辑并重新下发 #${editTaskId}` : '新建批量下发'"
      width="820px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="formRef"
        v-loading="optionsLoading"
        :model="form"
        :rules="rules"
        label-width="96px"
        @focusin="formRef?.clearValidate()"
      >
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="名称" prop="name">
              <el-input v-model="form.name" placeholder="例如：接入交换机 NTP 配置" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="配置来源">
              <el-radio-group v-model="form.mode">
                <el-radio-button value="template">已生成配置</el-radio-button>
                <el-radio-button value="raw">原始配置</el-radio-button>
              </el-radio-group>
            </el-form-item>
          </el-col>
        </el-row>

        <template v-if="form.mode === 'template' && editTaskId == null">
          <el-form-item label="配置模板">
            <el-select
              v-model="form.template_id"
              placeholder="请选择模板"
              filterable
              style="width: 100%"
              @change="handleTemplateChange"
            >
              <el-option
                v-for="item in templates"
                :key="item.id"
                :label="`${item.name}（${item.vendor}）${item.has_generated_config ? '' : ' - 未生成配置'}`"
                :value="item.id"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="已生成配置">
            <el-input
              :model-value="generatedConfig"
              type="textarea"
              :rows="8"
              readonly
              :placeholder="
                versionLoading
                  ? '正在读取配置...'
                  : '该模板尚未生成配置，请先到配置生成页面生成配置'
              "
            />
          </el-form-item>
        </template>

        <el-form-item v-else label="原始配置">
          <el-input
            v-model="form.rawConfig"
            type="textarea"
            :rows="8"
            placeholder="直接输入要下发的配置，每行一条。高危命令会在提交前二次确认。"
          />
        </el-form-item>

        <el-form-item label="目标设备" prop="device_ids">
          <DevicePicker v-model="form.device_ids" />
        </el-form-item>

        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="最大并发">
              <el-input-number
                v-model="form.max_concurrency"
                :min="1"
                :max="200"
                style="width: 100%"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="失败即停">
              <el-switch v-model="form.stop_on_error" />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>
      <div class="form-tip">创建后立即执行，可在下方列表实时查看每台设备的进度与日志。</div>
      <template #footer>
        <el-button @click="formVisible = false">取消</el-button>
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="submitting"
          @click="submit"
        >
          {{ editTaskId != null ? '保存并重新下发' : '开始下发' }}
        </el-button>
      </template>
    </el-dialog>

    <el-card shadow="never">
      <template #header>
        <span class="card-header">下发记录</span>
      </template>
      <el-table
        v-loading="loading"
        :data="tasks"
        border
        stripe
        empty-text="暂无下发记录"
      >
        <el-table-column prop="name" label="名称" min-width="180" show-overflow-tooltip />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="statusInfo(row.status).type" size="small">
              {{ statusInfo(row.status).label }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" min-width="210">
          <template #default="{ row }">
            <el-progress
              :percentage="taskPercent(row)"
              :stroke-width="8"
              :status="row.failed ? 'exception' : undefined"
            />
            <div class="muted progress-text">
              成功 {{ row.succeeded }} · 失败 {{ row.failed }} · 跳过 {{ row.skipped }} / 共 {{ row.total }}
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="created_by" label="创建人" width="110">
          <template #default="{ row }">{{ row.created_by || '-' }}</template>
        </el-table-column>
        <el-table-column label="创建时间" min-width="165">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetail(row)">详情</el-button>
            <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button
              v-if="['running', 'pending', 'queued'].includes(row.status)"
              link
              type="warning"
              @click="handleCancel(row)"
            >
              取消
            </el-button>
            <el-button
              v-if="['failed', 'partial', 'cancelled'].includes(row.status)"
              link
              type="primary"
              @click="handleRetry(row)"
            >
              重试
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[10, 20, 50]"
          :total="total"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
      </div>
    </el-card>

    <el-drawer v-model="detailVisible" title="下发详情" size="960px">
      <div v-loading="detailLoading" class="detail-body">
        <template v-if="detail">
          <el-descriptions :column="3" border size="small">
            <el-descriptions-item label="名称" :span="2">{{ detail.name }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="statusInfo(detail.status).type" size="small">
                {{ statusInfo(detail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="进度">
              {{ detail.succeeded + detail.failed }} / {{ detail.total }}
            </el-descriptions-item>
            <el-descriptions-item label="最大并发">{{ detail.max_concurrency }}</el-descriptions-item>
            <el-descriptions-item label="失败即停">{{ detail.stop_on_error ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="创建人">{{ detail.created_by || '-' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ formatTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="开始时间">{{ formatTime(detail.started_at) }}</el-descriptions-item>
            <el-descriptions-item label="结束时间">{{ formatTime(detail.finished_at) }}</el-descriptions-item>
            <el-descriptions-item label="消息" :span="3">{{ detail.message || '-' }}</el-descriptions-item>
            <el-descriptions-item label="变量" :span="3">
              <span class="mono">{{ formatJson(detail.variables) }}</span>
            </el-descriptions-item>
          </el-descriptions>

          <div class="section-title">目标设备</div>
          <el-table :data="detail.targets" border size="small" empty-text="暂无目标设备">
            <el-table-column type="expand">
              <template #default="{ row }">
                <div class="target-expand">
                  <div v-if="row.message" class="expand-section">
                    <h4>消息</h4>
                    <pre class="pre-block">{{ row.message }}</pre>
                  </div>
                  <div v-if="row.diff" class="expand-section">
                    <h4>配置差异</h4>
                    <pre class="pre-block">{{ row.diff }}</pre>
                  </div>
                  <div v-if="row.rendered_config" class="expand-section">
                    <h4>渲染配置</h4>
                    <pre class="pre-block">{{ row.rendered_config }}</pre>
                  </div>
                  <div v-if="row.log" class="expand-section">
                    <div class="expand-head">
                      <h4>执行日志</h4>
                      <el-button link type="primary" @click="downloadTargetLog(row)">
                        下载日志
                      </el-button>
                    </div>
                    <pre class="pre-block">{{ row.log }}</pre>
                  </div>
                  <el-empty
                    v-if="!row.message && !row.diff && !row.rendered_config && !row.log"
                    description="暂无更多信息"
                    :image-size="50"
                  />
                </div>
              </template>
            </el-table-column>
            <el-table-column label="设备" min-width="150">
              <template #default="{ row }">{{ row.device_name || row.device_id }}</template>
            </el-table-column>
            <el-table-column label="状态" width="100">
              <template #default="{ row }">
                <el-tag :type="statusInfo(row.status).type" size="small">
                  {{ statusInfo(row.status).label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="message" label="消息" min-width="220" show-overflow-tooltip>
              <template #default="{ row }">{{ row.message || '-' }}</template>
            </el-table-column>
            <el-table-column label="开始时间" min-width="160">
              <template #default="{ row }">{{ formatTime(row.started_at) }}</template>
            </el-table-column>
            <el-table-column label="结束时间" min-width="160">
              <template #default="{ row }">{{ formatTime(row.finished_at) }}</template>
            </el-table-column>
          </el-table>
        </template>
        <el-empty v-else-if="!detailLoading" description="未获取到下发详情" />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.mb-16 {
  margin-bottom: 10px;
}

.card-header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 600;
}

.card-header {
  font-weight: 600;
}

.form-tip {
  margin-left: 12px;
  font-size: 12px;
  color: #909399;
}

.progress-text {
  font-size: 12px;
  margin-top: 4px;
}

.detail-body {
  min-height: 200px;
}

.section-title {
  margin: 12px 0 8px;
  font-size: 15px;
  font-weight: 600;
}

.target-expand {
  padding: 4px 16px 8px;
}

.expand-section {
  margin-bottom: 12px;
}

.expand-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.expand-section h4 {
  margin: 0 0 6px;
  font-size: 13px;
  color: #606266;
}
</style>
