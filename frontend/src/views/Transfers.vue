<script setup lang="ts">
import { formatBytes } from '../utils/format'
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type UploadUserFile } from 'element-plus'
import { Plus, Refresh, Search, UploadFilled, VideoPlay } from '@element-plus/icons-vue'
import {
  createTransfer,
  deleteTransfer,
  downloadTransferTarget,
  getErrorMessage,
  getTransfer,
  getTransfers,
  updateTransfer
} from '../api'
import type { TransferDetail, TransferJob, TransferTarget } from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { useListPagination } from '../composables/useListPagination'
import { useLocalPagination } from '../composables/useLocalPagination'
import PaginationBar from '../components/PaginationBar.vue'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const PROTOCOLS = [
  { value: 'sftp', label: 'SFTP', port: 22 },
  { value: 'scp', label: 'SCP', port: 22 },
  { value: 'ftp', label: 'FTP', port: 21 },
  { value: 'tftp', label: 'TFTP', port: 69 }
]

const jobs = ref<TransferJob[]>([])
const total = ref(0)
const keyword = ref('')
const statusFilter = ref('')
const loading = ref(false)

const submitting = ref(false)
const formVisible = ref(false)
const editJobId = ref<number | null>(null)
// 编辑时记录原作业方向与账号，用于判断能否沿用原上传文件 / 原加密密码
const editOriginalDirection = ref<'upload' | 'download' | null>(null)
const editUsername = ref('')
const fileList = ref<UploadUserFile[]>([])
const form = reactive({
  name: '',
  protocol: 'sftp',
  direction: 'upload' as 'upload' | 'download',
  device_ids: [] as number[],
  remote_path: '',
  // 默认端口随协议联动：SFTP/SCP=22、FTP=21、TFTP=69
  port: 22,
  username: '',
  password: '',
  concurrency: 5
})

// 文件传输默认并发数与单任务上限（与后端默认值 5 / 校验上限 32 保持一致）
const DEFAULT_TRANSFER_CONCURRENCY = 5
const MAX_TRANSFER_CONCURRENCY = 32

// 规范化传输并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32
function normalizeTransferConcurrency(value: unknown) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULT_TRANSFER_CONCURRENCY
  return Math.min(Math.max(Math.round(number), 1), MAX_TRANSFER_CONCURRENCY)
}

function clampTransferConcurrency() {
  form.concurrency = normalizeTransferConcurrency(form.concurrency)
}

// 编辑时账号未变化且密码留空，后端会沿用原作业加密密码
const canReuseEditPassword = computed(
  () =>
    editJobId.value != null &&
    !!form.username.trim() &&
    form.username.trim() === editUsername.value
)

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<TransferDetail | null>(null)
// 详情抽屉传输目标本地分页：公共 composable 统一处理切片、页大小持久化与越界回退
const {
  page: targetPage,
  pageSize: targetPageSize,
  total: targetTotal,
  items: pagedTargets,
  reloadFirstPage: reloadTargetFirstPage,
  handleSizeChange: handleTargetSizeChange
} = useLocalPagination({
  storageKey: 'transfers.targets',
  source: () => detail.value?.targets,
})

const statusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  running: { label: '传输中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  partial: { label: '部分成功', type: 'warning' },
  incomplete: { label: '文件不完整', type: 'warning' },
  failed: { label: '失败', type: 'danger' },
  cancelled: { label: '已取消', type: 'info' },
  skipped: { label: '已跳过', type: 'info' }
}

function statusInfo(status: string) {
  return statusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function protocolLabel(value: string) {
  return PROTOCOLS.find((item) => item.value === value)?.label || value.toUpperCase()
}

function formatSpeed(value?: number | null): string {
  if (!value) return '-'
  return `${formatBytes(value)}/s`
}

function targetPercent(target: TransferTarget): number {
  if (target.status === 'success') return 100
  const totalSize = Number(target.file_size || 0)
  if (!totalSize) return 0
  return Math.min(100, Math.round((Number(target.transferred || 0) / totalSize) * 100))
}

function jobPercent(job: TransferJob): number {
  if (!job.total_bytes) {
    return job.status === 'success' ? 100 : 0
  }
  return Math.min(100, Math.round((job.transferred_bytes / job.total_bytes) * 100))
}

async function loadJobs(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const result = await getTransfers({
      page: page.value,
      page_size: pageSize.value,
      q: keyword.value || undefined,
      status: statusFilter.value || undefined
    })
    jobs.value = result.items
    total.value = result.total
    syncTrackedDownloadJobs()
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) loading.value = false
  }
}

