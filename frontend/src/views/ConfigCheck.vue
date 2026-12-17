<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  createConfigCheckRule,
  createConfigCheckRun,
  deleteConfigCheckRule,
  deleteConfigCheckRun,
  getConfigCheckRules,
  getConfigCheckRun,
  getConfigCheckRuns,
  getErrorMessage,
  updateConfigCheckRule
} from '../api'
import {
  formatTime,
  type ConfigCheckRule,
  type ConfigCheckRun,
  type ConfigCheckRunDetail
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import { readPageSize, savePageSize } from '../utils/pageSize'
import { useTabQuery } from '../utils/tabQuery'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'
type ItemMode = 'contains' | 'regex'
type CheckType = 'text' | 'block'

interface ItemDraft {
  content: string
  mode: ItemMode
}

interface StepDraft {
  /** 检查项组合表达式，留空时后端按全部检查项「且」组合 */
  expression: string
  remark: string
  items: ItemDraft[]
}

const activeTab = useTabQuery<'runs' | 'rules'>(['runs', 'rules'], 'runs')

// ---------- 检查记录 ----------
const runs = ref<ConfigCheckRun[]>([])
const runTotal = ref(0)
const runPage = ref(1)
const runPageSize = ref(readPageSize('config_check_runs', 10))
const runLoading = ref(false)
const runStatus = ref('')
const runKeyword = ref('')

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<ConfigCheckRunDetail | null>(null)
let refreshTimer: number | undefined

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

function checkTypeLabel(type?: string) {
  return type === 'block' ? '配置块' : '整份配置'
}

function runPercent(run: ConfigCheckRun): number {
  if (!run.total) return run.status === 'success' ? 100 : 0
  return Math.min(100, Math.round(((run.passed + run.failed) / run.total) * 100))
}

function hasActiveRuns() {
  return runs.value.some((run) => ['pending', 'running'].includes(run.status))
}

function clearRefreshTimer() {
  if (refreshTimer) {
    window.clearInterval(refreshTimer)
    refreshTimer = undefined
  }
}

/** 有进行中的检查时自动刷新列表与详情，结束后停止轮询 */
function scheduleRefresh() {
  const detailActive = !!detail.value && ['pending', 'running'].includes(detail.value.status)
  if (!hasActiveRuns() && !detailActive) {
    clearRefreshTimer()
    return
  }
  // 已有定时器时不重复创建，避免每次刷新都重置计时
  if (refreshTimer) return
  refreshTimer = window.setInterval(() => {
    loadRuns(false)
    if (detailVisible.value && detail.value) {
      loadDetail(detail.value.id, false)
    }
  }, 2500)
}

async function loadRuns(showLoading = true) {
  if (showLoading) runLoading.value = true
  try {
    const result = await getConfigCheckRuns({
      page: runPage.value,
      page_size: runPageSize.value,
      status: runStatus.value || undefined,
      keyword: runKeyword.value.trim() || undefined
    })
    runs.value = result.items
    runTotal.value = result.total
    scheduleRefresh()
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
    else clearRefreshTimer()
  } finally {
    runLoading.value = false
  }
}

function searchRuns() {
  runPage.value = 1
  loadRuns()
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
  runPage.value = 1
  loadRuns()
}

function handleRunPageChange(value: number) {
  runPage.value = value
  loadRuns()
}

function handleRunSizeChange(value: number) {
  runPageSize.value = value
  savePageSize('config_check_runs', value)
  runPage.value = 1
  loadRuns()
}

async function loadDetail(id: number, showLoading = true) {
  if (showLoading) detailLoading.value = true
  try {
    detail.value = await getConfigCheckRun(id)
    scheduleRefresh()
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    detailLoading.value = false
  }
}

function openDetail(row: ConfigCheckRun) {
  detailVisible.value = true
  detail.value = null
  loadDetail(row.id)
}

async function handleDeleteRun(row: ConfigCheckRun) {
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
  } catch (error: any) {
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
  description: '',
  check_type: 'text' as CheckType,
  block_start_content: '',
  block_start_mode: 'regex' as ItemMode,
  block_end_content: '',
  block_end_mode: 'regex' as ItemMode,
  steps: [] as StepDraft[]
})

const filteredRules = computed(() => {
  const text = ruleKeyword.value.trim().toLowerCase()
  if (!text) return rules.value
  return rules.value.filter(
    (rule) =>
      rule.name.toLowerCase().includes(text) ||
      (rule.description || '').toLowerCase().includes(text)
  )
})

