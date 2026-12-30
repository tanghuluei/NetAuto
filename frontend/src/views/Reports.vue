<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createReport,
  deleteReport,
  exportReport,
  getErrorMessage,
  getReport,
  getReports
} from '../api'
import { formatTime, type ReportRecord, type ReportSection } from '../types'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'
type ReportType = 'config' | 'compliance' | 'audit' | 'inspection'

const reportTypes: Array<{ value: ReportType; label: string; description: string }> = [
  { value: 'config', label: '配置报表', description: '设备配置概览、备份统计、配置模板与检查规则清单' },
  { value: 'compliance', label: '合规报表', description: '配置检查执行汇总与设备合规检查明细' },
  { value: 'audit', label: '审计报表', description: '平台操作审计日志与 RADIUS 认证 / 计费审计汇总' },
  { value: 'inspection', label: '巡检报告', description: '定时任务、信息采集、配置检查与备份运行情况汇总' }
]

function reportTypeLabel(value: string) {
  return reportTypes.find((item) => item.value === value)?.label || value || '-'
}

function statusTagType(value: string): TagType {
  if (value === 'success') return 'success'
  if (value === 'failed') return 'danger'
  if (value === 'running') return 'warning'
  if (value === 'pending') return 'info'
  return 'info'
}

function statusLabel(value: string) {
  return (
    { pending: '排队中', running: '生成中', success: '已完成', failed: '生成失败' }[value] ||
    value ||
    '-'
  )
}

// ---------- 报表列表 ----------
const loading = ref(false)
const reports = ref<ReportRecord[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('reports', 30, PAGE_SIZE_OPTIONS))
const filters = reactive({
  q: '',
  report_type: '',
  status: ''
})

async function loadReports(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const result = await getReports({
      page: page.value,
      page_size: pageSize.value,
      q: filters.q || undefined,
      report_type: filters.report_type || undefined,
      status: filters.status || undefined
    })
    reports.value = result.items
    total.value = result.total
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) loading.value = false
  }
}

function search() {
  page.value = 1
  loadReports()
}

function resetFilters() {
  filters.q = ''
  filters.report_type = ''
  filters.status = ''
  page.value = 1
  loadReports()
}

function handlePageChange(value: number) {
  page.value = value
  loadReports()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('reports', value)
  page.value = 1
  loadReports()
}

// ---------- 新建报表 ----------
const createVisible = ref(false)
const creating = ref(false)
const createFormRef = ref<FormInstance>()
const createForm = reactive({
  name: '',
  report_type: 'config' as ReportType,
  days: 30
})
const createRules: FormRules = {}

const selectedTypeDescription = computed(
  () => reportTypes.find((item) => item.value === createForm.report_type)?.description || ''
)

function openCreate() {
  Object.assign(createForm, { name: '', report_type: 'config', days: 30 })
  createVisible.value = true
  createFormRef.value?.clearValidate()
}

async function submitCreate() {
  if (!createFormRef.value || creating.value) return
  try {
    await createFormRef.value.validate()
  } catch {
    return
  }
  creating.value = true
  try {
    const params: Record<string, any> = {}
    if (createForm.report_type !== 'config') params.days = createForm.days
    await createReport({
      name: createForm.name.trim(),
      report_type: createForm.report_type,
      params
    })
    ElMessage.success('报表已提交后台生成')
    createVisible.value = false
    page.value = 1
    await loadReports()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    creating.value = false
  }
}

// ---------- 查看详情 ----------
const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<ReportRecord | null>(null)

async function openDetail(row: ReportRecord) {
  detailVisible.value = true
  detailLoading.value = true
  detail.value = row
  try {
    detail.value = await getReport(row.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    detailLoading.value = false
  }
}

const detailSections = computed<ReportSection[]>(() => {
  const sections = detail.value?.content?.sections
  return Array.isArray(sections) ? sections : []
})

const detailSummaryEntries = computed(() => {
  const summary = detail.value?.summary || {}
  return Object.entries(summary).map(([key, value]) => ({
    key,
    value: typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value ?? '-')
  }))
})

