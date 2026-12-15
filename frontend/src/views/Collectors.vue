<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  cancelCollectionTask,
  createCollectionTask,
  createCollector,
  deleteCollector,
  exportCollectionTask,
  getCollectionTask,
  getCollectionTasks,
  getCollectors,
  getErrorMessage,
  getVendors,
  retryCollectionTask,
  updateCollector
} from '../api'
import {
  formatJson,
  formatTime,
  type CollectionTask,
  type CollectionTaskDetail,
  type Collector,
  type CollectorVariant,
  type Vendor
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import { useAppSettingsStore } from '../stores/appSettings'
import { readPageSize, savePageSize } from '../utils/pageSize'
import { useTabQuery } from '../utils/tabQuery'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const appSettings = useAppSettingsStore()

const activeTab = useTabQuery<'tasks' | 'templates'>(['tasks', 'templates'], 'tasks')

// ---------- 采集模板 ----------
const loading = ref(false)
const collectors = ref<Collector[]>([])
const vendors = ref<Vendor[]>([])
const collKeyword = ref('')
const appliedKeyword = ref('')

const filteredCollectors = computed(() => {
  const keyword = appliedKeyword.value.trim().toLowerCase()
  if (!keyword) return collectors.value
  return collectors.value.filter(
    (item) =>
      (item.name || '').toLowerCase().includes(keyword) ||
      (item.description || '').toLowerCase().includes(keyword) ||
      (item.vendors || []).some((vendor) => vendor.toLowerCase().includes(keyword))
  )
})

function applyCollKeyword() {
  appliedKeyword.value = collKeyword.value
}

function resetCollKeyword() {
  collKeyword.value = ''
  appliedKeyword.value = ''
}

const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const saving = ref(false)
const formRef = ref<FormInstance>()
const form = reactive({
  id: null as number | null,
  name: '',
  description: ''
})

// 采集模板按厂商分别保存编辑中的内容：
// 选择厂商只切换当前编辑对象，填写了内容的厂商才视为“已添加”，保存时统一提交。
const variantDrafts = reactive<Record<string, { command: string; textfsm_template: string }>>({})
const selectedVendor = ref('')

const currentCommand = computed({
  get: () => variantDrafts[selectedVendor.value]?.command ?? '',
  set: (value: string) => {
    const draft = variantDrafts[selectedVendor.value]
    if (draft) draft.command = value
  }
})

const currentTextfsm = computed({
  get: () => variantDrafts[selectedVendor.value]?.textfsm_template ?? '',
  set: (value: string) => {
    const draft = variantDrafts[selectedVendor.value]
    if (draft) draft.textfsm_template = value
  }
})

// 已填写内容的厂商：用于下拉选项标记与“已添加”提示
const filledVendors = computed(() =>
  Object.entries(variantDrafts)
    .filter(([, draft]) => draft.command.trim() || draft.textfsm_template.trim())
    .map(([vendor]) => vendor)
)

const rules: FormRules = {
  name: [{ required: true, message: '请输入采集模板名称', trigger: [] }]
}

function vendorLabel(code: string) {
  return vendors.value.find((item) => item.code === code)?.label || code || '-'
}

function vendorOptionLabel(item: Vendor) {
  return filledVendors.value.includes(item.code) ? `${item.label}（已填写）` : item.label
}

function resetVariantDrafts() {
  for (const vendor of Object.keys(variantDrafts)) {
    delete variantDrafts[vendor]
  }
  selectedVendor.value = ''
}

function ensureVariantDraft(vendor: string) {
  if (!variantDrafts[vendor]) {
    variantDrafts[vendor] = { command: '', textfsm_template: '' }
  }
}

function handleVendorChange(vendor: string) {
  // 切换厂商时不需要手动保存：每个厂商的内容始终保留在 variantDrafts 中
  if (vendor) ensureVariantDraft(vendor)
}

// 只有填写了内容的厂商才加入提交列表；清空内容即表示移除该厂商
function collectVariants(): CollectorVariant[] {
  return Object.entries(variantDrafts)
    .filter(([, draft]) => draft.command.trim() || draft.textfsm_template.trim())
    .map(([vendor, draft]) => ({
      vendor,
      command: draft.command.trim(),
      textfsm_template: draft.textfsm_template
    }))
}

function validateVariants(variants: CollectorVariant[]): boolean {
  if (!variants.length) {
    ElMessage.warning('请选择厂商并填写采集命令')
    return false
  }
  for (const item of variants) {
    if (!item.command.trim()) {
      ElMessage.warning(`请填写 ${vendorLabel(item.vendor)} 的采集命令`)
      return false
    }
  }
  return true
}

function openCreate() {
  dialogMode.value = 'create'
  Object.assign(form, {
    id: null,
    name: '',
    description: ''
  })
  // 初始状态：不选择厂商，所有厂商的内容均为空
  resetVariantDrafts()
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function openEdit(row: Collector) {
  dialogMode.value = 'edit'
  Object.assign(form, {
    id: row.id,
    name: row.name,
    description: row.description || ''
  })
  resetVariantDrafts()
  for (const item of row.variants || []) {
    if (!item.vendor) continue
    variantDrafts[item.vendor] = {
      command: item.command || '',
      textfsm_template: item.textfsm_template || ''
    }
  }
  // 编辑时默认加载第一个已配置厂商，切换下拉即可查看其他厂商已填写的内容
  selectedVendor.value = Object.keys(variantDrafts)[0] || ''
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
  const variants = collectVariants()
  if (!validateVariants(variants)) return

  saving.value = true
  const payload = {
    name: form.name.trim(),
    description: form.description.trim(),
    variants
  }
  try {
    if (form.id) {
      await updateCollector(form.id, payload)
      ElMessage.success('采集模板更新成功')
    } else {
      await createCollector(payload)
      ElMessage.success('采集模板创建成功')
    }
    dialogVisible.value = false
    await loadCollectors()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function handleDelete(row: Collector) {
  try {
    await ElMessageBox.confirm(
      `确定删除采集模板「${row.name}」吗？历史采集记录将保留。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteCollector(row.id)
    ElMessage.success('删除成功')
    await loadCollectors()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// ---------- 直接采集 ----------
const collLoading = ref(false)
const collTasks = ref<CollectionTask[]>([])
const collTotal = ref(0)
const collPage = ref(1)
const collPageSize = ref(readPageSize('collectors.tasks', 10))
const collStatus = ref('')
let collTimer: number | undefined

const runName = ref('')
const runCollectorIds = ref<number[]>([])
const runDeviceIds = ref<number[]>([])
const runMaxConcurrency = ref(20)
const runSaving = ref(false)
const runVisible = ref(false)

const hasActiveCollTasks = computed(() =>
  (collTasks.value || []).some((task) => ['running', 'queued', 'pending'].includes(task.status))
)

const detailVisible = ref(false)
const detailLoading = ref(false)
const collDetail = ref<CollectionTaskDetail | null>(null)

const statusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  queued: { label: '排队中', type: 'info' },
  running: { label: '采集中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  succeeded: { label: '成功', type: 'success' },
  failed: { label: '失败', type: 'danger' },
  partial: { label: '部分成功', type: 'warning' },
  cancelled: { label: '已取消', type: 'info' }
}

function statusInfo(status: string) {
  return statusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function collTaskPercent(task: CollectionTask) {
  if (!task.total) return 0
  return Math.min(
    100,
    Math.round((((task.succeeded || 0) + (task.failed || 0)) / task.total) * 100)
  )
}

async function loadCollectors() {
  loading.value = true
  try {
    const result = await getCollectors()
    collectors.value = result.items
  } catch (error) {
    collectors.value = []
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

async function loadVendors() {
  try {
    vendors.value = await getVendors()
  } catch (error) {
    ElMessage.error(`厂商列表加载失败：${getErrorMessage(error)}`)
  }
}

function clearCollTimer() {
  if (collTimer) {
    window.clearInterval(collTimer)
    collTimer = undefined
  }
}

function scheduleCollTimer() {
  clearCollTimer()
  if (hasActiveCollTasks.value) {
    collTimer = window.setInterval(
      () => loadCollTasks(false),
      Math.max(1, appSettings.collectionPollInterval) * 1000
    )
  }
}

async function loadCollTasks(showLoading = true) {
  if (showLoading) collLoading.value = true
  try {
    const result = await getCollectionTasks({
      page: collPage.value,
      page_size: collPageSize.value,
      ...(collStatus.value ? { status: collStatus.value } : {})
    })
    collTasks.value = result.items
    collTotal.value = result.total
  } catch (error) {
    if (showLoading) {
      collTasks.value = []
      collTotal.value = 0
      ElMessage.error(getErrorMessage(error))
    } else {
      clearCollTimer()
    }
  } finally {
    if (showLoading) collLoading.value = false
    scheduleCollTimer()
  }
}

function searchCollTasks() {
  collPage.value = 1
  loadCollTasks()
}

function resetCollFilters() {
  collStatus.value = ''
  collPage.value = 1
  loadCollTasks()
}

function handleCollPageChange(value: number) {
  collPage.value = value
  loadCollTasks()
}

function handleCollSizeChange(value: number) {
  collPageSize.value = value
  savePageSize('collectors.tasks', value)
  collPage.value = 1
  loadCollTasks()
}

function resetRunForm() {
  runName.value = ''
  runCollectorIds.value = []
  runDeviceIds.value = []
  runMaxConcurrency.value = appSettings.taskDefaultMaxConcurrency || 20
}

function openRunDialog() {
  resetRunForm()
  runVisible.value = true
}

async function submitRun() {
  if (runSaving.value) return
  if (!runCollectorIds.value.length) {
    ElMessage.warning('请至少选择一个采集模板')
    return
  }
  if (!runDeviceIds.value.length) {
    ElMessage.warning('请至少选择一台目标设备')
    return
  }
  runSaving.value = true
  try {
    await createCollectionTask({
      name: runName.value.trim(),
      collector_ids: runCollectorIds.value,
      device_ids: runDeviceIds.value,
      max_concurrency: runMaxConcurrency.value
    })
    ElMessage.success('采集已开始')
    resetRunForm()
    runVisible.value = false
    collPage.value = 1
    await loadCollTasks()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    runSaving.value = false
  }
}

async function openCollDetail(row: CollectionTask) {
  detailVisible.value = true
  detailLoading.value = true
  collDetail.value = null
  try {
    collDetail.value = await getCollectionTask(row.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    detailLoading.value = false
  }
}

async function handleRetry(row: CollectionTask) {
  try {
    await retryCollectionTask(row.id)
    ElMessage.success('已重新开始采集')
    loadCollTasks(false)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function handleCancelTask(row: CollectionTask) {
  try {
    await ElMessageBox.confirm(
      `确定取消采集「${row.name}」吗？`,
      '取消确认',
      { type: 'warning', confirmButtonText: '取消采集', cancelButtonText: '返回' }
    )
    await cancelCollectionTask(row.id)
    ElMessage.success('采集已取消')
    loadCollTasks(false)
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function handleExport(row: CollectionTask, format: 'xlsx' | 'csv') {
  try {
    await exportCollectionTask(row.id, format)
    ElMessage.success(`正在导出 ${format === 'csv' ? 'CSV' : 'Excel'} 文件`)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function collectorNames(ids: number[]): string {
  if (!ids?.length) return '-'
  return ids.map((id) => collectors.value.find((c) => c.id === id)?.name || `#${id}`).join('、')
}

function refreshCurrent() {
  loadCollectors()
  if (activeTab.value === 'tasks') loadCollTasks()
}

watch(activeTab, (tab) => {
  if (tab === 'tasks') {
    loadCollTasks()
    scheduleCollTimer()
  } else {
    clearCollTimer()
  }
})

onMounted(async () => {
  await appSettings.load()
  await loadVendors()
  await loadCollectors()
  runMaxConcurrency.value = appSettings.taskDefaultMaxConcurrency || 20
  loadCollTasks()
})

onUnmounted(clearCollTimer)
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div v-if="activeTab === 'tasks'" class="header-filters">
        <el-select
          v-model="collStatus"
          placeholder="采集状态"
          clearable
          @change="searchCollTasks"
          @clear="searchCollTasks"
        >
          <el-option label="采集中" value="running" />
          <el-option label="成功" value="success" />
          <el-option label="失败" value="failed" />
          <el-option label="部分成功" value="partial" />
          <el-option label="已取消" value="cancelled" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="searchCollTasks">查询</el-button>
        <el-button :icon="Refresh" @click="resetCollFilters">重置</el-button>
      </div>
      <div v-else class="header-filters">
        <el-input
          v-model="collKeyword"
          placeholder="搜索模板名称 / 描述 / 厂商"
          clearable
          :prefix-icon="Search"
          @keyup.enter="applyCollKeyword"
          @clear="applyCollKeyword"
        />
        <el-button type="primary" :icon="Search" @click="applyCollKeyword">查询</el-button>
        <el-button :icon="Refresh" @click="resetCollKeyword">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
        <el-button v-if="activeTab === 'tasks'" type="primary" :icon="Plus" @click="openRunDialog">
          新建采集
        </el-button>
        <el-button v-if="activeTab === 'templates'" type="primary" :icon="Plus" @click="openCreate">
          新建模板
        </el-button>
      </div>
    </div>

    <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="信息采集" name="tasks">
                <el-dialog
          v-model="runVisible"
          title="新建信息采集"
          width="780px"
          top="6vh"
          destroy-on-close
          :close-on-click-modal="false"
        >
          <el-form label-width="90px">
            <el-row :gutter="16">
              <el-col :span="12">
                <el-form-item label="名称">
                  <el-input
                    v-model="runName"
                    placeholder="留空则按所选采集模板自动命名"
                    maxlength="128"
                  />
                </el-form-item>
              </el-col>
              <el-col :span="12">
                <el-form-item label="最大并发">
                  <el-input-number
                    v-model="runMaxConcurrency"
                    :min="1"
                    :max="200"
                    style="width: 100%"
                  />
                </el-form-item>
              </el-col>
            </el-row>

            <el-form-item label="采集模板">
              <el-select
                v-model="runCollectorIds"
                multiple
                filterable
                placeholder="请选择采集模板（可多选）"
                style="width: 100%"
              >
                <el-option
                  v-for="item in collectors"
                  :key="item.id"
                  :label="`${item.name}（${(item.vendors || []).map(vendorLabel).join(' / ') || '未配置厂商'}）`"
                  :value="item.id"
                />
              </el-select>
            </el-form-item>

            <el-form-item label="目标设备">
              <DevicePicker v-model="runDeviceIds" />
            </el-form-item>
          </el-form>
          <div class="form-tip">
            采集模板会按设备厂商自动选择对应的命令与 TextFSM；同一个模板可为不同厂商分别配置。
          </div>
          <template #footer>
            <el-button @click="runVisible = false">取消</el-button>
            <el-button
              type="primary"
              :icon="VideoPlay"
              :loading="runSaving"
              @click="submitRun"
            >
              开始采集
            </el-button>
          </template>
        </el-dialog>

        <el-card shadow="never">
          <template #header>
            <span class="card-header">采集记录</span>
          </template>
          <el-table
            v-loading="collLoading"
            :data="collTasks"
            border
            stripe
            empty-text="暂无采集记录"
          >
            <el-table-column prop="name" label="名称" min-width="150" show-overflow-tooltip />
            <el-table-column label="采集模板" min-width="180">
              <template #default="{ row }">{{ collectorNames(row.collector_ids) }}</template>
            </el-table-column>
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
                  :percentage="collTaskPercent(row)"
                  :stroke-width="8"
                  :status="row.failed ? 'exception' : undefined"
                />
                <div class="muted progress-text">
                  成功 {{ row.succeeded || 0 }} · 失败 {{ row.failed || 0 }} · 跳过 {{ row.skipped || 0 }} / 共 {{ row.total || 0 }}
                </div>
              </template>
            </el-table-column>
            <el-table-column label="创建时间" min-width="165">
              <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="创建人" width="110">
              <template #default="{ row }">{{ row.created_by || '-' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="300" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="openCollDetail(row)">详情</el-button>
                <el-button link type="primary" @click="handleExport(row, 'xlsx')">Excel</el-button>
                <el-button link type="primary" @click="handleExport(row, 'csv')">CSV</el-button>
                <el-button
                  v-if="['running', 'pending', 'queued'].includes(row.status)"
                  link
                  type="warning"
                  @click="handleCancelTask(row)"
                >
                  取消
                </el-button>
                <el-button
                  v-if="['failed', 'partial', 'cancelled'].includes(row.status)"
                  link
                  type="success"
                  @click="handleRetry(row)"
                >
                  重试
                </el-button>
              </template>
            </el-table-column>
          </el-table>

          <div class="pagination">
            <el-pagination
              v-model:current-page="collPage"
              v-model:page-size="collPageSize"
              :page-sizes="[10, 20, 50]"
              :total="collTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="handleCollPageChange"
              @size-change="handleCollSizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="采集模板" name="templates">
        <el-card shadow="never">
          <el-table
            v-loading="loading"
            :data="filteredCollectors"
            border
            stripe
            empty-text="暂无采集模板"
          >
            <el-table-column prop="name" label="名称" min-width="160" show-overflow-tooltip />
            <el-table-column label="支持厂商" min-width="220">
              <template #default="{ row }">
                <el-tag
                  v-for="vendor in row.vendors || []"
                  :key="vendor"
                  size="small"
                  effect="plain"
                  class="vendor-tag"
                >
                  {{ vendorLabel(vendor) }}
                </el-tag>
                <span v-if="!(row.vendors || []).length" class="muted">-</span>
              </template>
            </el-table-column>
            <el-table-column prop="description" label="描述" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.description || '-' }}</template>
            </el-table-column>
            <el-table-column label="创建时间" min-width="165">
              <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
                <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新建采集模板' : '编辑采集模板'"
      width="900px"
      top="5vh"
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
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="名称" prop="name">
              <el-input v-model="form.name" placeholder="例如：设备版本信息" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="描述">
              <el-input v-model="form.description" placeholder="采集模板用途说明" />
            </el-form-item>
          </el-col>
        </el-row>

        <div class="variant-title">
          <span>厂商命令与解析</span>
          <span
            v-if="filledVendors.length"
            class="variant-summary"
            :title="filledVendors.map(vendorLabel).join(' / ')"
          >
            已添加：{{ filledVendors.map(vendorLabel).join(' / ') }}
          </span>
        </div>

        <div class="variant-card">
          <div class="variant-head">
            <el-select
              v-model="selectedVendor"
              placeholder="选择厂商"
              filterable
              style="width: 220px"
              @change="handleVendorChange"
            >
              <el-option
                v-for="item in vendors"
                :key="item.code"
                :label="vendorOptionLabel(item)"
                :value="item.code"
              />
            </el-select>
          </div>

          <template v-if="selectedVendor">
            <el-form-item label="采集命令" label-width="90px">
              <el-input
                v-model="currentCommand"
                placeholder="例如：display version / show version"
              />
            </el-form-item>
            <el-form-item label="TextFSM" label-width="90px">
              <el-input
                v-model="currentTextfsm"
                type="textarea"
                :rows="8"
                placeholder="留空表示仅保存原始文本，不进行结构化解析"
              />
            </el-form-item>
          </template>
          <el-empty
            v-else
            description="请选择厂商后填写命令与 TextFSM"
            :image-size="60"
          />
        </div>

        <div class="form-tip">
          选择厂商并填写内容即添加该厂商；切换到其他厂商可继续添加，未填写内容的厂商不会保存。
        </div>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitForm">保存</el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="detailVisible" title="采集详情" size="960px">
      <div v-loading="detailLoading" class="detail-body">
        <template v-if="collDetail">
          <el-descriptions :column="3" border size="small">
            <el-descriptions-item label="名称" :span="2">{{ collDetail.name }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="statusInfo(collDetail.status).type" size="small">
                {{ statusInfo(collDetail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="目标设备数">{{ (collDetail.device_ids || []).length }}</el-descriptions-item>
            <el-descriptions-item label="采集模板" :span="2">{{ collectorNames(collDetail.collector_ids) }}</el-descriptions-item>
            <el-descriptions-item label="创建人">{{ collDetail.created_by || '-' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ formatTime(collDetail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="开始时间">{{ formatTime(collDetail.started_at) }}</el-descriptions-item>
            <el-descriptions-item label="完成时间">{{ formatTime(collDetail.finished_at) }}</el-descriptions-item>
          </el-descriptions>

          <div class="section-title">
            <span>采集结果</span>
            <span class="header-actions">
              <el-button size="small" @click="handleExport(collDetail, 'xlsx')">导出 Excel</el-button>
              <el-button size="small" @click="handleExport(collDetail, 'csv')">导出 CSV</el-button>
            </span>
          </div>
          <el-table :data="collDetail.runs || []" border size="small" empty-text="暂无采集记录">
            <el-table-column type="expand">
              <template #default="{ row }">
                <div class="target-expand">
                  <div v-if="row.error" class="expand-section">
                    <h4>错误</h4>
                    <pre class="pre-block">{{ row.error }}</pre>
                  </div>
                  <div v-if="row.result && Object.keys(row.result).length" class="expand-section">
                    <h4>解析结果</h4>
                    <pre class="pre-block">{{ formatJson(row.result) }}</pre>
                  </div>
                  <div v-if="row.log" class="expand-section">
                    <h4>执行日志</h4>
                    <pre class="pre-block">{{ row.log }}</pre>
                  </div>
                  <el-empty
                    v-if="!row.error && !(row.result && Object.keys(row.result).length) && !row.log"
                    description="暂无更多信息"
                    :image-size="50"
                  />
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="collector_name" label="采集模板" min-width="140">
              <template #default="{ row }">{{ row.collector_name || row.collector_id }}</template>
            </el-table-column>
            <el-table-column prop="device_name" label="设备" min-width="140">
              <template #default="{ row }">{{ row.device_name || row.device_id }}</template>
            </el-table-column>
            <el-table-column label="状态" width="100">
              <template #default="{ row }">
                <el-tag :type="statusInfo(row.status).type" size="small">
                  {{ statusInfo(row.status).label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="error" label="消息" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.error || '-' }}</template>
            </el-table-column>
            <el-table-column label="创建人" width="110">
              <template #default="{ row }">{{ row.created_by || '-' }}</template>
            </el-table-column>
          </el-table>
        </template>
        <el-empty v-else-if="!detailLoading" description="未获取到采集详情" />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.page-tabs {
  margin-top: -4px;
}

.mb-16 {
  margin-bottom: 10px;
}

.card-header {
  font-weight: 600;
}

.progress-text {
  margin-top: 4px;
  font-size: 12px;
}

.vendor-tag {
  margin: 0 4px 4px 0;
}

.form-tip {
  width: 100%;
  margin-top: 6px;
  font-size: 12px;
  color: #909399;
  line-height: 1.5;
}

.variant-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin: 6px 0 10px;
  font-weight: 600;
}

.variant-summary {
  min-width: 0;
  overflow: hidden;
  font-size: 12px;
  font-weight: normal;
  color: #909399;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.variant-card {
  margin-bottom: 10px;
  padding: 12px;
  border: 1px solid #ebeef5;
  border-radius: 6px;
  background: #fafafa;
}

.variant-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
}

.detail-body {
  min-height: 200px;
}

.section-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin: 12px 0 8px;
  font-size: 15px;
  font-weight: 600;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.target-expand {
  padding: 4px 16px 8px;
}

.expand-section {
  margin-bottom: 12px;
}

.expand-section h4 {
  margin: 0 0 6px;
  font-size: 13px;
  color: #606266;
}
</style>
