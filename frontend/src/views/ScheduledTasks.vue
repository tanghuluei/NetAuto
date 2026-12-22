<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search, VideoPlay } from '@element-plus/icons-vue'
import {
  createScheduledTask,
  deleteScheduledTask,
  getCollectors,
  getDeviceOptions,
  getErrorMessage,
  getScheduledTaskRuns,
  getScheduledTasks,
  runScheduledTask,
  updateScheduledTask
} from '../api'
import {
  formatTime,
  type Collector,
  type DeviceOptions,
  type ScheduledTask,
  type ScheduledTaskRun
} from '../types'
import DevicePicker from '../components/DevicePicker.vue'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useSingleExpand } from '../utils/singleExpand'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const loading = ref(false)
const scheduledTasks = ref<ScheduledTask[]>([])
const collectors = ref<Collector[]>([])
// 设备区域 / 设备类型可选范围（与设备管理保持一致，来自环境变量配置）
const deviceOptions = reactive<DeviceOptions>({ regions: [], device_types: [] })

// 定时任务接口未分页，查询条件在前端对已加载列表过滤
const filterKeyword = ref('')
const filterKind = ref('')
const appliedKeyword = ref('')
const appliedKind = ref('')

const filteredScheduledTasks = computed(() => {
  const keyword = appliedKeyword.value.trim().toLowerCase()
  return scheduledTasks.value.filter((item) => {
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
type ScheduledFormKind = 'backup' | 'inspect' | 'save' | 'transfer_cleanup' | 'discover' | 'ldap_sync' | 'history_cleanup'

// 定时任务统一并发数：默认 20，单任务上限 32（与后端保持一致；传输文件清理 / 历史任务记录清理 / AD 域同步不使用）
// 历史任务记录清理默认保留 90 天，传输文件清理默认保留 3 天（与后端默认值一致）
const DEFAULT_HISTORY_RETENTION_DAYS = 90
const DEFAULT_TRANSFER_RETENTION_DAYS = 3
const MAX_HISTORY_RETENTION_DAYS = 3650
const MAX_TRANSFER_RETENTION_DAYS = 365
const DEFAULT_MAX_CONCURRENCY = 20
const MAX_CONCURRENCY = 32

const form = reactive({
  id: null as number | null,
  name: '',
  kind: 'backup' as ScheduledFormKind,
  collector_ids: [] as number[],
  device_ids: [] as number[],
  cron: '0 2 * * *',
  enabled: true,
  retention_days: 3,
  // 设备自动发现配置；编辑时密码留空表示保持原值
  discover_targets: '',
  discover_protocol: 'ssh',
  discover_port: 22,
  // snmp+cli（SNMP + CLI 混合）回退到 SSH / Telnet 时使用的端口
  discover_ssh_port: 22,
  discover_telnet_port: 23,
  discover_username: '',
  discover_password: '',
  discover_enable_password: '',
  discover_community: '',
  // 任务并发数（1~32）：自动备份 / 自动巡检 / 自动保存 / 设备自动发现使用；transfer_cleanup / history_cleanup / ldap_sync 不使用
  max_concurrency: DEFAULT_MAX_CONCURRENCY,
  has_discover_password: false,
  has_discover_enable_password: false,
  has_discover_community: false,
  // 自动发现设备自动加入设备管理：设备区域 / 设备类型（所有协议必填）
  discover_region: '',
  discover_device_type: '',
  // 加入设备管理的登录配置：SSH / Telnet 沿用扫描字段，SNMP 单独填写
  discover_login_protocol: 'ssh',
  discover_login_port: 22,
  discover_login_username: '',
  discover_login_password: '',
  discover_login_enable_password: '',
  has_discover_login_password: false,
  has_discover_login_enable_password: false
})

const kindOptions = [
  { label: '自动备份', value: 'backup' },
  { label: '自动巡检', value: 'inspect' },
  { label: '自动保存', value: 'save' },
  { label: '传输文件清理', value: 'transfer_cleanup' },
  { label: '历史任务记录清理', value: 'history_cleanup' },
  { label: '设备自动发现', value: 'discover' },
  { label: 'AD 域同步', value: 'ldap_sync' }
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
  transfer_cleanup: { label: '传输文件清理', type: 'info' },
  history_cleanup: { label: '历史任务记录清理', type: 'info' },
  discover: { label: '设备自动发现', type: 'primary' },
  ldap_sync: { label: 'AD 域同步', type: 'success' }
}

const statusMap: Record<string, { label: string; type: TagType }> = {
  queued: { label: '排队中', type: 'info' },
  running: { label: '执行中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  partial: { label: '部分成功', type: 'warning' },
  failed: { label: '失败', type: 'danger' }
}

const runsVisible = ref(false)
const runsLoading = ref(false)
const runsTarget = ref<ScheduledTask | null>(null)
const runs = ref<ScheduledTaskRun[]>([])
const runsTotal = ref(0)
const runsPage = ref(1)
const runsPageSize = ref(readPageSize('scheduled-tasks.runs', 30, PAGE_SIZE_OPTIONS))
const runsTableRef = ref()
const handleRunsExpandChange = useSingleExpand(runsTableRef)
const runningId = ref<number | null>(null)

// 定时任务主列表分页状态（与执行记录 drawer 分开存储）
const page = ref(1)
const pageSize = ref(readPageSize('scheduled-tasks', 30, PAGE_SIZE_OPTIONS))
const total = ref(0)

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
function runPercent(run: ScheduledTaskRun) {
  if (!run.total) return run.status === 'success' ? 100 : 0
  return Math.min(
    100,
    Math.round((((run.succeeded || 0) + (run.failed || 0)) / run.total) * 100)
  )
}

function targetText(row: ScheduledTask) {
  // 传输文件清理面向全部传输任务，历史任务记录清理面向全部任务历史记录，AD 域同步面向 AD 域用户，均不选择目标设备
  if (row.kind === 'transfer_cleanup') return '全部传输任务'
  if (row.kind === 'history_cleanup') {
    return `清理保留 ${row.retention_days ?? DEFAULT_HISTORY_RETENTION_DAYS} 天前的历史任务记录`
  }
  if (row.kind === 'ldap_sync') return 'AD 域同步用户'
  if (row.kind === 'discover') {
    const targets = (row.discover_targets || '')
      .split(/[\s,，;；]+/)
      .map((item) => item.trim())
      .filter(Boolean)
    return targets.length ? `扫描目标 ${targets.length} 项（${targets[0]}${targets.length > 1 ? ' 等' : ''}）` : '未配置扫描目标'
  }
  return row.device_ids?.length ? `设备 ${row.device_ids.length} 台` : '未设置'
}

async function loadAll(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const [taskPage, collectorPage] = await Promise.all([
      getScheduledTasks({ page: page.value, page_size: pageSize.value }),
      getCollectors()
    ])
    scheduledTasks.value = taskPage.items
    total.value = taskPage.total
    collectors.value = collectorPage.items
  } catch (error) {
    if (showLoading) {
      scheduledTasks.value = []
      total.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

// 加载设备区域 / 设备类型可选范围（用于自动发现设备自动加入设备管理的必填分类）
async function loadDeviceOptions() {
  try {
    const options = await getDeviceOptions()
    deviceOptions.regions = options.regions
    deviceOptions.device_types = options.device_types
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

// 定时任务主列表分页处理
function handlePage(value: number) {
  page.value = value
  loadAll()
}

function handlePageSize(value: number) {
  pageSize.value = value
  savePageSize('scheduled-tasks', value)
  page.value = 1
  loadAll()
}

// 按自动发现协议返回默认端口（SSH 22 / Telnet 23 / SNMP 161 / SNMP + CLI 的 SNMP 端口 161）
function discoverDefaultPort(protocol: string) {
  if (protocol === 'snmp' || protocol === 'snmp+cli') return 161
  if (protocol === 'telnet') return 23
  return 22
}

// 设备管理登录协议默认端口：SSH 22 / Telnet 23
function discoverLoginDefaultPort(protocol: string) {
  return protocol === 'telnet' ? 23 : 22
}

// 切换设备管理登录协议时同步默认端口
function handleDiscoverLoginProtocolChange(value: string) {
  form.discover_login_port = discoverLoginDefaultPort(value)
}

// 规范化任务并发数：非法值回退默认值，低于 1 自动取 1，高于 32 自动取 32
function normalizeConcurrencyValue(value: unknown) {
  const number = Number(value)
  if (!Number.isFinite(number)) return DEFAULT_MAX_CONCURRENCY
  return Math.min(Math.max(Math.round(number), 1), MAX_CONCURRENCY)
}

function normalizeConcurrency() {
  form.max_concurrency = normalizeConcurrencyValue(form.max_concurrency)
}

// 传输文件清理 / 历史任务记录清理 / AD 域同步不使用并发数，提交统一默认值；其余类型收敛到 1~32
function resolvePayloadConcurrency(kind: string, value: unknown) {
  if (['transfer_cleanup', 'history_cleanup', 'ldap_sync'].includes(kind)) {
    return DEFAULT_MAX_CONCURRENCY
  }
  return normalizeConcurrencyValue(value)
}

function resetDiscoverFields() {
  Object.assign(form, {
    discover_targets: '',
    discover_protocol: 'ssh',
    discover_port: 22,
    discover_ssh_port: 22,
    discover_telnet_port: 23,
    discover_username: '',
    discover_password: '',
    discover_enable_password: '',
    discover_community: '',
    has_discover_password: false,
    has_discover_enable_password: false,
    has_discover_community: false,
    discover_region: '',
    discover_device_type: '',
    discover_login_protocol: 'ssh',
    discover_login_port: 22,
    discover_login_username: '',
    discover_login_password: '',
    discover_login_enable_password: '',
    has_discover_login_password: false,
    has_discover_login_enable_password: false
  })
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
    retention_days: DEFAULT_TRANSFER_RETENTION_DAYS,
    max_concurrency: DEFAULT_MAX_CONCURRENCY
  })
  resetDiscoverFields()
  dialogMode.value = 'create'
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function openEdit(row: ScheduledTask) {
  Object.assign(form, {
    id: row.id,
    name: row.name,
    kind:
      row.kind === 'collector'
        ? 'inspect'
        : (row.kind as ScheduledFormKind),
    collector_ids: [...(row.collector_ids || [])],
    device_ids: [...(row.device_ids || [])],
    cron: row.cron,
    enabled: row.enabled,
    retention_days:
      row.retention_days ??
      (row.kind === 'history_cleanup'
        ? DEFAULT_HISTORY_RETENTION_DAYS
        : DEFAULT_TRANSFER_RETENTION_DAYS),
    discover_targets: row.discover_targets || '',
    discover_protocol: row.discover_protocol || 'ssh',
    discover_port:
      row.discover_port || discoverDefaultPort(row.discover_protocol || 'ssh'),
    discover_ssh_port: row.discover_ssh_port || 22,
    discover_telnet_port: row.discover_telnet_port || 23,
    discover_username: row.discover_username || '',
    discover_password: '',
    discover_enable_password: '',
    discover_community: '',
    // 兼容历史自动发现并发字段，统一回显到 max_concurrency 并收敛到 1~32
    max_concurrency: normalizeConcurrencyValue(
      row.max_concurrency ?? row.discover_concurrency
    ),
    has_discover_password: Boolean(row.has_discover_password),
    has_discover_enable_password: Boolean(row.has_discover_enable_password),
    has_discover_community: Boolean(row.has_discover_community),
    discover_region: row.discover_region || '',
    discover_device_type: row.discover_device_type || '',
    discover_login_protocol: row.discover_login_protocol || 'ssh',
    discover_login_port:
      row.discover_login_port ||
      discoverLoginDefaultPort(row.discover_login_protocol || 'ssh'),
    discover_login_username: row.discover_login_username || '',
    discover_login_password: '',
    discover_login_enable_password: '',
    has_discover_login_password: Boolean(row.has_discover_login_password),
    has_discover_login_enable_password: Boolean(row.has_discover_login_enable_password)
  })
  dialogMode.value = 'edit'
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

// 切换自动发现协议时同步默认端口（SSH 22 / Telnet 23 / SNMP 161 / SNMP + CLI 的 SNMP 端口 161）
function handleDiscoverProtocolChange(value: string) {
  form.discover_port = discoverDefaultPort(value)
}

// 切换任务类型时套用对应保留天数默认值（历史任务记录清理 90 天 / 传输文件清理 3 天）
function handleKindChange(value: string) {
  if (value === 'history_cleanup') {
    form.retention_days = DEFAULT_HISTORY_RETENTION_DAYS
  } else if (value === 'transfer_cleanup') {
    form.retention_days = DEFAULT_TRANSFER_RETENTION_DAYS
  }
}

async function submitForm() {
  if (!formRef.value || saving.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }
  if (
    !['transfer_cleanup', 'history_cleanup', 'discover', 'ldap_sync'].includes(form.kind) &&
    !form.device_ids.length
  ) {
    ElMessage.warning('请至少选择一台目标设备')
    return
  }
  if (form.kind === 'inspect' && !form.collector_ids.length) {
    ElMessage.warning('自动巡检必须至少选择一个采集模板')
    return
  }
  if (form.kind === 'discover') {
    if (!form.discover_targets.trim()) {
      ElMessage.warning('请输入扫描目标（IP / 网段 / 范围）')
      return
    }
    // 扫描成功后设备直接加入设备管理，所有协议都必须选择区域 / 类型
    if (!form.discover_region) {
      ElMessage.warning('请选择设备区域')
      return
    }
    if (!form.discover_device_type) {
      ElMessage.warning('请选择设备类型')
      return
    }
    if (form.discover_protocol === 'snmp' || form.discover_protocol === 'snmp+cli') {
      if (!form.discover_community && !(form.id && form.has_discover_community)) {
        ElMessage.warning('请输入 SNMP 团体名')
        return
      }
    }
    if (form.discover_protocol === 'snmp+cli') {
      // SNMP + CLI 混合：SNMP 阶段使用团体名，SSH / Telnet 阶段共用登录账号、密码与可选特权密码
      if (!form.discover_username.trim()) {
        ElMessage.warning('请输入自动发现登录账号')
        return
      }
      if (!form.discover_password && !(form.id && form.has_discover_password)) {
        ElMessage.warning('请输入自动发现登录密码')
        return
      }
      // SSH / Telnet 端口既用于对应回退阶段扫描，也是命中后写入设备管理的登录端口；SNMP 命中统一按 ssh + SSH 端口加入
      const sshPort = Number(form.discover_ssh_port)
      if (!Number.isInteger(sshPort) || sshPort < 1 || sshPort > 65535) {
        ElMessage.warning('SSH 端口需为 1-65535 的整数')
        return
      }
      const telnetPort = Number(form.discover_telnet_port)
      if (!Number.isInteger(telnetPort) || telnetPort < 1 || telnetPort > 65535) {
        ElMessage.warning('Telnet 端口需为 1-65535 的整数')
        return
      }
    }
    if (form.discover_protocol === 'snmp') {
      // SNMP 扫描不携带登录凭据，设备管理登录配置需单独填写（特权密码选填）
      const loginPort = Number(form.discover_login_port)
      if (!Number.isInteger(loginPort) || loginPort < 1 || loginPort > 65535) {
        ElMessage.warning('设备管理登录端口需为 1-65535 的整数')
        return
      }
      if (!form.discover_login_username.trim()) {
        ElMessage.warning('请输入设备管理登录账号')
        return
      }
      if (
        !form.discover_login_password &&
        !(form.id && form.has_discover_login_password)
      ) {
        ElMessage.warning('请输入设备管理登录密码')
        return
      }
    } else if (form.discover_protocol === 'ssh' || form.discover_protocol === 'telnet') {
      if (!form.discover_username.trim()) {
        ElMessage.warning('请输入自动发现登录账号')
        return
      }
      if (!form.discover_password && !(form.id && form.has_discover_password)) {
        ElMessage.warning('请输入自动发现登录密码')
        return
      }
    }
  }

  // 提交前统一收敛并发数（不使用并发的类型由 resolvePayloadConcurrency 提交默认值）
  normalizeConcurrency()

  const payload = {
    name: form.name.trim(),
    kind: form.kind,
    collector_ids: form.kind === 'inspect' ? form.collector_ids : [],
    device_ids: ['transfer_cleanup', 'history_cleanup', 'discover', 'ldap_sync'].includes(form.kind)
      ? []
      : form.device_ids,
    cron: form.cron.trim(),
    enabled: form.enabled,
    retention_days: form.retention_days,
    discover_targets: form.kind === 'discover' ? form.discover_targets.trim() : '',
    discover_protocol: form.kind === 'discover' ? form.discover_protocol : 'ssh',
    discover_port: form.kind === 'discover' ? Number(form.discover_port) : 22,
    // snmp+cli 回退到 SSH / Telnet 时使用的端口；其他协议不生效，保持默认值
    discover_ssh_port:
      form.kind === 'discover' && form.discover_protocol === 'snmp+cli'
        ? Number(form.discover_ssh_port)
        : 22,
    discover_telnet_port:
      form.kind === 'discover' && form.discover_protocol === 'snmp+cli'
        ? Number(form.discover_telnet_port)
        : 23,
    // snmp+cli 同时使用 CLI 登录凭据（SSH / Telnet 阶段共用），仅纯 SNMP 不带登录凭据
    discover_username:
      form.kind === 'discover' && form.discover_protocol !== 'snmp'
        ? form.discover_username.trim()
        : '',
    discover_password:
      form.kind === 'discover' && form.discover_protocol !== 'snmp'
        ? form.discover_password
        : '',
    discover_enable_password:
      form.kind === 'discover' && form.discover_protocol !== 'snmp'
        ? form.discover_enable_password
        : '',
    discover_community:
      form.kind === 'discover' &&
      (form.discover_protocol === 'snmp' || form.discover_protocol === 'snmp+cli')
        ? form.discover_community
        : '',
    max_concurrency: resolvePayloadConcurrency(form.kind, form.max_concurrency),
    // 自动发现设备自动加入设备管理的区域 / 类型与登录配置
    discover_region: form.kind === 'discover' ? form.discover_region : '',
    discover_device_type: form.kind === 'discover' ? form.discover_device_type : '',
    // 仅纯 SNMP 单独填写设备管理登录配置；SNMP + CLI 不再提交自定义登录协议 / 端口，统一按实际命中通道与 SSH / Telnet 端口加入
    discover_login_protocol:
      form.kind === 'discover' && form.discover_protocol === 'snmp'
        ? form.discover_login_protocol
        : 'ssh',
    discover_login_port:
      form.kind === 'discover' && form.discover_protocol === 'snmp'
        ? Number(form.discover_login_port)
        : 22,
    discover_login_username:
      form.kind === 'discover' && form.discover_protocol === 'snmp'
        ? form.discover_login_username.trim()
        : '',
    discover_login_password:
      form.kind === 'discover' && form.discover_protocol === 'snmp'
        ? form.discover_login_password
        : '',
    discover_login_enable_password:
      form.kind === 'discover' && form.discover_protocol === 'snmp'
        ? form.discover_login_enable_password
        : ''
  }

  saving.value = true
  try {
    if (form.id) {
      await updateScheduledTask(form.id, payload)
      ElMessage.success('定时任务已更新')
    } else {
      await createScheduledTask(payload)
      ElMessage.success('定时任务已创建')
    }
    dialogVisible.value = false
    loadAll()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function toggleEnabled(row: ScheduledTask) {
  try {
    await updateScheduledTask(row.id, {
      name: row.name,
      kind: row.kind === 'collector' ? 'inspect' : row.kind,
      collector_ids: row.collector_ids || [],
      device_ids: row.device_ids || [],
      cron: row.cron,
      enabled: row.enabled,
      retention_days:
        row.retention_days ??
        (row.kind === 'history_cleanup'
          ? DEFAULT_HISTORY_RETENTION_DAYS
          : DEFAULT_TRANSFER_RETENTION_DAYS),
      discover_targets: row.discover_targets || '',
      discover_protocol: row.discover_protocol || 'ssh',
      discover_port:
        row.discover_port || discoverDefaultPort(row.discover_protocol || 'ssh'),
      discover_ssh_port: row.discover_ssh_port || 22,
      discover_telnet_port: row.discover_telnet_port || 23,
      discover_username: row.discover_username || '',
      max_concurrency: resolvePayloadConcurrency(
        row.kind === 'collector' ? 'inspect' : row.kind,
        row.max_concurrency ?? row.discover_concurrency
      ),
      // 启用状态切换不修改已保存的自动发现密码 / 团体名
      discover_password: '',
      discover_enable_password: '',
      discover_community: '',
      discover_region: row.discover_region || '',
      discover_device_type: row.discover_device_type || '',
      // 纯 SNMP 使用的单独登录配置；SNMP + CLI 不再读取，切换启用状态时保持原样不改写
      discover_login_protocol: row.discover_login_protocol || 'ssh',
      discover_login_port:
        row.discover_login_port ||
        discoverLoginDefaultPort(row.discover_login_protocol || 'ssh'),
      discover_login_username: row.discover_login_username || '',
      // 启用状态切换不修改已保存的设备管理登录密码
      discover_login_password: '',
      discover_login_enable_password: ''
    })
    ElMessage.success(row.enabled ? '已启用' : '已停用')
  } catch (error) {
    row.enabled = !row.enabled
    ElMessage.error(getErrorMessage(error))
  }
}

async function runNow(row: ScheduledTask) {
  try {
    await ElMessageBox.confirm(
      `确定立即执行定时任务「${row.name}」吗？`,
      '立即执行',
      { type: 'warning', confirmButtonText: '执行', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  runningId.value = row.id
  try {
    const result = await runScheduledTask(row.id)
    if (result.run.status === 'failed' && result.run.message?.includes('任务派发失败')) {
      ElMessage.error(result.run.message)
    } else {
      ElMessage.success('已提交后台执行，可在运行记录查看进度和结果')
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

async function loadRuns(row: ScheduledTask, showLoading = true) {
  if (showLoading) runsLoading.value = true
  try {
    const result = await getScheduledTaskRuns(row.id, {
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

async function openRuns(row: ScheduledTask) {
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
  savePageSize('scheduled-tasks.runs', value)
  runsPage.value = 1
  if (runsTarget.value) loadRuns(runsTarget.value)
}

async function handleDelete(row: ScheduledTask) {
  try {
    await ElMessageBox.confirm(
      `确定删除定时任务「${row.name}」吗？删除后不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteScheduledTask(row.id)
    ElMessage.success('删除成功')
    loadAll()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// 定时任务配置 / 执行记录变化时由 SSE 推送静默刷新列表与已打开的执行记录抽屉
useRealtime(
  'scheduled_tasks',
  async () => {
    await loadAll(false)
    if (runsVisible.value && runsTarget.value) {
      await loadRuns(runsTarget.value, false)
    }
  },
  { debounceMs: 500 }
)

onMounted(() => {
  loadAll()
  loadDeviceOptions()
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
          @change="search"
          @clear="search"
        >
          <el-option label="自动备份" value="backup" />
          <el-option label="自动巡检" value="inspect" />
          <el-option label="自动保存" value="save" />
          <el-option label="传输文件清理" value="transfer_cleanup" />
          <el-option label="历史任务记录清理" value="history_cleanup" />
          <el-option label="设备自动发现" value="discover" />
          <el-option label="AD 域同步" value="ldap_sync" />
        </el-select>
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadAll">刷新</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreate">新建定时任务</el-button>
      </div>
    </div>

    <el-card shadow="never">
      <div class="table-wrap">
        <el-table
          v-loading="loading"
          :data="filteredScheduledTasks"
          height="100%"
          border
          stripe
          empty-text="暂无定时任务"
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

      <div class="pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="PAGE_SIZE_OPTIONS"
          :total="total"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="handlePage"
          @size-change="handlePageSize"
        />
      </div>
    </el-card>

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新建定时任务' : '编辑定时任务'"
      width="960px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="130px"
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
              <el-select v-model="form.kind" style="width: 100%" @change="handleKindChange">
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
        <!-- 目标设备与并发数同一行：左列目标设备（与任务名称列对齐），右列并发数（与任务类型列对齐）；
             仅自动备份 / 自动巡检 / 自动保存使用（设备自动发现的并发数位于协议端口行，其余类型无并发） -->
        <el-row v-if="['backup', 'inspect', 'save'].includes(form.kind)" :gutter="12">
          <el-col :span="12">
            <el-form-item label="目标设备">
              <DevicePicker v-model="form.device_ids" placeholder="请选择目标设备" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="并发数">
              <el-input-number
                v-model="form.max_concurrency"
                :min="1"
                :max="MAX_CONCURRENCY"
                :step="1"
                step-strictly
                controls-position="right"
                style="width: 100%"
                @change="normalizeConcurrency"
              />
              <div class="form-tip">
                同一时间并发执行的设备数上限（1~{{ MAX_CONCURRENCY }}，默认
                {{ DEFAULT_MAX_CONCURRENCY }}）
              </div>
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
        <el-form-item v-if="form.kind === 'history_cleanup'" label="清理说明">
          <div class="form-tip form-tip--indent" style="padding-left: 0">
            清理超过保留天数的已结束历史任务记录：定时任务运行记录、批量下发任务及目标、信息采集任务及运行记录、配置检查运行及结果、文件传输作业及目标、外部通知发送记录、报表记录，并同步删除对应任务日志与传输中转文件；执行中 / 排队中记录与 RADIUS 审计日志不会被清理。
          </div>
        </el-form-item>
        <el-form-item
          v-if="form.kind === 'transfer_cleanup' || form.kind === 'history_cleanup'"
          label="保留天数"
        >
          <el-input-number
            v-model="form.retention_days"
            :min="1"
            :max="
              form.kind === 'history_cleanup'
                ? MAX_HISTORY_RETENTION_DAYS
                : MAX_TRANSFER_RETENTION_DAYS
            "
            controls-position="right"
            style="width: 140px"
          />
          <span style="margin-left: 10px; font-size: 12px; color: var(--el-text-color-secondary)">
            {{
              form.kind === 'history_cleanup'
                ? '任务结束时间超过该天数后，自动清理历史记录及关联日志 / 中转文件'
                : '任务完成超过该天数后，自动清理服务端上传 / 下载中转文件'
            }}
          </span>
        </el-form-item>
        <template v-else-if="form.kind === 'discover'">
          <el-form-item label="扫描目标">
            <el-input
              v-model="form.discover_targets"
              type="textarea"
              :rows="4"
              placeholder="支持单个 IP、CIDR 网段、IP 范围或主机名，多个目标用换行 / 逗号分隔，例如：10.0.0.1-10 或 192.168.1.0/24"
            />
            <div class="form-tip">
              自动发现支持 SSH / Telnet 登录或 SNMP v2c 读取设备信息；SNMP + CLI 混合模式优先使用 SNMP，失败后回退 SSH，SSH 失败后再回退 Telnet。识别厂商并读取设备名称、设备型号；扫描成功后直接自动加入设备管理（跳过设备管理中已存在的 IP，设备名称重名时自动追加「-重名」后缀），无法识别厂商的设备记为加入失败。
            </div>
          </el-form-item>
          <el-row :gutter="12">
            <el-col :span="12">
              <el-form-item label="设备区域" required>
                <el-select
                  v-model="form.discover_region"
                  placeholder="请选择设备区域"
                  style="width: 100%"
                >
                  <el-option
                    v-for="item in deviceOptions.regions"
                    :key="item"
                    :label="item"
                    :value="item"
                  />
                </el-select>
              </el-form-item>
            </el-col>
            <el-col :span="12">
              <el-form-item label="设备类型" required>
                <el-select
                  v-model="form.discover_device_type"
                  placeholder="请选择设备类型"
                  style="width: 100%"
                >
                  <el-option
                    v-for="item in deviceOptions.device_types"
                    :key="item"
                    :label="item"
                    :value="item"
                  />
                </el-select>
              </el-form-item>
            </el-col>
          </el-row>
          <el-row :gutter="12">
            <el-col :span="8">
              <el-form-item label="协议">
                <el-select
                  v-model="form.discover_protocol"
                  style="width: 100%"
                  @change="handleDiscoverProtocolChange"
                >
                  <el-option label="SSH" value="ssh" />
                  <el-option label="Telnet" value="telnet" />
                  <el-option label="SNMP" value="snmp" />
                  <!-- SNMP + CLI 混合：优先 SNMP，失败后 SSH，SSH 失败后 Telnet -->
                  <el-option label="SNMP + CLI" value="snmp+cli" />
                </el-select>
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <!-- snmp+cli 下该端口为 SNMP 阶段使用，默认为 161 -->
              <el-form-item :label="form.discover_protocol === 'snmp+cli' ? 'SNMP 端口' : '端口'">
                <el-input-number
                  v-model="form.discover_port"
                  :min="1"
                  :max="65535"
                  controls-position="right"
                  style="width: 100%"
                />
              </el-form-item>
            </el-col>
            <!-- 并发数放在端口后面（SSH / Telnet 与 SNMP 一致） -->
            <el-col :span="8">
              <el-form-item label="并发数">
                <el-input-number
                  v-model="form.max_concurrency"
                  :min="1"
                  :max="MAX_CONCURRENCY"
                  :step="1"
                  step-strictly
                  controls-position="right"
                  style="width: 100%"
                  @change="normalizeConcurrency"
                />
              </el-form-item>
            </el-col>
          </el-row>
          <el-row v-if="form.discover_protocol === 'snmp'" :gutter="12">
            <el-col :span="8">
              <el-form-item label="团体名">
                <MaskedPasswordInput
                  v-model="form.discover_community"
                  autocomplete="new-password"
                  :placeholder="
                    form.id && form.has_discover_community
                      ? '********'
                      : 'SNMP 团体名（Community）'
                  "
                />
              </el-form-item>
            </el-col>
            <!-- SNMP：登录协议 / 端口紧跟团体名之后 -->
            <el-col :span="8">
              <el-form-item label="登录协议" required>
                <el-select
                  v-model="form.discover_login_protocol"
                  style="width: 100%"
                  @change="handleDiscoverLoginProtocolChange"
                >
                  <el-option label="SSH" value="ssh" />
                  <el-option label="Telnet" value="telnet" />
                </el-select>
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <el-form-item label="登录端口" required>
                <el-input-number
                  v-model="form.discover_login_port"
                  :min="1"
                  :max="65535"
                  controls-position="right"
                  style="width: 100%"
                />
              </el-form-item>
            </el-col>
          </el-row>
          <!-- SNMP + CLI 混合：团体名（SNMP 阶段）与 SSH / Telnet 回退端口 -->
          <el-row v-else-if="form.discover_protocol === 'snmp+cli'" :gutter="12">
            <el-col :span="8">
              <el-form-item label="团体名" required>
                <MaskedPasswordInput
                  v-model="form.discover_community"
                  autocomplete="new-password"
                  :placeholder="
                    form.id && form.has_discover_community
                      ? '********'
                      : 'SNMP 团体名（Community）'
                  "
                />
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <el-form-item label="SSH 端口" required>
                <el-input-number
                  v-model="form.discover_ssh_port"
                  :min="1"
                  :max="65535"
                  controls-position="right"
                  style="width: 100%"
                />
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <el-form-item label="Telnet 端口" required>
                <el-input-number
                  v-model="form.discover_telnet_port"
                  :min="1"
                  :max="65535"
                  controls-position="right"
                  style="width: 100%"
                />
              </el-form-item>
            </el-col>
          </el-row>
          <!-- SSH / Telnet：账号 / 密码 / 特权密码横向一行。
               不能写成 v-else（会绑定到上一行 SNMP + CLI 的 v-else-if 上导致混合模式不渲染）；
               独立 v-if：SSH / Telnet 与 SNMP + CLI 都显示，仅纯 SNMP 不显示（纯 SNMP 用下方 discover_login_* 专属字段）。 -->
          <el-row v-if="form.discover_protocol !== 'snmp'" :gutter="12">
            <el-col :span="8">
              <el-form-item label="登录账号" :required="form.discover_protocol === 'snmp+cli'">
                <el-input v-model="form.discover_username" placeholder="设备登录账号" autocomplete="off" />
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <el-form-item label="登录密码" :required="form.discover_protocol === 'snmp+cli'">
                <MaskedPasswordInput
                  v-model="form.discover_password"
                  autocomplete="new-password"
                  :placeholder="form.id && form.has_discover_password ? '********' : '设备登录密码'"
                />
              </el-form-item>
            </el-col>
            <el-col :span="8">
              <el-form-item label="特权密码">
                <MaskedPasswordInput
                  v-model="form.discover_enable_password"
                  autocomplete="new-password"
                  :placeholder="
                    form.id && form.has_discover_enable_password
                      ? '********'
                      : '可选，enable 密码'
                  "
                />
              </el-form-item>
            </el-col>
          </el-row>
          <!-- SNMP + CLI 混合不单独选择设备管理登录协议 / 端口（避免与 SSH/Telnet 回退端口重复）：
               按 SNMP → SSH → Telnet 逐级尝试，SNMP 命中用 ssh + 上方 SSH 端口加入设备管理，SSH/Telnet 命中按各自回退端口加入，凭据三级共用。 -->
          <div v-if="form.discover_protocol === 'snmp+cli'" class="form-tip form-tip--indent">
            按 SNMP → SSH → Telnet 逐级尝试，成功即停；账号 / 密码 / 特权密码三级共用，SNMP 命中按 SSH 端口加入设备管理。
          </div>
          <template v-if="form.discover_protocol === 'snmp'">
            <el-row :gutter="12">
              <el-col :span="8">
                <el-form-item label="登录账号" required>
                  <el-input
                    v-model="form.discover_login_username"
                    placeholder="扫描到的设备加入设备管理后使用的登录账号"
                    autocomplete="off"
                  />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="登录密码" required>
                  <MaskedPasswordInput
                    v-model="form.discover_login_password"
                    autocomplete="new-password"
                    :placeholder="
                      form.id && form.has_discover_login_password
                        ? '********'
                        : '扫描到的设备加入设备管理后使用的登录密码'
                    "
                  />
                </el-form-item>
              </el-col>
              <el-col :span="8">
                <el-form-item label="特权密码">
                  <MaskedPasswordInput
                    v-model="form.discover_login_enable_password"
                    autocomplete="new-password"
                    :placeholder="
                      form.id && form.has_discover_login_enable_password
                        ? '********'
                        : '可选，enable 密码'
                    "
                  />
                </el-form-item>
              </el-col>
            </el-row>
          </template>
          <div v-else-if="form.discover_protocol !== 'snmp+cli'" class="form-tip form-tip--indent">
            扫描成功后自动加入设备管理，登录协议、端口、账号、密码与特权密码沿用上方扫描配置。
          </div>
        </template>
        <template v-else-if="form.kind === 'ldap_sync'">
          <el-form-item label="同步说明">
            <div class="form-tip form-tip--indent" style="padding-left: 0">
              按「用户管理 → 同步用户 → AD 域配置」中保存的服务器、同步范围与角色策略同步域用户；无需选择目标设备。
            </div>
          </el-form-item>
        </template>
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
          :page-sizes="PAGE_SIZE_OPTIONS"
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

.form-tip {
  /* 约束在表单内容区内自然换行，避免固定左边距叠加 width: 100% 后冲出弹窗 */
  box-sizing: border-box;
  width: auto;
  max-width: 100%;
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.5;
  white-space: normal;
  overflow-wrap: anywhere;
  word-break: break-word;
  color: var(--el-text-color-secondary);
}

.form-tip--indent {
  /* 独立于 el-form-item 的提示：用内边距与字段左边缘对齐（而非 margin-left），文字仍可在整个内容区内换行 */
  padding: 0 0 6px 130px;
}
</style>
