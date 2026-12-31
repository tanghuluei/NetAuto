<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  createCollectionTask,
  createCollector,
  deleteCollectionTask,
  deleteCollector,
  exportCollectionTask,
  getCollectionTask,
  getCollectionTasks,
  getCollectorHeaderMapping,
  getCollectors,
  getErrorMessage,
  getVendors,
  updateCollectionTask,
  updateCollector,
  updateCollectorHeaderMapping,
  validateCollectorTextfsm
} from '../api'
import {
  formatJson,
  formatTime,
  type CollectionTask,
  type CollectionTaskDetail,
  type Collector,
  type CollectorRun,
  type CollectorVariant,
  type Vendor
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import MappingDescriptionsTable, { type MappingCell } from '../components/MappingDescriptionsTable.vue'
import { DIALOG_PAGE_SIZE_OPTIONS, PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useSingleExpand } from '../utils/singleExpand'
import { useTabQuery } from '../utils/tabQuery'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const activeTab = useTabQuery<'tasks' | 'templates' | 'mapping'>(
  ['tasks', 'templates', 'mapping'],
  'tasks'
)
// 采集运行默认并发数（与后端默认值保持一致）与单任务上限（与后端校验上限 32 保持一致）
const DEFAULT_RUN_MAX_CONCURRENCY = 20
const MAX_RUN_CONCURRENCY = 32

// 规范化采集并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32
function normalizeRunMaxConcurrency(value: unknown) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULT_RUN_MAX_CONCURRENCY
  return Math.min(Math.max(Math.round(number), 1), MAX_RUN_CONCURRENCY)
}

function clampRunMaxConcurrency() {
  runMaxConcurrency.value = normalizeRunMaxConcurrency(runMaxConcurrency.value)
}

// ---------- 采集模板 ----------
const loading = ref(false)
const collectors = ref<Collector[]>([])
const vendors = ref<Vendor[]>([])
const collKeyword = ref('')
const appliedKeyword = ref('')
// 采集模板前端分页，筛选后只展示当前页，避免模板较多时纵向撑满页面
const tplPage = ref(1)
const tplPageSize = ref(readPageSize('collectors.templates', 30, PAGE_SIZE_OPTIONS))

const filteredCollectors = computed(() => {
  const keyword = appliedKeyword.value.trim().toLowerCase()
  if (!keyword) return collectors.value
  return collectors.value.filter(
    (item) =>
      (item.name || '').toLowerCase().includes(keyword) ||
      (item.vendors || []).some((vendor) => vendor.toLowerCase().includes(keyword))
  )
})

const pagedCollectors = computed(() => {
  const start = (tplPage.value - 1) * tplPageSize.value
  return filteredCollectors.value.slice(start, start + tplPageSize.value)
})

watch(
  () => filteredCollectors.value.length,
  (total) => {
    const maxPage = Math.max(1, Math.ceil(total / tplPageSize.value))
    if (tplPage.value > maxPage) tplPage.value = maxPage
  }
)

function applyCollKeyword() {
  appliedKeyword.value = collKeyword.value
  tplPage.value = 1
}

function resetCollKeyword() {
  collKeyword.value = ''
  appliedKeyword.value = ''
  tplPage.value = 1
}

function handleTplPageChange(value: number) {
  tplPage.value = value
}

function handleTplSizeChange(value: number) {
  tplPageSize.value = value
  savePageSize('collectors.templates', value)
  tplPage.value = 1
}

const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const saving = ref(false)
const formRef = ref<FormInstance>()
const form = reactive({
  id: null as number | null,
  name: ''
})

// 采集模板按厂商分别保存编辑中的内容：
// 选择厂商只切换当前编辑对象，填写了内容的厂商才视为“已添加”，保存时统一提交。
const variantDrafts = reactive<
  Record<
    string,
    {
      command: string
      textfsm_template: string
      textfsm_header_cn: Record<string, string>
    }
  >
>({})
const selectedVendor = ref('')

// 各厂商字段的内联校验错误：保存时统一校验，错误显示在对应输入框内
type VariantErrorField = 'command' | 'textfsm'
const variantErrors = reactive<Record<string, Partial<Record<VariantErrorField, string>>>>({})

