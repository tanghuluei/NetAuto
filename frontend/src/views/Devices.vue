<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import {
  DocumentCopy,
  Download,
  Plus,
  Refresh,
  Search,
  Upload,
  VideoPlay
} from '@element-plus/icons-vue'
import {
  backupDevice,
  batchAddDiscoveredDevices,
  batchDeleteDevices,
  batchUpdateDevices,
  checkDeviceCommands,
  createDevice,
  deleteDevice,
  deleteDiscoveredDevice,
  downloadBackup,
  downloadDeviceImportTemplate,
  execDevice,
  exportDevices,
  getBackupDiff,
  getBackups,
  getDeviceConfig,
  getDeviceOptions,
  getDevices,
  getDiscoveredDevices,
  getErrorMessage,
  getVendors,
  importDevices,
  updateDevice
} from '../api'
import ConfigDiff from '../components/ConfigDiff.vue'
import { readPageSize, savePageSize } from '../utils/pageSize'
import {
  formatTime,
  type Backup,
  type BackupDiff,
  type Device,
  type DeviceImportResult,
  type DiscoveredDevice,
  type DiscoveredDeviceAddItem,
  type Vendor
} from '../types'
import { useAppSettingsStore } from '../stores/appSettings'
import { usePageHeaderStore } from '../stores/pageHeader'
import { useTabQuery } from '../utils/tabQuery'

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

// 设备管理页标签：设备管理 / 自动发现，切换时同步 URL 查询参数 tab
const activeTab = useTabQuery<'devices' | 'discovery'>(['devices', 'discovery'], 'devices')
const loading = ref(false)
const devices = ref<Device[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('devices', 20))
const pageHeader = usePageHeaderStore()
const route = useRoute()
// 设备管理下的全部设备数量（不受列表筛选条件影响），用于页头副标题展示
const allTotal = ref<number | null>(null)
const allTotalLoading = ref(true)
// 设备管理批量操作：勾选设备后可批量修改区域 / 类型或批量删除
const deviceTableRef = ref<any>(null)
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
const appSettings = useAppSettingsStore()

const exporting = ref(false)
const importVisible = ref(false)
const importFile = ref<File | null>(null)
const importFileName = ref('')
const importing = ref(false)
const importResult = ref<DeviceImportResult | null>(null)

// ---------- 自动发现 ----------
const discoveryLoading = ref(false)
const discoveredDevices = ref<DiscoveredDevice[]>([])
const discoveryTotal = ref(0)
const discoveryPage = ref(1)
const discoveryPageSize = ref(readPageSize('device-discovery', 20))
const discoveryTableRef = ref<any>(null)
const discoveryFilters = reactive({
  q: '',
  vendor: ''
})
const selectedDiscovered = ref<DiscoveredDevice[]>([])
const batchDialogVisible = ref(false)
const batchSubmitting = ref(false)
// 待加入设备管理的最小清单，仅用于提交与统计；区域/类型统一设置，厂商沿用发现结果
interface BatchAddItem {
  id: number
  host: string
  protocol: string
}
const batchForms = ref<BatchAddItem[]>([])
// 自动发现加入设备管理的统一表单：区域/类型与 SNMP 凭据一次性应用到全部选中设备
const batchAddForm = reactive({
  region: '',
  device_type: '',
  // SNMP 发现结果加入时的登录协议与端口，默认 SSH / 22
  protocol: 'ssh' as 'ssh' | 'telnet',
  port: 22,
  username: '',
  password: '',
  enable_password: ''
})
// 选中项中存在 SNMP 发现结果时，才需要统一下发登录账号与密码
const batchHasSnmp = computed(() =>
  batchForms.value.some((item) => item.protocol === 'snmp')
)
const batchSnmpCount = computed(
  () => batchForms.value.filter((item) => item.protocol === 'snmp').length
)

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

// 批量加入弹窗切换协议时同步默认端口，避免影响编辑弹窗表单
function handleBatchProtocolChange(value: string) {
  batchAddForm.port = PROTOCOL_DEFAULT_PORTS[value] || 22
}

