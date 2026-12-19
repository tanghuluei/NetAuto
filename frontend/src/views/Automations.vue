<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  createSchedule,
  deleteSchedule,
  getCollectors,
  getErrorMessage,
  getScheduleRuns,
  getSchedules,
  runSchedule,
  updateSchedule
} from '../api'
import {
  formatTime,
  type Collector,
  type Schedule,
  type ScheduleRun
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import { readPageSize, savePageSize } from '../utils/pageSize'
import { useSingleExpand } from '../utils/singleExpand'
import { useAutoRefresh } from '../utils/useAutoRefresh'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const loading = ref(false)
const schedules = ref<Schedule[]>([])
const collectors = ref<Collector[]>([])

// 自动任务接口未分页，查询条件在前端对已加载列表过滤
const filterKeyword = ref('')
const filterKind = ref('')
const appliedKeyword = ref('')
const appliedKind = ref('')

const filteredSchedules = computed(() => {
  const keyword = appliedKeyword.value.trim().toLowerCase()
  return schedules.value.filter((item) => {
    // 历史数据的自动巡检 kind 为 collector，筛选时与 inspect 视为同一类型
    const kind = item.kind === 'collector' ? 'inspect' : item.kind
    if (appliedKind.value && kind !== appliedKind.value) return false
    if (!keyword) return true
    return item.name.toLowerCase().includes(keyword)
  })
})

function search() {
  appliedKeyword.value = filterKeyword.value
  appliedKind.value = filterKind.value
}

function resetFilters() {
  filterKeyword.value = ''
  filterKind.value = ''
  appliedKeyword.value = ''
  appliedKind.value = ''
}

const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const saving = ref(false)
const formRef = ref<FormInstance>()
const form = reactive({
  id: null as number | null,
  name: '',
  kind: 'backup' as 'backup' | 'inspect' | 'save' | 'transfer_cleanup',
  collector_ids: [] as number[],
  device_ids: [] as number[],
  cron: '0 2 * * *',
  enabled: true,
  retention_days: 3
})

const kindOptions = [
  { label: '自动备份', value: 'backup' },
  { label: '自动巡检', value: 'inspect' },
  { label: '自动保存', value: 'save' },
  { label: '传输文件清理', value: 'transfer_cleanup' }
]

const rules: FormRules = {
  name: [{ required: true, message: '请输入任务名称', trigger: [] }],
  kind: [{ required: true, message: '请选择任务类型', trigger: [] }],
  cron: [{ required: true, message: '请输入 cron 表达式', trigger: [] }]
}

const kindMap: Record<string, { label: string; type: TagType }> = {
  backup: { label: '自动备份', type: 'primary' },
  inspect: { label: '自动巡检', type: 'warning' },
  collector: { label: '自动巡检', type: 'warning' },
  save: { label: '自动保存', type: 'success' },
  transfer_cleanup: { label: '传输文件清理', type: 'info' }
}

const statusMap: Record<string, { label: string; type: TagType }> = {
  running: { label: '执行中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  partial: { label: '部分成功', type: 'warning' },
  failed: { label: '失败', type: 'danger' }
}

const runsVisible = ref(false)
const runsLoading = ref(false)
const runsTarget = ref<Schedule | null>(null)
const runs = ref<ScheduleRun[]>([])
const runsTotal = ref(0)
const runsPage = ref(1)
const runsPageSize = ref(readPageSize('automations.runs', 10))
const runsTableRef = ref()
const handleRunsExpandChange = useSingleExpand(runsTableRef)
const runningId = ref<number | null>(null)

function kindInfo(kind: string) {
  return kindMap[kind] || { label: kind, type: 'info' as TagType }
}

function statusInfo(status: string) {
  return statusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function collectorNames(ids: number[] | undefined) {
  const list = ids || []
  if (!list.length) return '-'
  return list
    .map((id) => collectors.value.find((item) => item.id === id)?.name || `采集模板 #${id}`)
    .join('、')
}

// 运行记录完成百分比：以已处理（成功 + 失败）数占比计算，无目标且成功的任务视为 100%
function runPercent(run: { total?: number; succeeded?: number; failed?: number; status?: string }) {
  if (!run.total) return run.status === 'success' ? 100 : 0
  return Math.min(
    100,
    Math.round((((run.succeeded || 0) + (run.failed || 0)) / run.total) * 100)
  )
}

function targetText(row: Schedule) {
  // 传输文件清理面向全部传输任务，不选择目标设备
  if (row.kind === 'transfer_cleanup') return '全部传输任务'
  return row.device_ids?.length ? `设备 ${row.device_ids.length} 台` : '未设置'
}

async function loadAll(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const [schedulePage, collectorPage] = await Promise.all([
      getSchedules(),
      getCollectors()
    ])
    schedules.value = schedulePage.items
    collectors.value = collectorPage.items
  } catch (error) {
    if (showLoading) {
      schedules.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

function openCreate() {
  Object.assign(form, {
    id: null,
    name: '',
    kind: 'backup',
    collector_ids: [],
    device_ids: [],
    cron: '0 2 * * *',
    enabled: true,
    retention_days: 3
  })
  dialogMode.value = 'create'
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function openEdit(row: Schedule) {
  Object.assign(form, {
    id: row.id,
    name: row.name,
    kind:
      row.kind === 'collector'
        ? 'inspect'
        : (row.kind as 'backup' | 'inspect' | 'save' | 'transfer_cleanup'),
    collector_ids: [...(row.collector_ids || [])],
    device_ids: [...(row.device_ids || [])],
    cron: row.cron,
    enabled: row.enabled,
    retention_days: row.retention_days ?? 3
  })
  dialogMode.value = 'edit'
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

async function submitForm() {
  if (!formRef.value || saving.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }
  if (form.kind !== 'transfer_cleanup' && !form.device_ids.length) {
    ElMessage.warning('请至少选择一台目标设备')
    return
  }
  if (form.kind === 'inspect' && !form.collector_ids.length) {
    ElMessage.warning('自动巡检必须至少选择一个采集模板')
    return
  }

  const payload = {
    name: form.name.trim(),
    kind: form.kind,
    collector_ids: form.kind === 'inspect' ? form.collector_ids : [],
    device_ids: form.kind === 'transfer_cleanup' ? [] : form.device_ids,
    cron: form.cron.trim(),
    enabled: form.enabled,
    retention_days: form.retention_days
  }

  saving.value = true
  try {
    if (form.id) {
      await updateSchedule(form.id, payload)
      ElMessage.success('自动任务已更新')
    } else {
      await createSchedule(payload)
      ElMessage.success('自动任务已创建')
    }
    dialogVisible.value = false
    loadAll()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function toggleEnabled(row: Schedule) {
  try {
    await updateSchedule(row.id, {
      name: row.name,
      kind: row.kind === 'collector' ? 'inspect' : row.kind,
      collector_ids: row.collector_ids || [],
      device_ids: row.device_ids || [],
      cron: row.cron,
      enabled: row.enabled,
      retention_days: row.retention_days ?? 3
    })
    ElMessage.success(row.enabled ? '已启用' : '已停用')
  } catch (error) {
    row.enabled = !row.enabled
    ElMessage.error(getErrorMessage(error))
  }
}

async function runNow(row: Schedule) {
  try {
    await ElMessageBox.confirm(
      `确定立即执行自动任务「${row.name}」吗？`,
      '立即执行',
      { type: 'warning', confirmButtonText: '执行', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  runningId.value = row.id
  try {
    const result = await runSchedule(row.id)
    if (result.run.status === 'success') {
      ElMessage.success(result.run.message || '执行完成')
    } else {
      ElMessage.warning(result.run.message || '执行完成，存在失败设备')
    }
    loadAll()
    if (runsVisible.value && runsTarget.value?.id === row.id) {
      loadRuns(row)
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    runningId.value = null
  }
}

async function loadRuns(row: Schedule, showLoading = true) {
  if (showLoading) runsLoading.value = true
  try {
    const result = await getScheduleRuns(row.id, {
      page: runsPage.value,
      page_size: runsPageSize.value
    })
    runs.value = result.items
    runsTotal.value = result.total
  } catch (error) {
    if (showLoading) {
      runs.value = []
      runsTotal.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) runsLoading.value = false
  }
}

async function openRuns(row: Schedule) {
  runsTarget.value = row
  runsPage.value = 1
  runsVisible.value = true
  await loadRuns(row)
}

function handleRunsPage(value: number) {
  runsPage.value = value
  if (runsTarget.value) loadRuns(runsTarget.value)
}

function handleRunsSize(value: number) {
  runsPageSize.value = value
  savePageSize('automations.runs', value)
  runsPage.value = 1
  if (runsTarget.value) loadRuns(runsTarget.value)
}

async function handleDelete(row: Schedule) {
  try {
    await ElMessageBox.confirm(
      `确定删除自动任务「${row.name}」吗？删除后不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteSchedule(row.id)
    ElMessage.success('删除成功')
    loadAll()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

onMounted(() => {
  loadAll()
})

// 仅当前页面可见时每 5 秒静默刷新任务列表；运行记录抽屉打开时同步刷新运行记录
useAutoRefresh(async () => {
  if (loading.value) return
  await loadAll(false)
  if (runsVisible.value && runsTarget.value) {
    await loadRuns(runsTarget.value, false)
  }
})
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div class="header-filters">
        <el-input
          v-model="filterKeyword"
          placeholder="搜索任务名称"
          clearable
          :prefix-icon="Search"
          @keyup.enter="search"
          @clear="search"
        />
        <el-select
          v-model="filterKind"
          placeholder="任务类型"
          clearable
          style="width: 130px"
          @change="search"
          @clear="search"
        >
          <el-option label="自动备份" value="backup" />
          <el-option label="自动巡检" value="inspect" />
          <el-option label="自动保存" value="save" />
          <el-option label="传输文件清理" value="transfer_cleanup" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadAll">刷新</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreate">新建自动任务</el-button>
      </div>
    </div>

    <el-card shadow="never">
      <div class="table-wrap">
        <el-table
          v-loading="loading"
          :data="filteredSchedules"
          height="100%"
          border
          stripe
          empty-text="暂无自动任务"
        >
          <el-table-column prop="name" label="任务名称" min-width="220" show-overflow-tooltip />
          <el-table-column label="类型" width="130">
            <template #default="{ row }">
              <el-tag :type="kindInfo(row.kind).type" size="small">
                {{ kindInfo(row.kind).label }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="目标范围" min-width="220" show-overflow-tooltip>
            <template #default="{ row }">{{ targetText(row) }}</template>
          </el-table-column>
          <el-table-column label="采集模板" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.kind === 'inspect' || row.kind === 'collector' ? collectorNames(row.collector_ids) : '-' }}
            </template>
          </el-table-column>
          <el-table-column prop="cron" label="cron" width="130" />
          <el-table-column label="启用" width="80">
            <template #default="{ row }">
              <el-switch v-model="row.enabled" @change="toggleEnabled(row)" />
            </template>
          </el-table-column>
          <el-table-column label="上次执行" min-width="150">
            <template #default="{ row }">{{ formatTime(row.last_run_at) }}</template>
          </el-table-column>
          <el-table-column label="下次执行" min-width="150">
            <template #default="{ row }">{{ formatTime(row.next_run_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="280">
            <template #default="{ row }">
              <el-button
                link
                type="primary"
                :icon="VideoPlay"
                :loading="runningId === row.id"
                @click="runNow(row)"
              >
                立即执行
              </el-button>
              <el-button link type="primary" @click="openRuns(row)">运行记录</el-button>
              <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
              <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新建自动任务' : '编辑自动任务'"
      width="760px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="100px"
        @focusin="formRef?.clearValidate()"
      >
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="任务名称" prop="name">
              <el-input v-model="form.name" placeholder="例如：每日核心设备备份" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="任务类型" prop="kind">
              <el-select v-model="form.kind" style="width: 100%">
                <el-option
                  v-for="item in kindOptions"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item v-if="form.kind === 'inspect'" label="采集模板">
          <el-select
            v-model="form.collector_ids"
            multiple
            filterable
            collapse-tags
            collapse-tags-tooltip
            placeholder="可选择一个或多个采集模板，自动巡检会依次运行所选模板"
            style="width: 100%"
          >
            <el-option
              v-for="item in collectors"
              :key="item.id"
              :label="`${item.name}${(item.vendors || []).length ? '（' + item.vendors.join(' / ') + '）' : ''}`"
              :value="item.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item v-if="form.kind === 'transfer_cleanup'" label="保留天数">
          <el-input-number
            v-model="form.retention_days"
            :min="1"
            :max="365"
            controls-position="right"
            style="width: 140px"
          />
          <span style="margin-left: 10px; font-size: 12px; color: var(--el-text-color-secondary)">
            任务完成超过该天数后，自动清理服务端上传 / 下载中转文件
          </span>
        </el-form-item>
        <el-form-item v-else label="目标设备">
          <DevicePicker v-model="form.device_ids" placeholder="请选择目标设备" />
        </el-form-item>
        <el-row :gutter="12">
          <el-col :span="18">
            <el-form-item label="cron 表达式" prop="cron">
              <el-input v-model="form.cron" placeholder="例如：0 2 * * *" />
            </el-form-item>
          </el-col>
          <el-col :span="6">
            <el-form-item label="启用">
              <el-switch v-model="form.enabled" />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitForm">保存</el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="runsVisible"
      :title="`运行记录 - ${runsTarget?.name || ''}`"
      size="900px"
    >
      <el-table
        ref="runsTableRef"
        v-loading="runsLoading"
        :data="runs"
        row-key="id"
        border
        size="small"
        empty-text="暂无运行记录"
        @expand-change="handleRunsExpandChange"
      >
        <el-table-column type="expand" width="48">
          <template #default="{ row }">
            <div class="run-message-detail">
              <div class="run-message-detail__label">消息详情</div>
              <div class="run-message-detail__content">{{ row.message || '无消息详情' }}</div>
            </div>
          </template>
        </el-table-column>
        <el-table-column prop="id" label="ID" width="70" />
        <el-table-column label="触发方式" width="100">
          <template #default="{ row }">{{ row.trigger === 'manual' ? '手动' : '定时' }}</template>
        </el-table-column>
        <el-table-column label="创建人" width="110">
          <template #default="{ row }">{{ row.created_by || '-' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag :type="statusInfo(row.status).type" size="small">
              {{ statusInfo(row.status).label }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="结果" min-width="220">
          <template #default="{ row }">
            成功 {{ row.succeeded }} / 失败 {{ row.failed }} / 共 {{ row.total }}（{{ runPercent(row) }}%）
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

      <div class="pagination">
        <el-pagination
          v-model:current-page="runsPage"
          v-model:page-size="runsPageSize"
          :page-sizes="[30, 100, 200]"
          :total="runsTotal"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="handleRunsPage"
          @size-change="handleRunsSize"
        />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.run-message-detail {
  padding: 8px 12px;
  line-height: 1.6;
}

.run-message-detail__label {
  margin-bottom: 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

.run-message-detail__content {
  white-space: pre-wrap;
  word-break: break-word;
  color: var(--el-text-color-primary);
}
</style>
