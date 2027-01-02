<script setup lang="ts">
import { formatTime } from '../utils/format'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules, type UploadFile } from 'element-plus'
import { DocumentCopy, Download, Plus, Refresh, RefreshLeft, Search, Upload, VideoPlay } from '@element-plus/icons-vue'
import {
  backupDevice,
  batchDeleteDevices,
  batchUpdateDevices,
  checkDeviceCommands,
  createDevice,
  deleteDevice,
  downloadBackup,
  downloadDeviceImportTemplate,
  execDevice,
  exportDevices,
  getAllBackups,
  getAllDevices,
  getBackupDiff,
  getBackups,
  getDeviceConfig,
  getDeviceOptions,
  getDevices,
  getErrorMessage,
  getVendors,
  importDevices,
  updateDevice
} from '../api'
import ConfigDiff from '../components/ConfigDiff.vue'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { useListPagination } from '../composables/useListPagination'
import { useLocalPagination } from '../composables/useLocalPagination'
import PaginationBar from '../components/PaginationBar.vue'
import SearchInput from '../components/SearchInput.vue'
import { type Backup, type BackupDiff, type Device, type DeviceImportResult, type Vendor } from '../types'
import { usePageHeaderStore } from '../stores/pageHeader'
import { useRealtime } from '../utils/realtime'

interface DeviceForm {
  id: number | null
  name: string
  host: string
  port: number
  vendor: string
  region: string
  device_type: string
  protocol: string
  username: string
  password: string
  enable_password: string
  model: string
  description: string
}

const loading = ref(false)
const devices = ref<Device[]>([])
const total = ref(0)
const pageHeader = usePageHeaderStore()
const route = useRoute()
// 设备管理下的全部设备数量（不受列表筛选条件影响），用于页头副标题展示
const allTotal = ref<number | null>(null)
const allTotalLoading = ref(true)
// 设备管理批量操作：勾选设备后可批量修改区域 / 类型或批量删除
const deviceTableRef = ref<{ clearSelection?: () => void } | null>(null)
const selectedDevices = ref<Device[]>([])
const batchEditVisible = ref(false)
const batchEditSubmitting = ref(false)
const batchEditForm = reactive({
  region: '',
  device_type: '',
  // 账号 / 密码 / 特权密码留空表示不修改，填写的才覆盖
  username: '',
  password: '',
  enable_password: ''
})
const filters = reactive({
  q: '',
  vendor: '',
  region: '',
  device_type: ''
})

const vendors = ref<Vendor[]>([])
const deviceRegions = ref<string[]>([])
const deviceTypes = ref<string[]>([])
const metaLoading = ref(false)

const exporting = ref(false)
const importVisible = ref(false)
const importFile = ref<File | null>(null)
const importFileName = ref('')
const importing = ref(false)
const importResult = ref<DeviceImportResult | null>(null)

const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const saving = ref(false)
// 编辑时若原设备已配置密码，密码框仅显示星号掩码且不允许查看明文
const editHasPassword = ref(false)
const editHasEnablePassword = ref(false)
const formRef = ref<FormInstance>()
const form = reactive<DeviceForm>({
  id: null,
  name: '',
  host: '',
  port: 22,
  vendor: '',
  region: '',
  device_type: '',
  protocol: 'ssh',
  username: '',
  password: '',
  enable_password: '',
  model: '',
  description: ''
})

const rules: FormRules = {
  name: [{ required: true, message: '请输入设备名称', trigger: [] }],
  host: [{ required: true, message: '请输入管理地址', trigger: [] }],
  port: [{ required: true, message: '请输入端口', trigger: [] }],
  vendor: [{ required: true, message: '请选择厂商', trigger: [] }],
  region: [{ required: true, message: '请选择设备区域', trigger: [] }],
  device_type: [{ required: true, message: '请选择设备类型', trigger: [] }]
}

const protocolOptions = computed(() => {
  const vendor = vendors.value.find((item) => item.code === form.vendor)
  return vendor?.protocols?.length ? vendor.protocols : ['ssh', 'telnet']
})

// 自动化设备各协议的默认端口，切换协议时同步填入
const PROTOCOL_DEFAULT_PORTS: Record<string, number> = {
  ssh: 22,
  telnet: 23
}

function handleProtocolChange(value: string) {
  form.port = PROTOCOL_DEFAULT_PORTS[value] || 22
}

const backingId = ref<number | null>(null)
const backupDialogVisible = ref(false)
const backupTargetId = ref<number | null>(null)
const backupRows = ref<Backup[]>([])
const selectedBackups = ref<Backup[]>([])
const backupLoading = ref(false)
const backupTableRef = ref()
// 备份记录弹窗本地分页：公共 composable 统一处理切片、页大小持久化与越界回退
const {
  page: backupPage,
  pageSize: backupPageSize,
  total: backupTotal,
  items: pagedBackupRows,
  handleSizeChange: handleBackupSizeChange
} = useLocalPagination({
  storageKey: 'devices.backups',
  source: () => backupRows.value,
})
// 配置比对：跨设备列出全部备份，可任选两份比较
const compareVisible = ref(false)
const compareRows = ref<Backup[]>([])
const compareSelected = ref<Backup[]>([])
const compareLoading = ref(false)
const compareKeyword = ref('')
const compareTableRef = ref()
const filteredCompareRows = computed(() => {
  const keyword = compareKeyword.value.trim().toLowerCase()
  if (!keyword) return compareRows.value
  return compareRows.value.filter(
    (row) =>
      (row.device_name || '').toLowerCase().includes(keyword) ||
      String(row.id).includes(keyword)
  )
})
// 配置比对弹窗本地分页：公共 composable 统一处理切片、页大小持久化与越界回退
const {
  page: comparePage,
  pageSize: comparePageSize,
  total: compareTotal,
  items: pagedCompareRows,
  handleSizeChange: handleCompareSizeChange
} = useLocalPagination({
  storageKey: 'devices.compare',
  source: () => filteredCompareRows.value,
})
watch(compareKeyword, () => {
  comparePage.value = 1
})
const diffVisible = ref(false)
const diffLoading = ref(false)
const diffResult = ref<BackupDiff | null>(null)
const configVisible = ref(false)
const configLoading = ref(false)
const configDevice = ref<Device | null>(null)
const configContent = ref('')
const execVisible = ref(false)
const execTarget = ref<Device | null>(null)
const execCommands = ref('')
const execLoading = ref(false)
const execOutputs = ref<Array<{ command: string; output: string }>>([])