function formatCell(value: any) {
  if (value === null || value === undefined || value === '') return '-'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

async function handleExport(row: ReportRecord) {
  try {
    await exportReport(row.id, `${row.name || 'report'}_${row.id}.xlsx`)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function handleDelete(row: ReportRecord) {
  try {
    await ElMessageBox.confirm(
      `确定删除报表「${row.name}」吗？删除后不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteReport(row.id)
    ElMessage.success('删除成功')
    if (reports.value.length === 1 && page.value > 1) page.value -= 1
    await loadReports()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') ElMessage.error(getErrorMessage(error))
  }
}

// 报表生成状态变化时由 SSE 推送静默刷新列表与当前打开的报表详情
useRealtime(
  'reports',
  async () => {
    await loadReports(false)
    if (detailVisible.value && detail.value?.id != null) {
      try {
        detail.value = await getReport(detail.value.id)
      } catch {
        // SSE 静默刷新失败保留当前内容
      }
    }
  },
  { debounceMs: 600 }
)

onMounted(() => {
  loadReports()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <!-- 单卡一体化面板：工具栏 / 表格 / 底栏 -->
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-input
            v-model="filters.q"
            class="wb-filter-search"
            placeholder="搜索报表名称"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-select v-model="filters.report_type" placeholder="报表类型" clearable @change="search">
            <el-option v-for="item in reportTypes" :key="item.value" :label="item.label" :value="item.value" />
          </el-select>
          <el-select v-model="filters.status" placeholder="生成状态" clearable @change="search">
            <el-option label="排队中" value="pending" />
            <el-option label="生成中" value="running" />
            <el-option label="已完成" value="success" />
            <el-option label="生成失败" value="failed" />
          </el-select>
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadReports()">刷新</el-button>
          <el-button type="primary" :icon="Plus" @click="openCreate">新建报表</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹 -->
      <div class="wb-table-wrap">
        <!-- 列宽压缩到 1440 视口全可见；操作列固定右侧且不遮挡创建 / 完成时间 -->
        <el-table v-loading="loading" :data="reports" height="100%">
          <el-table-column prop="name" label="报表名称" min-width="140" show-overflow-tooltip />
          <el-table-column label="报表类型" width="104">
            <template #default="{ row }">
              <el-tag size="small" type="primary" effect="plain">{{ row.report_type_label || reportTypeLabel(row.report_type) }}</el-tag>
            </template>
          </el-table-column>
          <!-- 统计周期列需容纳 4 个汉字表头，避免在 1440 视口下表头折行 -->
          <el-table-column label="统计周期" width="84">
            <template #default="{ row }">{{ row.params?.days ? row.params.days + ' 天' : '-' }}</template>
          </el-table-column>
          <el-table-column label="生成状态" width="86">
            <template #default="{ row }">
              <el-tag :type="statusTagType(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="结果摘要" min-width="160" show-overflow-tooltip>
            <template #default="{ row }">
              <span v-if="row.status === 'failed'" class="error-text">{{ row.error || '生成失败' }}</span>
              <span v-else-if="row.status === 'success'">
                {{ Object.entries(row.summary || {}).slice(0, 3).map(([k, v]) => k + '：' + v).join('；') || '-' }}
              </span>
              <span v-else class="muted">后台生成中，请稍候…</span>
            </template>
          </el-table-column>
          <el-table-column prop="created_by" label="创建人" width="70">
            <template #default="{ row }">{{ row.created_by || '-' }}</template>
          </el-table-column>
          <el-table-column label="创建时间" min-width="150">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="完成时间" min-width="150">
            <template #default="{ row }">{{ formatTime(row.finished_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="160" fixed="right">
            <template #default="{ row }">
              <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
              <div class="row-actions">
                <el-button link type="primary" :disabled="row.status !== 'success' && row.status !== 'failed'" @click="openDetail(row)">查看</el-button>
                <el-button link type="primary" :disabled="row.status !== 'success'" @click="handleExport(row)">导出Excel</el-button>
                <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
              </div>
            </template>
          </el-table-column>
          <template #empty>
            <el-empty description="暂无报表" :image-size="72" />
          </template>
        </el-table>
      </div>

      <!-- 底部：左侧统计信息、右侧分页保持原配置与绑定 -->
      <div class="wb-footer">
        <span class="wb-footer-info">共 {{ total }} 份报表</span>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="PAGE_SIZE_OPTIONS"
          :total="total"
          layout="total, sizes, prev, pager, next"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
      </div>
    </div>

    <el-dialog
      v-model="createVisible"
      title="新建报表"
      width="520px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="createFormRef" :model="createForm" :rules="createRules" label-width="100px">
        <el-form-item label="报表类型" required>
          <el-select v-model="createForm.report_type" style="width: 100%">
            <el-option v-for="item in reportTypes" :key="item.value" :label="item.label" :value="item.value" />
          </el-select>
          <div class="type-tip">{{ selectedTypeDescription }}</div>
        </el-form-item>
        <el-form-item label="报表名称">
          <el-input v-model="createForm.name" placeholder="留空则使用报表类型名称" />
        </el-form-item>
        <el-form-item v-if="createForm.report_type !== 'config'" label="统计周期">
          <el-input-number v-model="createForm.days" :min="1" :max="3650" />
          <span class="ml-6 muted">天（近 N 天数据）</span>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="submitCreate">生成报表</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="detailVisible"
      :title="detail?.name ? '报表详情 - ' + detail.name : '报表详情'"
      width="86%"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div v-loading="detailLoading" class="report-detail">
        <template v-if="detail">
          <div class="detail-meta">
            <el-tag size="small" type="primary" effect="plain">{{ detail.report_type_label || reportTypeLabel(detail.report_type) }}</el-tag>
            <el-tag size="small" :type="statusTagType(detail.status)">{{ statusLabel(detail.status) }}</el-tag>
            <span class="muted">创建人：{{ detail.created_by || '-' }}</span>
            <span class="muted">创建时间：{{ formatTime(detail.created_at) }}</span>
            <span class="muted">完成时间：{{ formatTime(detail.finished_at) }}</span>
          </div>
          <el-alert v-if="detail.status === 'failed'" :title="detail.error || '报表生成失败'" type="error" :closable="false" show-icon />
          <template v-if="detail.status === 'success'">
            <div class="section-title">汇总信息</div>
            <el-descriptions :column="2" border size="small" class="summary-desc">
              <el-descriptions-item v-for="entry in detailSummaryEntries" :key="entry.key" :label="entry.key">
                {{ entry.value }}
              </el-descriptions-item>
            </el-descriptions>
            <template v-for="(section, sectionIndex) in detailSections" :key="sectionIndex">
              <div class="section-title">
                {{ section.title }}
                <span class="muted">共 {{ section.rows?.length || 0 }} 行</span>
              </div>
              <!-- 详情明细表统一去掉外框与斑马纹，与全站直线型表格风格一致 -->
              <el-table :data="section.rows || []" size="small" max-height="360">
                <el-table-column type="index" label="#" width="60" />
                <el-table-column
                  v-for="(header, columnIndex) in section.headers || []"
                  :key="columnIndex"
                  :label="header"
                  min-width="140"
                  show-overflow-tooltip
                >
                  <template #default="{ row }">{{ formatCell(row[columnIndex]) }}</template>
                </el-table-column>
                <template #empty>
                  <el-empty description="暂无数据" :image-size="52" />
                </template>
              </el-table>
            </template>
          </template>
          <el-empty v-else-if="detail.status !== 'failed'" description="报表正在后台生成中，请稍后重新查看" />
        </template>
      </div>
      <template #footer>
        <el-button @click="detailVisible = false">关闭</el-button>
        <el-button
          v-if="detail?.status === 'success'"
          type="primary"
          @click="detail && handleExport(detail)"
        >
          导出 Excel
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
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

.report-detail {
  min-height: 220px;
  max-height: 72vh;
  overflow: auto;
  padding-right: 6px;
}

.detail-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 14px;
}

.section-title {
  display: flex;
  align-items: center;
  gap: 12px;
  margin: 18px 0 10px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.summary-desc {
  margin-bottom: 8px;
}

.type-tip {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.5;
}

.error-text {
  color: var(--el-color-danger);
}
</style>
