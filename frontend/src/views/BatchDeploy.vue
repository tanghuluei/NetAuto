<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  checkBatchDeploy,
  createBatchDeploy,
  deleteBatchDeploy,
  downloadBatchDeployTargetLog,
  getBatchDeploy,
  getBatchDeploys,
  getBatchDeployTargetLog,
  getErrorMessage,
  updateBatchDeploy
} from '../api'
import {
  formatTime,
  type BatchDeployDetail,
  type BatchDeployTask,
  type DangerFinding
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import { DIALOG_PAGE_SIZE_OPTIONS, PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useSingleExpand } from '../utils/singleExpand'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'


const tasks = ref<BatchDeployTask[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('batch-deploy', 30, PAGE_SIZE_OPTIONS))
const statusFilter = ref('')
const loading = ref(false)
// 批量下发默认并发数与单任务上限（与后端默认值 / 校验上限 32 保持一致）
const DEFAULT_MAX_CONCURRENCY = 20
const MAX_BATCH_CONCURRENCY = 32

// 规范化下发并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32
function normalizeMaxConcurrency(value: unknown) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULT_MAX_CONCURRENCY
  return Math.min(Math.max(Math.round(number), 1), MAX_BATCH_CONCURRENCY)
}

function clampFormMaxConcurrency() {
  form.max_concurrency = normalizeMaxConcurrency(form.max_concurrency)
}

const formRef = ref<FormInstance>()
const submitting = ref(false)
const editTaskId = ref<number | null>(null)
const formVisible = ref(false)
const form = reactive({
  name: '',
  device_ids: [] as number[],
  rawConfig: '',
  max_concurrency: DEFAULT_MAX_CONCURRENCY,
  stop_on_error: true,
  backup_before_deploy: true
})

const rules = computed<FormRules>(() => ({
  name: [{ required: true, message: '请输入下发名称', trigger: [] }],
  device_ids: [{ type: 'array', required: true, message: '请选择目标设备', trigger: [] }]
}))

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<BatchDeployDetail | null>(null)
const targetPage = ref(1)
const targetPageSize = ref(readPageSize('batch-deploy-target', 20, DIALOG_PAGE_SIZE_OPTIONS))
const targetTotal = computed(() => detail.value?.targets?.length || 0)
const pagedTargets = computed(() => {
  const targets = detail.value?.targets || []
  const start = (targetPage.value - 1) * targetPageSize.value
  return targets.slice(start, start + targetPageSize.value)
})
const targetTableRef = ref()
const handleSingleExpand = useSingleExpand(targetTableRef)
// 执行日志按目标展开时按需加载，详情接口不再内联大块日志文本
const targetLogs = reactive<Record<number, string>>({})
const targetLogLoading = reactive<Record<number, boolean>>({})
const targetLogLoaded = reactive<Record<number, boolean>>({})

async function loadTargetLog(target: { id: number }) {
  if (!detail.value || targetLogLoaded[target.id] || targetLogLoading[target.id]) return
  targetLogLoading[target.id] = true
  try {
    targetLogs[target.id] = await getBatchDeployTargetLog(detail.value.id, target.id)
    targetLogLoaded[target.id] = true
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    targetLogLoading[target.id] = false
  }
}

function handleTargetExpandChange(row: any, expandedRows: any[]) {
  handleSingleExpand(row, expandedRows)
  if (Array.isArray(expandedRows) && expandedRows.some((item) => item?.id === row?.id)) {
    loadTargetLog(row)
  }
}

function resetTargetLogs() {
  for (const key of Object.keys(targetLogs)) delete targetLogs[Number(key)]
  for (const key of Object.keys(targetLogLoading)) delete targetLogLoading[Number(key)]
  for (const key of Object.keys(targetLogLoaded)) delete targetLogLoaded[Number(key)]
}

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

// 兼容旧日志：去掉 ------ 分隔线及以上的任务头信息
function logLines(log?: string) {
  const lines = (log || '').replace(/\r\n/g, '\n').split('\n')
  const separatorIndex = lines.findIndex((line) => /^-{3,}\s*$/.test(line))
  const content = separatorIndex >= 0 ? lines.slice(separatorIndex + 1) : lines
  while (content.length && !content[0].trim()) content.shift()
  while (content.length && !content[content.length - 1].trim()) content.pop()
  return content
}

function isLogCommand(line: string) {
  // 新日志命令以 "> " 开头；兼容旧日志带时间戳前缀的命令行
  return /^(?:\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]\s*)?> /.test(line.trimStart())
}

// 仅带时间戳的非命令错误 / 失败状态日志红色高亮；连接、备份等普通信息保持常规颜色
function isLogError(line: string) {
  const text = line.trimStart()
  if (!/^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\]/.test(text)) return false
  if (isLogCommand(line)) return false
  return /(失败|错误|异常|状态:\s*failed)/.test(text)
}