async function refreshDetail(id: number) {
  try {
    detail.value = await getTransfer(id)
  } catch {
    // SSE 静默刷新失败不打断页面
  }
}

// 下载方向目标自动回传：记录当前页面跟踪中的下载作业与已处理目标，避免重复下载
const trackedDownloadJobIds = new Set<number>()
const baselinedDownloadJobIds = new Set<number>()
const handledDownloadTargetIds = new Set<number>()
let downloadSyncRunning = false
let downloadSyncPending = false

/** 把列表中处于执行中的下载作业纳入自动下载跟踪（历史已完成作业不自动下载） */
function syncTrackedDownloadJobs() {
  for (const job of jobs.value) {
    if (job.direction !== 'download') continue
    if (!['pending', 'running'].includes(job.status)) continue
    trackedDownloadJobIds.add(job.id)
  }
}

/**
 * 新创建或编辑重新执行的下载作业：以接口返回的目标明细作为初始基线，
 * 后续仅对基线之后新成功的目标触发自动下载。
 */
function seedTrackedDownloadJob(job: TransferDetail) {
  if (job.direction !== 'download') {
    trackedDownloadJobIds.delete(job.id)
    baselinedDownloadJobIds.delete(job.id)
    return
  }
  trackedDownloadJobIds.add(job.id)
  baselinedDownloadJobIds.add(job.id)
  for (const target of job.targets || []) {
    if (target.status === 'success') handledDownloadTargetIds.add(target.id)
  }
}

/** 自动回传单个成功目标文件；失败只提示一次，不重试避免重复弹窗 */
async function autoDownloadTarget(jobId: number, target: TransferTarget) {
  try {
    await downloadTransferTarget(jobId, target.id, target.file_name)
  } catch (error) {
    ElMessage.warning(`自动下载「${target.file_name}」失败：${getErrorMessage(error)}`)
  }
}

/** 逐个检查跟踪中的下载作业：目标从非成功变为成功后自动触发浏览器下载 */
async function runDownloadSyncPass() {
  for (const jobId of Array.from(trackedDownloadJobIds)) {
    if (!trackedDownloadJobIds.has(jobId)) continue
    let record: TransferDetail
    if (detailVisible.value && detail.value && detail.value.id === jobId) {
      // 详情抽屉已随 SSE 刷新，直接复用同一份明细，避免重复请求
      record = detail.value
    } else {
      try {
        record = await getTransfer(jobId)
      } catch {
        // 作业已被删除或无法访问：停止跟踪
        trackedDownloadJobIds.delete(jobId)
        baselinedDownloadJobIds.delete(jobId)
        continue
      }
    }
    const targets = record.targets || []
    const hasActiveTarget = targets.some((target) =>
      ['pending', 'running'].includes(target.status)
    )
    const baselineReady = baselinedDownloadJobIds.has(jobId)
    if (!baselineReady) {
      // 首次观察到的作业：把此前已成功的目标视为历史文件，不重复下载
      for (const target of targets) {
        if (target.status === 'success') handledDownloadTargetIds.add(target.id)
      }
      baselinedDownloadJobIds.add(jobId)
    } else {
      for (const target of targets) {
        if (target.status !== 'success') continue
        if (handledDownloadTargetIds.has(target.id)) continue
        handledDownloadTargetIds.add(target.id)
        await autoDownloadTarget(jobId, target)
      }
    }
    if (!hasActiveTarget) {
      trackedDownloadJobIds.delete(jobId)
      baselinedDownloadJobIds.delete(jobId)
    }
  }
}

/** 串行执行下载同步，SSE 事件重叠时合并补跑，避免同一目标并发重复下载 */
async function processTrackedDownloads() {
  if (downloadSyncRunning) {
    downloadSyncPending = true
    return
  }
  downloadSyncRunning = true
  try {
    do {
      downloadSyncPending = false
      await runDownloadSyncPass()
    } while (downloadSyncPending)
  } finally {
    downloadSyncRunning = false
  }
}