async function loadMeta() {
  metaLoading.value = true
  try {
    const [vendorList, options] = await Promise.all([getVendors(), getDeviceOptions()])
    vendors.value = vendorList
    deviceRegions.value = options.regions
    deviceTypes.value = options.device_types
  } catch (error) {
    ElMessage.error(`基础选项加载失败：${getErrorMessage(error)}`)
  } finally {
    metaLoading.value = false
  }
}

async function loadDevices(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const params: Record<string, unknown> = {
      page: page.value,
      page_size: pageSize.value
    }
    if (filters.q.trim()) params.q = filters.q.trim()
    if (filters.vendor) params.vendor = filters.vendor
    if (filters.region) params.region = filters.region
    if (filters.device_type) params.device_type = filters.device_type

    const result = await getDevices(params)
    devices.value = result.items
    total.value = result.total
    if (showLoading) {
      selectedDevices.value = []
      deviceTableRef.value?.clearSelection?.()
    }
  } catch (error) {
    if (showLoading) {
      devices.value = []
      total.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

async function loadAllTotal(showLoading = true) {
  if (showLoading) allTotalLoading.value = true
  try {
    const result = await getDevices({ page: 1, page_size: 1 })
    allTotal.value = result.total
  } catch {
    // 统计失败时保留上一次的数量，不打断设备列表
  } finally {
    if (showLoading) allTotalLoading.value = false
  }
}

// 页头副标题展示全部设备数量，筛选条件变化不影响该统计
watch(
  [allTotal, allTotalLoading],
  () => {
    if (allTotalLoading.value) {
      pageHeader.set(route.path, '正在统计设备数量…')
    } else if (allTotal.value == null) {
      pageHeader.set(route.path, '设备数量统计失败')
    } else {
      pageHeader.set(route.path, `当前设备数量 ${allTotal.value} 台`)
    }
  },
  { immediate: true }
)

const { page, pageSize, reloadFirstPage: search, handlePageChange, handleSizeChange } =
  useListPagination({
    storageKey: 'devices',
    load: loadDevices
  })

function resetFilters() {
  filters.q = ''
  filters.vendor = ''
  filters.region = ''
  filters.device_type = ''
  search()
}

function exportParams() {
  const params: Record<string, unknown> = {}
  if (filters.q.trim()) params.q = filters.q.trim()
  if (filters.vendor) params.vendor = filters.vendor
  if (filters.region) params.region = filters.region
  if (filters.device_type) params.device_type = filters.device_type
  return params
}

async function handleExport(mode: 'merge' | 'region') {
  exporting.value = true
  try {
    await exportDevices(exportParams(), mode)
    ElMessage.success('导出已开始')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    exporting.value = false
  }
}

function openImport() {
  importFile.value = null
  importFileName.value = ''
  importResult.value = null
  importVisible.value = true
}

function handleFileChange(uploadFile: UploadFile) {
  importFile.value = uploadFile?.raw || null
  importFileName.value = uploadFile?.name || ''
}

async function downloadTemplate() {
  try {
    await downloadDeviceImportTemplate()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function submitImport() {
  if (!importFile.value || importing.value) {
    ElMessage.warning('请先选择导入文件')
    return
  }
  importing.value = true
  try {
    importResult.value = await importDevices(importFile.value)
    const result = importResult.value
    if (result.failed) {
      ElMessage.warning(`导入完成：成功 ${result.success}，跳过 ${result.skipped}，失败 ${result.failed}`)
    } else {
      ElMessage.success(`导入完成：成功 ${result.success}，跳过 ${result.skipped}`)
    }
    loadDevices()
    loadAllTotal()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    importing.value = false
  }
}

function resetForm() {
  Object.assign(form, {
    id: null,
    name: '',
    host: '',
    port: 22,
    vendor: '',
    region: '',
    device_type: '',
    protocol: 'ssh',
    username: '',
    password: '',
    enable_password: '',
    model: '',
    description: ''
  })
  editHasPassword.value = false
  editHasEnablePassword.value = false
  formRef.value?.clearValidate()
}

function openCreate() {
  dialogMode.value = 'create'
  resetForm()
  dialogVisible.value = true
}

function openEdit(row: Device) {
  dialogMode.value = 'edit'
  Object.assign(form, {
    id: row.id,
    name: row.name,
    host: row.host,
    port: row.port,
    vendor: row.vendor,
    region: row.region || '',
    device_type: row.device_type || '',
    protocol: row.protocol,
    username: row.username || '',
    password: '',
    enable_password: '',
    model: row.model || '',
    description: row.description || ''
  })
  editHasPassword.value = Boolean(row.has_password)
  editHasEnablePassword.value = Boolean(row.has_enable_password)
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function handleVendorChange(code: string) {
  const vendor = vendors.value.find((item) => item.code === code)
  if (!vendor) return
  form.port = vendor.default_port || 22
  form.protocol = vendor.protocols?.[0] || 'ssh'
}

async function submitForm() {
  if (!formRef.value || saving.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }

  saving.value = true
  const payload: Record<string, unknown> = {
    name: form.name.trim(),
    host: form.host.trim(),
    port: Number(form.port),
    vendor: form.vendor,
    region: form.region,
    device_type: form.device_type,
    protocol: form.protocol,
    username: form.username.trim(),
    model: form.model.trim(),
    description: form.description.trim()
  }
  // 编辑时密码留空表示保持原值
  if (form.password) payload.password = form.password
  else if (!form.id) payload.password = ''
  if (form.enable_password) payload.enable_password = form.enable_password
  else if (!form.id) payload.enable_password = ''

  try {
    if (form.id) {
      await updateDevice(form.id, payload)
      ElMessage.success('设备更新成功')
    } else {
      await createDevice(payload)
      ElMessage.success('设备创建成功')
    }
    dialogVisible.value = false
    loadDevices()
    loadAllTotal()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function openBackupDialog(row: Device) {
  backupTargetId.value = row.id
  backupRows.value = []
  selectedBackups.value = []
  backupPage.value = 1
  backupDialogVisible.value = true
  backupTableRef.value?.clearSelection?.()
  await loadBackupRows()
}

async function loadBackupRows() {
  if (backupTargetId.value == null) return
  backupLoading.value = true
  try {
    // 逐页拉取该设备全部备份，避免单次固定 200 条导致历史备份被截断
    backupRows.value = await getAllBackups({ device_id: backupTargetId.value })
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    backupLoading.value = false
  }
}

async function backupNowFromDialog() {
  if (backupTargetId.value == null) return
  backingId.value = backupTargetId.value
  try {
    const backup = await backupDevice(backupTargetId.value)
    ElMessage.success(`备份完成，记录 #${backup.id}`)
    await loadBackupRows()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    backingId.value = null
  }
}

function canSelectBackup(row: Backup) {
  return (
    selectedBackups.value.length < 2 ||
    selectedBackups.value.some((item) => item.id === row.id)
  )
}

function handleBackupSelectionChange(rows: Backup[]) {
  selectedBackups.value = rows
}

async function handleBackupDownload(row: Backup) {
  try {
    await downloadBackup(row.id, `${row.device_name || 'device'}_${row.id}.cfg`)
    ElMessage.success('已开始下载')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function sourceLabel(source?: string) {
  const map: Record<string, string> = {
    manual: '手动备份',
    pre_deploy: '下发前备份',
    scheduled: '定时备份'
  }
  return source ? map[source] || source : '-'
}

async function showBackupDiff(left: Backup, right: Backup) {
  diffVisible.value = true
  diffLoading.value = true
  diffResult.value = null
  try {
    diffResult.value = await getBackupDiff(left.id, right.id)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    diffLoading.value = false
  }
}

async function openBackupDiff() {
  if (selectedBackups.value.length !== 2) {
    ElMessage.warning('请先勾选两份备份')
    return
  }
  await showBackupDiff(selectedBackups.value[0], selectedBackups.value[1])
}

async function openCompareDialog() {
  compareVisible.value = true
  compareKeyword.value = ''
  compareRows.value = []
  compareSelected.value = []
  comparePage.value = 1
  compareTableRef.value?.clearSelection?.()
  await loadCompareRows()
}

async function loadCompareRows() {
  compareLoading.value = true
  try {
    // 逐页拉全量备份与设备，避免固定 page_size=500 在数据量增长后截断
    const [backups, devices] = await Promise.all([
      getAllBackups(),
      getAllDevices()
    ])
    const deviceMap = new Map<number, Device>()
    for (const item of devices || []) {
      deviceMap.set(item.id, item)
    }
    compareRows.value = (backups || []).map((row) => {
      const device = deviceMap.get(row.device_id)
      return {
        ...row,
        address:
          device ? `${device.host}:${device.port}` : '-'
      }
    })
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    compareLoading.value = false
  }
}

function canSelectCompare(row: Backup) {
  return (
    compareSelected.value.length < 2 ||
    compareSelected.value.some((item) => item.id === row.id)
  )
}

function handleCompareSelectionChange(rows: Backup[]) {
  compareSelected.value = rows
}

async function openCompareDiff() {
  if (compareSelected.value.length !== 2) {
    ElMessage.warning('请先勾选两份备份')
    return
  }
  await showBackupDiff(compareSelected.value[0], compareSelected.value[1])
}

async function openConfig(row: Device) {
  configDevice.value = row
  configContent.value = ''
  configVisible.value = true
  configLoading.value = true
  try {
    const result = await getDeviceConfig(row.id)
    configContent.value = result.content || ''
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    configLoading.value = false
  }
}

function openExec(row: Device) {
  execTarget.value = row
  const vendor = vendors.value.find((item) => item.code === row.vendor)
  execCommands.value = vendor?.show_config || ''
  execOutputs.value = []
  execVisible.value = true
}

async function runCommands() {
  if (!execTarget.value || execLoading.value) return
  const commands = execCommands.value
    .split('\n')
    .map((item) => item.trim())
    .filter(Boolean)
  if (!commands.length) {
    ElMessage.warning('请至少输入一条命令')
    return
  }

  execLoading.value = true
  execOutputs.value = []
  try {
    let allowDangerous = false
    // 高危命令检查已内置为默认行为，设备执行命令提交前始终检查并二次确认
    const check = await checkDeviceCommands(commands)
    if (check.findings?.length) {
      const lines = check.findings
        .slice(0, 10)
        .map((item) => `第 ${item.line} 行 [${item.reason}] ${item.content}`)
      if (check.findings.length > 10) {
        lines.push(`... 共 ${check.findings.length} 处`)
      }
      try {
        await ElMessageBox.confirm(
          `检测到以下高危命令：\n\n${lines.join('\n')}\n\n确认继续执行？`,
          '高危命令确认',
          {
            type: 'warning',
            confirmButtonText: '确认执行',
            cancelButtonText: '取消'
          }
        )
        allowDangerous = true
      } catch {
        return
      }
    }
    const result = await execDevice(execTarget.value.id, {
      commands,
      allow_dangerous: allowDangerous
    })
    execOutputs.value = result.outputs || []
    if (result.ok) {
      ElMessage.success('命令执行完成')
    } else {
      const detail = result.error ? `（${result.error}）` : ''
      ElMessage.warning(
        result.failed_command
          ? `命令报错，错误命令：${result.failed_command}${detail}`
          : '命令执行完成，但存在失败命令'
      )
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    execLoading.value = false
  }
}

function handleDeviceSelectionChange(rows: Device[]) {
  selectedDevices.value = rows
}

function openBatchEditDialog() {
  if (!selectedDevices.value.length) {
    ElMessage.warning('请先勾选需要修改的设备')
    return
  }
  batchEditForm.region = ''
  batchEditForm.device_type = ''
  batchEditForm.username = ''
  batchEditForm.password = ''
  batchEditForm.enable_password = ''
  batchEditVisible.value = true
}

async function submitBatchEdit() {
  if (batchEditSubmitting.value) return
  const hasChange = Boolean(
    batchEditForm.region ||
      batchEditForm.device_type ||
      batchEditForm.username.trim() ||
      batchEditForm.password ||
      batchEditForm.enable_password
  )
  if (!hasChange) {
    ElMessage.warning('请至少填写一项要修改的内容（设备区域 / 设备类型 / 账号 / 密码 / 特权密码）')
    return
  }
  const payload: {
    ids: number[]
    region?: string
    device_type?: string
    username?: string
    password?: string
    enable_password?: string
  } = { ids: selectedDevices.value.map((item) => item.id) }
  if (batchEditForm.region) payload.region = batchEditForm.region
  if (batchEditForm.device_type) payload.device_type = batchEditForm.device_type
  if (batchEditForm.username.trim()) payload.username = batchEditForm.username.trim()
  if (batchEditForm.password) payload.password = batchEditForm.password
  if (batchEditForm.enable_password) payload.enable_password = batchEditForm.enable_password
  batchEditSubmitting.value = true
  try {
    const result = await batchUpdateDevices(payload)
    batchEditVisible.value = false
    ElMessage.success(`已修改 ${result.updated} 台设备`)
    loadDevices()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    batchEditSubmitting.value = false
  }
}

// 批量操作下拉命令分发：编辑打开批量修改弹窗，删除走二次确认后批量删除
function handleBatchCommand(command: string) {
  if (command === 'edit') {
    openBatchEditDialog()
  } else if (command === 'delete') {
    handleBatchDelete()
  }
}

async function handleBatchDelete() {
  if (!selectedDevices.value.length) {
    ElMessage.warning('请先勾选需要删除的设备')
    return
  }
  const ids = selectedDevices.value.map((item) => item.id)
  try {
    await ElMessageBox.confirm(
      `确定批量删除选中的 ${ids.length} 台设备吗？删除后不可恢复。`,
      '批量删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    const result = await batchDeleteDevices(ids)
    ElMessage.success(`已删除 ${result.deleted} 台设备`)
    if (devices.value.length <= ids.length && page.value > 1) page.value -= 1
    loadDevices()
    loadAllTotal()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function handleDelete(row: Device) {
  try {
    await ElMessageBox.confirm(
      `确定删除设备「${row.name}」吗？删除后不可恢复。`,
      '删除确认',
      {
        type: 'warning',
        confirmButtonText: '删除',
        cancelButtonText: '取消'
      }
    )
    await deleteDevice(row.id)
    ElMessage.success('删除成功')
    if (devices.value.length === 1 && page.value > 1) page.value -= 1
    loadDevices()
    loadAllTotal()
  } catch (error) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// 设备与备份数据变化时由 SSE 推送静默刷新列表；备份 / 比对弹窗打开时同步刷新弹窗数据
useRealtime(
  ['devices', 'backups'],
  async () => {
    await loadDevices(false)
    await loadAllTotal(false)
    if (backupDialogVisible.value) await loadBackupRows()
    if (compareVisible.value) await loadCompareRows()
  },
  { debounceMs: 600 }
)

onMounted(async () => {
  loadMeta()
  loadDevices()
  loadAllTotal()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮；所有按钮常显，批量操作未勾选设备时禁用 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <SearchInput
            v-model="filters.q"
            class="wb-filter-search"
            placeholder="搜索名称 / 地址 / 型号"
            @search="search"
          />
          <el-select
            v-model="filters.vendor"
            class="wb-filter-select--wide"
            placeholder="厂商"
            clearable
            filterable
            @change="search"
          >
            <el-option
              v-for="item in vendors"
              :key="item.code"
              :label="item.label"
              :value="item.code"
            />
          </el-select>
          <el-select
            v-model="filters.region"
            class="wb-filter-select--wide"
            placeholder="设备区域"
            clearable
            filterable
            @change="search"
          >
            <el-option v-for="item in deviceRegions" :key="item" :label="item" :value="item" />
          </el-select>
          <el-select
            v-model="filters.device_type"
            class="wb-filter-select--wide"
            placeholder="设备类型"
            clearable
            filterable
            @change="search"
          >
            <el-option v-for="item in deviceTypes" :key="item" :label="item" :value="item" />
          </el-select>
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="RefreshLeft" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadDevices()">刷新</el-button>
          <el-button :icon="Upload" @click="openImport">导入</el-button>
          <el-dropdown @command="handleExport">
            <el-button :icon="Download" :loading="exporting">导出</el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="merge">合并导出</el-dropdown-item>
                <el-dropdown-item command="region">分区域导出</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button :icon="DocumentCopy" @click="openCompareDialog">配置比对</el-button>
          <!-- 批量操作下拉：未勾选设备时置灰禁用；批量编辑打开批量修改弹窗，批量删除走二次确认 -->
          <el-dropdown
            trigger="click"
            :disabled="!selectedDevices.length"
            @command="handleBatchCommand"
          >
            <el-button :disabled="!selectedDevices.length">
              批量操作（{{ selectedDevices.length }}）
            </el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="edit">批量编辑</el-dropdown-item>
                <el-dropdown-item command="delete" divided class="dropdown-item-danger">
                  批量删除
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button type="primary" :icon="Plus" @click="openCreate">新增设备</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内统一边框表格，无斑马纹，保留轻量悬停高亮；
           列宽按内容计算并收紧，窄屏时外层横向滚动，避免列被压缩导致文字竖排折行 -->
      <div class="wb-table-wrap">
        <div class="device-table-inner">
          <el-table
            ref="deviceTableRef"
            v-loading="loading"
            :data="devices"
            height="100%"
            @selection-change="handleDeviceSelectionChange"
          >
            <el-table-column type="selection" width="44" />
            <el-table-column prop="name" label="名称" min-width="108" show-overflow-tooltip />
            <el-table-column label="地址" width="118" show-overflow-tooltip>
              <template #default="{ row }">
                <span class="mono cell-nowrap">{{ row.host }}:{{ row.port }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="vendor" label="厂商" min-width="110" show-overflow-tooltip />
            <el-table-column label="设备区域" width="78" show-overflow-tooltip>
              <template #default="{ row }">{{ row.region || '-' }}</template>
            </el-table-column>
            <el-table-column label="设备类型" width="94" show-overflow-tooltip>
              <template #default="{ row }">{{ row.device_type || '-' }}</template>
            </el-table-column>
            <el-table-column prop="protocol" label="协议" width="66" />
            <el-table-column label="型号" min-width="96" show-overflow-tooltip>
              <template #default="{ row }">{{ row.model || '-' }}</template>
            </el-table-column>
            <el-table-column label="账号" width="82" show-overflow-tooltip>
              <template #default="{ row }">{{ row.username || '-' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="250">
              <template #default="{ row }">
                <div class="device-actions">
                  <el-button link type="primary" @click="openExec(row)">执行命令</el-button>
                  <el-button link type="primary" @click="openConfig(row)">查看配置</el-button>
                  <el-button link type="primary" @click="openBackupDialog(row)">备份</el-button>
                  <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
                </div>
              </template>
            </el-table-column>
            <template #empty>
              <el-empty description="暂无设备，点击右上角新增设备" :image-size="72" />
            </template>
          </el-table>
        </div>
      </div>

      <!-- 底部：公共分页组件统一左侧勾选统计与右侧分页 -->
      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="total"
        variant="footer"
        @page-change="handlePageChange"
        @size-change="handleSizeChange"
      >
        <template #info>共 {{ total }} 台设备 · 已选 {{ selectedDevices.length }} 台</template>
      </PaginationBar>
    </div>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新增设备' : '编辑设备'"
      width="720px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="88px"
        v-loading="metaLoading"
        @focusin="formRef?.clearValidate()"
      >
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="设备名称" prop="name">
              <el-input
                v-model="form.name"
                placeholder="例如：核心交换机-01"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="管理地址" prop="host">
              <el-input v-model="form.host" placeholder="IP 或域名" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="厂商" prop="vendor">
              <el-select
                v-model="form.vendor"
                placeholder="请选择厂商"
                style="width: 100%"
                @change="handleVendorChange"
              >
                <el-option
                  v-for="item in vendors"
                  :key="item.code"
                  :label="item.label"
                  :value="item.code"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="端口" prop="port">
              <el-input-number v-model="form.port" :min="1" :max="65535" style="width: 120px" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="设备区域" prop="region">
              <el-select v-model="form.region" placeholder="请选择设备区域" style="width: 100%">
                <el-option
                  v-for="item in deviceRegions"
                  :key="item"
                  :label="item"
                  :value="item"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="设备类型" prop="device_type">
              <el-select v-model="form.device_type" placeholder="请选择设备类型" style="width: 100%">
                <el-option
                  v-for="item in deviceTypes"
                  :key="item"
                  :label="item"
                  :value="item"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="协议">
              <el-select v-model="form.protocol" style="width: 100%" @change="handleProtocolChange">
                <el-option
                  v-for="item in protocolOptions"
                  :key="item"
                  :label="item"
                  :value="item"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="型号">
              <el-input v-model="form.model" placeholder="设备型号" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="账号">
              <el-input v-model="form.username" placeholder="登录账号" autocomplete="off" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="密码">
              <MaskedPasswordInput
                v-model="form.password"
                autocomplete="new-password"
                :placeholder="
                  form.id
                    ? editHasPassword
                      ? '********'
                      : '留空表示不修改'
                    : '登录密码'
                "
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="特权密码">
              <MaskedPasswordInput
                v-model="form.enable_password"
                autocomplete="new-password"
                :placeholder="
                  form.id
                    ? editHasEnablePassword
                      ? '********'
                      : '留空表示不修改'
                    : '可选，enable 密码'
                "
              />
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="描述">
              <el-input
                v-model="form.description"
                type="textarea"
                :rows="2"
                placeholder="设备用途、备注等"
              />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitForm">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="batchEditVisible"
      title="批量修改设备"
      width="520px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-form-item label="已选设备">
          <span>{{ selectedDevices.length }} 台</span>
        </el-form-item>
        <el-form-item label="设备区域">
          <el-select
            v-model="batchEditForm.region"
            clearable
            placeholder="不修改请留空"
            style="width: 100%"
          >
            <el-option v-for="item in deviceRegions" :key="item" :label="item" :value="item" />
          </el-select>
        </el-form-item>
        <el-form-item label="设备类型">
          <el-select
            v-model="batchEditForm.device_type"
            clearable
            placeholder="不修改请留空"
            style="width: 100%"
          >
            <el-option v-for="item in deviceTypes" :key="item" :label="item" :value="item" />
          </el-select>
        </el-form-item>
        <el-form-item label="账号">
          <el-input
            v-model="batchEditForm.username"
            clearable
            placeholder="不修改请留空"
            autocomplete="off"
          />
        </el-form-item>
        <el-form-item label="密码">
          <MaskedPasswordInput
            v-model="batchEditForm.password"
            clearable
            placeholder="不修改请留空"
            autocomplete="new-password"
          />
        </el-form-item>
        <el-form-item label="特权密码">
          <MaskedPasswordInput
            v-model="batchEditForm.enable_password"
            clearable
            placeholder="不修改请留空"
            autocomplete="new-password"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="batchEditVisible = false">取消</el-button>
        <el-button type="primary" :loading="batchEditSubmitting" @click="submitBatchEdit">
          确认修改
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="importVisible"
      title="导入设备"
      width="720px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div class="import-tip">
        导入规则：设备区域、设备类型为必填项且需在环境变量配置的可选范围内；同名设备跳过；同 IP 只保留第一条；每行设备的账号、密码、特权密码会直接写入该设备。
      </div>
      <div class="import-actions">
        <el-upload
          :auto-upload="false"
          :limit="1"
          accept=".xlsx,.xlsm,.csv"
          :on-change="handleFileChange"
        >
          <el-button :icon="Upload">选择文件</el-button>
        </el-upload>
        <el-button link type="primary" @click="downloadTemplate">下载导入模板</el-button>
        <span v-if="importFileName" class="muted">{{ importFileName }}</span>
      </div>

      <div v-if="importResult" class="import-result">
        <el-alert
          :title="`共 ${importResult.total} 行：成功 ${importResult.success}，跳过 ${importResult.skipped}，失败 ${importResult.failed}`"
          :type="importResult.failed ? 'warning' : 'success'"
          :closable="false"
          show-icon
        />
        <div class="muted import-extra">
          导出时仅管理员可包含明文密码。
        </div>
        <el-table
          v-if="importResult.errors.length"
          :data="importResult.errors"
          size="small"
          border
          max-height="260"
          class="mt-16"
        >
          <el-table-column prop="row" label="行号" width="70" />
          <el-table-column prop="name" label="设备名称" min-width="130" />
          <el-table-column prop="host" label="管理地址" min-width="130" />
          <el-table-column prop="message" label="结果" min-width="240" />
        </el-table>
      </div>

      <template #footer>
        <el-button @click="importVisible = false">关闭</el-button>
        <el-button type="primary" :loading="importing" @click="submitImport">
          开始导入
        </el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="execVisible" title="执行命令" size="900px" class="exec-drawer">
      <div v-if="execTarget" class="exec-header">
        <div>
          <strong>{{ execTarget.name }}</strong>
          <span class="muted mono">{{ execTarget.host }}:{{ execTarget.port }}</span>
        </div>
        <el-tag size="small">{{ execTarget.vendor }} / {{ execTarget.protocol }}</el-tag>
      </div>

      <div class="mt-16 exec-command-row">
        <el-input
          v-model="execCommands"
          class="exec-command-input"
          type="textarea"
          :rows="6"
          placeholder="例如：
show version
show running-config"
        />
        <el-button
          type="primary"
          :icon="VideoPlay"
          :loading="execLoading"
          @click="runCommands"
        >
          执行
        </el-button>
      </div>

      <div class="mt-16 exec-output">
        <div class="output-title">执行输出</div>
        <div class="exec-output-list">
          <el-empty v-if="!execOutputs.length" description="暂无输出" :image-size="60" />
          <div
            v-for="(item, index) in execOutputs"
            :key="`${index}-${item.command}`"
            class="output-item"
          >
            <div class="output-command">$ {{ item.command }}</div>
            <pre class="pre-block">{{ item.output || '(无输出)' }}</pre>
          </div>
        </div>
      </div>
    </el-drawer>

    <el-drawer
      v-model="configVisible"
      :title="`运行配置 - ${configDevice?.name || ''}`"
      size="900px"
      class="config-drawer"
    >
      <div v-loading="configLoading" class="config-drawer-body">
        <pre class="pre-block config-pre">{{ configContent || '暂无配置内容' }}</pre>
      </div>
    </el-drawer>

    <el-dialog
      v-model="backupDialogVisible"
      title="设备备份"
      width="860px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="pagination-dialog"
    >
      <div class="dialog-toolbar">
        <span class="muted">该设备的备份记录</span>
        <el-button type="primary" :loading="backingId !== null" @click="backupNowFromDialog">
          立即备份
        </el-button>
        <el-button
          class="dialog-toolbar-primary"
          type="primary"
          :disabled="selectedBackups.length !== 2"
          @click="openBackupDiff"
        >
          开始对比（{{ selectedBackups.length }}/2）
        </el-button>
      </div>
      <!-- 备份表格占满弹窗剩余高度内部滚动，分页固定在底部一行 -->
      <div class="pagination-table-wrap">
        <el-table
          ref="backupTableRef"
          v-loading="backupLoading"
          :data="pagedBackupRows"
          row-key="id"
          height="100%"
          border          @selection-change="handleBackupSelectionChange"
        >
          <el-table-column type="selection" width="46" :selectable="canSelectBackup" :reserve-selection="true" />
          <el-table-column prop="id" label="ID" width="70" />
          <el-table-column prop="source" label="来源" width="120">
            <template #default="{ row }">
              <span>{{ sourceLabel(row.source) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="变更" width="100">
            <template #default="{ row }">
              <el-tag v-if="row.is_changed" type="warning" size="small">有变更</el-tag>
              <el-tag v-else type="info" size="small" effect="plain">无变更</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="大小" width="100">
            <template #default="{ row }">{{ (row.size ?? 0) }} B</template>
          </el-table-column>
          <el-table-column label="创建时间" min-width="165">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="110">
            <template #default="{ row }">
              <el-button link type="primary" :icon="Download" @click="handleBackupDownload(row)">
                下载
              </el-button>
            </template>
          </el-table-column>
          <template #empty>
            <el-empty description="暂无备份记录" :image-size="56" />
          </template>
        </el-table>
      </div>
      <!-- 弹窗内统一使用公共分页组件（固定在底部一行，dialog 容器样式） -->
      <PaginationBar
        v-model:page="backupPage"
        v-model:page-size="backupPageSize"
        :total="backupTotal"
        variant="dialog"
        @size-change="handleBackupSizeChange"
      />
    </el-dialog>

    <el-dialog
      v-model="compareVisible"
      title="配置比对"
      width="92%"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="pagination-dialog"
    >
      <div class="dialog-toolbar">
        <SearchInput
          v-model="compareKeyword"
          class="wb-filter-search"
          placeholder="搜索设备名称 / 备份 ID"
        />
        <el-button :icon="Refresh" @click="loadCompareRows">刷新</el-button>
        <span class="muted">所有设备的备份记录，勾选任意两份进行比对</span>
        <el-button
          class="dialog-toolbar-primary"
          type="primary"
          :disabled="compareSelected.length !== 2"
          @click="openCompareDiff"
        >
          开始比对（{{ compareSelected.length }}/2）
        </el-button>
      </div>
      <!-- 比对表格占满弹窗剩余高度内部滚动，分页固定在底部一行 -->
      <div class="pagination-table-wrap">
        <el-table
          ref="compareTableRef"
          v-loading="compareLoading"
          :data="pagedCompareRows"
          row-key="id"
          border
          height="100%"
          @selection-change="handleCompareSelectionChange"
        >
          <el-table-column type="selection" width="46" :selectable="canSelectCompare" :reserve-selection="true" />
          <el-table-column prop="id" label="ID" width="70" />
          <el-table-column label="设备" min-width="160" show-overflow-tooltip>
            <template #default="{ row }">{{ row.device_name || row.device_id }}</template>
          </el-table-column>
          <el-table-column label="地址" min-width="160">
            <template #default="{ row }">{{ row.address || '-' }}</template>
          </el-table-column>
          <el-table-column label="来源" width="110">
            <template #default="{ row }">{{ sourceLabel(row.source) }}</template>
          </el-table-column>
          <el-table-column label="变更" width="90">
            <template #default="{ row }">
              <el-tag v-if="row.is_changed" type="warning" size="small">有变更</el-tag>
              <el-tag v-else type="info" size="small" effect="plain">无变更</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="大小" width="100">
            <template #default="{ row }">{{ row.size ?? 0 }} B</template>
          </el-table-column>
          <el-table-column label="创建人" width="120">
            <template #default="{ row }">{{ row.created_by || '-' }}</template>
          </el-table-column>
          <el-table-column label="备份时间" min-width="165">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <template #empty>
            <el-empty description="暂无备份记录" :image-size="56" />
          </template>
        </el-table>
      </div>
      <!-- 弹窗内统一使用公共分页组件（固定在底部一行，dialog 容器样式） -->
      <PaginationBar
        v-model:page="comparePage"
        v-model:page-size="comparePageSize"
        :total="compareTotal"
        variant="dialog"
        @size-change="handleCompareSizeChange"
      />
    </el-dialog>

    <el-dialog
      v-model="diffVisible"
      title="配置对比"
      width="96%"
      top="6vh"
      class="diff-dialog"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div v-loading="diffLoading" class="diff-dialog-body">
        <template v-if="diffResult">
          <div class="diff-meta">
            <div class="diff-side">
              <div class="diff-side-title">
                {{ diffResult.left.device_name || diffResult.left.device_id }}
                <span class="muted">#{{ diffResult.left.id }}</span>
                · {{ formatTime(diffResult.left.created_at) }} ·
                {{ sourceLabel(diffResult.left.source) }} ·
                {{ diffResult.left.size ?? 0 }} B
              </div>
            </div>
            <div class="diff-side right">
              <div class="diff-side-title">
                {{ diffResult.right.device_name || diffResult.right.device_id }}
                <span class="muted">#{{ diffResult.right.id }}</span>
                · {{ formatTime(diffResult.right.created_at) }} ·
                {{ sourceLabel(diffResult.right.source) }} ·
                {{ diffResult.right.size ?? 0 }} B
              </div>
            </div>
          </div>
          <el-alert
            v-if="!diffResult.same_device"
            title="注意：两份备份来自不同设备，差异结果仅供参考"
            type="warning"
            :closable="false"
            class="mb-8"
          />
          <ConfigDiff
            :rows="diffResult.rows"
            :stats="diffResult.stats"
            :left-label="`${diffResult.left.device_name || diffResult.left.device_id} #${diffResult.left.id} · ${formatTime(diffResult.left.created_at)} · ${sourceLabel(diffResult.left.source)}`"
            :right-label="`${diffResult.right.device_name || diffResult.right.device_id} #${diffResult.right.id} · ${formatTime(diffResult.right.created_at)} · ${sourceLabel(diffResult.right.source)}`"
            :truncated="diffResult.truncated"
          />
        </template>
        <el-empty v-else-if="!diffLoading" description="未获取到差异结果" />
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
/* 表格外层横向滚动：极窄窗口下保持列宽不被压缩，常规宽度仍由 PersistentTable 铺满 */
.wb-table-wrap {
  overflow: auto;
}

.device-table-inner {
  height: 100%;
  min-width: 1040px;
}

.device-table-inner :deep(.el-table) {
  height: 100%;
}

/* 设备表列数较多：单元格左右间距收敛到 12px，与默认表头文字宽度匹配，避免内容被挤断 */
.device-table-inner :deep(.el-table .cell) {
  padding: 0 12px;
}

/* 地址列不允许断行折行，超长时由 show-overflow-tooltip 省略号 + 悬停完整展示 */
.cell-nowrap {
  white-space: nowrap;
  word-break: normal;
}

.device-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.device-actions .el-button {
  height: auto;
  margin-left: 0 !important;
  padding: 0;
  font-size: 13px;
}

.import-tip {
  padding: 10px 12px;
  margin-bottom: 12px;
  background: var(--el-color-primary-light-9);
  border: 1px solid var(--el-color-primary-light-8);
  border-radius: 4px;
  color: var(--el-text-color-regular);
  font-size: 13px;
  line-height: 1.7;
}

.import-actions {
  display: flex;
  align-items: center;
  gap: 12px;
}

.import-result {
  margin-top: 10px;
}

.import-extra {
  margin-top: 8px;
  font-size: 12px;
}

.exec-drawer :deep(.el-drawer__body) {
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* 命令输入框占满剩余宽度，执行按钮紧随其右侧并底部对齐 */
.exec-command-row {
  display: flex;
  align-items: flex-end;
  gap: 10px;
}

.exec-command-input {
  flex: 1;
  min-width: 0;
}

.exec-output {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.exec-output-list {
  flex: 1;
  min-height: 0;
  overflow: auto;
}

.exec-output .pre-block {
  max-height: none;
}

.exec-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.exec-header .muted {
  margin-left: 10px;
}

.config-drawer :deep(.el-drawer__body) {
  padding: 8px;
  overflow: hidden;
}

.config-drawer-body {
  height: 100%;
}

.config-pre {
  height: 100%;
  max-height: none;
  margin: 0;
}

.diff-dialog :deep(.el-dialog__body) {
  padding: 6px 10px 10px;
}

.diff-dialog-body {
  display: flex;
  flex-direction: column;
  gap: 4px;
  height: calc(100vh - 110px);
  min-height: 0;
}

.diff-dialog-body :deep(.diff-view) {
  flex: 1;
  min-height: 0;
}

.diff-line {
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.output-title {
  font-weight: 600;
  margin-bottom: 8px;
}

.output-item {
  margin-bottom: 10px;
}

.output-command {
  font-family: Consolas, Monaco, monospace;
  font-size: 12px;
  color: var(--el-color-primary);
  padding: 6px 10px;
  background: var(--el-color-primary-light-9);
  border-radius: 4px;
}

.diff-meta {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}

.diff-side {
  flex: 1;
  min-width: 260px;
  padding: 4px 8px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
}

.diff-side.right {
  text-align: right;
}

.diff-side-title {
  font-weight: 600;
  margin-bottom: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
</style>