const currentCommandError = computed(
  () => variantErrors[selectedVendor.value]?.command || ''
)
const currentTextfsmError = computed(
  () => variantErrors[selectedVendor.value]?.textfsm || ''
)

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
    variantDrafts[vendor] = { command: '', textfsm_template: '', textfsm_header_cn: {} }
  }
}

function setVariantError(vendor: string, field: VariantErrorField, message: string) {
  if (!variantErrors[vendor]) variantErrors[vendor] = {}
  variantErrors[vendor][field] = message
}

function clearVariantError(vendor: string, field: VariantErrorField) {
  if (!vendor || !variantErrors[vendor]) return
  delete variantErrors[vendor][field]
  if (!variantErrors[vendor].command && !variantErrors[vendor].textfsm) {
    delete variantErrors[vendor]
  }
}

function clearVariantErrors() {
  for (const vendor of Object.keys(variantErrors)) {
    delete variantErrors[vendor]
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
      textfsm_template: draft.textfsm_template,
      // 保留已在「中英映射表」中配置的中文映射，避免编辑模板时丢失
      textfsm_header_cn: { ...draft.textfsm_header_cn }
    }))
}

/** 校验各厂商必填项（采集命令、TextFSM）与 TextFSM 语法，全部通过后才允许保存 */
async function validateVariants(variants: CollectorVariant[]): Promise<boolean> {
  // 只选中了厂商但未填写任何内容时，仍需校验当前可见的输入框，让必填错误显示在采集命令输入框内；
  // 未选择任何厂商且没有任何已填写内容时，没有可承载内联错误的输入框，给出提示即可。
  let targets = variants
  if (!targets.length) {
    const vendor = selectedVendor.value
    if (!vendor) {
      ElMessage.warning('请选择厂商并填写采集命令')
      return false
    }
    ensureVariantDraft(vendor)
    const draft = variantDrafts[vendor]
    targets = [
      {
        vendor,
        command: (draft?.command || '').trim(),
        textfsm_template: draft?.textfsm_template || '',
        textfsm_header_cn: { ...(draft?.textfsm_header_cn || {}) }
      }
    ]
  }
  let hasError = false
  for (const item of targets) {
    if (!item.command.trim()) {
      setVariantError(item.vendor, 'command', '请输入采集命令')
      hasError = true
    }
    if (!item.textfsm_template.trim()) {
      setVariantError(item.vendor, 'textfsm', '请输入 TextFSM 模板')
      hasError = true
    }
  }
  // 已填写的 TextFSM 模板调用后端实际解析校验，保证与运行时语法校验一致
  await Promise.all(
    targets
      .filter((item) => item.textfsm_template.trim())
      .map(async (item) => {
        try {
          await validateCollectorTextfsm(item.textfsm_template)
        } catch (error) {
          setVariantError(item.vendor, 'textfsm', getErrorMessage(error))
          hasError = true
        }
      })
  )
  if (hasError) {
    // 自动切到第一个出错的厂商，确保红字错误提示可见
    const failed = targets.find((item) => {
      const itemError = variantErrors[item.vendor]
      return Boolean(itemError?.command || itemError?.textfsm)
    })
    if (failed) {
      ensureVariantDraft(failed.vendor)
      selectedVendor.value = failed.vendor
    }
  }
  return !hasError
}