async function loadRules() {
  rulesLoading.value = true
  try {
    const result = await getConfigCheckRules()
    rules.value = result.items
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    rulesLoading.value = false
  }
}

function defaultStepExpression(relation: string | undefined, itemCount: number): string {
  if (itemCount <= 0) return ''
  const sep = relation === 'or' ? ' or ' : ' and '
  return Array.from({ length: itemCount }, (_, index) => index + 1).join(sep)
}

function emptyStep(): StepDraft {
  return { expression: '', remark: '', items: [{ content: '', mode: 'regex' }] }
}

function resetRuleForm() {
  editingId.value = null
  ruleForm.name = ''
  ruleForm.description = ''
  ruleForm.check_type = 'text'
  ruleForm.block_start_content = ''
  ruleForm.block_start_mode = 'regex'
  ruleForm.block_end_content = ''
  ruleForm.block_end_mode = 'regex'
  ruleForm.steps = [emptyStep()]
}

function openCreateRule() {
  resetRuleForm()
  ruleVisible.value = true
}

function openEditRule(row: ConfigCheckRule) {
  editingId.value = row.id
  ruleForm.name = row.name
  ruleForm.description = row.description || ''
  ruleForm.check_type = row.check_type === 'block' ? 'block' : 'text'
  ruleForm.block_start_content = row.block_start_content || ''
  ruleForm.block_start_mode = row.block_start_mode === 'contains' ? 'contains' : 'regex'
  ruleForm.block_end_content = row.block_end_content || ''
  ruleForm.block_end_mode = row.block_end_mode === 'contains' ? 'contains' : 'regex'
  ruleForm.steps = (row.steps || []).map((step) => {
    const items: ItemDraft[] = (step.items || []).map((item) => ({
      content: item.content,
      mode: item.mode === 'contains' ? 'contains' : 'regex'
    }))
    return {
      // 旧规则没有表达式时按原 relation 推导默认表达式用于回显
      expression:
        step.expression || defaultStepExpression(step.relation, items.length),
      remark: step.remark || '',
      items
    }
  })
  if (!ruleForm.steps.length) ruleForm.steps = [emptyStep()]
  ruleVisible.value = true
}

function addStep() {
  ruleForm.steps.push(emptyStep())
}

function removeStep(index: number) {
  ruleForm.steps.splice(index, 1)
}

function addItem(step: StepDraft) {
  const previousCount = step.items.length
  const nextCount = previousCount + 1
  // 若当前表达式是简单的全部「且 / 或」链，自动追加新序号，避免新增检查项后漏引用
  const simpleAnd = defaultStepExpression('and', previousCount)
  const simpleOr = defaultStepExpression('or', previousCount)
  const trimmed = step.expression.trim()
  step.items.push({ content: '', mode: 'regex' })
  if (trimmed && trimmed === simpleAnd) {
    step.expression = `${trimmed} and ${nextCount}`
  } else if (trimmed && trimmed === simpleOr) {
    step.expression = `${trimmed} or ${nextCount}`
  }
}

function removeItem(step: StepDraft, index: number) {
  const previousCount = step.items.length
  const trimmed = step.expression.trim()
  const simpleAnd = defaultStepExpression('and', previousCount)
  const simpleOr = defaultStepExpression('or', previousCount)
  step.items.splice(index, 1)
  const nextCount = step.items.length
  // 简单链式表达式同步重排序号；复杂表达式保留原文，由保存校验提示用户调整
  if (trimmed && trimmed === simpleAnd) {
    step.expression = defaultStepExpression('and', nextCount)
  } else if (trimmed && trimmed === simpleOr) {
    step.expression = defaultStepExpression('or', nextCount)
  }
}