function taskPercent(task: BatchDeployTask) {
  if (!task.total) return 0
  return Math.min(
    100,
    Math.round(((task.succeeded || 0) + (task.failed || 0)) / task.total * 100)
  )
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
  } finally {
    if (showLoading) loading.value = false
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

function handleTargetSizeChange(value: number) {
  targetPageSize.value = value
  savePageSize('batch-deploy-target', value)
  targetPage.value = 1
}

function resetForm() {
  editTaskId.value = null
  Object.assign(form, {
    name: '',
    device_ids: [],
    rawConfig: '',
    max_concurrency: DEFAULT_MAX_CONCURRENCY,
    stop_on_error: true,
    backup_before_deploy: true
  })
  formRef.value?.clearValidate()
}

function openCreate() {
  resetForm()
  formVisible.value = true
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

  if (!form.rawConfig.trim()) {
    ElMessage.warning('请输入要下发的配置内容')
    return
  }

  // 提交前再次收敛并发数，避免手动输入越界值
  clampFormMaxConcurrency()
  const payload: Record<string, any> = {
    name: form.name.trim(),
    device_ids: form.device_ids,
    raw_config: form.rawConfig,
    max_concurrency: form.max_concurrency,
    stop_on_error: form.stop_on_error,
    backup_before_deploy: form.backup_before_deploy
  }
  const checkPayload = { raw_config: form.rawConfig }

  submitting.value = true
  try {
    // 高危命令检查已内置为默认行为，批量下发提交前始终检查并二次确认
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
      device_ids: (record.targets || [])
        .map((target) => target.device_id)
        .filter((value): value is number => value != null),
      rawConfig: record.raw_config || '',
      max_concurrency: normalizeMaxConcurrency(
        record.max_concurrency ?? DEFAULT_MAX_CONCURRENCY
      ),
      stop_on_error: record.stop_on_error,
      backup_before_deploy: record.backup_before_deploy !== false
    })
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
  targetPage.value = 1
  resetTargetLogs()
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
    // SSE 静默刷新失败不打断页面
  }
}