const backingId = ref<number | null>(null)
const backupDialogVisible = ref(false)
const backupTargetId = ref<number | null>(null)
const backupRows = ref<Backup[]>([])
const selectedBackups = ref<Backup[]>([])
const backupLoading = ref(false)
// 配置比对：跨设备列出全部备份，可任选两份比较
const compareVisible = ref(false)
const compareRows = ref<Backup[]>([])
const compareSelected = ref<Backup[]>([])
const compareLoading = ref(false)
const compareKeyword = ref('')
const filteredCompareRows = computed(() => {
  const keyword = compareKeyword.value.trim().toLowerCase()
  if (!keyword) return compareRows.value
  return compareRows.value.filter(
    (row) =>
      (row.device_name || '').toLowerCase().includes(keyword) ||
      String(row.id).includes(keyword)
  )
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

async function loadDevices() {
  loading.value = true
  try {
    const params: Record<string, any> = {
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
    selectedDevices.value = []
    deviceTableRef.value?.clearSelection()
  } catch (error) {
    devices.value = []
    total.value = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

async function loadAllTotal() {
  allTotalLoading.value = true
  try {
    const result = await getDevices({ page: 1, page_size: 1 })
    allTotal.value = result.total
  } catch {
    // 统计失败时保留上一次的数量，不打断设备列表
  } finally {
    allTotalLoading.value = false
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

function search() {
  page.value = 1
  loadDevices()
}

function resetFilters() {
  filters.q = ''
  filters.vendor = ''
  filters.region = ''
  filters.device_type = ''
  page.value = 1
  loadDevices()
}

function handlePageChange(value: number) {
  page.value = value
  loadDevices()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('devices', value)
  page.value = 1
  loadDevices()
}

function exportParams() {
  const params: Record<string, any> = {}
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

function handleFileChange(uploadFile: any) {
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
  const payload: Record<string, any> = {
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

function vendorLabel(code?: string) {
  if (!code) return '-'
  return vendors.value.find((item) => item.code === code)?.label || code
}

async function loadDiscoveredDevices() {
  discoveryLoading.value = true
  try {
    const params: Record<string, any> = {
      page: discoveryPage.value,
      page_size: discoveryPageSize.value
    }
    if (discoveryFilters.q.trim()) params.q = discoveryFilters.q.trim()
    if (discoveryFilters.vendor) params.vendor = discoveryFilters.vendor
    const result = await getDiscoveredDevices(params)
    discoveredDevices.value = result.items
    discoveryTotal.value = result.total
    selectedDiscovered.value = []
  } catch (error) {
    discoveredDevices.value = []
    discoveryTotal.value = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    discoveryLoading.value = false
  }
}

function searchDiscovered() {
  discoveryPage.value = 1
  loadDiscoveredDevices()
}

function resetDiscoveredFilters() {
  discoveryFilters.q = ''
  discoveryFilters.vendor = ''
  discoveryPage.value = 1
  loadDiscoveredDevices()
}

function handleDiscoveryPageChange(value: number) {
  discoveryPage.value = value
  loadDiscoveredDevices()
}

function handleDiscoverySizeChange(value: number) {
  discoveryPageSize.value = value
  savePageSize('device-discovery', value)
  discoveryPage.value = 1
  loadDiscoveredDevices()
}

function handleDiscoverySelectionChange(rows: DiscoveredDevice[]) {
  selectedDiscovered.value = rows
}

function isRowSelectable(row: DiscoveredDevice) {
  return !row.existing
}

function openBatchAddDialog() {
  if (!selectedDiscovered.value.length) {
    ElMessage.warning('请先勾选需要加入设备管理的自动发现设备')
    return
  }
  // 统一设置前清空表单，避免沿用上一次填写的内容
  batchForms.value = selectedDiscovered.value.map((row) => ({
    id: row.id,
    host: row.host,
    protocol: (row.protocol || 'ssh').toLowerCase()
  }))
  // 厂商直接沿用发现结果，弹窗中无需选择
  Object.assign(batchAddForm, {
    region: '',
    device_type: '',
    protocol: 'ssh',
    port: 22,
    username: '',
    password: '',
    enable_password: ''
  })
  batchDialogVisible.value = true
}

async function submitBatchAdd() {
  if (batchSubmitting.value) return
  const forms = batchForms.value
  if (!forms.length) return
  // 统一表单校验：区域 / 类型必填，厂商沿用发现结果
  if (!batchAddForm.region) {
    ElMessage.warning('请选择设备区域')
    return
  }
  if (!batchAddForm.device_type) {
    ElMessage.warning('请选择设备类型')
    return
  }
  // 仅当选中项含 SNMP 发现结果时才要求填写登录凭据
  if (batchHasSnmp.value) {
    const port = Number(batchAddForm.port)
    if (!Number.isInteger(port) || port < 1 || port > 65535) {
      ElMessage.warning('SNMP 发现设备的端口需为 1-65535 的整数')
      return
    }
    if (!batchAddForm.username.trim()) {
      ElMessage.warning('选中的 SNMP 发现设备需要填写登录账号')
      return
    }
    if (!batchAddForm.password) {
      ElMessage.warning('选中的 SNMP 发现设备需要填写登录密码')
      return
    }
  }
  const items: DiscoveredDeviceAddItem[] = forms.map((item) => ({
    id: item.id,
    region: batchAddForm.region,
    device_type: batchAddForm.device_type,
    // SSH / Telnet 沿用发现到的凭据，仅 SNMP 使用统一下发的账号密码
    ...(item.protocol === 'snmp'
      ? {
          protocol: batchAddForm.protocol,
          port: Number(batchAddForm.port),
          username: batchAddForm.username.trim(),
          password: batchAddForm.password,
          enable_password: batchAddForm.enable_password
        }
      : {})
  }))
  batchSubmitting.value = true
  try {
    const result = await batchAddDiscoveredDevices(items)
    batchDialogVisible.value = false
    await Promise.all([loadDiscoveredDevices(), loadDevices(), loadAllTotal()])
    if (result.failed) {
      ElMessage.warning(`已加入 ${result.added} 台，失败 ${result.failed} 台`)
      const details = result.errors
        .slice(0, 10)
        .map((item) => `${item.host || ''} ${item.name || ''}：${item.message}`)
        .join('\n')
      ElMessageBox.alert(
        details + (result.errors.length > 10 ? `\n... 共 ${result.errors.length} 项` : ''),
        '部分设备加入失败',
        { type: 'warning', confirmButtonText: '知道了' }
      ).catch(() => {})
    } else {
      ElMessage.success(`已成功加入 ${result.added} 台设备`)
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    batchSubmitting.value = false
  }
}

async function handleDeleteDiscovered(row: DiscoveredDevice) {
  try {
    await ElMessageBox.confirm(
      `确定删除自动发现记录「${row.name || row.host}」吗？`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteDiscoveredDevice(row.id)
    ElMessage.success('删除成功')
    if (discoveredDevices.value.length === 1 && discoveryPage.value > 1) {
      discoveryPage.value -= 1
    }
    loadDiscoveredDevices()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

async function openBackupDialog(row: Device) {
  backupTargetId.value = row.id
  backupRows.value = []
  selectedBackups.value = []
  backupDialogVisible.value = true
  await loadBackupRows()
}

async function loadBackupRows() {
  if (backupTargetId.value == null) return
  backupLoading.value = true
  try {
    const result = await getBackups({
      device_id: backupTargetId.value,
      page: 1,
      page_size: 200
    })
    backupRows.value = result.items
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
  await loadCompareRows()
}

async function loadCompareRows() {
  compareLoading.value = true
  try {
    const [result, devicePage] = await Promise.all([
      getBackups({ page: 1, page_size: 500 }),
      getDevices()
    ])
    const deviceMap = new Map<number, Device>()
    for (const item of devicePage.items || []) {
      deviceMap.set(item.id, item)
    }
    compareRows.value = (result.items || []).map((row) => {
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
    if (appSettings.dangerCheckEnabled) {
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
        } catch {
          return
        }
      }
    }
    const result = await execDevice(execTarget.value.id, { commands })
    execOutputs.value = result.outputs || []
    if (result.ok) {
      ElMessage.success('命令执行完成')
    } else {
      ElMessage.warning('命令执行完成，但存在失败命令')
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
  } catch (error: any) {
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
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

watch(activeTab, (tab) => {
  if (tab === 'discovery') loadDiscoveredDevices()
})

onMounted(async () => {
  loadMeta()
  await appSettings.load()
  loadDevices()
  loadAllTotal()
  if (activeTab.value === 'discovery') loadDiscoveredDevices()
})
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <template v-if="activeTab === 'devices'">
        <div class="header-filters">
          <el-input
            v-model="filters.q"
            placeholder="搜索名称 / 地址 / 型号"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-select v-model="filters.vendor" placeholder="厂商" clearable @change="search">
            <el-option
              v-for="item in vendors"
              :key="item.code"
              :label="item.label"
              :value="item.code"
            />
          </el-select>
          <el-select v-model="filters.region" placeholder="设备区域" clearable @change="search">
            <el-option v-for="item in deviceRegions" :key="item" :label="item" :value="item" />
          </el-select>
          <el-select v-model="filters.device_type" placeholder="设备类型" clearable @change="search">
            <el-option v-for="item in deviceTypes" :key="item" :label="item" :value="item" />
          </el-select>
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="header-actions">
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
          <el-button type="primary" :icon="DocumentCopy" @click="openCompareDialog">配置比对</el-button>
          <el-button
            :disabled="!selectedDevices.length"
            @click="openBatchEditDialog"
          >
            批量编辑（{{ selectedDevices.length }}）
          </el-button>
          <el-button
            type="danger"
            plain
            :disabled="!selectedDevices.length"
            @click="handleBatchDelete"
          >
            批量删除（{{ selectedDevices.length }}）
          </el-button>
          <el-button type="primary" :icon="Plus" @click="openCreate">新增设备</el-button>
        </div>
      </template>
      <template v-else>
        <div class="header-filters">
          <el-input
            v-model="discoveryFilters.q"
            placeholder="搜索名称 / 地址 / 型号"
            clearable
            :prefix-icon="Search"
            @keyup.enter="searchDiscovered"
            @clear="searchDiscovered"
          />
          <el-select
            v-model="discoveryFilters.vendor"
            placeholder="厂商"
            clearable
            @change="searchDiscovered"
            @clear="searchDiscovered"
          >
            <el-option
              v-for="item in vendors"
              :key="item.code"
              :label="item.label"
              :value="item.code"
            />
          </el-select>
          <el-button type="primary" :icon="Search" @click="searchDiscovered">查询</el-button>
          <el-button :icon="Refresh" @click="resetDiscoveredFilters">重置</el-button>
        </div>
        <div class="header-actions">
          <el-button :icon="Refresh" @click="loadDiscoveredDevices()">刷新</el-button>
          <el-button
            type="primary"
            :icon="Plus"
            :disabled="!selectedDiscovered.length"
            @click="openBatchAddDialog"
          >
            批量加入设备（{{ selectedDiscovered.length }}）
          </el-button>
        </div>
      </template>
    </div>

    <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="设备管理" name="devices">
        <el-card shadow="never">
      <div class="table-wrap">
        <el-table
          ref="deviceTableRef"
          v-loading="loading"
          :data="devices"
          height="100%"
          border
          stripe
          empty-text="暂无设备，点击右上角新增"
          @selection-change="handleDeviceSelectionChange"
        >
          <el-table-column type="selection" width="46" />
          <el-table-column prop="name" label="名称" min-width="150" show-overflow-tooltip />
          <el-table-column label="地址" min-width="150">
            <template #default="{ row }">
              <span class="mono">{{ row.host }}:{{ row.port }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="vendor" label="厂商" width="110" />
          <el-table-column label="设备区域" width="110" show-overflow-tooltip>
            <template #default="{ row }">{{ row.region || '-' }}</template>
          </el-table-column>
          <el-table-column label="设备类型" width="120" show-overflow-tooltip>
            <template #default="{ row }">{{ row.device_type || '-' }}</template>
          </el-table-column>
          <el-table-column prop="protocol" label="协议" width="90" />
          <el-table-column label="型号" min-width="130" show-overflow-tooltip>
            <template #default="{ row }">{{ row.model || '-' }}</template>
          </el-table-column>
          <el-table-column label="账号" width="130">
            <template #default="{ row }">{{ row.username || '-' }}</template>
          </el-table-column>
          <el-table-column label="操作" width="380">
            <template #default="{ row }">
              <el-button link type="primary" @click="openExec(row)">执行命令</el-button>
              <el-button link type="primary" @click="openConfig(row)">查看配置</el-button>
              <el-button link type="primary" @click="openBackupDialog(row)">
                备份
              </el-button>
              <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
              <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>

          <div class="pagination">
            <el-pagination
              v-model:current-page="page"
              v-model:page-size="pageSize"
              :page-sizes="[30, 100, 200]"
              :total="total"
              layout="total, sizes, prev, pager, next, jumper"
              @current-change="handlePageChange"
              @size-change="handleSizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="自动发现" name="discovery">
        <el-card shadow="never">
          <div class="table-wrap">
            <el-table
              ref="discoveryTableRef"
              v-loading="discoveryLoading"
              :data="discoveredDevices"
              height="100%"
              border
              stripe
              empty-text="暂无自动发现设备，请先在定时任务中创建并执行「设备自动发现」任务"
              @selection-change="handleDiscoverySelectionChange"
            >
              <el-table-column type="selection" width="46" :selectable="isRowSelectable" />
              <el-table-column label="设备名称" min-width="150" show-overflow-tooltip>
                <template #default="{ row }">{{ row.name || '-' }}</template>
              </el-table-column>
              <el-table-column label="管理地址" min-width="160" show-overflow-tooltip>
                <template #default="{ row }">
                  <span class="mono">{{ row.host }}:{{ row.port }}</span>
                </template>
              </el-table-column>
              <el-table-column label="厂商" width="130" show-overflow-tooltip>
                <template #default="{ row }">{{ vendorLabel(row.vendor) }}</template>
              </el-table-column>
              <el-table-column label="型号" min-width="140" show-overflow-tooltip>
                <template #default="{ row }">{{ row.model || '-' }}</template>
              </el-table-column>
              <el-table-column prop="protocol" label="协议" width="90" />
              <el-table-column label="账号" width="120" show-overflow-tooltip>
                <template #default="{ row }">{{ row.username || '-' }}</template>
              </el-table-column>
              <el-table-column label="来源任务" min-width="160" show-overflow-tooltip>
                <template #default="{ row }">{{ row.task_name || '-' }}</template>
              </el-table-column>
              <el-table-column label="发现时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.discovered_at) }}</template>
              </el-table-column>
              <el-table-column label="状态" width="100">
                <template #default="{ row }">
                  <el-tag v-if="row.existing" type="info" size="small">已存在</el-tag>
                  <el-tag v-else type="success" size="small">待加入</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="90">
                <template #default="{ row }">
                  <el-button link type="danger" @click="handleDeleteDiscovered(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
          <div class="pagination">
            <el-pagination
              v-model:current-page="discoveryPage"
              v-model:page-size="discoveryPageSize"
              :page-sizes="[30, 100, 200]"
              :total="discoveryTotal"
              layout="total, sizes, prev, pager, next, jumper"
              @current-change="handleDiscoveryPageChange"
              @size-change="handleDiscoverySizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新增设备' : '编辑设备'"
      width="720px"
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
              <el-input
                v-model="form.password"
                type="password"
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
              <el-input
                v-model="form.enable_password"
                type="password"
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
      v-model="batchDialogVisible"
      title="批量加入设备管理"
      width="640px"
      top="5vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div class="import-tip">
        以下设置将统一应用到已选的 {{ batchForms.length }} 台设备（其中 SNMP 发现
        {{ batchSnmpCount }} 台）。设备厂商、名称与型号随发现结果写入设备管理；SSH /
        Telnet 发现到的账号、密码、特权密码、协议与端口直接沿用，无需填写；SNMP 发现结果按
        设置的登录协议与端口（默认 SSH / 22）加入，并需统一下发登录账号、登录密码和特权密码（特权密码可选）。
      </div>
      <el-form label-width="90px">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="设备区域" required>
              <el-select
                v-model="batchAddForm.region"
                placeholder="请选择设备区域"
                style="width: 100%"
              >
                <el-option v-for="item in deviceRegions" :key="item" :label="item" :value="item" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="设备类型" required>
              <el-select
                v-model="batchAddForm.device_type"
                placeholder="请选择设备类型"
                style="width: 100%"
              >
                <el-option v-for="item in deviceTypes" :key="item" :label="item" :value="item" />
              </el-select>
            </el-form-item>
          </el-col>
          <template v-if="batchHasSnmp">
            <el-col :span="12">
              <el-form-item label="协议">
                <el-select
                  v-model="batchAddForm.protocol"
                  style="width: 100%"
                  @change="handleBatchProtocolChange"
                >
                  <el-option label="SSH" value="ssh" />
                  <el-option label="Telnet" value="telnet" />
                </el-select>
              </el-form-item>
            </el-col>
            <el-col :span="12">
              <el-form-item label="端口">
                <el-input-number v-model="batchAddForm.port" :min="1" :max="65535" style="width: 120px" />
              </el-form-item>
            </el-col>
            <el-col :span="12">
              <el-form-item label="账号" required>
                <el-input
                  v-model="batchAddForm.username"
                  placeholder="SNMP 发现设备统一的登录账号"
                  autocomplete="off"
                />
              </el-form-item>
            </el-col>
            <el-col :span="12">
              <el-form-item label="密码" required>
                <el-input
                  v-model="batchAddForm.password"
                  type="password"
                  placeholder="SNMP 发现设备统一的登录密码"
                  autocomplete="new-password"
                />
              </el-form-item>
            </el-col>
            <el-col :span="12">
              <el-form-item label="特权密码">
                <el-input
                  v-model="batchAddForm.enable_password"
                  type="password"
                  placeholder="可选，SNMP 发现设备统一的 enable 密码"
                  autocomplete="new-password"
                />
              </el-form-item>
            </el-col>
          </template>
        </el-row>
      </el-form>
      <template #footer>
        <el-button @click="batchDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="batchSubmitting" @click="submitBatchAdd">
          确认加入（{{ batchForms.length }}）
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="batchEditVisible"
      title="批量修改设备"
      width="520px"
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
          <el-input
            v-model="batchEditForm.password"
            type="password"
            clearable
            placeholder="不修改请留空"
            autocomplete="new-password"
          />
        </el-form-item>
        <el-form-item label="特权密码">
          <el-input
            v-model="batchEditForm.enable_password"
            type="password"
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
          <div v-for="(item, index) in execOutputs" :key="index" class="output-item">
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
    >
      <div class="toolbar">
        <span class="muted">该设备的备份记录</span>
        <el-button type="primary" :loading="backingId !== null" @click="backupNowFromDialog">
          立即备份
        </el-button>
        <el-button type="primary" :disabled="selectedBackups.length !== 2" @click="openBackupDiff">
          开始对比（{{ selectedBackups.length }}/2）
        </el-button>
      </div>
      <el-table
        v-loading="backupLoading"
        :data="backupRows"
        border
        stripe
        empty-text="暂无备份记录"
        @selection-change="handleBackupSelectionChange"
      >
        <el-table-column type="selection" width="46" :selectable="canSelectBackup" />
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
      </el-table>
    </el-dialog>

    <el-dialog
      v-model="compareVisible"
      title="配置比对"
      width="92%"
      top="5vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div class="toolbar">
        <el-input
          v-model="compareKeyword"
          placeholder="搜索设备名称 / 备份 ID"
          clearable
          :prefix-icon="Search"
          style="width: 240px"
        />
        <el-button :icon="Refresh" @click="loadCompareRows">刷新</el-button>
        <span class="muted">所有设备的备份记录，勾选任意两份进行比对</span>
        <el-button
          type="primary"
          :disabled="compareSelected.length !== 2"
          @click="openCompareDiff"
        >
          开始比对（{{ compareSelected.length }}/2）
        </el-button>
      </div>
      <el-table
        v-loading="compareLoading"
        :data="filteredCompareRows"
        border
        stripe
        height="58vh"
        empty-text="暂无备份记录"
        @selection-change="handleCompareSelectionChange"
      >
        <el-table-column type="selection" width="46" :selectable="canSelectCompare" />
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
      </el-table>
    </el-dialog>

    <el-dialog
      v-model="diffVisible"
      title="配置对比"
      width="96%"
      top="2vh"
      class="diff-dialog"
      destroy-on-close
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
.header-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.import-tip {
  padding: 10px 12px;
  margin-bottom: 12px;
  background: #f4f8ff;
  border: 1px solid #d9ecff;
  border-radius: 4px;
  color: #606266;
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
  border-bottom: 1px solid #ebeef5;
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
  color: #409eff;
  padding: 6px 10px;
  background: #ecf5ff;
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
  border: 1px solid #ebeef5;
  border-radius: 6px;
  background: #fafafa;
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