const { page, pageSize, reloadFirstPage: search, handlePageChange, handleSizeChange } =
  useListPagination({
    storageKey: 'transfers',
    load: loadJobs
  })

function resetFilters() {
  keyword.value = ''
  statusFilter.value = ''
  search()
}

function defaultPort(protocol: string): number {
  return PROTOCOLS.find((item) => item.value === protocol)?.port || 22
}

function handleProtocolChange(value: string) {
  // 切换协议时始终同步为该协议的默认端口，仍可再手动修改
  form.port = defaultPort(value)
}

function resetForm() {
  editJobId.value = null
  editOriginalDirection.value = null
  editUsername.value = ''
  form.name = ''
  form.protocol = 'sftp'
  form.direction = 'upload'
  form.device_ids = []
  form.remote_path = ''
  form.port = defaultPort(form.protocol)
  form.username = ''
  form.password = ''
  form.concurrency = 5
  fileList.value = []
}

function openCreate() {
  resetForm()
  formVisible.value = true
}

async function openEdit(row: TransferJob) {
  if (['pending', 'running'].includes(row.status)) {
    ElMessage.warning('正在执行中的记录不允许编辑，请等待执行结束')
    return
  }
  try {
    const record = await getTransfer(row.id)
    editJobId.value = record.id
    editOriginalDirection.value = record.direction === 'upload' ? 'upload' : 'download'
    editUsername.value = (record.username || '').trim()
    // 设备从目标明细去重推导；作业级密码留空表示沿用原密码
    const deviceIds: number[] = []
    for (const target of record.targets || []) {
      if (target.device_id != null && !deviceIds.includes(target.device_id)) {
        deviceIds.push(target.device_id)
      }
    }
    Object.assign(form, {
      name: record.name || '',
      protocol: record.protocol,
      direction: record.direction,
      device_ids: deviceIds,
      remote_path: record.remote_path || '',
      port: record.port ?? defaultPort(record.protocol),
      username: record.username || '',
      password: '',
      concurrency: normalizeTransferConcurrency(
        record.concurrency ?? DEFAULT_TRANSFER_CONCURRENCY
      )
    })
    fileList.value = []
    formVisible.value = true
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function submit() {
  if (submitting.value) return
  if (!form.device_ids.length) {
    ElMessage.warning('请至少选择一台目标设备')
    return
  }
  if (!form.remote_path.trim()) {
    ElMessage.warning(form.direction === 'upload' ? '请填写远程目录' : '请填写远程文件路径')
    return
  }
  // 登录凭据可选：填写账号时必须同时填写密码，均留空则沿用设备管理中保存的凭据；
  // 编辑时账号未改变可留空密码，由后端沿用原作业加密密码
  if (form.protocol !== 'tftp') {
    const loginUsername = form.username.trim()
    if (loginUsername && !form.password && !canReuseEditPassword.value) {
      ElMessage.warning('请填写登录密码')
      return
    }
    if (!loginUsername && form.password) {
      ElMessage.warning('请填写登录账号')
      return
    }
  }
  const files: File[] = []
  for (const item of fileList.value) {
    if (item.raw) files.push(item.raw)
  }
  const canReuseUpload =
    editJobId.value != null && editOriginalDirection.value === 'upload'
  if (form.direction === 'upload' && !files.length && !canReuseUpload) {
    ElMessage.warning('请选择要上传的文件')
    return
  }

  // 提交前再次收敛并发数，避免手动输入越界值
  clampTransferConcurrency()
  submitting.value = true
  try {
    const payload = {
      name: form.name.trim(),
      protocol: form.protocol as 'ftp' | 'scp' | 'sftp' | 'tftp',
      direction: form.direction,
      device_ids: form.device_ids,
      remote_path: form.remote_path.trim(),
      port: form.port,
      concurrency: form.concurrency,
      username: form.protocol === 'tftp' ? '' : form.username.trim(),
      password: form.protocol === 'tftp' ? '' : form.password,
      files: form.direction === 'upload' ? files : []
    }
    const saved =
      editJobId.value != null
        ? await updateTransfer(editJobId.value, payload)
        : await createTransfer(payload)
    if (editJobId.value != null) {
      ElMessage.success('已保存并重新开始传输')
    } else {
      ElMessage.success('传输已开始')
    }
    // 以本次创建 / 编辑返回的目标明细建立自动下载基线
    seedTrackedDownloadJob(saved)
    resetForm()
    formVisible.value = false
    page.value = 1
    await loadJobs()
    void processTrackedDownloads()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    submitting.value = false
  }
}

async function openDetail(row: TransferJob) {
  detailVisible.value = true
  detailLoading.value = true
  detail.value = null
  reloadTargetFirstPage()
  try {
    detail.value = await getTransfer(row.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    detailLoading.value = false
  }
}

async function handleDelete(row: TransferJob) {
  if (['pending', 'running'].includes(row.status)) {
    ElMessage.warning('正在传输中的记录不允许删除，请等待传输结束')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确定删除传输记录「${row.name}」吗？相关中转文件会一并清理。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteTransfer(row.id)
    ElMessage.success('传输记录已删除')
    if (detail.value?.id === row.id) {
      detailVisible.value = false
      detail.value = null
    }
    await loadJobs()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// 传输任务进度与目标状态变化时由 SSE 推送静默刷新列表与已打开详情；
// 下载方向目标成功后自动拉取文件回传浏览器
useRealtime(
  'transfers',
  async () => {
    await loadJobs(false)
    if (detailVisible.value && detail.value?.id != null) {
      await refreshDetail(detail.value.id)
    }
    await processTrackedDownloads()
  },
  { debounceMs: 500 }
)

onMounted(async () => {
  await loadJobs()
  await processTrackedDownloads()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-input
            v-model="keyword"
            class="wb-filter-search"
            placeholder="搜索名称 / 远端路径 / 创建人"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-select
            v-model="statusFilter"
            placeholder="传输状态"
            clearable
            @change="search"
            @clear="search"
          >
            <el-option label="等待中" value="pending" />
            <el-option label="传输中" value="running" />
            <el-option label="成功" value="success" />
            <el-option label="部分成功" value="partial" />
            <el-option label="文件不完整" value="incomplete" />
            <el-option label="失败" value="failed" />
            <el-option label="已取消" value="cancelled" />
          </el-select>
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadJobs()">刷新</el-button>
          <el-button type="primary" :icon="Plus" @click="openCreate">新建传输</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹，窄屏横向滚动保持列宽 -->
      <div class="wb-table-wrap">
        <div class="transfer-table-inner">
          <!-- 列宽压缩到 1440 视口全可见；操作列固定在右侧，窄屏横向滚动时仍可直接操作 -->
          <el-table v-loading="loading" :data="jobs" height="100%">
            <el-table-column prop="name" label="名称" min-width="145" show-overflow-tooltip />
            <el-table-column label="协议" width="76">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ protocolLabel(row.protocol) }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="方向" width="64">
              <template #default="{ row }">{{ row.direction === 'upload' ? '上传' : '下载' }}</template>
            </el-table-column>
            <el-table-column prop="remote_path" label="远程路径" min-width="155" show-overflow-tooltip />
            <el-table-column label="文件数" width="68">
              <template #default="{ row }">{{ row.total_files }}</template>
            </el-table-column>
            <el-table-column label="总大小" width="92">
              <template #default="{ row }">{{ formatBytes(row.total_bytes) }}</template>
            </el-table-column>
            <!-- 列表列顺序固定为状态在进度前：优先展示传输结果状态，再展示进度明细 -->
            <el-table-column label="状态" width="88">
              <template #default="{ row }">
                <el-tag :type="statusInfo(row.status).type" size="small">
                  {{ statusInfo(row.status).label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="进度" width="150">
              <template #default="{ row }">
                <el-progress
                  :percentage="jobPercent(row)"
                  :stroke-width="8"
                  :status="
                    row.status === 'failed'
                      ? 'exception'
                      : row.status === 'incomplete'
                        ? 'warning'
                        : undefined
                  "
                >
                  <template #default>{{ jobPercent(row) }}%</template>
                </el-progress>
                <div class="muted progress-text">
                  {{ formatBytes(row.transferred_bytes) }} / {{ formatBytes(row.total_bytes) }}
                </div>
              </template>
            </el-table-column>
            <el-table-column label="创建时间" min-width="158">
              <template #default="{ row }">{{ row.created_at ? new Date(row.created_at).toLocaleString() : '-' }}</template>
            </el-table-column>
            <el-table-column label="创建人" width="80">
              <template #default="{ row }">{{ row.created_by || '-' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="124" fixed="right">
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
              <el-empty description="暂无传输记录" :image-size="72" />
            </template>
          </el-table>
        </div>
      </div>

      <!-- 底部：公共分页组件统一记录统计与分页布局 -->
      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="total"
        variant="footer"
        info="共 {{ total }} 条记录"
        @page-change="handlePageChange"
        @size-change="handleSizeChange"
      />
    </div>

    <el-dialog
      v-model="formVisible"
      :title="editJobId != null ? `编辑并重新传输 #${editJobId}` : '新建传输'"
      width="820px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="名称">
              <el-input v-model="form.name" placeholder="留空则自动命名" maxlength="128" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="协议">
              <el-select v-model="form.protocol" style="width: 100%" @change="handleProtocolChange">
                <el-option
                  v-for="item in PROTOCOLS"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>

        <el-row v-if="form.protocol !== 'tftp'" :gutter="16">
          <el-col :span="12">
            <el-form-item label="登录账号">
              <el-input
                v-model="form.username"
                placeholder="留空使用设备管理中保存的账号"
                maxlength="128"
                autocomplete="off"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="登录密码">
              <MaskedPasswordInput
                v-model="form.password"
                :placeholder="
                  canReuseEditPassword
                    ? '留空沿用原作业密码'
                    : '留空使用设备管理中保存的密码'
                "
                maxlength="128"
                autocomplete="new-password"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="方向">
              <el-radio-group v-model="form.direction">
                <el-radio-button value="upload">上传</el-radio-button>
                <el-radio-button value="download">下载</el-radio-button>
              </el-radio-group>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="端口">
              <el-input-number
                v-model="form.port"
                :min="1"
                :max="65535"
                controls-position="right"
                style="width: 100%"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="并发数">
              <el-input-number
                v-model="form.concurrency"
                :min="1"
                :max="MAX_TRANSFER_CONCURRENCY"
                :step="1"
                step-strictly
                controls-position="right"
                style="width: 100%"
                @change="clampTransferConcurrency"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item label="目标设备">
          <DevicePicker v-model="form.device_ids" />
        </el-form-item>

        <el-form-item :label="form.direction === 'upload' ? '远程目录' : '远程文件'">
          <el-input
            v-model="form.remote_path"
            :placeholder="
              form.direction === 'upload'
                ? '例如：/opt/firmware 或 flash:'
                : '例如：/opt/firmware/image.bin 或 flash:image.bin'
            "
          />
        </el-form-item>

        <el-form-item v-if="form.direction === 'upload'" label="本地文件">
          <el-upload
            v-model:file-list="fileList"
            :auto-upload="false"
            multiple
            drag
            class="upload-box"
          >
            <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
            <div class="el-upload__text">拖拽文件到此处，或<em>点击选择</em></div>
          </el-upload>
          <div
            v-if="editJobId != null && editOriginalDirection === 'upload'"
            class="form-tip edit-upload-tip"
          >
            编辑时未重新选择文件将沿用原上传文件。
          </div>
        </el-form-item>
      </el-form>
      <div class="form-tip">
        每个「设备 × 文件」独立记录进度、速率与结果，多账号之间互不影响；上传 / 下载中转文件由「定时任务」中的「传输文件清理」定时清理（可配置保留天数）。
      </div>
      <template #footer>
        <el-button @click="formVisible = false">取消</el-button>
        <el-button type="primary" :icon="VideoPlay" :loading="submitting" @click="submit">
          {{ editJobId != null ? '保存并重新传输' : '开始传输' }}
        </el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="detailVisible" title="传输详情" size="1000px" class="pagination-drawer">
      <div v-loading="detailLoading" class="pagination-layout">
        <template v-if="detail">
          <el-descriptions :column="3" border size="small">
            <el-descriptions-item label="名称" :span="2">{{ detail.name }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              <el-tag :type="statusInfo(detail.status).type" size="small">
                {{ statusInfo(detail.status).label }}
              </el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="协议">{{ protocolLabel(detail.protocol) }}</el-descriptions-item>
            <el-descriptions-item label="方向">
              {{ detail.direction === 'upload' ? '上传' : '下载' }}
            </el-descriptions-item>
            <el-descriptions-item label="并发数">{{ detail.concurrency }}</el-descriptions-item>
            <el-descriptions-item label="登录账号">
              {{ detail.protocol === 'tftp' ? '-' : detail.username || '使用设备凭据' }}
            </el-descriptions-item>
            <el-descriptions-item label="远程路径" :span="2">
              <span class="mono">{{ detail.remote_path }}</span>
            </el-descriptions-item>
            <el-descriptions-item label="文件数">{{ detail.total_files }}</el-descriptions-item>
            <el-descriptions-item label="总大小">{{ formatBytes(detail.total_bytes) }}</el-descriptions-item>
            <el-descriptions-item label="已传输">
              {{ formatBytes(detail.transferred_bytes) }}（{{ jobPercent(detail) }}%）
            </el-descriptions-item>
            <el-descriptions-item label="创建人">{{ detail.created_by || '-' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间" :span="2">
              {{ detail.created_at ? new Date(detail.created_at).toLocaleString() : '-' }}
            </el-descriptions-item>
            <el-descriptions-item v-if="detail.message" label="消息" :span="3">
              {{ detail.message }}
            </el-descriptions-item>
          </el-descriptions>

          <div class="section-title">设备与文件进度</div>
          <!-- 详情明细表统一去掉外框，与全站直线型表格风格一致 -->
          <div class="pagination-table-wrap">
            <el-table :data="pagedTargets" row-key="id" height="100%" size="small">
              <el-table-column label="设备" min-width="150">
                <template #default="{ row }">
                  <div>{{ row.device_name || row.device_id }}</div>
                  <div class="muted device-host">{{ row.device_host || '-' }}</div>
                </template>
              </el-table-column>
              <el-table-column prop="file_name" label="文件" min-width="170" show-overflow-tooltip />
              <el-table-column label="状态" width="100">
                <template #default="{ row }">
                  <el-tag :type="statusInfo(row.status).type" size="small">
                    {{ statusInfo(row.status).label }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="文件大小 / 已传输 / 速度" min-width="300">
                <template #default="{ row }">
                  <el-progress
                    :percentage="targetPercent(row)"
                    :stroke-width="8"
                    :status="
                      row.status === 'failed'
                        ? 'exception'
                        : row.status === 'incomplete'
                          ? 'warning'
                          : undefined
                    "
                  >
                    <template #default>{{ targetPercent(row) }}%</template>
                  </el-progress>
                  <div class="muted progress-text">
                    {{ formatBytes(row.transferred) }} / {{ formatBytes(row.file_size) }} ·
                    {{ formatSpeed(row.speed) }}
                  </div>
                </template>
              </el-table-column>
              <el-table-column prop="message" label="消息" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.message || '-' }}</template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无传输明细" :image-size="56" />
              </template>
            </el-table>
          </div>
          <!-- 抽屉内统一使用公共分页组件（固定在底部一行，dialog 容器样式） -->
          <PaginationBar
            v-model:page="targetPage"
            v-model:page-size="targetPageSize"
            :total="targetTotal"
            variant="dialog"
            @size-change="handleTargetSizeChange"
          />
        </template>
        <el-empty v-else-if="!detailLoading" description="未获取到传输详情" />
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
/* 表格外层横向滚动：窄屏下保持列宽不被压缩 */
.wb-table-wrap {
  overflow: auto;
}

/* 表格宽度跟随容器，列宽已在模板中压缩到 1440 视口全可见，窄屏由外层横向滚动兜底 */
.transfer-table-inner {
  width: 100%;
  height: 100%;
}

.transfer-table-inner :deep(.el-table) {
  height: 100%;
}

.transfer-table-inner :deep(.el-table .cell) {
  padding: 0 12px;
}

.form-tip {
  margin-left: 12px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.upload-box {
  width: 100%;
}

.progress-text {
  margin-top: 4px;
  font-size: 12px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.device-host {
  font-size: 12px;
}

.section-title {
  margin: 12px 0 8px;
  font-weight: 600;
}

.edit-upload-tip {
  margin-left: 0;
  margin-top: 4px;
}
</style>