async function handleDelete(row: BatchDeployTask) {
  if (['pending', 'running', 'queued'].includes(row.status)) {
    ElMessage.warning('正在执行中的记录不允许删除，请等待执行结束')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定删除下发记录「${row.name}」吗？执行明细与日志会一并删除。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteBatchDeploy(row.id)
    ElMessage.success('下发记录已删除')
    if (detail.value?.id === row.id) {
      detailVisible.value = false
      detail.value = null
      resetTargetLogs()
    }
    await loadTasks()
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

// 批量下发任务与目标进度变化时由 SSE 推送静默刷新列表和已打开详情
useRealtime(
  'batch_deploy',
  async () => {
    await loadTasks(false)
    if (detailVisible.value && detail.value?.id != null) {
      await refreshDetail(detail.value.id)
    }
  },
  { debounceMs: 400 }
)

onMounted(() => {
  resetForm()
  loadTasks()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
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
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadTasks()">刷新</el-button>
          <el-button type="primary" :icon="Plus" @click="openCreate">新建下发</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹，窄屏横向滚动保持列宽 -->
      <div class="wb-table-wrap">
        <div class="batch-table-inner">
          <el-table
            v-loading="loading"
            :data="tasks"
            height="100%"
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
                >
                  <template #default>{{ taskPercent(row) }}%</template>
                </el-progress>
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
            <el-table-column label="操作" width="160">
              <template #default="{ row }">
                <!-- 行操作按钮紧凑排列，保持原按钮与事件不变 -->
                <div class="row-actions">
                  <el-button link type="primary" @click="openDetail(row)">详情</el-button>
                  <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
                </div>
              </template>
            </el-table-column>
            <!-- 空状态统一使用 el-empty -->
            <template #empty>
              <el-empty description="暂无下发记录" :image-size="72" />
            </template>
          </el-table>
        </div>
      </div>

      <!-- 底部：左侧记录统计、右侧分页 -->
      <div class="wb-footer">
        <span class="wb-footer-info">共 {{ total }} 条记录</span>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="PAGE_SIZE_OPTIONS"
          :total="total"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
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
        :model="form"
        :rules="rules"
        label-width="120px"
        @focusin="formRef?.clearValidate()"
      >
        <el-row :gutter="16">
          <el-col :span="24">
            <el-form-item label="名称" prop="name">
              <el-input v-model="form.name" placeholder="例如：接入交换机 NTP 配置" />
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item label="配置内容">
          <el-input
            v-model="form.rawConfig"
            type="textarea"
            :rows="16"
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
                :max="MAX_BATCH_CONCURRENCY"
                :step="1"
                step-strictly
                controls-position="right"
                style="width: 100%"
                @change="clampFormMaxConcurrency"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="失败即停">
              <el-switch v-model="form.stop_on_error" />
              <span class="switch-tip">设备命令报错时停止该设备后续命令</span>
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="16">
          <el-col :span="24">
            <el-form-item label="下发前自动备份">
              <el-switch v-model="form.backup_before_deploy" />
              <span class="switch-tip">下发前自动保存当前配置，便于后续核对</span>
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>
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

    <el-drawer
      v-model="detailVisible"
      title="下发详情"
      size="960px"
      class="batch-detail-drawer"
    >
      <div v-loading="detailLoading" class="detail-body">
        <template v-if="detail">
          <el-descriptions :column="3" border size="small" class="detail-summary">
            <el-descriptions-item label="名称" :span="2">{{ detail.name }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="statusInfo(detail.status).type" size="small">
                {{ statusInfo(detail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="进度">
              {{ detail.succeeded + detail.failed }} / {{ detail.total }}（{{ taskPercent(detail) }}%）
            </el-descriptions-item>
            <el-descriptions-item label="最大并发">{{ detail.max_concurrency }}</el-descriptions-item>
            <el-descriptions-item label="失败即停">{{ detail.stop_on_error ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="下发前自动备份">{{ detail.backup_before_deploy !== false ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="创建人">{{ detail.created_by || '-' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ formatTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="开始时间">{{ formatTime(detail.started_at) }}</el-descriptions-item>
            <el-descriptions-item label="结束时间">{{ formatTime(detail.finished_at) }}</el-descriptions-item>
            <el-descriptions-item label="消息" :span="3">{{ detail.message || '-' }}</el-descriptions-item>
          </el-descriptions>

          <div class="section-title">目标设备</div>
          <div class="target-table-wrap">
            <el-table
              ref="targetTableRef"
              :data="pagedTargets"
              row-key="id"
              height="100%"
              size="small"
              @expand-change="handleTargetExpandChange"
            >
              <el-table-column type="expand">
                <template #default="{ row }">
                  <div class="target-expand" v-loading="!!targetLogLoading[row.id]">
                    <div v-if="targetLogs[row.id]" class="expand-section">
                      <div class="expand-head">
                        <h4>执行日志</h4>
                        <el-button link type="primary" @click="downloadTargetLog(row)">
                          下载日志
                        </el-button>
                      </div>
                      <div class="pre-block log-view">
                        <div
                          v-for="(line, index) in logLines(targetLogs[row.id])"
                          :key="index"
                          :class="[
                            'log-line',
                            {
                              'log-command': isLogCommand(line),
                              'log-error': isLogError(line)
                            }
                          ]"
                        >
                          {{ line || ' ' }}
                        </div>
                      </div>
                    </div>
                    <el-empty
                      v-else-if="targetLogLoaded[row.id]"
                      description="暂无执行日志"
                      :image-size="50"
                    />
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="设备" min-width="150">
                <template #default="{ row }">{{ row.device_name || row.device_id }}</template>
              </el-table-column>
              <el-table-column label="设备IP" min-width="130">
                <template #default="{ row }">{{ row.device_ip || '-' }}</template>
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
              <template #empty>
                <el-empty description="暂无目标设备" :image-size="56" />
              </template>
            </el-table>
          </div>
          <div class="pagination target-pagination">
            <el-pagination
              v-model:current-page="targetPage"
              v-model:page-size="targetPageSize"
              :page-sizes="DIALOG_PAGE_SIZE_OPTIONS"
              :total="targetTotal"
              layout="total, sizes, prev, pager, next, jumper"
              @size-change="handleTargetSizeChange"
            />
          </div>
        </template>
        <el-empty v-else-if="!detailLoading" description="未获取到下发详情" />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* 表格外层横向滚动：窄屏下保持列宽不被压缩 */
.wb-table-wrap {
  overflow: auto;
}

.batch-table-inner {
  height: 100%;
  min-width: 940px;
}

.batch-table-inner :deep(.el-table) {
  height: 100%;
}

.batch-table-inner :deep(.el-table .cell) {
  padding: 0 12px;
}

/* 行操作按钮紧凑排列，统一使用 gap 控制间距 */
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

.card-header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 600;
}

.form-tip {
  margin-left: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.progress-text {
  font-size: 12px;
  margin-top: 4px;
}

.switch-tip {
  margin-left: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.batch-detail-drawer :deep(.el-drawer__body) {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.detail-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.detail-summary {
  flex-shrink: 0;
}

.section-title {
  flex-shrink: 0;
  margin: 12px 0 8px;
  font-size: 15px;
  font-weight: 600;
}

/* 目标设备表格占满剩余高度，分页固定在最底部 */
.target-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.target-table-wrap > .el-table {
  height: 100%;
}

.target-pagination {
  flex-shrink: 0;
  margin-top: 10px;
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
  color: var(--el-text-color-regular);
}

.log-view {
  /* 与设备管理执行命令一致：黑框随内容自适应高度，不出现内部滚动 */
  height: auto;
  max-height: none;
  overflow: visible;
  padding-top: 8px;
  padding-bottom: 8px;
}

.log-line {
  min-height: 1.6em;
  white-space: pre-wrap;
  word-break: break-all;
}

.log-command {
  color: #38bdf8;
  font-weight: 600;
}

.log-error {
  color: #f87171;
  font-weight: 600;
}
</style>
