<script setup lang="ts">
import { formatTime } from '../utils/format'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, Plus, QuestionFilled, Refresh, RefreshLeft, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  createConfigCheckRule,
  createConfigCheckRun,
  deleteConfigCheckRule,
  deleteConfigCheckRun,
  getConfigCheckRules,
  getConfigCheckRun,
  getConfigCheckRuns,
  getErrorMessage,
  updateConfigCheckRule,
  updateConfigCheckRun
} from '../api'
import { type ConfigCheckConditionMode, type ConfigCheckItem, type ConfigCheckRule, type ConfigCheckRun, type ConfigCheckRunDetail, type ConfigCheckStep } from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import PaginationBar from '../components/PaginationBar.vue'
import FilterSelect from '../components/FilterSelect.vue'
import SearchInput from '../components/SearchInput.vue'
import { useListPagination } from '../composables/useListPagination'
import { useLocalPagination } from '../composables/useLocalPagination'
import { useSingleExpand } from '../utils/singleExpand'
import { useTabQuery } from '../utils/tabQuery'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

// 配置检查执行状态筛选下拉选项（与 FilterSelect 配合按最长文案自适应宽度）
const CONFIG_CHECK_RUN_STATUS_OPTIONS = [
  { label: '等待中', value: 'pending' },
  { label: '检查中', value: 'running' },
  { label: '全部通过', value: 'success' },
  { label: '存在未通过', value: 'failed' }
]
type ItemMode = 'contains' | 'regex'

// 分支判断条件的提示文案：说明分支通过条件与空接口 / 取反判断用法（填入判断条件输入框占位提示，避免单独占行）
const BRANCH_CONDITION_TIP =
  '分支可不配置检查项，判断条件命中即视为该分支通过；空接口可用「块内为空」分支直接通过，或用「不包含 / 不正则」匹配不存在某配置的块。'
// 判断条件填写示例（鼠标悬停 title 中展示，避免与提示文案争抢占位空间）
const BRANCH_CONDITION_EXAMPLE = '块内存在该配置时才检查本分支，例如：switchport mode access'

// 检查规则弹窗各输入框的悬停提示：所有输入框均通过 title 在鼠标悬停时显示填写说明
const RULE_NAME_TIP = '规则名称用于在规则列表和执行检查时识别规则，不能与已有规则重名，建议写清检查对象与用途。'
const STEP_EXPRESSION_TIP =
  '步骤组合表达式：用序号引用本步检查项（从 1 开始），支持 and / or / not、且 / 或 / 非、&& / || 与括号，例如 1 and (2 or 3)；留空默认全部检查项按「且」组合。'
const ITEM_CONTENT_TIP =
  '检查项配置片段：包含=原文区分大小写匹配；正则=多行正则搜索，特殊字符（如 . * + ? ( ) [ ] 等）需按正则转义。'
const ITEM_MODE_TIP = '检查项匹配方式：包含=原文区分大小写匹配；正则=多行正则搜索。'
const BLOCK_START_TIP =
  '配置块起始条件（必填，仅支持单行）：按行匹配配置块起始行，支持包含 / 正则（默认正则）；块从起始行开始，块名优先取起始正则第一个捕获组，否则取起始行原文。'
const BLOCK_END_TIP =
  '配置块结尾条件（可选，仅支持单行）：按行匹配配置块结尾行，留空表示延伸到下一个起始块或配置末尾；建议华为结尾用正则 ^#$，思科用 ^!$。'
const BLOCK_START_MODE_TIP =
  '配置块起始条件匹配方式：包含=起始行包含指定文本；正则=按正则表达式逐行搜索（特殊字符需转义）。'
const BLOCK_END_MODE_TIP =
  '配置块结尾条件匹配方式：包含=结尾行包含指定文本；正则=按正则表达式逐行搜索（特殊字符需转义）。'
const BRANCH_EXPRESSION_TIP =
  '分支组合表达式：用序号引用本分支检查项（从 1 开始），支持 and / or / not、且 / 或 / 非、&& / || 与括号，例如 1 and (2 or 3)；留空默认全部检查项按「且」组合。'
const BRANCH_CONDITION_MODE_TIP =
  '判断条件匹配方式：包含 / 正则 / 不包含（取反）/ 不正则（取反）/ 块内为空（忽略空行及 #、! 分隔符后为空即命中）。'

interface ItemDraft {
  content: string
  mode: ItemMode
}

interface StepDraft {
  /** 检查项组合表达式，留空时后端按全部检查项「且」组合 */
  expression: string
  items: ItemDraft[]
}

interface BranchDraft {
  /** 分支判断条件：块内存在该配置时才检查本分支的检查项 */
  condition_content: string
  condition_mode: ConfigCheckConditionMode
  /** 分支检查项组合表达式，留空时后端按全部检查项「且」组合 */
  expression: string
  items: ItemDraft[]
}

const activeTab = useTabQuery<'runs' | 'rules'>(['runs', 'rules'], 'runs')

// ---------- 检查记录 ----------
const runs = ref<ConfigCheckRun[]>([])
const runTotal = ref(0)
const runLoading = ref(false)
const runStatus = ref('')
const runKeyword = ref('')

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<ConfigCheckRunDetail | null>(null)
const detailId = ref<number | null>(null)
// 详情抽屉检查结果本地分页：公共 composable 统一处理切片、页大小持久化与越界回退
const {
  page: resultPage,
  pageSize: resultPageSize,
  total: resultTotal,
  items: pagedResults,
  handleSizeChange: handleResultSizeChange
} = useLocalPagination({
  storageKey: 'config_check_results',
  source: () => detail.value?.results,
})
const resultTableRef = ref()
const handleResultExpandChange = useSingleExpand(resultTableRef)

const runStatusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  running: { label: '检查中', type: 'warning' },
  success: { label: '全部通过', type: 'success' },
  failed: { label: '存在未通过', type: 'danger' }
}

const resultStatusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  passed: { label: '通过', type: 'success' },
  failed: { label: '未通过', type: 'danger' },
  error: { label: '异常', type: 'warning' }
}