function validateRuleForm(): string {
  if (!ruleForm.name.trim()) return '请输入检查规则名称'
  if (ruleForm.check_type === 'block') {
    if (!ruleForm.block_start_content.trim()) return '请填写配置块起始条件'
    if (ruleForm.block_start_content.includes('\n')) return '配置块起始条件仅支持单行'
    if (ruleForm.block_end_content.includes('\n')) return '配置块结尾条件仅支持单行'
  }
  if (!ruleForm.steps.length) return '请至少添加一个检查步骤'
  for (let index = 0; index < ruleForm.steps.length; index += 1) {
    const step = ruleForm.steps[index]
    if (!step.items.length) return `第 ${index + 1} 步至少需要一条检查项`
    if (step.items.some((item) => !item.content.trim())) {
      return `第 ${index + 1} 步存在空的检查内容`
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
  const payload = {
    name: ruleForm.name.trim(),
    description: ruleForm.description.trim(),
    check_type: ruleForm.check_type,
    block_start_content: ruleForm.block_start_content,
    block_start_mode: ruleForm.block_start_mode,
    block_end_content: ruleForm.block_end_content,
    block_end_mode: ruleForm.block_end_mode,
    steps: ruleForm.steps.map((step) => ({
      expression: step.expression.trim(),
      remark: step.remark.trim(),
      items: step.items.map((item) => ({
        content: item.content,
        mode: item.mode
      }))
    }))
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
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// ---------- 发起检查 ----------
const runVisible = ref(false)
const runSaving = ref(false)
const runRuleId = ref<number | null>(null)
const runSource = ref<'live' | 'backup'>('live')
const runDeviceIds = ref<number[]>([])

function openRunDialog(rule?: ConfigCheckRule) {
  runRuleId.value = rule?.id ?? rules.value[0]?.id ?? null
  runSource.value = 'live'
  runDeviceIds.value = []
  runVisible.value = true
  if (!rules.value.length) loadRules()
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
  runSaving.value = true
  try {
    const created = await createConfigCheckRun({
      rule_id: runRuleId.value,
      device_ids: runDeviceIds.value,
      source: runSource.value
    })
    ElMessage.success('配置检查已开始')
    runVisible.value = false
    runPage.value = 1
    await loadRuns()
    // 直接打开详情，便于查看每台设备的实时检查进度
    detailVisible.value = true
    detail.value = null
    loadDetail(created.id)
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
  else {
    clearRefreshTimer()
    loadRules()
  }
})

onMounted(() => {
  loadRuns()
  loadRules()
})

onUnmounted(clearRefreshTimer)
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div v-if="activeTab === 'runs'" class="header-filters">
        <el-input
          v-model="runKeyword"
          placeholder="搜索规则名称 / 创建人"
          clearable
          :prefix-icon="Search"
          style="width: 150px"
          @keyup.enter="searchRuns"
          @clear="searchRuns"
        />
        <el-select
          v-model="runStatus"
          placeholder="检查状态"
          clearable
          style="width: 120px"
          @change="searchRuns"
          @clear="searchRuns"
        >
          <el-option label="等待中" value="pending" />
          <el-option label="检查中" value="running" />
          <el-option label="全部通过" value="success" />
          <el-option label="存在未通过" value="failed" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="searchRuns">查询</el-button>
        <el-button :icon="Refresh" @click="resetRunFilters">重置</el-button>
      </div>
      <div v-else class="header-filters">
        <el-input
          v-model="ruleKeyword"
          placeholder="搜索规则名称 / 描述"
          clearable
          :prefix-icon="Search"
          style="width: 150px"
          @keyup.enter="searchRules"
          @clear="searchRules"
        />
        <el-button type="primary" :icon="Search" @click="searchRules">查询</el-button>
        <el-button :icon="Refresh" @click="resetRuleFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
        <el-button v-if="activeTab === 'runs'" type="primary" :icon="Plus" @click="openRunDialog()">
          新建检查
        </el-button>
        <el-button v-else type="primary" :icon="Plus" @click="openCreateRule">新建规则</el-button>
      </div>
    </div>

    <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="检查记录" name="runs">
        <el-card shadow="never">
          <div class="table-wrap">
            <el-table
              v-loading="runLoading"
              :data="runs"
              height="100%"
              border
              stripe
              empty-text="暂无检查记录"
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
                  />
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
              <el-table-column label="操作" width="130">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openDetail(row)">详情</el-button>
                  <el-button
                    v-if="!['pending', 'running'].includes(row.status)"
                    link
                    type="danger"
                    @click="handleDeleteRun(row)"
                  >
                    删除
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>

          <div class="pagination">
            <el-pagination
              v-model:current-page="runPage"
              v-model:page-size="runPageSize"
              :page-sizes="[30, 100, 200]"
              :total="runTotal"
              layout="total, sizes, prev, pager, next, jumper"
              @current-change="handleRunPageChange"
              @size-change="handleRunSizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="检查规则" name="rules">
        <el-card shadow="never">
          <div class="table-wrap">
            <el-table
              v-loading="rulesLoading"
              :data="filteredRules"
              height="100%"
              border
              stripe
              empty-text="暂无检查规则"
            >
              <el-table-column prop="name" label="规则名称" min-width="170" show-overflow-tooltip />
              <el-table-column prop="description" label="说明" min-width="220" show-overflow-tooltip />
              <el-table-column label="检查类型" width="110">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.check_type === 'block' ? 'warning' : 'info'">
                    {{ checkTypeLabel(row.check_type) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="步骤 / 检查项" width="130">
                <template #default="{ row }">{{ row.step_count }} 步 / {{ row.item_count }} 项</template>
              </el-table-column>
              <el-table-column label="更新时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.updated_at) }}</template>
              </el-table-column>
              <el-table-column label="创建人" width="110">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="190">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openRunDialog(row)">执行</el-button>
                  <el-button link type="primary" @click="openEditRule(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDeleteRule(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog
      v-model="runVisible"
      title="新建配置检查"
      width="720px"
      top="8vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-form-item label="检查规则">
          <el-select v-model="runRuleId" placeholder="请选择检查规则" style="width: 100%">
            <el-option
              v-for="rule in rules"
              :key="rule.id"
              :label="`${rule.name}（${checkTypeLabel(rule.check_type)} / ${rule.step_count} 步 / ${rule.item_count} 项）`"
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
          开始检查
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="ruleVisible"
      :title="editingId ? '编辑检查规则' : '新建检查规则'"
      width="880px"
      top="5vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="规则名称">
              <el-input v-model="ruleForm.name" placeholder="例如：核心交换机基线检查" maxlength="128" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="说明">
              <el-input v-model="ruleForm.description" placeholder="可选，说明规则用途" maxlength="255" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="检查类型">
          <el-radio-group v-model="ruleForm.check_type">
            <el-radio-button value="text">整份配置</el-radio-button>
            <el-radio-button value="block">配置块</el-radio-button>
          </el-radio-group>
          <span class="muted type-tip">
            {{ ruleForm.check_type === 'block' ? '匹配多个配置块，逐块检查并在结果中定位到具体块' : '在完整设备配置中检查配置片段是否存在' }}
          </span>
        </el-form-item>
      </el-form>

      <div class="rule-tip">
        <template v-if="ruleForm.check_type === 'block'">
          起始 / 结尾条件按行匹配（包含=该行包含文本，正则=该行正则搜索，默认为正则）；匹配到的每个配置块都会单独执行下方步骤。块名优先取起始正则的第一个捕获组，否则取起始行原文。未匹配到任何配置块时视为未通过。
        </template>
        <template v-else>
          步骤按顺序执行：前一步全部满足后才会继续检查下一步；每个步骤内的检查项用序号（1、2、3…）配合表达式自定义「且 / 或」组合，可为每项单独选择「包含」或「正则」，默认为正则。
        </template>
        <div class="step-expression-tip">
          步骤表达式支持 <code>and</code> / <code>or</code> / <code>not</code> 与括号（也可写 且 / 或 / 非、&& / ||），例如 <code>1 and (2 or 3)</code> 表示第 1 项必须存在且第 2、3 项至少存在一项；留空默认全部检查项按「且」组合。
        </div>
      </div>

      <el-card v-if="ruleForm.check_type === 'block'" shadow="never" class="block-card">
        <template #header>
          <div class="step-header">
            <span class="step-title">配置块起止条件</span>
          </div>
        </template>
        <div class="block-row">
          <span class="block-label">起始</span>
          <el-input
            v-model="ruleForm.block_start_content"
            placeholder="例如：^interface\s+GigabitEthernet 或 interface GigabitEthernet"
          />
          <el-select v-model="ruleForm.block_start_mode" style="width: 110px">
            <el-option label="包含" value="contains" />
            <el-option label="正则" value="regex" />
          </el-select>
        </div>
        <div class="block-row">
          <span class="block-label">结尾</span>
          <el-input
            v-model="ruleForm.block_end_content"
            placeholder="可选，留空到下一个起始块或配置末尾；如 ^#$ / ^!$"
          />
          <el-select v-model="ruleForm.block_end_mode" style="width: 110px">
            <el-option label="包含" value="contains" />
            <el-option label="正则" value="regex" />
          </el-select>
        </div>
        <div class="block-tip">
          逐行匹配；结尾留空时块持续到下一个起始块或配置末尾。建议华为配置块结尾用正则 <code>^#$</code>，思科用 <code>^!$</code>。
        </div>
      </el-card>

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
                class="step-expression"
              />
              <el-input
                v-model="step.remark"
                size="small"
                placeholder="步骤说明（可选）"
                maxlength="255"
                class="step-remark"
              />
              <el-button
                link
                type="danger"
                :icon="Delete"
                :disabled="ruleForm.steps.length <= 1"
                @click="removeStep(stepIndex)"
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
            />
            <el-select v-model="item.mode" class="item-mode-select">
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

      <el-button type="primary" plain :icon="Plus" @click="addStep">添加检查步骤</el-button>

      <template #footer>
        <el-button @click="ruleVisible = false">取消</el-button>
        <el-button type="primary" :loading="ruleSaving" @click="submitRule">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="detailVisible"
      title="检查详情"
      width="980px"
      top="6vh"
      destroy-on-close
    >
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="4" border size="small">
            <el-descriptions-item label="检查规则">{{ detail.rule_name }}</el-descriptions-item>
            <el-descriptions-item label="请求来源">{{ sourceLabel(detail.source) }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="runStatusInfo(detail.status).type" size="small">
                {{ runStatusInfo(detail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="进度">
              通过 {{ detail.passed }} · 未通过 {{ detail.failed }} / 共 {{ detail.total }}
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
            title="检查正在后台执行，结果会自动刷新。"
          />

          <el-table :data="detail.results" border stripe class="detail-table">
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
                  v-if="row.detail?.check_type === 'block' || row.detail?.blocks"
                  class="detail-steps"
                >
                  <div class="block-summary">
                    <el-tag size="small" type="info">配置块检查</el-tag>
                    <span class="muted">
                      匹配 {{ row.detail?.matched_count || 0 }} 个配置块，未通过 {{ row.detail?.failed_count || 0 }} 个
                    </span>
                  </div>
                  <div v-if="row.detail?.block?.start_content" class="block-def muted">
                    起始：{{ row.detail.block.start_content }}（{{ modeLabel(row.detail.block.start_mode) }}）
                    <template v-if="row.detail.block.end_content">
                      ；结尾：{{ row.detail.block.end_content }}（{{ modeLabel(row.detail.block.end_mode) }}）
                    </template>
                  </div>
                  <div v-if="!row.detail?.matched_count" class="muted empty-detail">
                    未匹配到配置块，请检查规则中的起始 / 结尾条件。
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
                        <span class="block-name">{{ block.name }}</span>
                        <span v-if="block.header && block.header !== block.name" class="muted block-header">
                          {{ block.header }}
                        </span>
                      </div>
                      <div v-if="!block.passed && block.steps?.length" class="block-steps">
                        <div
                          v-for="step in block.steps"
                          :key="step.step_no"
                          class="detail-step"
                        >
                          <div class="detail-step-header">
                            <el-tag size="small" :type="step.passed ? 'success' : 'danger'">
                              第 {{ step.step_no }} 步 · {{ step.expression || (step.relation === 'or' ? '或' : '且') }} · {{ step.passed ? '通过' : '未通过' }}
                            </el-tag>
                            <span v-if="step.remark" class="muted">{{ step.remark }}</span>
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
                <div v-else-if="row.detail?.steps?.length" class="detail-steps">
                  <div
                    v-for="step in row.detail.steps"
                    :key="step.step_no"
                    class="detail-step"
                  >
                    <div class="detail-step-header">
                      <el-tag size="small" :type="step.passed ? 'success' : 'danger'">
                        第 {{ step.step_no }} 步 · {{ step.expression || (step.relation === 'or' ? '或' : '且') }} · {{ step.passed ? '通过' : '未通过' }}
                      </el-tag>
                      <span v-if="step.remark" class="muted">{{ step.remark }}</span>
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
                <div v-else class="muted empty-detail">{{ row.message || '暂无检查明细' }}</div>
              </template>
            </el-table-column>
            <el-table-column prop="device_name" label="设备" min-width="160" show-overflow-tooltip />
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
        </template>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.progress-text {
  margin-top: 4px;
  font-size: 12px;
}

.rule-tip,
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

.rule-tip .step-expression-tip {
  margin-top: 4px;
  font-size: 12px;
}

.rule-tip code {
  padding: 0 4px;
  background: var(--el-fill-color-light);
  border-radius: 3px;
}

.block-card {
  margin-bottom: 12px;
}

.block-card :deep(.el-card__header) {
  padding: 10px 16px;
}

.block-card :deep(.el-card__body) {
  padding: 12px 16px;
}

.block-row {
  display: flex;
  align-items: center;
  flex-wrap: nowrap;
  gap: 8px;
  margin-bottom: 8px;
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

.block-tip {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.6;
}

.block-tip code {
  padding: 0 4px;
  background: var(--el-fill-color-light);
  border-radius: 3px;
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

.step-expression {
  flex: 0 0 240px;
  width: 240px;
}

.step-remark {
  flex: 1;
  min-width: 140px;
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

.detail-table {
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