function openCreate() {
  dialogMode.value = 'create'
  Object.assign(form, {
    id: null,
    name: ''
  })
  // 初始状态：不选择厂商，所有厂商的内容均为空
  resetVariantDrafts()
  clearVariantErrors()
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function openEdit(row: Collector) {
  dialogMode.value = 'edit'
  Object.assign(form, {
    id: row.id,
    name: row.name
  })
  resetVariantDrafts()
  for (const item of row.variants || []) {
    if (!item.vendor) continue
    variantDrafts[item.vendor] = {
      command: item.command || '',
      textfsm_template: item.textfsm_template || '',
      textfsm_header_cn: { ...(item.textfsm_header_cn || {}) }
    }
  }
  // 编辑时默认加载第一个已配置厂商，切换下拉即可查看其他厂商已填写的内容
  selectedVendor.value = Object.keys(variantDrafts)[0] || ''
  clearVariantErrors()
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

async function submitForm() {
  if (!formRef.value || saving.value) return
  clearVariantErrors()
  saving.value = true
  try {
    try {
      await formRef.value.validate()
    } catch {
      return
    }
    const variants = collectVariants()
    if (!(await validateVariants(variants))) return

    const payload = {
      name: form.name.trim(),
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
      const message = getErrorMessage(error)
      // 兜底：若后端仍返回 TextFSM 校验错误，内联显示到当前厂商文本域
      if (message.includes('TextFSM 模板') && selectedVendor.value) {
        setVariantError(selectedVendor.value, 'textfsm', message)
        return
      }
      ElMessage.error(message)
    }
  } finally {
    saving.value = false
  }
}

async function handleDelete(row: Collector) {
  try {
    await ElMessageBox.confirm(
      `确定删除采集模板「${row.name}」吗？仅删除模板及厂商配置，历史采集结果将保留。`,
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

// ---------- 中英映射表 ----------
// 自动汇总所有采集模板的 TextFSM 表头字段，用户只需填写对应的中文名称，不绑定具体模板 / 厂商
// 中英映射按表头字段分页，默认每页 30 个字段（每行 4 组，与系统信息表格样式一致）
const mappingPage = ref(1)
const mappingPageSize = ref(readPageSize('collectors.mapping', 30, PAGE_SIZE_OPTIONS))
const mappingRows = ref<MappingCell[]>([])
const mappingTotal = computed(() => mappingRows.value.length)
// 当前页字段交给固定列宽描述表渲染，每行 4 组「英文表头 + 中文输入」
const mappingPageItems = computed(() => {
  const start = (mappingPage.value - 1) * mappingPageSize.value
  return mappingRows.value.slice(start, start + mappingPageSize.value)
})
function updateMappingCn(item: MappingCell, value: string) {
  item.cn = value
}
watch(mappingTotal, (total) => {
  const maxPage = Math.max(1, Math.ceil(total / mappingPageSize.value))
  if (mappingPage.value > maxPage) mappingPage.value = maxPage
})
function handleMappingPageChange(value: number) {
  mappingPage.value = value
}
function handleMappingSizeChange(value: number) {
  mappingPageSize.value = value
  savePageSize('collectors.mapping', value)
  mappingPage.value = 1
}
const mappingLoading = ref(false)
const mappingSaving = ref(false)
let mappingRequestId = 0

/** 读取所有采集模板表头字段及已保存的中文映射，并回填输入框 */
async function loadMappingRows(showLoading = true, resetPage = true) {
  const requestId = ++mappingRequestId
  if (showLoading) mappingLoading.value = true
  try {
    const result = await getCollectorHeaderMapping()
    if (requestId !== mappingRequestId) return
    const saved = result.textfsm_header_cn || {}
    mappingRows.value = (result.headers || []).map((header) => ({
      header,
      cn: saved[header] || ''
    }))
    if (resetPage) mappingPage.value = 1
  } catch (error) {
    if (requestId !== mappingRequestId) return
    if (showLoading) {
      mappingRows.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading && requestId === mappingRequestId) mappingLoading.value = false
  }
}

async function saveMapping() {
  if (mappingSaving.value) return
  mappingSaving.value = true
  try {
    const headerCn: Record<string, string> = {}
    for (const row of mappingRows.value) {
      const cn = row.cn.trim()
      if (cn) headerCn[row.header] = cn
    }
    const result = await updateCollectorHeaderMapping(headerCn)
    const saved = result.textfsm_header_cn || {}
    mappingRows.value = (result.headers || []).map((header) => ({
      header,
      cn: saved[header] || ''
    }))
    const maxPage = Math.max(1, Math.ceil(mappingRows.value.length / mappingPageSize.value))
    if (mappingPage.value > maxPage) mappingPage.value = maxPage
    ElMessage.success('中英映射保存成功')
    await loadCollectors()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    mappingSaving.value = false
  }
}

// ---------- 直接采集 ----------
const collLoading = ref(false)
const collTasks = ref<CollectionTask[]>([])
const collTotal = ref(0)
const collPage = ref(1)
const collPageSize = ref(readPageSize('collectors.tasks', 30, PAGE_SIZE_OPTIONS))
const collStatus = ref('')

const runName = ref('')
const runCollectorIds = ref<number[]>([])
const runDeviceIds = ref<number[]>([])
const runMaxConcurrency = ref(20)
const runSaving = ref(false)
const runVisible = ref(false)
const editTaskId = ref<number | null>(null)

const detailVisible = ref(false)
const detailLoading = ref(false)
const collDetail = ref<CollectionTaskDetail | null>(null)
const collDetailId = ref<number | null>(null)
const detailRunPage = ref(1)
const detailRunPageSize = ref(readPageSize('collectors.runs', 20, DIALOG_PAGE_SIZE_OPTIONS))
const detailRunTotal = computed(() => collDetail.value?.runs?.length || 0)
const pagedDetailRuns = computed(() => {
  const runs = collDetail.value?.runs || []
  const start = (detailRunPage.value - 1) * detailRunPageSize.value
  return runs.slice(start, start + detailRunPageSize.value)
})
function handleDetailRunSizeChange(value: number) {
  detailRunPageSize.value = value
  savePageSize('collectors.runs', value)
  detailRunPage.value = 1
}
const detailTableRef = ref()
const expandedDetailRunId = ref<number | null>(null)
const handleDetailExpandChange = (row: CollectorRun, expandedRows: CollectorRun[]) => {
  expandedDetailRunId.value = expandedRows.length ? row.id : null
  useSingleExpand(detailTableRef)(row, expandedRows)
}

// 采集详情按前端分页，切页时收起当前页已展开的行，避免展开行跨页残留
function handleDetailRunPageChange(value: number) {
  const expanded = collDetail.value?.runs?.find((row) => row.id === expandedDetailRunId.value)
  if (expanded) detailTableRef.value?.toggleRowExpansion?.(expanded, false)
  expandedDetailRunId.value = null
  detailRunPage.value = value
}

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

async function loadCollectors(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const result = await getCollectors()
    collectors.value = result.items
  } catch (error) {
    if (showLoading) {
      collectors.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

async function loadVendors() {
  try {
    vendors.value = await getVendors()
  } catch (error) {
    ElMessage.error(`厂商列表加载失败：${getErrorMessage(error)}`)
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
    }
  } finally {
    if (showLoading) collLoading.value = false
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
  editTaskId.value = null
  runName.value = ''
  runCollectorIds.value = []
  runDeviceIds.value = []
  runMaxConcurrency.value = DEFAULT_RUN_MAX_CONCURRENCY
}

function openRunDialog() {
  resetRunForm()
  runVisible.value = true
}

async function openEditTask(row: CollectionTask) {
  if (['pending', 'running', 'queued'].includes(row.status)) {
    ElMessage.warning('正在执行中的记录不允许编辑，请等待执行结束')
    return
  }
  let record = row
  if (!record.collector_ids || !record.device_ids) {
    try {
      record = await getCollectionTask(row.id)
    } catch (error) {
      ElMessage.error(getErrorMessage(error))
      return
    }
  }
  editTaskId.value = record.id
  runName.value = record.name || ''
  runCollectorIds.value = [...(record.collector_ids || [])]
  runDeviceIds.value = [...(record.device_ids || [])]
  runMaxConcurrency.value = normalizeRunMaxConcurrency(
    record.max_concurrency ?? DEFAULT_RUN_MAX_CONCURRENCY
  )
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
  // 提交前再次收敛并发数，避免手动输入越界值
  clampRunMaxConcurrency()
  runSaving.value = true
  try {
    const payload = {
      name: runName.value.trim(),
      collector_ids: runCollectorIds.value,
      device_ids: runDeviceIds.value,
      max_concurrency: runMaxConcurrency.value
    }
    if (editTaskId.value != null) {
      await updateCollectionTask(editTaskId.value, payload)
      ElMessage.success('已保存并重新开始采集')
    } else {
      await createCollectionTask(payload)
      ElMessage.success('采集已开始')
    }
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

let collDetailRequestSeq = 0
async function openCollDetail(row: CollectionTask) {
  const seq = ++collDetailRequestSeq
  collDetailId.value = row.id
  detailVisible.value = true
  detailLoading.value = true
  collDetail.value = null
  detailRunPage.value = 1
  try {
    const result = await getCollectionTask(row.id)
    if (seq === collDetailRequestSeq && collDetailId.value === row.id) {
      collDetail.value = result
    }
  } catch (error) {
    if (seq === collDetailRequestSeq) ElMessage.error(getErrorMessage(error))
  } finally {
    if (seq === collDetailRequestSeq) detailLoading.value = false
  }
}

async function handleDeleteTask(row: CollectionTask) {
  if (['pending', 'running', 'queued'].includes(row.status)) {
    ElMessage.warning('正在执行中的记录不允许删除，请等待执行结束')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定删除采集记录「${row.name}」吗？关联的采集结果会一并删除。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteCollectionTask(row.id)
    ElMessage.success('采集记录已删除')
    if (collDetail.value?.id === row.id) {
      detailVisible.value = false
      collDetail.value = null
    }
    await loadCollTasks()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function handleExport(row: CollectionTask) {
  try {
    await exportCollectionTask(row.id)
    ElMessage.success('正在导出 Excel 文件')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function collectorNames(ids: number[]): string {
  if (!ids?.length) return '-'
  return ids.map((id) => collectors.value.find((c) => c.id === id)?.name || `#${id}`).join('、')
}

async function refreshCurrent() {
  await loadCollectors()
  if (activeTab.value === 'tasks') loadCollTasks()
  if (activeTab.value === 'mapping') await loadMappingRows()
}

watch(
  () => detailRunTotal.value,
  (total) => {
    const maxPage = Math.max(1, Math.ceil(total / detailRunPageSize.value))
    if (detailRunPage.value > maxPage) detailRunPage.value = maxPage
  }
)

watch(activeTab, (tab) => {
  if (tab === 'tasks') {
    loadCollTasks()
  } else if (tab === 'mapping') {
    // 进入中英映射表时自动读取所有采集模板的表头字段
    loadMappingRows()
  }
})

// 采集任务 / 模板 / 运行进度变化时由 SSE 推送静默刷新当前标签数据与已打开详情
useRealtime(
  'collectors',
  async () => {
    if (activeTab.value === 'tasks') {
      await loadCollTasks(false)
      if (detailVisible.value && collDetailId.value != null) {
        try {
          const result = await getCollectionTask(collDetailId.value)
          if (collDetailId.value === result.id) collDetail.value = result
        } catch {
          // SSE 静默刷新失败不打断当前查看
        }
      }
    } else if (activeTab.value === 'templates') {
      await loadCollectors(false)
    }
    // 中英映射为可编辑表单页，自动刷新会覆盖未保存输入，因此不自动重载映射行
  },
  { debounceMs: 500 }
)

onMounted(async () => {
  await loadVendors()
  await loadCollectors()
  runMaxConcurrency.value = DEFAULT_RUN_MAX_CONCURRENCY
  loadCollTasks()
  if (activeTab.value === 'mapping') await loadMappingRows()
})
</script>

<template>
  <!-- 方案 D：单卡一体化工作台，工具栏 + 标签页统一收进唯一面板 -->
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 顶部工具栏：左侧按当前标签页展示筛选条件，右侧展示全局操作按钮 -->
      <div class="wb-toolbar">
        <div v-if="activeTab === 'tasks'" class="wb-filters">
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
      <div v-else-if="activeTab === 'templates'" class="wb-filters">
        <el-input
          v-model="collKeyword"
          class="wb-filter-search"
          placeholder="搜索模板名称 / 厂商"
          clearable
          :prefix-icon="Search"
          @keyup.enter="applyCollKeyword"
          @clear="applyCollKeyword"
        />
        <el-button type="primary" :icon="Search" @click="applyCollKeyword">查询</el-button>
        <el-button :icon="Refresh" @click="resetCollKeyword">重置</el-button>
      </div>

        <div class="wb-actions">
          <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
        <el-button
          v-if="activeTab === 'mapping'"
          type="primary"
          :loading="mappingSaving"
          :disabled="!mappingRows.length"
          @click="saveMapping"
        >
          保存映射
        </el-button>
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
        <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹 -->
        <div class="wb-table-wrap">
          <el-table
            v-loading="collLoading"
            :data="collTasks"
            height="100%"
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
                  >
                    <template #default>{{ collTaskPercent(row) }}%</template>
                  </el-progress>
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
              <el-table-column label="操作" width="240">
                <template #default="{ row }">
                  <!-- 行操作按钮统一紧凑排列 -->
                  <div class="row-actions">
                    <el-button link type="primary" @click="openCollDetail(row)">详情</el-button>
                    <el-button link type="primary" @click="openEditTask(row)">编辑</el-button>
                    <el-button link type="primary" @click="handleExport(row)">Excel</el-button>
                    <el-button link type="danger" @click="handleDeleteTask(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <!-- 空状态统一为 el-empty -->
              <template #empty>
                <el-empty description="暂无采集记录" :image-size="72" />
              </template>
          </el-table>
        </div>

        <!-- 底部：统计信息与分页 -->
        <div class="wb-footer">
          <span class="wb-footer-info">共 {{ collTotal }} 条采集记录</span>
          <el-pagination
            v-model:current-page="collPage"
            v-model:page-size="collPageSize"
            :page-sizes="PAGE_SIZE_OPTIONS"
            :total="collTotal"
            layout="total, sizes, prev, pager, next, jumper"
            @current-change="handleCollPageChange"
            @size-change="handleCollSizeChange"
          />
        </div>
      </el-tab-pane>

      <el-tab-pane label="采集模板" name="templates">
        <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹 -->
        <div class="wb-table-wrap">
          <el-table
            v-loading="loading"
            :data="pagedCollectors"
            height="100%"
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
              <el-table-column label="创建时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="操作" width="140">
                <template #default="{ row }">
                  <!-- 行操作按钮统一紧凑排列 -->
                  <div class="row-actions">
                    <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <!-- 空状态统一为 el-empty -->
              <template #empty>
                <el-empty description="暂无采集模板" :image-size="72" />
              </template>
          </el-table>
        </div>
        <!-- 底部：统计信息与分页 -->
        <div class="wb-footer">
          <span class="wb-footer-info">共 {{ filteredCollectors.length }} 个采集模板</span>
          <el-pagination
            v-model:current-page="tplPage"
            v-model:page-size="tplPageSize"
            :page-sizes="PAGE_SIZE_OPTIONS"
            :total="filteredCollectors.length"
            layout="total, sizes, prev, pager, next, jumper"
            @current-change="handleTplPageChange"
            @size-change="handleTplSizeChange"
          />
        </div>
      </el-tab-pane>

      <el-tab-pane label="中英映射表" name="mapping">
        <!-- 数据区：中英映射表按内容自适应高度，外层保持可滚动 -->
        <div class="wb-table-wrap mapping-table-wrap">
          <MappingDescriptionsTable
            :items="mappingPageItems"
            :loading="mappingLoading"
            empty-text="暂无 TextFSM 表头字段，请先创建采集模板"
            @update-cn="updateMappingCn"
          />
        </div>
        <!-- 底部：统计信息与分页 -->
        <div class="wb-footer">
          <span class="wb-footer-info">共 {{ mappingTotal }} 个表头字段</span>
          <el-pagination
            v-model:current-page="mappingPage"
            v-model:page-size="mappingPageSize"
            :page-sizes="PAGE_SIZE_OPTIONS"
            :total="mappingTotal"
            layout="total, sizes, prev, pager, next, jumper"
            @current-change="handleMappingPageChange"
            @size-change="handleMappingSizeChange"
          />
        </div>
      </el-tab-pane>
      </el-tabs>
    </div>

    <!-- 采集运行配置弹窗：保留在根节点内，作为 wb-panel 的兄弟节点 -->
    <el-dialog
      v-model="runVisible"
      :title="editTaskId != null ? `编辑并重新采集 #${editTaskId}` : '新建信息采集'"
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
                :max="MAX_RUN_CONCURRENCY"
                :step="1"
                step-strictly
                controls-position="right"
                style="width: 100%"
                @change="clampRunMaxConcurrency"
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
          {{ editTaskId != null ? '保存并重新采集' : '开始采集' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新建采集模板' : '编辑采集模板'"
      width="900px"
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
        <el-form-item label="名称" prop="name">
          <el-input v-model="form.name" placeholder="例如：设备版本信息" />
        </el-form-item>

        <div class="variant-title">
          <span>厂商命令与解析</span>
          <el-select
            v-model="selectedVendor"
            placeholder="选择厂商"
            filterable
            class="variant-vendor-select"
            @change="handleVendorChange"
          >
            <el-option
              v-for="item in vendors"
              :key="item.code"
              :label="vendorOptionLabel(item)"
              :value="item.code"
            />
          </el-select>
          <span
            v-if="filledVendors.length"
            class="variant-summary"
            :title="filledVendors.map(vendorLabel).join(' / ')"
          >
            已添加：{{ filledVendors.map(vendorLabel).join(' / ') }}
          </span>
        </div>

        <div class="variant-card">
          <template v-if="selectedVendor">
            <el-form-item label="采集命令" label-width="90px" :error="currentCommandError">
              <el-input
                v-model="currentCommand"
                placeholder="例如：display version / show version"
                @focus="clearVariantError(selectedVendor, 'command')"
              />
            </el-form-item>
            <el-form-item label="TextFSM" label-width="90px" :error="currentTextfsmError">
              <el-input
                v-model="currentTextfsm"
                type="textarea"
                :rows="20"
                placeholder="请输入 TextFSM 模板（结构化解析规则）"
                @focus="clearVariantError(selectedVendor, 'textfsm')"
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
          选择厂商并填写内容即添加该厂商；切换到其他厂商可继续添加，未填写内容的厂商不会保存。TextFSM 表头中文名称可在「中英映射表」标签页自动生成并填写。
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
              <el-button size="small" @click="handleExport(collDetail)">导出 Excel</el-button>
            </span>
          </div>
          <el-table
            ref="detailTableRef"
            :data="pagedDetailRuns"
            row-key="id"
            size="small"
            @expand-change="handleDetailExpandChange"
          >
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
            <template #empty>
              <el-empty description="暂无采集记录" :image-size="56" />
            </template>
          </el-table>
          <div class="pagination detail-pagination">
            <el-pagination
              v-model:current-page="detailRunPage"
              v-model:page-size="detailRunPageSize"
              :page-sizes="DIALOG_PAGE_SIZE_OPTIONS"
              :total="detailRunTotal"
              layout="total, sizes, prev, pager, next, jumper"
              @current-change="handleDetailRunPageChange"
              @size-change="handleDetailRunSizeChange"
            />
          </div>
        </template>
        <el-empty v-else-if="!detailLoading" description="未获取到采集详情" />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.detail-pagination {
  margin-top: 10px;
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
  color: var(--el-text-color-secondary);
  line-height: 1.5;
}

.variant-title {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 6px 0 10px;
  font-weight: 600;
}

.variant-vendor-select {
  width: 220px;
}

.variant-summary {
  min-width: 0;
  margin-left: auto;
  overflow: hidden;
  font-size: 12px;
  font-weight: normal;
  color: var(--el-text-color-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 中英映射表放在标签页内容区：铺满剩余高度并允许纵向滚动，左右留白与工具栏对齐 */
.mapping-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 12px var(--na-panel-padding-x);
}

/* 行操作按钮紧凑排列，统一使用 gap 控制间距，避免相邻按钮 margin 叠加撑宽操作列 */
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

.variant-card {
  margin-bottom: 10px;
  padding: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-light);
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

.section-title .header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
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
  color: var(--el-text-color-regular);
}
</style>