function runStatusInfo(status: string) {
  return runStatusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function resultStatusInfo(status: string) {
  return resultStatusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function sourceLabel(source: string) {
  if (source === 'backup') return '最近备份'
  if (source === 'live') return '实时抓取'
  return '-'
}

function modeLabel(mode: string) {
  return mode === 'regex' ? '正则' : '包含'
}

const conditionModeLabels: Record<string, string> = {
  contains: '包含',
  regex: '正则',
  not_contains: '不包含（取反）',
  not_regex: '不正则（取反）',
  empty: '块内为空'
}

function conditionModeLabel(mode?: string) {
  return conditionModeLabels[mode || 'regex'] || mode || '正则'
}

/** 按规则实际配置的检查内容生成展示名称 */
function ruleScopeLabel(row: ConfigCheckRule) {
  const hasSteps = (row.step_count || 0) > 0 || (row.steps?.length || 0) > 0
  const hasBlocks = (row.branch_count || 0) > 0 || (row.branches?.length || 0) > 0
  if (hasSteps && hasBlocks) return '整份配置 + 配置块'
  return hasBlocks ? '配置块' : '整份配置'
}

/** 规则列表“检查内容”列的彩色标签：整份配置蓝色、配置块橙色，分别展示 */
function ruleScopeTags(row: ConfigCheckRule) {
  const hasSteps = (row.step_count || 0) > 0 || (row.steps?.length || 0) > 0
  const hasBlocks = (row.branch_count || 0) > 0 || (row.branches?.length || 0) > 0
  const tags: Array<{ label: string; type: TagType }> = []
  if (hasSteps || !hasBlocks) tags.push({ label: '整份配置', type: 'primary' })
  if (hasBlocks) tags.push({ label: '配置块', type: 'warning' })
  return tags
}

function hasBlockDetail(detail?: {
  blocks?: unknown
  matched_count?: number
  block?: unknown
} | null) {
  return Boolean(detail && (detail.blocks || detail.matched_count != null || detail.block))
}

function runPercent(run: ConfigCheckRun): number {
  if (!run.total) return run.status === 'success' ? 100 : 0
  return Math.min(100, Math.round(((run.passed + run.failed) / run.total) * 100))
}

let runsRequestSeq = 0
async function loadRuns(showLoading = true) {
  const seq = ++runsRequestSeq
  if (showLoading) runLoading.value = true
  try {
    const result = await getConfigCheckRuns({
      page: runPage.value,
      page_size: runPageSize.value,
      status: runStatus.value || undefined,
      keyword: runKeyword.value.trim() || undefined
    })
    // 只应用最后一次请求结果，避免快速翻页/筛选时旧响应覆盖新数据
    if (seq !== runsRequestSeq) return
    runs.value = result.items
    runTotal.value = result.total
  } catch (error) {
    if (seq === runsRequestSeq && showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (seq === runsRequestSeq && showLoading) runLoading.value = false
  }
}

// 检查记录分页：公共分页逻辑统一处理页码、页大小持久化与加载
const {
  page: runPage,
  pageSize: runPageSize,
  reloadFirstPage: reloadRunsFirstPage,
  handlePageChange: handleRunPageChange,
  handleSizeChange: handleRunSizeChange
} = useListPagination({
  storageKey: 'config_check_runs',
  load: () => loadRuns()
})

function searchRuns() {
  reloadRunsFirstPage()
}

/** 规则列表在前端按关键词过滤，查询按钮用于重新拉取最新规则 */
function searchRules() {
  loadRules()
}

function resetRuleFilters() {
  ruleKeyword.value = ''
  loadRules()
}

function resetRunFilters() {
  runStatus.value = ''
  runKeyword.value = ''
  reloadRunsFirstPage()
}

let detailRequestSeq = 0
async function loadDetail(id: number, showLoading = true) {
  const seq = ++detailRequestSeq
  if (showLoading) detailLoading.value = true
  try {
    const result = await getConfigCheckRun(id)
    if (seq !== detailRequestSeq || detailId.value !== id) return
    detail.value = result
  } catch (error) {
    if (seq === detailRequestSeq && showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (seq === detailRequestSeq && showLoading) detailLoading.value = false
  }
}

function openDetail(row: ConfigCheckRun) {
  detailId.value = row.id
  detailVisible.value = true
  detail.value = null
  resultPage.value = 1
  loadDetail(row.id)
}

async function handleDeleteRun(row: ConfigCheckRun) {
  if (['pending', 'running'].includes(row.status)) {
    ElMessage.warning('检查正在执行中，暂不能删除')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定删除检查记录「${row.rule_name}」吗？删除后明细不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteConfigCheckRun(row.id)
    ElMessage.success('检查记录已删除')
    if (detail.value?.id === row.id) {
      detailVisible.value = false
      detail.value = null
    }
    loadRuns()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// ---------- 检查规则 ----------
const rules = ref<ConfigCheckRule[]>([])
const rulesLoading = ref(false)
const ruleKeyword = ref('')

const ruleVisible = ref(false)
const ruleSaving = ref(false)
const editingId = ref<number | null>(null)
const ruleForm = reactive({
  name: '',
  use_steps: true,
  use_blocks: false,
  block_start_content: '',
  block_start_mode: 'regex' as ItemMode,
  block_end_content: '',
  block_end_mode: 'regex' as ItemMode,
  steps: [] as StepDraft[],
  branches: [] as BranchDraft[]
})

const filteredRules = computed(() => {
  const text = ruleKeyword.value.trim().toLowerCase()
  if (!text) return rules.value
  return rules.value.filter((rule) => rule.name.toLowerCase().includes(text))
})

let rulesRequestSeq = 0
async function loadRules(showLoading = true) {
  const seq = ++rulesRequestSeq
  if (showLoading) rulesLoading.value = true
  try {
    const result = await getConfigCheckRules()
    if (seq !== rulesRequestSeq) return
    rules.value = result.items
  } catch (error) {
    if (seq === rulesRequestSeq && showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (seq === rulesRequestSeq && showLoading) rulesLoading.value = false
  }
}

function defaultStepExpression(relation: string | undefined, itemCount: number): string {
  if (itemCount <= 0) return ''
  const sep = relation === 'or' ? ' or ' : ' and '
  return Array.from({ length: itemCount }, (_, index) => index + 1).join(sep)
}

function emptyStep(): StepDraft {
  return { expression: '', items: [{ content: '', mode: 'regex' }] }
}

function emptyBranch(): BranchDraft {
  return {
    condition_content: '',
    condition_mode: 'regex',
    expression: '',
    items: [{ content: '', mode: 'regex' }]
  }
}

function resetRuleForm() {
  editingId.value = null
  ruleForm.name = ''
  ruleForm.use_steps = true
  ruleForm.use_blocks = false
  ruleForm.block_start_content = ''
  ruleForm.block_start_mode = 'regex'
  ruleForm.block_end_content = ''
  ruleForm.block_end_mode = 'regex'
  ruleForm.steps = [emptyStep()]
  ruleForm.branches = [emptyBranch()]
}

function openCreateRule() {
  resetRuleForm()
  ruleVisible.value = true
}

function mapItems(items: ConfigCheckItem[] | undefined): ItemDraft[] {
  return (items || []).map((item) => ({
    content: item.content,
    mode: item.mode === 'contains' ? 'contains' : 'regex'
  }))
}

function mapSteps(steps: ConfigCheckStep[] | undefined): StepDraft[] {
  return (steps || []).map((step) => {
    const items = mapItems(step.items)
    return {
      // 旧规则没有表达式时按原 relation 推导默认表达式用于回显
      expression:
        step.expression || defaultStepExpression(step.relation, items.length),
      items
    }
  })
}

function openEditRule(row: ConfigCheckRule) {
  editingId.value = row.id
  ruleForm.name = row.name
  ruleForm.block_start_content = row.block_start_content || ''
  ruleForm.block_start_mode = row.block_start_mode === 'contains' ? 'contains' : 'regex'
  ruleForm.block_end_content = row.block_end_content || ''
  ruleForm.block_end_mode = row.block_end_mode === 'contains' ? 'contains' : 'regex'
  const steps = mapSteps(row.steps)
  let branches: BranchDraft[] = (row.branches || []).map((branch) => ({
    condition_content: branch.condition_content || '',
    condition_mode: (branch.condition_mode || 'regex') as ConfigCheckConditionMode,
    expression: branch.expression || '',
    items: mapItems(branch.items)
  }))
  let legacyBlock = false
  if (row.check_type === 'block' && !branches.length && steps.length) {
    // 兼容尚未迁移的旧版配置块规则：规则级步骤合并为默认分支（判断条件 .* 命中所有块）
    legacyBlock = true
    const flatItems = steps.flatMap((step) => step.items)
    branches = [
      {
        condition_content: '.*',
        condition_mode: 'regex',
        expression: '',
        items: flatItems.length ? flatItems : [{ content: '', mode: 'regex' }]
      }
    ]
  }
  ruleForm.use_blocks =
    branches.length > 0 ||
    Boolean((row.block_start_content || '').trim()) ||
    row.check_type === 'block'
  ruleForm.use_steps = !legacyBlock && (steps.length > 0 || !ruleForm.use_blocks)
  ruleForm.steps = steps.length && !legacyBlock ? steps : [emptyStep()]
  ruleForm.branches = branches.length ? branches : [emptyBranch()]
  ruleVisible.value = true
}

function addStep(steps: StepDraft[]) {
  steps.push(emptyStep())
}

function removeStep(steps: StepDraft[], index: number) {
  steps.splice(index, 1)
}

function addBranch() {
  ruleForm.branches.push(emptyBranch())
}

function removeBranch(index: number) {
  ruleForm.branches.splice(index, 1)
}

type CheckItemOwner = { expression: string; items: ItemDraft[] }

function addItem(target: CheckItemOwner) {
  const previousCount = target.items.length
  const nextCount = previousCount + 1
  // 若当前表达式是简单的全部「且 / 或」链，自动追加新序号，避免新增检查项后漏引用
  const simpleAnd = defaultStepExpression('and', previousCount)
  const simpleOr = defaultStepExpression('or', previousCount)
  const trimmed = target.expression.trim()
  target.items.push({ content: '', mode: 'regex' })
  if (trimmed && trimmed === simpleAnd) {
    target.expression = `${trimmed} and ${nextCount}`
  } else if (trimmed && trimmed === simpleOr) {
    target.expression = `${trimmed} or ${nextCount}`
  }
}

function removeItem(target: CheckItemOwner, index: number, allowEmpty = false) {
  if (!allowEmpty && target.items.length <= 1) return
  const previousCount = target.items.length
  const trimmed = target.expression.trim()
  const simpleAnd = defaultStepExpression('and', previousCount)
  const simpleOr = defaultStepExpression('or', previousCount)
  target.items.splice(index, 1)
  const nextCount = target.items.length
  // 简单链式表达式同步重排序号；复杂表达式保留原文，由保存校验提示用户调整
  if (trimmed && trimmed === simpleAnd) {
    target.expression = defaultStepExpression('and', nextCount)
  } else if (trimmed && trimmed === simpleOr) {
    target.expression = defaultStepExpression('or', nextCount)
  }
}

function validateStepList(steps: StepDraft[], prefix = ''): string {
  if (!steps.length) return `${prefix}请至少添加一个检查步骤`
  for (let index = 0; index < steps.length; index += 1) {
    const step = steps[index]
    if (!step.items.length) return `${prefix}第 ${index + 1} 步至少需要一条检查项`
    if (step.items.some((item) => !item.content.trim())) {
      return `${prefix}第 ${index + 1} 步存在空的检查内容`
    }
  }
  return ''
}

function validateRuleForm(): string {
  if (!ruleForm.name.trim()) return '请输入检查规则名称'
  if (!ruleForm.use_steps && !ruleForm.use_blocks) {
    return '请至少启用整份配置检查或配置块检查'
  }
  if (ruleForm.use_steps) {
    const message = validateStepList(ruleForm.steps)
    if (message) return message
  }
  if (!ruleForm.use_blocks) return ''
  if (!ruleForm.block_start_content.trim()) return '请填写配置块起始条件'
  if (ruleForm.block_start_content.includes('\n')) return '配置块起始条件仅支持单行'
  if (ruleForm.block_end_content.includes('\n')) return '配置块结尾条件仅支持单行'
  if (!ruleForm.branches.length) return '请至少添加一个分支判断'
  for (let index = 0; index < ruleForm.branches.length; index += 1) {
    const branch = ruleForm.branches[index]
    if (branch.condition_mode !== 'empty') {
      if (!branch.condition_content.trim()) {
        return `请填写第 ${index + 1} 个分支的判断条件`
      }
      if (branch.condition_content.includes('\n')) {
        return `第 ${index + 1} 个分支的判断条件仅支持单行`
      }
    }
    if (branch.expression.trim() && !branch.items.length) {
      return `第 ${index + 1} 个分支未配置检查项时不能填写组合表达式`
    }
    if (branch.items.some((item) => !item.content.trim())) {
      return `第 ${index + 1} 个分支存在空的检查内容`
    }
  }
  return ''
}

async function submitRule() {
  const message = validateRuleForm()
  if (message) {
    ElMessage.warning(message)
    return
  }
  const itemPayload = (item: ItemDraft) => ({
    content: item.content,
    mode: item.mode
  })
  const stepPayload = (step: StepDraft) => ({
    expression: step.expression.trim(),
    items: step.items.map(itemPayload)
  })
  const payload = {
    name: ruleForm.name.trim(),
    check_type: 'unified',
    block_start_content: ruleForm.use_blocks ? ruleForm.block_start_content : '',
    block_start_mode: ruleForm.use_blocks ? ruleForm.block_start_mode : 'regex',
    block_end_content: ruleForm.use_blocks ? ruleForm.block_end_content : '',
    block_end_mode: ruleForm.use_blocks ? ruleForm.block_end_mode : 'regex',
    steps: ruleForm.use_steps ? ruleForm.steps.map(stepPayload) : [],
    branches: ruleForm.use_blocks
      ? ruleForm.branches.map((branch) => ({
          condition_content: branch.condition_content,
          condition_mode: branch.condition_mode,
          expression: branch.expression.trim(),
          items: branch.items.map(itemPayload)
        }))
      : []
  }
  ruleSaving.value = true
  try {
    if (editingId.value) {
      await updateConfigCheckRule(editingId.value, payload)
      ElMessage.success('检查规则已保存')
    } else {
      await createConfigCheckRule(payload)
      ElMessage.success('检查规则已创建')
    }
    ruleVisible.value = false
    await loadRules()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    ruleSaving.value = false
  }
}

async function handleDeleteRule(row: ConfigCheckRule) {
  try {
    await ElMessageBox.confirm(
      `确定删除检查规则「${row.name}」吗？历史检查记录会保留。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteConfigCheckRule(row.id)
    ElMessage.success('检查规则已删除')
    loadRules()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// ---------- 发起检查 ----------
const runVisible = ref(false)
const runSaving = ref(false)
const editRunId = ref<number | null>(null)
const runRuleId = ref<number | null>(null)
const runSource = ref<'live' | 'backup'>('live')
const runDeviceIds = ref<number[]>([])
// 本次检查并发数：默认 20，范围 1~32（与后端校验保持一致）
const DEFAULT_RUN_MAX_CONCURRENCY = 20
const MAX_RUN_CONCURRENCY = 32
const runMaxConcurrency = ref(DEFAULT_RUN_MAX_CONCURRENCY)

// 规范化检查并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32
function normalizeRunMaxConcurrency(value: unknown) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULT_RUN_MAX_CONCURRENCY
  return Math.min(Math.max(Math.round(number), 1), MAX_RUN_CONCURRENCY)
}

function clampRunMaxConcurrency() {
  runMaxConcurrency.value = normalizeRunMaxConcurrency(runMaxConcurrency.value)
}

function openRunDialog(rule?: ConfigCheckRule) {
  editRunId.value = null
  runRuleId.value = rule?.id ?? rules.value[0]?.id ?? null
  runSource.value = 'live'
  runDeviceIds.value = []
  runMaxConcurrency.value = DEFAULT_RUN_MAX_CONCURRENCY
  runVisible.value = true
  if (!rules.value.length) loadRules()
}

async function openEditRun(row: ConfigCheckRun) {
  if (['pending', 'running'].includes(row.status)) {
    ElMessage.warning('检查正在执行中，不允许编辑；请等待执行结束')
    return
  }
  try {
    // 旧记录可能未保存 device_ids，通过详情从检查结果中推导目标设备
    let deviceIds = row.device_ids || []
    if (!deviceIds.length) {
      const record = await getConfigCheckRun(row.id)
      deviceIds = (record.device_ids || []).length
        ? record.device_ids || []
        : Array.from(
            new Set(
              (record.results || [])
                .map((item) => item.device_id)
                .filter((value): value is number => value != null)
            )
          )
    }
    editRunId.value = row.id
    runRuleId.value = row.rule_id ?? null
    runSource.value = row.source === 'backup' ? 'backup' : 'live'
    runDeviceIds.value = [...deviceIds]
    // 编辑回显并发数并收敛到 1~32，旧记录缺省时使用默认值 20
    runMaxConcurrency.value = normalizeRunMaxConcurrency(
      row.max_concurrency ?? DEFAULT_RUN_MAX_CONCURRENCY
    )
    runVisible.value = true
    if (!rules.value.length) loadRules()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function submitRun() {
  if (!runRuleId.value) {
    ElMessage.warning('请选择检查规则')
    return
  }
  if (!runDeviceIds.value.length) {
    ElMessage.warning('请选择至少一台目标设备')
    return
  }
  // 提交前再次收敛并发数，避免手动输入越界值
  clampRunMaxConcurrency()
  const payload = {
    rule_id: runRuleId.value,
    device_ids: runDeviceIds.value,
    source: runSource.value,
    max_concurrency: runMaxConcurrency.value
  }
  const isEdit = editRunId.value != null
  runSaving.value = true
  try {
    const saved = isEdit
      ? await updateConfigCheckRun(editRunId.value as number, payload)
      : await createConfigCheckRun(payload)
    ElMessage.success(isEdit ? '已保存并重新开始检查' : '配置检查已开始')
    editRunId.value = null
    runVisible.value = false
    if (!isEdit) runPage.value = 1
    await loadRuns()
    // 直接打开详情，便于查看每台设备的实时检查进度
    detailId.value = saved.id
    detailVisible.value = true
    detail.value = null
    resultPage.value = 1
    loadDetail(saved.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    runSaving.value = false
  }
}

function refreshCurrent() {
  if (activeTab.value === 'runs') loadRuns()
  else loadRules()
}

watch(activeTab, (tab) => {
  if (tab === 'runs') loadRuns()
  else loadRules()
})

// 配置检查规则 / 运行中任务进度变化时由 SSE 推送静默刷新列表与详情抽屉
useRealtime(
  'config_check',
  async () => {
    if (activeTab.value === 'runs') {
      await loadRuns(false)
      if (detailVisible.value && detailId.value != null) {
        await loadDetail(detailId.value, false)
      }
    } else {
      await loadRules(false)
    }
  },
  { debounceMs: 500 }
)

onMounted(() => {
  loadRuns()
  loadRules()
})
</script>

<template>
  <!-- 方案 D：单卡一体化工作台，工具栏 + 标签页统一收进唯一面板 -->
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 标签页：检查记录 / 检查规则，页签在面板顶部，各页签内独立工具栏 -->
      <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="检查记录" name="runs">
        <!-- 页签工具栏：左侧筛选条件，右侧刷新 / 新建检查 -->
        <div class="wb-toolbar">
          <div class="wb-filters">
            <SearchInput
              v-model="runKeyword"
              class="wb-filter-search"
              placeholder="搜索规则名称 / 创建人"
              @search="searchRuns"
            />
            <FilterSelect
              v-model="runStatus"
              :options="CONFIG_CHECK_RUN_STATUS_OPTIONS"
              placeholder="检查状态"
              clearable
              @change="searchRuns"
              @clear="searchRuns"
            />
            <el-button type="primary" :icon="Search" @click="searchRuns">查询</el-button>
            <el-button :icon="RefreshLeft" @click="resetRunFilters">重置</el-button>
          </div>
          <div class="wb-actions">
            <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
            <el-button type="primary" :icon="Plus" @click="openRunDialog()">新建检查</el-button>
          </div>
        </div>
        <!-- 数据区：单卡内统一边框表格，无斑马纹 -->
        <div class="wb-table-wrap">
          <el-table
            v-loading="runLoading"
            :data="runs"
            height="100%"
          >
              <el-table-column prop="rule_name" label="检查规则" min-width="160" show-overflow-tooltip />
              <el-table-column label="配置来源" width="110">
                <template #default="{ row }">{{ sourceLabel(row.source) }}</template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }">
                  <el-tag :type="runStatusInfo(row.status).type" size="small">
                    {{ runStatusInfo(row.status).label }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="进度" min-width="200">
                <template #default="{ row }">
                  <el-progress
                    :percentage="runPercent(row)"
                    :stroke-width="8"
                    :status="row.failed ? 'exception' : undefined"
                  >
                    <template #default>
                      <span>{{ runPercent(row) }}%</span>
                    </template>
                  </el-progress>
                  <div class="muted progress-text">
                    通过 {{ row.passed || 0 }} · 未通过 {{ row.failed || 0 }} / 共 {{ row.total || 0 }}
                  </div>
                </template>
              </el-table-column>
              <el-table-column label="创建时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="创建人" width="110">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="170">
                <template #default="{ row }">
                  <!-- 行操作按钮统一紧凑排列 -->
                  <div class="row-actions">
                    <el-button link type="primary" @click="openDetail(row)">详情</el-button>
                    <el-button link type="primary" @click="openEditRun(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDeleteRun(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <!-- 空状态统一为 el-empty -->
              <template #empty>
                <el-empty description="暂无检查记录" :image-size="72" />
              </template>
          </el-table>
        </div>

        <!-- 底部：公共分页组件统一统计信息与分页 -->
        <PaginationBar
          v-model:page="runPage"
          v-model:page-size="runPageSize"
          :total="runTotal"
          variant="footer"
          :info="`共 ${runTotal} 条检查记录`"
          @page-change="handleRunPageChange"
          @size-change="handleRunSizeChange"
        />
      </el-tab-pane>

      <el-tab-pane label="检查规则" name="rules">
        <!-- 页签工具栏：左侧规则名称搜索，右侧刷新 / 新建规则 -->
        <div class="wb-toolbar">
          <div class="wb-filters">
            <SearchInput
              v-model="ruleKeyword"
              class="wb-filter-search"
              placeholder="搜索规则名称"
              @search="searchRules"
            />
            <el-button type="primary" :icon="Search" @click="searchRules">查询</el-button>
            <el-button :icon="RefreshLeft" @click="resetRuleFilters">重置</el-button>
          </div>
          <div class="wb-actions">
            <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
            <el-button type="primary" :icon="Plus" @click="openCreateRule">新建规则</el-button>
          </div>
        </div>
        <!-- 数据区：单卡内统一边框表格，无斑马纹 -->
        <div class="wb-table-wrap">
          <el-table
            v-loading="rulesLoading"
            :data="filteredRules"
            height="100%"
          >
              <el-table-column prop="name" label="规则名称" min-width="170" show-overflow-tooltip />
              <el-table-column label="检查内容" width="170">
                <template #default="{ row }">
                  <span class="rule-scope-tags">
                    <el-tag
                      v-for="tag in ruleScopeTags(row)"
                      :key="tag.label"
                      size="small"
                      effect="plain"
                      :type="tag.type"
                      class="rule-scope-tag"
                    >
                      {{ tag.label }}
                    </el-tag>
                  </span>
                </template>
              </el-table-column>
              <el-table-column label="步骤 / 分支 / 检查项" width="200">
                <template #default="{ row }">
                  {{ row.step_count || 0 }} 步 / {{ row.branch_count || 0 }} 分支 / {{ row.item_count }} 项
                </template>
              </el-table-column>
              <el-table-column label="更新时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.updated_at) }}</template>
              </el-table-column>
              <el-table-column label="创建人" width="110">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="190">
                <template #default="{ row }">
                  <!-- 行操作按钮统一紧凑排列 -->
                  <div class="row-actions">
                    <el-button link type="primary" @click="openRunDialog(row)">执行</el-button>
                    <el-button link type="primary" @click="openEditRule(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDeleteRule(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <!-- 空状态统一为 el-empty -->
              <template #empty>
                <el-empty description="暂无检查规则" :image-size="72" />
              </template>
          </el-table>
        </div>
        <!-- 底部：统计信息（规则列表原本无分页） -->
        <div class="wb-footer">
          <span class="wb-footer-info">共 {{ filteredRules.length }} 条检查规则</span>
        </div>
      </el-tab-pane>
      </el-tabs>
    </div>

    <el-dialog
      v-model="runVisible"
      :title="editRunId != null ? `编辑并重新检查 #${editRunId}` : '新建配置检查'"
      width="720px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-form-item label="检查规则">
          <el-select v-model="runRuleId" placeholder="请选择检查规则" style="width: 100%">
            <el-option
              v-for="rule in rules"
              :key="rule.id"
              :label="`${rule.name}（${ruleScopeLabel(rule)} / ${rule.step_count || 0} 步 / ${rule.branch_count || 0} 分支 / ${rule.item_count} 项）`"
              :value="rule.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="配置来源">
          <el-radio-group v-model="runSource">
            <el-radio-button value="live">实时抓取运行配置</el-radio-button>
            <el-radio-button value="backup">使用最近一次备份</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="并发数">
          <el-input-number
            v-model="runMaxConcurrency"
            :min="1"
            :max="MAX_RUN_CONCURRENCY"
            :step="1"
            step-strictly
            controls-position="right"
            style="width: 200px"
            @change="clampRunMaxConcurrency"
          />
          <span class="form-tip" style="margin-left: 10px">
            同时检查的设备数上限（1~{{ MAX_RUN_CONCURRENCY }}，默认 {{ DEFAULT_RUN_MAX_CONCURRENCY }}）
          </span>
        </el-form-item>
        <el-form-item label="目标设备">
          <DevicePicker v-model="runDeviceIds" />
        </el-form-item>
      </el-form>
      <div class="form-tip">
        实时抓取会通过 SSH 读取设备当前运行配置，耗时较长但结果最准确；使用备份不占用设备，但配置可能不是最新。
      </div>
      <template #footer>
        <el-button @click="runVisible = false">取消</el-button>
        <el-button type="primary" :icon="VideoPlay" :loading="runSaving" @click="submitRun">
          {{ editRunId != null ? '保存并重新检查' : '开始检查' }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="ruleVisible"
      :title="editingId ? '编辑检查规则' : '新建检查规则'"
      width="880px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <!-- 规则名称输入框与查看规则说明同行，缩短输入框节省纵向空间 -->
        <div class="rule-name-row">
          <el-form-item label="规则名称" class="rule-name-item">
            <el-input
              v-model="ruleForm.name"
              placeholder="例如：核心交换机基线检查"
              maxlength="128"
              :title="RULE_NAME_TIP"
            />
          </el-form-item>
          <el-popover
            placement="bottom-end"
            :width="560"
            trigger="hover"
            :show-after="100"
            :hide-after="150"
          >
            <template #reference>
              <el-button link type="primary" :icon="QuestionFilled" class="rule-tip-trigger">
                查看规则说明
              </el-button>
            </template>
            <!-- 规则详细说明收纳到悬停浮层，避免长段文字占用弹窗上下空间 -->
            <div class="rule-tip-popover">
              <p v-if="ruleForm.use_blocks">
                起始 / 结尾条件按行匹配（包含=该行包含文本，正则=该行正则搜索，默认为正则）；匹配到的每个配置块（内容包含起始行与结尾行）都按下方分支判断逐块执行。每个分支先判断块内是否存在判断条件，命中后再按组合表达式检查该分支的检查项；一个配置块命中任意一个分支即视为正常，未命中任何分支判断条件则视为未通过。块名优先取起始正则的第一个捕获组，否则取起始行原文。配置了整份配置步骤时，未命中任何配置块会忽略配置块部分；仅配置块规则时未匹配到任何配置块视为未通过。
              </p>
              <p v-if="ruleForm.use_steps">
                整份配置步骤只检查未被任何配置块覆盖的配置文本（未启用配置块时检查完整配置）；步骤按顺序执行：前一步全部满足后才会继续检查下一步；每个步骤内的检查项用序号（1、2、3…）配合表达式自定义「且 / 或」组合，可为每项单独选择「包含」或「正则」，默认为正则。整份配置步骤与所有命中的配置块都通过时规则才通过。
              </p>
              <p class="step-expression-tip">
                步骤表达式支持 <code>and</code> / <code>or</code> / <code>not</code> 与括号（也可写 且 / 或 / 非、&& / ||），例如 <code>1 and (2 or 3)</code> 表示第 1 项必须存在且第 2、3 项至少存在一项；留空默认全部检查项按「且」组合。
              </p>
            </div>
          </el-popover>
        </div>
        <el-form-item label="检查内容">
          <div class="scope-switches">
            <el-checkbox v-model="ruleForm.use_steps">整份配置检查（未命中配置块的配置文本）</el-checkbox>
            <el-checkbox v-model="ruleForm.use_blocks">配置块检查（按起止条件提取并逐块分支判断）</el-checkbox>
          </div>
        </el-form-item>
      </el-form>

      <!-- 整份配置检查：与检查内容中的勾选项顺序一致，放在配置块检查前面 -->
      <el-card v-if="ruleForm.use_steps" shadow="never" class="section-card">
        <template #header>
          <div class="step-header">
            <span class="step-title">整份配置检查</span>
            <span class="muted section-hint">未命中配置块的配置文本；步骤按顺序执行</span>
          </div>
        </template>
        <div class="step-list">
          <el-card
            v-for="(step, stepIndex) in ruleForm.steps"
            :key="stepIndex"
            shadow="never"
            class="step-card"
          >
            <template #header>
              <div class="step-header">
                <span class="step-title">第 {{ stepIndex + 1 }} 步</span>
                <el-input
                  v-model="step.expression"
                  size="small"
                  clearable
                  maxlength="2000"
                  placeholder="组合表达式：如 1 and (2 or 3)"
                  :title="STEP_EXPRESSION_TIP"
                  class="step-expression"
                />
                <el-button
                  link
                  type="danger"
                  :icon="Delete"
                  :disabled="ruleForm.steps.length <= 1"
                  @click="removeStep(ruleForm.steps, stepIndex)"
                >
                  删除步骤
                </el-button>
              </div>
            </template>

            <div v-for="(item, itemIndex) in step.items" :key="itemIndex" class="item-row">
              <span class="item-index">{{ itemIndex + 1 }}</span>
              <el-input
                v-model="item.content"
                placeholder="配置片段，例如：interface GigabitEthernet0/0/1（正则模式需转义特殊字符）"
                :title="ITEM_CONTENT_TIP"
              />
              <el-select v-model="item.mode" class="item-mode-select" :title="ITEM_MODE_TIP">
                <el-option label="包含" value="contains" />
                <el-option label="正则" value="regex" />
              </el-select>
              <el-button
                link
                type="danger"
                :icon="Delete"
                :disabled="step.items.length <= 1"
                @click="removeItem(step, itemIndex)"
              />
            </div>
            <el-button link type="primary" :icon="Plus" @click="addItem(step)">添加检查项</el-button>
          </el-card>
        </div>

        <el-button type="primary" plain :icon="Plus" @click="addStep(ruleForm.steps)">
          添加检查步骤
        </el-button>
      </el-card>

      <!-- 配置块检查：起止条件与分支判断收进同一张大卡片，用内嵌区和左侧引导线体现从属关系 -->
      <el-card v-if="ruleForm.use_blocks" shadow="never" class="section-card block-section-card">
        <template #header>
          <div class="step-header">
            <span class="step-title">配置块检查</span>
            <span class="muted section-hint">按起止条件提取配置块，块内命中任一分支即视为该块通过</span>
          </div>
        </template>

        <div class="block-def-card">
          <div class="block-def-title">配置块起止条件</div>
          <div class="block-row">
            <span class="block-label">起始</span>
            <el-input
              v-model="ruleForm.block_start_content"
              placeholder="例如：^interface\s+GigabitEthernet 或 interface GigabitEthernet"
              :title="BLOCK_START_TIP"
            />
            <el-select v-model="ruleForm.block_start_mode" style="width: 110px" :title="BLOCK_START_MODE_TIP">
              <el-option label="包含" value="contains" />
              <el-option label="正则" value="regex" />
            </el-select>
          </div>
          <div class="block-row block-row-last">
            <span class="block-label">结尾</span>
            <el-input
              v-model="ruleForm.block_end_content"
              placeholder="可选，留空到下一个起始块或配置末尾；建议华为结尾用正则 ^#$，思科用 ^!$"
              :title="BLOCK_END_TIP"
            />
            <el-select v-model="ruleForm.block_end_mode" style="width: 110px" :title="BLOCK_END_MODE_TIP">
              <el-option label="包含" value="contains" />
              <el-option label="正则" value="regex" />
            </el-select>
          </div>
        </div>

        <div class="branch-section">
          <div class="branch-section-header">
            <span class="branch-section-title">分支判断</span>
            <span class="muted section-hint">
              共 {{ ruleForm.branches.length }} 个分支，块内命中任意一个分支即视为该块通过
            </span>
          </div>
          <div class="branch-list">
            <el-card
              v-for="(branch, branchIndex) in ruleForm.branches"
              :key="branchIndex"
              shadow="never"
              class="branch-card"
            >
              <template #header>
                <div class="step-header">
                  <span class="step-title">分支 {{ branchIndex + 1 }}</span>
                  <el-input
                    v-model="branch.expression"
                    size="small"
                    clearable
                    maxlength="2000"
                    placeholder="组合表达式：如 1 and (2 or 3)，留空默认全部检查项「且」组合（支持 and / or / not、且 / 或 / 非、&& / || 与括号）"
                    :title="BRANCH_EXPRESSION_TIP"
                    class="branch-expression"
                  />
                  <el-button
                    link
                    type="danger"
                    :icon="Delete"
                    :disabled="ruleForm.branches.length <= 1"
                    @click="removeBranch(branchIndex)"
                  >
                    删除分支
                  </el-button>
                </div>
              </template>

              <div class="branch-condition-row">
                <span class="branch-label">判断条件</span>
                <el-input
                  v-model="branch.condition_content"
                  :disabled="branch.condition_mode === 'empty'"
                  :placeholder="branch.condition_mode === 'empty' ? '块内没有任何子配置时命中（无需填写）' : BRANCH_CONDITION_TIP"
                  :title="branch.condition_mode === 'empty' ? '块内没有任何子配置时命中（无需填写）' : BRANCH_CONDITION_TIP + ' 示例：' + BRANCH_CONDITION_EXAMPLE"
                />
                <el-select
                  v-model="branch.condition_mode"
                  class="branch-condition-mode"
                  :title="BRANCH_CONDITION_MODE_TIP"
                >
                  <el-option label="包含" value="contains" />
                  <el-option label="正则" value="regex" />
                  <el-option label="不包含（取反）" value="not_contains" />
                  <el-option label="不正则（取反）" value="not_regex" />
                  <el-option label="块内为空" value="empty" />
                </el-select>
              </div>
              <div class="branch-items">
                <div v-for="(item, itemIndex) in branch.items" :key="itemIndex" class="item-row">
                  <span class="item-index">{{ itemIndex + 1 }}</span>
                  <el-input
                    v-model="item.content"
                    placeholder="配置片段，例如：interface GigabitEthernet0/0/1（正则模式需转义特殊字符）"
                    :title="ITEM_CONTENT_TIP"
                  />
                  <el-select v-model="item.mode" class="item-mode-select" :title="ITEM_MODE_TIP">
                    <el-option label="包含" value="contains" />
                    <el-option label="正则" value="regex" />
                  </el-select>
                  <el-button
                    link
                    type="danger"
                    :icon="Delete"
                    @click="removeItem(branch, itemIndex, true)"
                  />
                </div>
                <div v-if="!branch.items.length" class="muted branch-empty-tip">
                  未配置检查项，判断条件命中即视为该分支通过
                </div>
                <el-button link type="primary" :icon="Plus" @click="addItem(branch)">添加检查项</el-button>
              </div>
            </el-card>
          </div>

          <el-button type="primary" plain :icon="Plus" @click="addBranch">添加分支判断</el-button>
        </div>
      </el-card>

      <template #footer>
        <el-button @click="ruleVisible = false">取消</el-button>
        <el-button type="primary" :loading="ruleSaving" @click="submitRule">保存</el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="detailVisible"
      title="检查详情"
      size="980px"
      destroy-on-close
      class="pagination-drawer"
    >
      <div v-loading="detailLoading" class="pagination-layout">
        <template v-if="detail">
          <el-descriptions :column="4" border size="small">
            <el-descriptions-item label="检查规则">{{ detail.rule_name }}</el-descriptions-item>
            <el-descriptions-item label="请求来源">{{ sourceLabel(detail.source) }}</el-descriptions-item>
            <el-descriptions-item label="并发数">{{ detail.max_concurrency ?? DEFAULT_RUN_MAX_CONCURRENCY }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="runStatusInfo(detail.status).type" size="small">
                {{ runStatusInfo(detail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="进度">
              {{ runPercent(detail) }}% · 通过 {{ detail.passed }} · 未通过 {{ detail.failed }} / 共 {{ detail.total }}
            </el-descriptions-item>
            <el-descriptions-item label="创建人">{{ detail.created_by || '-' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ formatTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="开始时间">{{ formatTime(detail.started_at) }}</el-descriptions-item>
            <el-descriptions-item label="结束时间">{{ formatTime(detail.finished_at) }}</el-descriptions-item>
          </el-descriptions>

          <el-alert
            v-if="detail.status === 'running' || detail.status === 'pending'"
            class="detail-alert"
            type="info"
            :closable="false"
            show-icon
            title="检查正在后台执行，可点击刷新查看最新结果。"
          />

          <div class="pagination-table-wrap detail-table-wrap">
            <el-table
              ref="resultTableRef"
              :data="pagedResults"
              row-key="id"
              height="100%"
              @expand-change="handleResultExpandChange"
            >
              <el-table-column type="expand">
                <template #default="{ row }">
                  <el-alert
                    v-if="row.detail?.fallback"
                    class="fallback-alert"
                    type="warning"
                    :closable="false"
                    show-icon
                    :title="`已回退到${row.detail?.source ? sourceLabel(row.detail.source) : '备用来源'}：${row.detail.fallback}`"
                  />
                  <div
                    v-if="hasBlockDetail(row.detail)"
                    class="detail-steps"
                  >
                    <div class="block-summary">
                      <el-tag size="small" type="info">配置块检查</el-tag>
                      <span class="muted">
                        匹配 {{ row.detail?.matched_count || 0 }} 个配置块，未通过 {{ row.detail?.failed_count || 0 }} 个
                      </span>
                      <el-tag v-if="row.detail?.block_ignored" size="small" type="info" effect="plain">
                        未命中配置块，已忽略
                      </el-tag>
                    </div>
                    <div v-if="row.detail?.block?.start_content" class="block-def muted">
                      起始：{{ row.detail.block.start_content }}（{{ modeLabel(row.detail.block.start_mode) }}）
                      <template v-if="row.detail.block.end_content">
                        ；结尾：{{ row.detail.block.end_content }}（{{ modeLabel(row.detail.block.end_mode) }}）
                      </template>
                    </div>
                    <div v-if="!row.detail?.matched_count" class="muted empty-detail">
                      {{ row.detail?.block_ignored ? '未命中任何配置块，配置块部分已忽略，由整份配置步骤决定结果。' : '未匹配到配置块，请检查规则中的起始 / 结尾条件。' }}
                    </div>
                    <template v-else>
                      <div
                        v-for="block in row.detail.blocks || []"
                        :key="block.index"
                        class="block-item"
                        :class="{ 'block-failed': !block.passed }"
                      >
                        <div class="block-item-header">
                          <el-tag size="small" :type="block.passed ? 'success' : 'danger'">
                            {{ block.passed ? '通过' : '未通过' }}
                          </el-tag>
                          <el-tag v-if="block.empty" size="small" type="info" effect="plain">
                            空配置块
                          </el-tag>
                          <span class="block-name">{{ block.name }}</span>
                          <span v-if="block.header && block.header !== block.name" class="muted block-header">
                            {{ block.header }}
                          </span>
                        </div>
                        <div v-if="!block.passed && block.branches?.length" class="block-steps">
                          <div
                            v-for="branch in block.branches"
                            :key="branch.index"
                            class="branch-item"
                            :class="{ 'branch-failed': !branch.passed }"
                          >
                            <div class="branch-item-header">
                              <el-tag size="small" :type="branch.passed ? 'success' : 'danger'">
                                分支 {{ branch.index }} · {{ branch.passed ? '通过' : '未通过' }}
                              </el-tag>
                              <el-tag
                                size="small"
                                effect="plain"
                                :type="branch.condition.matched ? 'success' : 'info'"
                              >
                                判断条件{{ branch.condition.matched ? '命中' : '未命中' }}
                              </el-tag>
                            </div>
                            <div class="branch-condition">
                              <span class="muted item-mode">
                                判断条件（{{ conditionModeLabel(branch.condition.mode) }}）
                              </span>
                              <pre class="item-content">{{ branch.condition.content || (branch.condition.mode === 'empty' ? '块内为空' : '') }}</pre>
                              <div v-if="branch.condition.error" class="item-error">{{ branch.condition.error }}</div>
                            </div>
                            <div
                              v-if="branch.condition.matched && (branch.items?.length || branch.expression)"
                              class="block-steps branch-detail-steps"
                            >
                              <div v-if="branch.expression" class="branch-condition">
                                <span class="muted item-mode">组合表达式</span>
                                <pre class="item-content">{{ branch.expression }}</pre>
                              </div>
                              <div v-if="branch.expression_error" class="item-error step-error">
                                {{ branch.expression_error }}
                              </div>
                              <div
                                v-for="(item, itemIndex) in branch.items || []"
                                :key="itemIndex"
                                class="check-item"
                              >
                                <el-tag
                                  size="small"
                                  effect="plain"
                                  :type="item.matched ? 'success' : 'danger'"
                                >
                                  {{ item.matched ? '存在' : '缺失' }}
                                </el-tag>
                                <span class="muted item-mode">{{ item.mode === 'regex' ? '正则' : '包含' }}</span>
                                <pre class="item-content">{{ item.content }}</pre>
                                <div v-if="item.error" class="item-error">{{ item.error }}</div>
                              </div>
                            </div>
                            <div
                              v-else-if="branch.condition.matched && branch.steps?.length"
                              class="block-steps branch-detail-steps"
                            >
                              <div v-for="step in branch.steps" :key="step.step_no" class="detail-step">
                                <div class="detail-step-header">
                                  <el-tag size="small" :type="step.passed ? 'success' : 'danger'">
                                    第 {{ step.step_no }} 步 · {{ step.expression || (step.relation === 'or' ? '或' : '且') }} · {{ step.passed ? '通过' : '未通过' }}
                                  </el-tag>
                                </div>
                                <div v-if="step.expression_error" class="item-error step-error">
                                  {{ step.expression_error }}
                                </div>
                                <div
                                  v-for="(item, itemIndex) in step.items"
                                  :key="itemIndex"
                                  class="check-item"
                                >
                                  <el-tag
                                    size="small"
                                    effect="plain"
                                    :type="item.matched ? 'success' : 'danger'"
                                  >
                                    {{ item.matched ? '存在' : '缺失' }}
                                  </el-tag>
                                  <span class="muted item-mode">{{ item.mode === 'regex' ? '正则' : '包含' }}</span>
                                  <pre class="item-content">{{ item.content }}</pre>
                                  <div v-if="item.error" class="item-error">{{ item.error }}</div>
                                </div>
                              </div>
                            </div>
                            <div
                              v-else-if="branch.condition.matched"
                              class="muted branch-empty-tip"
                            >
                              未配置检查项，判断条件命中即视为通过
                            </div>
                          </div>
                        </div>
                        <div v-else-if="!block.passed && block.steps?.length" class="block-steps">
                          <div
                            v-for="step in block.steps"
                            :key="step.step_no"
                            class="detail-step"
                          >
                            <div class="detail-step-header">
                              <el-tag size="small" :type="step.passed ? 'success' : 'danger'">
                                第 {{ step.step_no }} 步 · {{ step.expression || (step.relation === 'or' ? '或' : '且') }} · {{ step.passed ? '通过' : '未通过' }}
                              </el-tag>
                            </div>
                            <div v-if="step.expression_error" class="item-error step-error">
                              {{ step.expression_error }}
                            </div>
                            <div
                              v-for="(item, itemIndex) in step.items"
                              :key="itemIndex"
                              class="check-item"
                            >
                              <el-tag
                                size="small"
                                effect="plain"
                                :type="item.matched ? 'success' : 'danger'"
                              >
                                {{ item.matched ? '存在' : '缺失' }}
                              </el-tag>
                              <span class="muted item-mode">{{ item.mode === 'regex' ? '正则' : '包含' }}</span>
                              <pre class="item-content">{{ item.content }}</pre>
                              <div v-if="item.error" class="item-error">{{ item.error }}</div>
                            </div>
                          </div>
                        </div>
                      </div>
                    </template>
                  </div>
                  <div v-if="row.detail?.steps?.length" class="detail-steps">
                    <div v-if="hasBlockDetail(row.detail)" class="block-summary">
                      <el-tag size="small" type="info">整份配置检查（未命中配置块的配置文本）</el-tag>
                      <span class="muted">{{ row.detail.text_passed === false ? '未通过' : '通过' }}</span>
                    </div>
                    <div
                      v-for="step in row.detail.steps"
                      :key="step.step_no"
                      class="detail-step"
                    >
                      <div class="detail-step-header">
                        <el-tag size="small" :type="step.passed ? 'success' : 'danger'">
                          第 {{ step.step_no }} 步 · {{ step.expression || (step.relation === 'or' ? '或' : '且') }} · {{ step.passed ? '通过' : '未通过' }}
                        </el-tag>
                      </div>
                      <div v-if="step.expression_error" class="item-error step-error">
                        {{ step.expression_error }}
                      </div>
                      <div
                        v-for="(item, itemIndex) in step.items"
                        :key="itemIndex"
                        class="check-item"
                      >
                        <el-tag
                          size="small"
                          effect="plain"
                          :type="item.matched ? 'success' : 'danger'"
                        >
                          {{ item.matched ? '存在' : '缺失' }}
                        </el-tag>
                        <span class="muted item-mode">{{ item.mode === 'regex' ? '正则' : '包含' }}</span>
                        <pre class="item-content">{{ item.content }}</pre>
                        <div v-if="item.error" class="item-error">{{ item.error }}</div>
                      </div>
                    </div>
                  </div>
                  <div
                    v-if="!hasBlockDetail(row.detail) && !row.detail?.steps?.length"
                    class="muted empty-detail"
                  >
                    {{ row.message || '暂无检查明细' }}
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="device_name" label="设备" min-width="160" show-overflow-tooltip />
              <!-- 详情结果表展示设备 IP 快照，与批量下发详情保持一致 -->
              <el-table-column label="设备IP" min-width="130">
                <template #default="{ row }">{{ row.device_ip || '-' }}</template>
              </el-table-column>
              <el-table-column label="实际来源" width="120">
                <template #default="{ row }">
                  <el-tooltip
                    v-if="row.detail?.fallback"
                    :content="row.detail.fallback"
                    placement="top"
                  >
                    <el-tag size="small" type="warning">
                      {{ row.detail?.source ? sourceLabel(row.detail.source) : '-' }}（回退）
                    </el-tag>
                  </el-tooltip>
                  <el-tag v-else-if="row.detail?.source" size="small" type="info">
                    {{ sourceLabel(row.detail.source) }}
                  </el-tag>
                  <span v-else class="muted">-</span>
                </template>
              </el-table-column>
              <el-table-column label="结果" width="100">
                <template #default="{ row }">
                  <el-tag :type="resultStatusInfo(row.status).type" size="small">
                    {{ resultStatusInfo(row.status).label }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="message" label="说明" min-width="320" show-overflow-tooltip />
            </el-table>
          </div>
          <!-- 抽屉内统一使用公共分页组件（固定在底部一行，dialog 容器样式） -->
          <PaginationBar
            v-model:page="resultPage"
            v-model:page-size="resultPageSize"
            :total="resultTotal"
            variant="dialog"
            @size-change="handleResultSizeChange"
          />
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.progress-text {
  margin-top: 4px;
  font-size: 12px;
}

.form-tip {
  margin-bottom: 12px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
  line-height: 1.6;
}

.type-tip {
  margin-left: 12px;
  font-size: 12px;
}

/* 检查内容两个复选框横向排列：整份配置在前、配置块在后，窄屏自动折行 */
.scope-switches {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 18px;
  width: 100%;
}

.scope-switches :deep(.el-checkbox) {
  margin-right: 0;
}

/* 规则名称与查看规则说明同行：缩短名称输入框，节省弹窗纵向空间 */
.rule-name-row {
  display: flex;
  align-items: center;
  gap: 12px;
}

.rule-name-item {
  flex: 1;
  min-width: 0;
  max-width: 520px;
  margin-bottom: 10px;
}

.rule-tip-trigger {
  flex-shrink: 0;
  margin-bottom: 10px;
}

/* 规则列表检查内容列的多枚标签：与配置生成变量标签风格一致 */
.rule-scope-tags {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
}

.rule-scope-tag {
  margin-right: 0;
}

.rule-tip-popover {
  color: var(--el-text-color-regular);
  font-size: 13px;
  line-height: 1.7;
}

.rule-tip-popover p {
  margin: 0 0 8px;
  word-break: break-word;
}

.rule-tip-popover p:last-child {
  margin-bottom: 0;
}

.rule-tip-popover .step-expression-tip {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.rule-tip-popover code {
  padding: 0 4px;
  background: var(--el-fill-color-light);
  border-radius: 3px;
}

/* 检查内容大卡片：整份配置检查 / 配置块检查统一外框 */
.section-card {
  margin-bottom: 12px;
}

.section-card :deep(.el-card__header) {
  padding: 10px 16px;
}

.section-card :deep(.el-card__body) {
  padding: 12px 16px;
}

.section-hint {
  font-size: 12px;
  line-height: 1.5;
  word-break: break-word;
}

/* 配置块起止条件内嵌在配置块检查卡片顶部 */
.block-def-card {
  padding: 10px 12px;
  margin-bottom: 12px;
  background: var(--el-fill-color-lighter);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}

.block-def-title {
  margin-bottom: 8px;
  color: var(--el-text-color-primary);
  font-size: 13px;
  font-weight: 600;
}

.block-row {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 8px;
  margin-bottom: 8px;
}

.block-row-last {
  margin-bottom: 0;
}

.block-label {
  width: 36px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
  flex-shrink: 0;
}

.block-row :deep(.el-input) {
  flex: 1;
  min-width: 0;
}

.block-row :deep(.el-select) {
  flex: 0 0 110px;
  width: 110px;
}

/* 分支判断区域：左侧引导线 + 缩进，体现分支从属于当前配置块 */
.branch-section {
  padding-left: 14px;
  border-left: 2px solid var(--el-color-primary-light-7);
}

.branch-section-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}

.branch-section-title {
  color: var(--el-text-color-primary);
  font-size: 13px;
  font-weight: 600;
}

.branch-card {
  margin-bottom: 10px;
}

.branch-card :deep(.el-card__header) {
  padding: 8px 12px;
  background: var(--el-fill-color-light);
}

.branch-card :deep(.el-card__body) {
  padding: 10px 12px;
}

.branch-condition-row {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 8px;
  margin-bottom: 8px;
}

.branch-label {
  width: 72px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
  flex-shrink: 0;
}

.branch-condition-row :deep(.el-input) {
  flex: 1;
  min-width: 0;
}

.branch-condition-mode {
  flex: 0 0 140px;
  width: 140px;
}

/* 步骤 / 分支头部的组合表达式输入框：与右侧删除按钮同行，并撑满剩余宽度，保持一致美观 */
.step-expression,
.branch-expression {
  flex: 1 1 320px;
  min-width: 220px;
}

.branch-empty-tip {
  margin-bottom: 6px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.step-list {
  margin-bottom: 12px;
}

.step-card {
  margin-bottom: 12px;
}

.step-header {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}

.step-title {
  font-weight: 600;
}

.item-row {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 8px;
  margin-bottom: 8px;
}

.item-index {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: 0 0 24px;
  width: 24px;
  height: 24px;
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  border-radius: 50%;
  font-size: 12px;
  font-weight: 600;
}

.item-row :deep(.el-input) {
  flex: 1;
  min-width: 0;
}

.item-mode-select {
  flex: 0 0 96px;
  width: 96px;
}

.detail-alert {
  margin: 12px 0;
}

.detail-table-wrap {
  margin-top: 12px;
}

.fallback-alert {
  margin: 8px 12px 0;
}

.detail-steps {
  padding: 4px 12px 12px;
}

.block-summary {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}

.block-def {
  margin-bottom: 10px;
  font-size: 12px;
  word-break: break-all;
}

.block-item {
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
}

.block-item:last-child {
  border-bottom: none;
}

.block-item-header {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.block-name {
  font-weight: 600;
  font-size: 13px;
  word-break: break-all;
}

.block-header {
  font-size: 12px;
  word-break: break-all;
}

.block-steps {
  margin-top: 8px;
  padding-left: 12px;
  border-left: 2px solid var(--el-color-danger-light-5);
}

.branch-item {
  padding: 6px 0 8px;
  border-bottom: 1px dashed var(--el-border-color-lighter);
}

.branch-item:last-child {
  border-bottom: none;
}

.branch-item-header {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.branch-condition {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 4px;
}

.branch-condition .item-mode {
  flex-shrink: 0;
  white-space: nowrap;
}

.branch-detail-steps {
  margin-top: 6px;
  padding-left: 12px;
  border-left: 2px solid var(--el-border-color-lighter);
}

.detail-step {
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
}

.detail-step:last-child {
  border-bottom: none;
}

.detail-step-header {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}

.check-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 6px;
}

.item-mode {
  font-size: 12px;
  line-height: 22px;
}

.item-content {
  flex: 1;
  margin: 0;
  padding: 4px 8px;
  background: var(--el-fill-color-light);
  border-radius: 4px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}

.item-error {
  color: var(--el-color-danger);
  font-size: 12px;
}

.step-error {
  margin-bottom: 6px;
}

.empty-detail {
  padding: 8px 12px;
}
</style>
