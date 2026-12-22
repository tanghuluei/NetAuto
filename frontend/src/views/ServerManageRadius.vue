<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch, type Component } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import {
  ArrowRight,
  CircleCheckFilled,
  Connection,
  DataAnalysis,
  Document,
  Guide,
  Key,
  Link,
  Lock,
  Monitor,
  Odometer,
  Operation,
  Plus,
  Promotion,
  Refresh,
  Search,
  Setting,
  Tickets,
  Timer,
  UserFilled,
  WarningFilled
} from '@element-plus/icons-vue'
import {
  createRadiusExternalServer,
  createRadiusNasClient,
  createRadiusPolicy,
  deleteRadiusExternalServer,
  deleteRadiusNasClient,
  deleteRadiusPolicy,
  getErrorMessage,
  getRadiusAuditLogs,
  getRadiusBuiltinConfig,
  getRadiusExternalServers,
  getRadiusFailoverConfig,
  getRadiusNasClients,
  getRadiusPolicies,
  getRadiusRuntimeStatus,
  getRadiusSessions,
  probeRadiusExternalServer,
  testRadiusAuth,
  updateRadiusExternalServer,
  updateRadiusFailoverConfig,
  updateRadiusNasClient,
  updateRadiusPolicy,
  updateRadiusBuiltinConfig
} from '../api'
import {
  formatJson,
  formatTime,
  type RadiusAuditLog,
  type RadiusBuiltinConfig,
  type RadiusExternalServer,
  type RadiusFailoverConfig,
  type RadiusNasClient,
  type RadiusPolicy,
  type RadiusPrimarySource,
  type RadiusSession,
  type RadiusVendor
} from '../types'
import { LOG_PAGE_SIZE_OPTIONS, PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'
type TabName = 'overview' | 'server' | 'external' | 'nas' | 'policies' | 'test' | 'sessions' | 'audit'

interface NavItem {
  name: TabName
  label: string
  desc: string
  icon: Component
}

// 重构后的侧边导航：按「运行 / 接入与路由 / 验证与追踪」分组，替代旧版横向标签页
const navGroups: Array<{ label: string; items: NavItem[] }> = [
  {
    label: '运行',
    items: [
      { name: 'overview', label: '运行总览', desc: '状态 / 路由 / 指标', icon: Odometer },
      { name: 'server', label: '内置服务', desc: '监听与认证配置', icon: Monitor }
    ]
  },
  {
    label: '接入与路由',
    items: [
      { name: 'external', label: '外部 RADIUS', desc: '主备策略与代理', icon: Connection },
      { name: 'nas', label: 'NAS 客户端', desc: '密钥与网段匹配', icon: Link },
      { name: 'policies', label: '授权策略', desc: 'VLAN / 权限下发', icon: Setting }
    ]
  },
  {
    label: '验证与追踪',
    items: [
      { name: 'test', label: '认证测试', desc: '模拟 / 真实 UDP', icon: Promotion },
      { name: 'sessions', label: '计费会话', desc: '在线会话与流量', icon: Tickets },
      { name: 'audit', label: '审计日志', desc: '认证与计费轨迹', icon: Document }
    ]
  }
]

const activeTab = ref<TabName>('overview')

function goTab(tab: TabName) {
  activeTab.value = tab
}

// ---------- 内置 RADIUS 配置（平台自身作为服务端） ----------
const builtinConfig = ref<RadiusBuiltinConfig | null>(null)
const configLoading = ref(false)
const configSaving = ref(false)
const configFormRef = ref<FormInstance>()
const configForm = reactive({
  enabled: true,
  bind_host: '0.0.0.0',
  auth_port: 1812,
  acct_port: 1813,
  default_secret: '',
  default_vendor: 'generic' as RadiusVendor,
  allow_local: true,
  allow_ldap: false,
  auth_order: 'local_first' as 'local_first' | 'ldap_first'
})

const vendorOptions: Array<{ value: RadiusVendor; label: string }> = [
  { value: 'generic', label: '通用 / 其他' },
  { value: 'cisco', label: 'Cisco' },
  { value: 'huawei', label: '华为 Huawei' },
  { value: 'h3c', label: '华三 H3C' },
  { value: 'ruijie', label: '锐捷 Ruijie' }
]

function vendorLabel(value: string) {
  return vendorOptions.find((item) => item.value === value)?.label || value || '-'
}

async function loadBuiltinConfig() {
  configLoading.value = true
  try {
    const data = await getRadiusBuiltinConfig()
    builtinConfig.value = data
    Object.assign(configForm, {
      enabled: data.enabled,
      bind_host: data.bind_host || '0.0.0.0',
      auth_port: data.auth_port,
      acct_port: data.acct_port,
      default_secret: '',
      default_vendor: data.default_vendor || 'generic',
      allow_local: data.allow_local,
      allow_ldap: data.allow_ldap,
      auth_order: data.auth_order || 'local_first'
    })
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    configLoading.value = false
  }
}

async function submitBuiltinConfig() {
  if (configSaving.value) return
  if (!configForm.allow_local && !configForm.allow_ldap) {
    ElMessage.warning('至少启用一种认证源（本地用户或 AD 域）')
    return
  }
  if (!builtinConfig.value?.has_default_secret && !configForm.default_secret.trim()) {
    ElMessage.warning('首次配置必须填写全局默认共享密钥')
    return
  }
  if (configForm.auth_port === configForm.acct_port) {
    ElMessage.warning('认证端口与计费端口不能相同')
    return
  }
  configSaving.value = true
  const payload: Record<string, any> = {
    enabled: configForm.enabled,
    bind_host: configForm.bind_host.trim() || '0.0.0.0',
    auth_port: configForm.auth_port,
    acct_port: configForm.acct_port,
    default_vendor: configForm.default_vendor,
    allow_local: configForm.allow_local,
    allow_ldap: configForm.allow_ldap,
    auth_order: configForm.auth_order
  }
  if (configForm.default_secret.trim()) payload.default_secret = configForm.default_secret
  try {
    const data = await updateRadiusBuiltinConfig(payload)
    builtinConfig.value = data
    configForm.default_secret = ''
    ElMessage.success('内置 RADIUS 配置已保存；监听地址 / 端口变更将自动热重载生效（容器端口映射需同步调整）')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    configSaving.value = false
  }
}

// ---------- 主备路由与外部 RADIUS ----------
const failoverConfig = ref<RadiusFailoverConfig | null>(null)
const failoverLoading = ref(false)
const failoverSaving = ref(false)
const failoverForm = reactive({
  primary_source: 'builtin' as RadiusPrimarySource,
  probe_interval_seconds: 30,
  probe_timeout_seconds: 2,
  proxy_timeout_seconds: 3,
  proxy_total_timeout_seconds: 6,
  proxy_source_ip: ''
})

const externalServers = ref<RadiusExternalServer[]>([])
const externalLoading = ref(false)
const externalDialogVisible = ref(false)
const externalSaving = ref(false)
const externalFormRef = ref<FormInstance>()
const externalHasSecret = ref(false)
const externalForm = reactive({
  id: null as number | null,
  name: '',
  host: '',
  auth_port: 1812,
  acct_port: 1813,
  shared_secret: '',
  priority: 100,
  enabled: true,
  description: ''
})
const externalRules: FormRules = {
  name: [{ required: true, message: '请输入外部 RADIUS 服务器名称', trigger: 'blur' }],
  host: [{ required: true, message: '请输入服务器 IP 或域名', trigger: 'blur' }]
}

async function loadFailoverConfig() {
  failoverLoading.value = true
  try {
    const data = await getRadiusFailoverConfig()
    failoverConfig.value = data
    Object.assign(failoverForm, {
      primary_source: data.primary_source || 'builtin',
      probe_interval_seconds: data.probe_interval_seconds || 30,
      probe_timeout_seconds: data.probe_timeout_seconds || 2,
      proxy_timeout_seconds: data.proxy_timeout_seconds || 3,
      proxy_total_timeout_seconds: data.proxy_total_timeout_seconds || 6,
      proxy_source_ip: data.proxy_source_ip || ''
    })
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    failoverLoading.value = false
  }
}

async function submitFailoverConfig() {
  if (failoverSaving.value) return
  if (failoverForm.proxy_total_timeout_seconds < failoverForm.proxy_timeout_seconds) {
    ElMessage.warning('转发总超时必须大于等于单次转发超时')
    return
  }
  failoverSaving.value = true
  try {
    const data = await updateRadiusFailoverConfig({
      ...failoverForm,
      proxy_source_ip: failoverForm.proxy_source_ip.trim()
    })
    failoverConfig.value = data
    ElMessage.success('主备与回退配置已保存，RADIUS 服务将按配置自动选择主用并回退备用侧')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    failoverSaving.value = false
  }
}

async function loadExternalServers() {
  externalLoading.value = true
  try {
    const result = await getRadiusExternalServers()
    externalServers.value = result.items || []
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    externalLoading.value = false
  }
}

function loadExternalTab() {
  loadFailoverConfig()
  loadExternalServers()
}

function openCreateExternal() {
  externalHasSecret.value = false
  Object.assign(externalForm, {
    id: null,
    name: '',
    host: '',
    auth_port: 1812,
    acct_port: 1813,
    shared_secret: '',
    priority: 100,
    enabled: true,
    description: ''
  })
  externalDialogVisible.value = true
}

function openEditExternal(row: RadiusExternalServer) {
  externalHasSecret.value = !!row.has_shared_secret
  Object.assign(externalForm, {
    id: row.id,
    name: row.name,
    host: row.host,
    auth_port: row.auth_port,
    acct_port: row.acct_port,
    shared_secret: '',
    priority: row.priority,
    enabled: row.enabled,
    description: row.description || ''
  })
  externalDialogVisible.value = true
}

async function submitExternal() {
  if (!externalFormRef.value || externalSaving.value) return
  try {
    await externalFormRef.value.validate()
  } catch {
    return
  }
  if (!externalForm.id && !externalForm.shared_secret.trim()) {
    ElMessage.warning('新增外部 RADIUS 服务器时必须填写共享密钥')
    return
  }
  if (externalForm.auth_port === externalForm.acct_port) {
    ElMessage.warning('认证端口与计费端口不能相同')
    return
  }
  externalSaving.value = true
  const payload: Record<string, any> = {
    name: externalForm.name.trim(),
    host: externalForm.host.trim(),
    auth_port: externalForm.auth_port,
    acct_port: externalForm.acct_port,
    priority: externalForm.priority,
    enabled: externalForm.enabled,
    description: externalForm.description.trim()
  }
  if (externalForm.shared_secret.trim()) payload.shared_secret = externalForm.shared_secret
  try {
    if (externalForm.id) {
      await updateRadiusExternalServer(externalForm.id, payload)
      ElMessage.success('外部 RADIUS 服务器已更新')
    } else {
      await createRadiusExternalServer(payload)
      ElMessage.success('外部 RADIUS 服务器已创建')
    }
    externalDialogVisible.value = false
    await loadExternalServers()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    externalSaving.value = false
  }
}

async function handleDeleteExternal(row: RadiusExternalServer) {
  try {
    await ElMessageBox.confirm(`确认删除外部 RADIUS 服务器「${row.name}」？`, '删除确认', { type: 'warning' })
  } catch {
    return
  }
  try {
    await deleteRadiusExternalServer(row.id)
    ElMessage.success('外部 RADIUS 服务器已删除')
    await loadExternalServers()
    await loadFailoverConfig()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

const probingId = ref<number | null>(null)

async function handleProbeExternal(row: RadiusExternalServer) {
  probingId.value = row.id
  try {
    const res = await probeRadiusExternalServer(row.id)
    ElMessage.success(res.message || '已提交后台心跳探测')
    // 主动探测在后台线程 / Celery 执行，稍后刷新列表与在线统计
    window.setTimeout(() => {
      loadExternalServers()
      loadFailoverConfig()
    }, 1200)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    probingId.value = null
  }
}

function externalStatusLabel(row: RadiusExternalServer) {
  if (!row.enabled) return '已停用'
  return row.online ? '在线' : '离线'
}

function probeMethodLabel(value: string | undefined) {
  if (value === 'status-server') return 'Status-Server'
  if (value === 'access-request') return '合成 Access-Request'
  return '-'
}

// ---------- NAS 客户端 ----------
const nasClients = ref<RadiusNasClient[]>([])
const nasLoading = ref(false)
const nasDialogVisible = ref(false)
const nasSaving = ref(false)
const nasFormRef = ref<FormInstance>()
const nasHasSecret = ref(false)
const nasForm = reactive({
  id: null as number | null,
  name: '',
  ip_cidr: '',
  vendor: 'generic' as RadiusVendor,
  shared_secret: '',
  enabled: true,
  description: ''
})
const nasRules: FormRules = {
  name: [{ required: true, message: '请输入 NAS 客户端名称', trigger: 'blur' }],
  ip_cidr: [{ required: true, message: '请输入单台 IP 或 CIDR 网段', trigger: 'blur' }]
}

async function loadNasClients() {
  nasLoading.value = true
  try {
    const result = await getRadiusNasClients()
    nasClients.value = result.items || []
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    nasLoading.value = false
  }
}

function openCreateNas() {
  nasHasSecret.value = false
  Object.assign(nasForm, {
    id: null,
    name: '',
    ip_cidr: '',
    vendor: 'generic',
    shared_secret: '',
    enabled: true,
    description: ''
  })
  nasDialogVisible.value = true
}

function openEditNas(row: RadiusNasClient) {
  nasHasSecret.value = !!row.has_shared_secret
  Object.assign(nasForm, {
    id: row.id,
    name: row.name,
    ip_cidr: row.ip_cidr,
    vendor: row.vendor || 'generic',
    shared_secret: '',
    enabled: row.enabled,
    description: row.description || ''
  })
  nasDialogVisible.value = true
}

async function submitNas() {
  if (!nasFormRef.value || nasSaving.value) return
  try {
    await nasFormRef.value.validate()
  } catch {
    return
  }
  if (!nasForm.id && !nasForm.shared_secret.trim()) {
    ElMessage.warning('新增 NAS 客户端时必须填写共享密钥')
    return
  }
  nasSaving.value = true
  const payload: Record<string, any> = {
    name: nasForm.name.trim(),
    ip_cidr: nasForm.ip_cidr.trim(),
    vendor: nasForm.vendor,
    enabled: nasForm.enabled,
    description: nasForm.description.trim()
  }
  if (nasForm.shared_secret.trim()) payload.shared_secret = nasForm.shared_secret
  try {
    if (nasForm.id) {
      await updateRadiusNasClient(nasForm.id, payload)
      ElMessage.success('NAS 客户端已更新')
    } else {
      await createRadiusNasClient(payload)
      ElMessage.success('NAS 客户端已创建')
    }
    nasDialogVisible.value = false
    await loadNasClients()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    nasSaving.value = false
  }
}

async function handleDeleteNas(row: RadiusNasClient) {
  try {
    await ElMessageBox.confirm(
      `确定删除 NAS 客户端「${row.name}」吗？删除后该地址将回退全局默认密钥。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteRadiusNasClient(row.id)
    ElMessage.success('删除成功')
    await loadNasClients()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') ElMessage.error(getErrorMessage(error))
  }
}

// ---------- 授权策略 ----------
const policies = ref<RadiusPolicy[]>([])
const policiesLoading = ref(false)
const policyDialogVisible = ref(false)
const policySaving = ref(false)
const policyFormRef = ref<FormInstance>()
const policyForm = reactive({
  id: null as number | null,
  name: '',
  priority: 100,
  match_type: 'all' as 'all' | 'user' | 'group' | 'role',
  match_value: '',
  action: 'allow' as 'allow' | 'deny',
  privilege: 1,
  vlan_id: 0,
  filter_id: '',
  session_timeout: 0,
  idle_timeout: 0,
  custom_attrs_text: '[]',
  enabled: true,
  remark: ''
})
const policyRules: FormRules = {
  name: [{ required: true, message: '请输入策略名称', trigger: 'blur' }]
}

async function loadPolicies() {
  policiesLoading.value = true
  try {
    const result = await getRadiusPolicies()
    policies.value = result.items || []
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    policiesLoading.value = false
  }
}

function openCreatePolicy() {
  Object.assign(policyForm, {
    id: null,
    name: '',
    priority: 100,
    match_type: 'all',
    match_value: '',
    action: 'allow',
    privilege: 1,
    vlan_id: 0,
    filter_id: '',
    session_timeout: 0,
    idle_timeout: 0,
    custom_attrs_text: '[]',
    enabled: true,
    remark: ''
  })
  policyDialogVisible.value = true
}

function openEditPolicy(row: RadiusPolicy) {
  Object.assign(policyForm, {
    id: row.id,
    name: row.name,
    priority: row.priority,
    match_type: row.match_type,
    match_value: row.match_value || '',
    action: row.action,
    privilege: row.privilege ?? 1,
    vlan_id: row.vlan_id ?? 0,
    filter_id: row.filter_id || '',
    session_timeout: row.session_timeout ?? 0,
    idle_timeout: row.idle_timeout ?? 0,
    custom_attrs_text: JSON.stringify(row.custom_attrs || [], null, 2),
    enabled: row.enabled,
    remark: row.remark || ''
  })
  policyDialogVisible.value = true
}

async function submitPolicy() {
  if (!policyFormRef.value || policySaving.value) return
  try {
    await policyFormRef.value.validate()
  } catch {
    return
  }
  if (policyForm.match_type !== 'all' && !policyForm.match_value.trim()) {
    ElMessage.warning('按用户、AD 组或角色匹配时必须填写匹配内容')
    return
  }
  let customAttrs: any[] = []
  const rawAttrs = policyForm.custom_attrs_text.trim()
  if (rawAttrs) {
    try {
      const parsed = JSON.parse(rawAttrs)
      if (!Array.isArray(parsed)) {
        ElMessage.warning('自定义属性必须为 JSON 数组')
        return
      }
      customAttrs = parsed
    } catch {
      ElMessage.warning('自定义属性 JSON 格式不正确')
      return
    }
  }
  policySaving.value = true
  const payload: Record<string, any> = {
    name: policyForm.name.trim(),
    priority: policyForm.priority,
    match_type: policyForm.match_type,
    match_value: policyForm.match_type === 'all' ? '' : policyForm.match_value.trim(),
    action: policyForm.action,
    privilege: policyForm.privilege,
    vlan_id: policyForm.vlan_id,
    filter_id: policyForm.filter_id.trim(),
    session_timeout: policyForm.session_timeout,
    idle_timeout: policyForm.idle_timeout,
    custom_attrs: customAttrs,
    enabled: policyForm.enabled,
    remark: policyForm.remark.trim()
  }
  try {
    if (policyForm.id) {
      await updateRadiusPolicy(policyForm.id, payload)
      ElMessage.success('策略已更新')
    } else {
      await createRadiusPolicy(payload)
      ElMessage.success('策略已创建')
    }
    policyDialogVisible.value = false
    await loadPolicies()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    policySaving.value = false
  }
}

async function handleDeletePolicy(row: RadiusPolicy) {
  try {
    await ElMessageBox.confirm(
      `确定删除授权策略「${row.name}」吗？`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteRadiusPolicy(row.id)
    ElMessage.success('删除成功')
    await loadPolicies()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') ElMessage.error(getErrorMessage(error))
  }
}

// ---------- 认证测试 ----------
const testFormRef = ref<FormInstance>()
const testSubmitting = ref(false)
const testForm = reactive({
  test_mode: 'simulate' as 'simulate' | 'udp',
  nas_client_id: null as number | null,
  username: '',
  password: '',
  nas_ip: '',
  nas_identifier: 'netauto',
  calling_station_id: '',
  called_station_id: '',
  groups: ''
})
const testRules: FormRules = {
  username: [{ required: true, message: '请输入用户名', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }]
}

async function submitAuthTest() {
  if (!testFormRef.value || testSubmitting.value) return
  try {
    await testFormRef.value.validate()
  } catch {
    return
  }
  testSubmitting.value = true
  try {
    const result = await testRadiusAuth({
      test_mode: testForm.test_mode,
      nas_client_id: testForm.nas_client_id || null,
      username: testForm.username.trim(),
      password: testForm.password,
      nas_ip: testForm.nas_ip.trim(),
      nas_identifier: testForm.nas_identifier.trim(),
      calling_station_id: testForm.calling_station_id.trim(),
      called_station_id: testForm.called_station_id.trim(),
      groups: testForm.groups.trim()
    })
    ElMessage.success(result.message || '已提交后台认证测试')
    testForm.password = ''
    logsPage.value = 1
    loadAuditLogs(false)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    testSubmitting.value = false
  }
}

// ---------- 计费会话 ----------
const sessions = ref<RadiusSession[]>([])
const sessionsLoading = ref(false)
const sessionsTotal = ref(0)
const sessionsPage = ref(1)
const sessionsPageSize = ref(readPageSize('radius.sessions', 30, PAGE_SIZE_OPTIONS))
const sessionFilters = reactive({ q: '', status: '' })

async function loadSessions(showLoading = true) {
  if (showLoading) sessionsLoading.value = true
  try {
    const result = await getRadiusSessions({
      page: sessionsPage.value,
      page_size: sessionsPageSize.value,
      q: sessionFilters.q || undefined,
      status: sessionFilters.status || undefined
    })
    sessions.value = result.items
    sessionsTotal.value = result.total
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) sessionsLoading.value = false
  }
}

function searchSessions() {
  sessionsPage.value = 1
  loadSessions()
}

function resetSessionFilters() {
  sessionFilters.q = ''
  sessionFilters.status = ''
  sessionsPage.value = 1
  loadSessions()
}

function onSessionsSizeChange(size: number) {
  sessionsPageSize.value = size
  savePageSize('radius.sessions', size)
  sessionsPage.value = 1
  loadSessions()
}

function formatBytes(value: number | null | undefined) {
  const size = Number(value || 0)
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  if (size < 1024 * 1024 * 1024) return `${(size / 1024 / 1024).toFixed(1)} MB`
  return `${(size / 1024 / 1024 / 1024).toFixed(2)} GB`
}

// ---------- 审计日志 ----------
const logs = ref<RadiusAuditLog[]>([])
const logsLoading = ref(false)
const logsTotal = ref(0)
const logsPage = ref(1)
const logsPageSize = ref(readPageSize('radius.audit', 30, LOG_PAGE_SIZE_OPTIONS))
const logFilters = reactive({ q: '', event_type: '', status: '' })

async function loadAuditLogs(showLoading = true) {
  if (showLoading) logsLoading.value = true
  try {
    const result = await getRadiusAuditLogs({
      page: logsPage.value,
      page_size: logsPageSize.value,
      q: logFilters.q || undefined,
      event_type: logFilters.event_type || undefined,
      status: logFilters.status || undefined
    })
    logs.value = result.items
    logsTotal.value = result.total
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) logsLoading.value = false
  }
}

function searchLogs() {
  logsPage.value = 1
  loadAuditLogs()
}

function resetLogFilters() {
  logFilters.q = ''
  logFilters.event_type = ''
  logFilters.status = ''
  logsPage.value = 1
  loadAuditLogs()
}

function onLogsSizeChange(size: number) {
  logsPageSize.value = size
  savePageSize('radius.audit', size)
  logsPage.value = 1
  loadAuditLogs()
}

function eventTypeLabel(value: string) {
  return { auth: '认证', accounting: '计费', platform: '平台登录' }[value] || value || '-'
}

function statusTagType(value: string): TagType {
  if (value === 'accept' || value === 'success') return 'success'
  if (value === 'reject' || value === 'failed' || value === 'error') return 'danger'
  if (value === 'challenge' || value === 'pending') return 'warning'
  return 'info'
}

function statusLabel(value: string) {
  return (
    {
      accept: '认证通过',
      reject: '认证拒绝',
      success: '成功',
      failed: '失败',
      error: '异常',
      challenge: '挑战认证',
      pending: '处理中'
    }[value] || value || '-'
  )
}

function matchTypeLabel(value: string) {
  return { all: '全部用户', user: '按用户名', group: '按 AD 组', role: '按平台角色' }[value] || value
}

function trashLabel(value: string) {
  return { active: '在线', stopped: '已停止' }[value] || value || '-'
}

// ---------- 重构界面：总览指标、列表筛选与派生状态 ----------
const overviewLoading = ref(false)
const overviewLogs = ref<RadiusAuditLog[]>([])
const overviewSessions = ref<RadiusSession[]>([])
const overviewLogsTotal = ref(0)
const overviewSessionsTotal = ref(0)

// 外部 RADIUS 服务器 / NAS 客户端 / 授权策略列表的本地关键字筛选，不额外请求后端
const externalKeyword = ref('')
const nasKeyword = ref('')
const policyKeyword = ref('')

const filteredExternalServers = computed(() => {
  const keyword = externalKeyword.value.trim().toLowerCase()
  if (!keyword) return externalServers.value
  return externalServers.value.filter((row) => {
    const text = [
      row.name,
      row.host,
      String(row.auth_port),
      String(row.acct_port),
      row.description || '',
      externalStatusLabel(row),
      probeMethodLabel(row.probe_method)
    ]
      .join(' ')
      .toLowerCase()
    return text.includes(keyword)
  })
})

const filteredNasClients = computed(() => {
  const keyword = nasKeyword.value.trim().toLowerCase()
  if (!keyword) return nasClients.value
  return nasClients.value.filter((row) => {
    const text = [row.name, row.ip_cidr, vendorLabel(row.vendor), row.description || '']
      .join(' ')
      .toLowerCase()
    return text.includes(keyword)
  })
})

const filteredPolicies = computed(() => {
  const keyword = policyKeyword.value.trim().toLowerCase()
  if (!keyword) return policies.value
  return policies.value.filter((row) => {
    const text = [
      row.name,
      matchTypeLabel(row.match_type),
      row.match_value || '',
      row.action === 'allow' ? '放行' : '拒绝',
      row.remark || ''
    ]
      .join(' ')
      .toLowerCase()
    return text.includes(keyword)
  })
})

const priorityExternalServers = computed(() =>
  [...externalServers.value].sort((a, b) => a.priority - b.priority).slice(0, 4)
)

const runtimeOnline = computed(() => !!builtinConfig.value?.runtime.online)
const runtimeMessage = computed(
  () => builtinConfig.value?.runtime.message || '正在读取运行状态'
)

const authAcceptRate = computed(() => {
  const runtime = builtinConfig.value?.runtime
  if (!runtime || !runtime.auth_requests) return 0
  return Math.min(100, Math.round((runtime.auth_accepts / runtime.auth_requests) * 100))
})

const acctAcceptRate = computed(() => {
  const runtime = builtinConfig.value?.runtime
  if (!runtime || !runtime.acct_requests) return 0
  return Math.min(100, Math.round((runtime.acct_accepts / runtime.acct_requests) * 100))
})

const externalEnabledTotal = computed(() => failoverConfig.value?.external_enabled_total ?? 0)
const externalOnlineTotal = computed(() => failoverConfig.value?.external_online_total ?? 0)
const externalOnlineRate = computed(() =>
  externalEnabledTotal.value
    ? Math.round((externalOnlineTotal.value / externalEnabledTotal.value) * 100)
    : 0
)
const enabledNasCount = computed(() => nasClients.value.filter((item) => item.enabled).length)
const enabledPolicyCount = computed(() => policies.value.filter((item) => item.enabled).length)

const currentPrimaryLabel = computed(() =>
  failoverConfig.value?.primary_source === 'external' ? '外部 RADIUS' : '内置 RADIUS'
)

const builtinStateLabel = computed(() => {
  const config = failoverConfig.value
  if (!config) return '读取中'
  if (config.builtin_available) return '可用'
  return config.builtin_enabled ? '不可用' : '已停用'
})

const builtinStateTagType = computed<TagType>(() => {
  const config = failoverConfig.value
  if (!config) return 'info'
  if (config.builtin_available) return 'success'
  return config.builtin_enabled ? 'danger' : 'info'
})

const externalStateLabel = computed(() => {
  if (externalOnlineTotal.value > 0) return externalOnlineTotal.value + ' 台在线'
  return externalEnabledTotal.value > 0 ? '全部离线' : '未配置 / 停用'
})

const externalStateTagType = computed<TagType>(() => {
  if (externalOnlineTotal.value > 0) return 'success'
  return externalEnabledTotal.value > 0 ? 'danger' : 'info'
})

function navBadge(name: TabName): string {
  if (name === 'external') return externalServers.value.length ? String(externalServers.value.length) : ''
  if (name === 'nas') return nasClients.value.length ? String(nasClients.value.length) : ''
  if (name === 'policies') return policies.value.length ? String(policies.value.length) : ''
  return ''
}

function formatCount(value: number | null | undefined) {
  return Number(value || 0).toLocaleString('zh-CN')
}

// 总览页最近会话 / 审计动态：独立请求小分页，不影响列表页的分页状态
async function loadOverviewActivity(showError = true) {
  try {
    const [sessionResult, logResult] = await Promise.all([
      getRadiusSessions({ page: 1, page_size: 6 }),
      getRadiusAuditLogs({ page: 1, page_size: 6 })
    ])
    overviewSessions.value = sessionResult.items || []
    overviewSessionsTotal.value = sessionResult.total || 0
    overviewLogs.value = logResult.items || []
    overviewLogsTotal.value = logResult.total || 0
  } catch (error) {
    if (showError) ElMessage.error(getErrorMessage(error))
  }
}

async function loadOverview() {
  overviewLoading.value = true
  try {
    await Promise.all([
      loadBuiltinConfig(),
      loadFailoverConfig(),
      loadExternalServers(),
      loadNasClients(),
      loadPolicies()
    ])
    await loadOverviewActivity()
  } finally {
    overviewLoading.value = false
  }
}

function refreshAll() {
  if (activeTab.value === 'overview') {
    loadOverview()
    return
  }
  loadBuiltinConfig()
  loadFailoverConfig()
  loadExternalServers()
  loadOverviewActivity(false)
  if (activeTab.value === 'nas') loadNasClients()
  else if (activeTab.value === 'policies') loadPolicies()
  else if (activeTab.value === 'test') loadNasClients()
  else if (activeTab.value === 'sessions') loadSessions()
  else if (activeTab.value === 'audit') loadAuditLogs()
}

watch(activeTab, (tab) => {
  if (tab === 'overview') loadOverview()
  if (tab === 'server') loadBuiltinConfig()
  if (tab === 'external') loadExternalTab()
  if (tab === 'nas') loadNasClients()
  if (tab === 'policies') loadPolicies()
  if (tab === 'test') loadNasClients()
  if (tab === 'sessions') loadSessions()
  if (tab === 'audit') loadAuditLogs()
})

// 只刷新运行状态字段，不把服务端配置回填到正在编辑的表单
async function refreshRadiusRuntime(): Promise<void> {
  if (activeTab.value === 'overview' || activeTab.value === 'server') {
    try {
      const runtime = await getRadiusRuntimeStatus()
      if (builtinConfig.value) {
        builtinConfig.value = { ...builtinConfig.value, runtime }
      }
    } catch {
      // 状态查询失败保留上一次快照
    }
  }
  if (activeTab.value === 'overview' || activeTab.value === 'external') {
    try {
      const data = await getRadiusFailoverConfig()
      failoverConfig.value = data
    } catch {
      // 主备状态查询失败保留上一次快照
    }
  }
  if (activeTab.value === 'overview') {
    loadOverviewActivity(false)
  }
}

// RADIUS 会话 / 审计日志 / 服务状态变化时由 SSE 推送静默刷新当前页面；有编辑表单的配置页不自动覆盖输入
useRealtime(
  'radius',
  () => {
    const tab = activeTab.value
    refreshRadiusRuntime()
    if (tab === 'overview') {
      loadExternalServers()
      loadOverviewActivity(false)
    } else if (tab === 'external') {
      loadExternalServers()
    } else if (tab === 'nas') {
      loadNasClients()
    } else if (tab === 'policies') {
      loadPolicies()
    } else if (tab === 'sessions') {
      loadSessions(false)
    } else if (tab === 'audit') {
      loadAuditLogs(false)
    }
  },
  { debounceMs: 800 }
)

onMounted(() => {
  loadOverview()
})
</script>

<template>
  <!-- 方案 D：单卡一体化浅色工作台外壳，弹窗保留为 wb-panel 的兄弟节点 -->
  <div class="page page-fill workbench-page radius-page">
    <div class="wb-panel">
      <!-- 顶部工具栏：实时运行概览与操作，沿用 wb-toolbar 浅色工作台风格 -->
      <section class="wb-toolbar hero-card">
      <div class="hero-copy">
        <div class="hero-eyebrow">
          <span class="hero-pulse" :class="{ offline: !runtimeOnline }"></span>
          RADIUS ACCESS CONTROL · 实时运行面板
        </div>
        <h1>认证与计费，统一接入工作台</h1>
        <p class="hero-desc">
          平台 RADIUS 前置代理：内置认证 / 授权 / 计费，多台外部 RADIUS 主备对接，
          Status-Server / 合成探测双策略，整体超时、熔断、UDP 重传去重与监听热重载。
        </p>
        <div class="hero-chips">
          <span class="hero-chip"><i class="chip-dot" :class="{ off: !runtimeOnline }"></i>内置服务 · {{ runtimeOnline ? '在线' : '离线' }}</span>
          <span class="hero-chip">当前主用 · {{ currentPrimaryLabel }}</span>
          <span class="hero-chip">外部 RADIUS · {{ externalOnlineTotal }} / {{ externalEnabledTotal }} 在线</span>
          <span class="hero-chip">UDP {{ builtinConfig?.runtime.auth_port || configForm.auth_port }} / {{ builtinConfig?.runtime.acct_port || configForm.acct_port }}</span>
        </div>
      </div>
      <div class="hero-side">
        <div class="hero-live">
          <div class="hero-live-orb" :class="{ offline: !runtimeOnline }">
            <el-icon><Monitor /></el-icon>
          </div>
          <div>
            <div class="hero-live-label">独立 RADIUS 进程</div>
            <div class="hero-live-value">{{ runtimeOnline ? '运行中' : '未运行' }}</div>
          </div>
        </div>
        <div class="hero-buttons">
          <el-button class="hero-btn primary-btn" :icon="Promotion" @click="goTab('test')">发起认证测试</el-button>
          <el-button class="hero-btn" :icon="Refresh" @click="refreshAll">刷新状态</el-button>
        </div>
      </div>
    </section>

    <div class="workspace">
      <aside class="nav-rail">
        <template v-for="group in navGroups" :key="group.label">
          <div class="nav-caption">{{ group.label }}</div>
          <button
            v-for="item in group.items"
            :key="item.name"
            type="button"
            class="nav-item"
            :class="{ active: activeTab === item.name }"
            @click="goTab(item.name)"
          >
            <span class="nav-icon"><el-icon><component :is="item.icon" /></el-icon></span>
            <span class="nav-text">
              <span class="nav-label">{{ item.label }}</span>
              <span class="nav-desc">{{ item.desc }}</span>
            </span>
            <span v-if="item.name === 'server'" class="nav-live-dot" :class="{ off: !runtimeOnline }"></span>
            <span v-else-if="navBadge(item.name)" class="nav-badge">{{ navBadge(item.name) }}</span>
          </button>
        </template>
        <div class="nav-foot">
          <div class="nav-foot-label">运行摘要</div>
          <div class="nav-foot-row"><span>认证请求</span><b>{{ formatCount(builtinConfig?.runtime.auth_requests) }}</b></div>
          <div class="nav-foot-row"><span>计费请求</span><b>{{ formatCount(builtinConfig?.runtime.acct_requests) }}</b></div>
          <div class="nav-foot-row"><span>去重命中</span><b>{{ formatCount(builtinConfig?.runtime.dedup_hits) }}</b></div>
        </div>
      </aside>

      <section class="panel-area">
        <!-- 运行总览 -->
        <div v-if="activeTab === 'overview'" class="panel-fill" v-loading="overviewLoading">
          <!-- 工具栏：左侧页签说明，右侧刷新总览 / 服务配置操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">运行总览</h2>
                <p class="section-sub">服务健康度、主备路由、外部 RADIUS 服务器与近期审计事件集中呈现；数据随实时事件自动刷新。</p>
              </div>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadOverview">刷新总览</el-button>
              <el-button type="primary" :icon="Setting" @click="goTab('server')">服务配置</el-button>
            </div>
          </div>

          <!-- 内容区：面板内可滚动概览看板 -->
          <div class="wb-body overview-body">
          <div class="overview-metrics">
            <div class="metric-card accent-blue">
              <div class="metric-icon"><el-icon><Connection /></el-icon></div>
              <div class="metric-body">
                <div class="metric-label">认证请求</div>
                <div class="metric-value">{{ formatCount(builtinConfig?.runtime.auth_requests) }}</div>
                <div class="metric-sub">
                  <span>通过 {{ formatCount(builtinConfig?.runtime.auth_accepts) }}</span>
                  <span>拒绝 {{ formatCount(builtinConfig?.runtime.auth_rejects) }}</span>
                  <span>挑战 {{ formatCount(builtinConfig?.runtime.auth_challenges) }}</span>
                  <span>异常 {{ formatCount(builtinConfig?.runtime.auth_errors) }}</span>
                </div>
                <div class="metric-progress"><span :style="{ width: authAcceptRate + '%' }"></span></div>
                <div class="metric-caption">认证通过率 {{ authAcceptRate }}%</div>
              </div>
            </div>

            <div class="metric-card accent-teal">
              <div class="metric-icon"><el-icon><Tickets /></el-icon></div>
              <div class="metric-body">
                <div class="metric-label">计费请求</div>
                <div class="metric-value">{{ formatCount(builtinConfig?.runtime.acct_requests) }}</div>
                <div class="metric-sub">
                  <span>成功 {{ formatCount(builtinConfig?.runtime.acct_accepts) }}</span>
                  <span>异常 {{ formatCount(builtinConfig?.runtime.acct_errors) }}</span>
                  <span>会话总数 {{ formatCount(overviewSessionsTotal) }}</span>
                </div>
                <div class="metric-progress"><span :style="{ width: acctAcceptRate + '%' }"></span></div>
                <div class="metric-caption">计费成功率 {{ acctAcceptRate }}%</div>
              </div>
            </div>

            <div class="metric-card accent-amber">
              <div class="metric-icon"><el-icon><DataAnalysis /></el-icon></div>
              <div class="metric-body">
                <div class="metric-label">外部 RADIUS 在线</div>
                <div class="metric-value">{{ externalOnlineTotal }} <small>/ {{ externalEnabledTotal }}</small></div>
                <div class="metric-sub">
                  <span>主用侧 {{ currentPrimaryLabel }}</span>
                  <span>{{ externalEnabledTotal ? 'Status-Server 优先探测' : '尚未配置外部 RADIUS' }}</span>
                </div>
                <div class="metric-progress"><span :style="{ width: externalOnlineRate + '%' }"></span></div>
                <div class="metric-caption">启用服务器在线率 {{ externalOnlineRate }}%</div>
              </div>
            </div>

            <div class="metric-card accent-violet">
              <div class="metric-icon"><el-icon><Operation /></el-icon></div>
              <div class="metric-body">
                <div class="metric-label">重传去重命中</div>
                <div class="metric-value">{{ formatCount(builtinConfig?.runtime.dedup_hits) }}</div>
                <div class="metric-sub">
                  <span>限流丢弃 {{ formatCount(builtinConfig?.runtime.dropped_rate_limit) }}</span>
                  <span>过载丢弃 {{ formatCount(builtinConfig?.runtime.dropped_overload) }}</span>
                </div>
                <div class="metric-progress"><span :style="{ width: runtimeOnline ? '100%' : '0%' }"></span></div>
                <div class="metric-caption">相同来源与报文在 TTL 内回放缓存的响应</div>
              </div>
            </div>
          </div>

          <div class="overview-main-row">
            <div class="surface-card route-card">
              <div class="card-head">
                <div>
                  <div class="card-title">流量路由拓扑</div>
                  <div class="card-sub">交换机统一指向平台监听端口，按主备偏好与实时可用性自动调度</div>
                </div>
                <span class="state-pill" :class="runtimeOnline ? 'ok' : 'off'">
                  <i></i>{{ runtimeOnline ? '前置代理运行中' : '前置代理离线' }}
                </span>
              </div>
              <div class="route-map">
                <div class="route-node ingress-node">
                  <div class="node-icon"><el-icon><Monitor /></el-icon></div>
                  <div class="node-copy">
                    <div class="node-title">NAS / 交换机</div>
                    <div class="node-sub">统一接入平台端口</div>
                    <div class="node-ports">
                      <span>UDP {{ builtinConfig?.runtime.auth_port || configForm.auth_port }}</span>
                      <span>UDP {{ builtinConfig?.runtime.acct_port || configForm.acct_port }}</span>
                    </div>
                  </div>
                </div>
                <div class="route-arrow"><el-icon><ArrowRight /></el-icon></div>
                <div class="route-node proxy-node">
                  <div class="node-icon"><el-icon><DataAnalysis /></el-icon></div>
                  <div class="node-copy">
                    <div class="node-title">RADIUS 前置代理</div>
                    <div class="node-sub">报文校验 · 重签转发 · 回退</div>
                    <div class="node-ports">
                      <span>限流 {{ runtimeOnline ? '启用' : '待机' }}</span>
                      <span>去重缓存</span>
                    </div>
                  </div>
                </div>
                <div class="route-arrow"><el-icon><ArrowRight /></el-icon></div>
                <div class="route-branches">
                  <div
                    class="branch-card"
                    :class="{
                      'is-primary': failoverConfig?.primary_source === 'builtin',
                      'is-unavailable': !failoverConfig?.builtin_available
                    }"
                  >
                    <div class="branch-top">
                      <span class="branch-role">{{ failoverConfig?.primary_source === 'builtin' ? '当前主用' : '故障回退' }}</span>
                      <el-tag :type="builtinStateTagType" size="small" effect="plain">{{ builtinStateLabel }}</el-tag>
                    </div>
                    <div class="branch-title">内置 RADIUS</div>
                    <div class="branch-desc">本地用户 + AD 域认证 · 授权策略下发</div>
                  </div>
                  <div
                    class="branch-card"
                    :class="{
                      'is-primary': failoverConfig?.primary_source === 'external',
                      'is-unavailable': externalOnlineTotal === 0
                    }"
                  >
                    <div class="branch-top">
                      <span class="branch-role">{{ failoverConfig?.primary_source === 'external' ? '当前主用' : '故障回退' }}</span>
                      <el-tag :type="externalStateTagType" size="small" effect="plain">{{ externalStateLabel }}</el-tag>
                    </div>
                    <div class="branch-title">外部 RADIUS</div>
                    <div class="branch-desc">启用 {{ externalEnabledTotal }} 台 · 在线 {{ externalOnlineTotal }} 台 · 按优先级转发</div>
                  </div>
                </div>
              </div>
              <div class="route-foot">
                <span class="foot-pill"><el-icon><Timer /></el-icon>探测 {{ failoverConfig?.probe_interval_seconds ?? '-' }}s / 超时 {{ failoverConfig?.probe_timeout_seconds ?? '-' }}s</span>
                <span class="foot-pill"><el-icon><Lock /></el-icon>单次 {{ failoverConfig?.proxy_timeout_seconds ?? '-' }}s / 总预算 {{ failoverConfig?.proxy_total_timeout_seconds ?? '-' }}s</span>
                <span v-if="failoverConfig?.proxy_source_ip" class="foot-pill">转发源 IP {{ failoverConfig.proxy_source_ip }}</span>
                <el-button link type="primary" class="foot-link" @click="goTab('external')">
                  调整路由策略<el-icon><ArrowRight /></el-icon>
                </el-button>
              </div>
            </div>

            <div class="surface-card activity-card">
              <div class="card-head">
                <div>
                  <div class="card-title">最近审计事件</div>
                  <div class="card-sub">认证 / 计费 / 平台登录的最新结果</div>
                </div>
                <el-button link type="primary" @click="goTab('audit')">全部 {{ formatCount(overviewLogsTotal) }} 条</el-button>
              </div>
              <div v-if="overviewLogs.length" class="activity-list">
                <div v-for="log in overviewLogs" :key="log.id" class="activity-item">
                  <div class="activity-mark" :class="'mark-' + statusTagType(log.status)">
                    <el-icon v-if="log.status === 'accept' || log.status === 'success'"><CircleCheckFilled /></el-icon>
                    <el-icon v-else><WarningFilled /></el-icon>
                  </div>
                  <div class="activity-main">
                    <div class="activity-title">
                      <b>{{ log.username || '匿名用户' }}</b>
                      <el-tag :type="statusTagType(log.status)" size="small" effect="plain">{{ statusLabel(log.status) }}</el-tag>
                    </div>
                    <div class="activity-msg">{{ log.reply_message || '无结果消息' }}</div>
                    <div class="activity-meta">{{ eventTypeLabel(log.event_type) }} · {{ log.nas_name || log.nas_ip || '未知 NAS' }} · {{ formatTime(log.created_at) }}</div>
                  </div>
                </div>
              </div>
              <div v-else class="empty-block">
                <el-icon><Document /></el-icon>
                <span>暂无审计事件，发起一次认证测试即可看到结果</span>
              </div>
            </div>
          </div>

          <div class="resource-grid">
            <button type="button" class="resource-card" @click="goTab('nas')">
              <span class="res-icon res-blue"><el-icon><Link /></el-icon></span>
              <span class="res-copy">
                <span class="res-label">NAS 客户端</span>
                <span class="res-value">{{ nasClients.length }}</span>
                <span class="res-sub">已启用 {{ enabledNasCount }} 台 · 独立密钥优先</span>
              </span>
              <el-icon class="res-arrow"><ArrowRight /></el-icon>
            </button>
            <button type="button" class="resource-card" @click="goTab('policies')">
              <span class="res-icon res-teal"><el-icon><Setting /></el-icon></span>
              <span class="res-copy">
                <span class="res-label">授权策略</span>
                <span class="res-value">{{ policies.length }}</span>
                <span class="res-sub">已启用 {{ enabledPolicyCount }} 条 · 按优先级匹配</span>
              </span>
              <el-icon class="res-arrow"><ArrowRight /></el-icon>
            </button>
            <button type="button" class="resource-card" @click="goTab('sessions')">
              <span class="res-icon res-amber"><el-icon><Tickets /></el-icon></span>
              <span class="res-copy">
                <span class="res-label">计费会话</span>
                <span class="res-value">{{ formatCount(overviewSessionsTotal) }}</span>
                <span class="res-sub">{{ overviewSessions.length ? '最近：' + overviewSessions[0].username + ' / ' + (overviewSessions[0].framed_ip || overviewSessions[0].nas_ip || '-') : '在线 / 已停止会话记录' }}</span>
              </span>
              <el-icon class="res-arrow"><ArrowRight /></el-icon>
            </button>
            <button type="button" class="resource-card" @click="goTab('audit')">
              <span class="res-icon res-violet"><el-icon><Document /></el-icon></span>
              <span class="res-copy">
                <span class="res-label">审计日志</span>
                <span class="res-value">{{ formatCount(overviewLogsTotal) }}</span>
                <span class="res-sub">认证 / 计费 / 平台登录轨迹</span>
              </span>
              <el-icon class="res-arrow"><ArrowRight /></el-icon>
            </button>
          </div>
          </div>
        </div>
        <!-- 内置 RADIUS 服务 -->
        <div v-if="activeTab === 'server'" class="panel-fill" v-loading="configLoading">
          <!-- 工具栏：左侧页签说明，右侧刷新状态操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">内置 RADIUS 服务</h2>
                <p class="section-sub">平台自身作为 RADIUS 服务端提供认证、授权与计费；监听配置保存后独立进程自动热重载生效。</p>
              </div>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadBuiltinConfig">刷新状态</el-button>
            </div>
          </div>

          <!-- 内容区：面板内可滚动运行状态与配置表单 -->
          <div class="wb-body">
          <div class="server-grid">
            <div class="surface-card runtime-panel">
              <div class="card-head">
                <div>
                  <div class="card-title">运行状态</div>
                  <div class="card-sub">独立进程心跳、配置热重载与实时计数</div>
                </div>
                <span class="state-pill" :class="runtimeOnline ? 'ok' : 'off'">
                  <i></i>{{ runtimeOnline ? '在线' : '离线' }}
                </span>
              </div>
              <div class="runtime-banner" :class="runtimeOnline ? 'ok' : 'off'">
                <div class="runtime-orb"><el-icon><Monitor /></el-icon></div>
                <div class="runtime-banner-copy">
                  <div class="runtime-banner-title">{{ runtimeOnline ? '认证与计费监听正常' : '独立 RADIUS 服务未在线' }}</div>
                  <div class="runtime-banner-sub">{{ runtimeMessage }}</div>
                </div>
              </div>
              <div v-if="builtinConfig?.runtime.last_reload_error" class="reload-warn">
                <el-icon><WarningFilled /></el-icon>
                <span>{{ builtinConfig.runtime.last_reload_error }}</span>
              </div>
              <div class="runtime-info-grid">
                <div class="info-cell">
                  <label>主机</label>
                  <span>{{ builtinConfig?.runtime.hostname || '-' }}</span>
                </div>
                <div class="info-cell">
                  <label>进程 PID</label>
                  <span>{{ builtinConfig?.runtime.pid || '-' }}</span>
                </div>
                <div class="info-cell">
                  <label>监听地址</label>
                  <span>{{ builtinConfig?.runtime.bind_host || configForm.bind_host }} · UDP {{ builtinConfig?.runtime.auth_port || configForm.auth_port }} / {{ builtinConfig?.runtime.acct_port || configForm.acct_port }}</span>
                </div>
                <div class="info-cell">
                  <label>最近心跳</label>
                  <span>{{ formatTime(builtinConfig?.runtime.heartbeat_at) }}</span>
                </div>
                <div class="info-cell">
                  <label>配置摘要</label>
                  <span>{{ builtinConfig?.runtime.listen_config_hash ? builtinConfig.runtime.listen_config_hash.slice(0, 12) : '-' }}</span>
                </div>
                <div class="info-cell">
                  <label>最近热重载</label>
                  <span>{{ builtinConfig?.runtime.config_reloaded_at ? formatTime(builtinConfig.runtime.config_reloaded_at) : '-' }}</span>
                </div>
              </div>
              <div class="metric-grid compact">
                <div class="mini-metric">
                  <div class="mini-metric-title">认证请求</div>
                  <div class="mini-metric-value">{{ formatCount(builtinConfig?.runtime.auth_requests) }}</div>
                  <div class="mini-metric-sub">
                    通过 {{ formatCount(builtinConfig?.runtime.auth_accepts) }} / 拒绝 {{ formatCount(builtinConfig?.runtime.auth_rejects) }} /
                    挑战 {{ formatCount(builtinConfig?.runtime.auth_challenges) }} / 异常 {{ formatCount(builtinConfig?.runtime.auth_errors) }}
                  </div>
                </div>
                <div class="mini-metric">
                  <div class="mini-metric-title">计费请求</div>
                  <div class="mini-metric-value">{{ formatCount(builtinConfig?.runtime.acct_requests) }}</div>
                  <div class="mini-metric-sub">
                    成功 {{ formatCount(builtinConfig?.runtime.acct_accepts) }} / 异常 {{ formatCount(builtinConfig?.runtime.acct_errors) }}
                  </div>
                </div>
                <div class="mini-metric">
                  <div class="mini-metric-title">重传去重命中</div>
                  <div class="mini-metric-value">{{ formatCount(builtinConfig?.runtime.dedup_hits) }}</div>
                  <div class="mini-metric-sub">相同来源与原始报文直接回放缓存响应</div>
                </div>
                <div class="mini-metric">
                  <div class="mini-metric-title">限流 / 过载丢弃</div>
                  <div class="mini-metric-value">{{ formatCount(builtinConfig?.runtime.dropped_rate_limit) }} / {{ formatCount(builtinConfig?.runtime.dropped_overload) }}</div>
                  <div class="mini-metric-sub">单 IP 每秒限流 / 共享并发槽位已满丢弃</div>
                </div>
              </div>
            </div>

            <div class="surface-card config-panel">
              <div class="card-head">
                <div>
                  <div class="card-title">监听与认证配置</div>
                  <div class="card-sub">监听地址 / 端口变更将自动热重载；容器部署需同步端口映射</div>
                </div>
              </div>
              <el-form ref="configFormRef" :model="configForm" label-position="top" class="config-form">
                <div class="form-grid">
                  <el-form-item label="启用内置 RADIUS" class="span-2">
                    <div class="switch-line">
                      <el-switch v-model="configForm.enabled" />
                      <span class="muted">关闭后内置侧拒绝认证请求，仍可作为外部 RADIUS 前置代理</span>
                    </div>
                  </el-form-item>
                  <el-form-item label="监听地址">
                    <el-input v-model="configForm.bind_host" placeholder="0.0.0.0" />
                  </el-form-item>
                  <el-form-item label="默认厂商">
                    <el-select v-model="configForm.default_vendor" style="width: 100%">
                      <el-option v-for="item in vendorOptions" :key="item.value" :label="item.label" :value="item.value" />
                    </el-select>
                  </el-form-item>
                  <el-form-item label="认证 UDP 端口">
                    <el-input-number v-model="configForm.auth_port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
                  </el-form-item>
                  <el-form-item label="计费 UDP 端口">
                    <el-input-number v-model="configForm.acct_port" :min="1" :max="65535" controls-position="right" style="width: 100%" />
                  </el-form-item>
                  <el-form-item label="全局默认共享密钥" :required="!builtinConfig?.has_default_secret" class="span-2">
                    <el-input
                      v-model="configForm.default_secret"
                      type="password"
                      show-password
                      :placeholder="builtinConfig?.has_default_secret ? '已配置，留空表示保持原密钥' : '首次配置必须填写全局默认共享密钥'"
                    />
                    <div class="muted form-tip">未匹配到 NAS 客户端独立密钥时使用；各台 / 各网段可在「NAS 客户端」配置独立密钥。</div>
                  </el-form-item>
                  <el-form-item label="本地用户认证">
                    <div class="switch-line">
                      <el-switch v-model="configForm.allow_local" />
                      <span class="muted">使用平台 users 表本地账号校验</span>
                    </div>
                  </el-form-item>
                  <el-form-item label="AD 域认证">
                    <div class="switch-line">
                      <el-switch v-model="configForm.allow_ldap" />
                      <span class="muted">复用系统设置中的 LDAP / AD 配置</span>
                    </div>
                  </el-form-item>
                  <el-form-item label="认证源顺序" class="span-2">
                    <el-select v-model="configForm.auth_order" style="width: 100%">
                      <el-option label="先本地用户，后 AD 域" value="local_first" />
                      <el-option label="先 AD 域，后本地用户" value="ldap_first" />
                    </el-select>
                    <div class="muted form-tip">默认厂商用于未配置 NAS 客户端或按厂商生成授权 VSA；至少启用一种认证源。</div>
                  </el-form-item>
                </div>
                <div class="form-actions">
                  <el-button type="primary" :loading="configSaving" @click="submitBuiltinConfig">保存配置</el-button>
                  <span class="muted action-hint">保存后独立 RADIUS 服务进程将自动热重载并回写生效端口</span>
                </div>
              </el-form>
            </div>
          </div>
          </div>
        </div>

        <!-- 外部 RADIUS 服务器与主备路由 -->
        <div v-if="activeTab === 'external'" class="panel-fill">
          <!-- 工具栏：左侧页签说明，右侧刷新状态 / 新增服务器操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">外部 RADIUS 服务器与主备路由</h2>
                <p class="section-sub">决定内置 / 外部主用侧，配置探测与转发超时、源 IP 和熔断策略；交换机始终只需指向平台端口。</p>
              </div>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadExternalTab">刷新状态</el-button>
              <el-button type="primary" :icon="Plus" @click="openCreateExternal">新增外部 RADIUS 服务器</el-button>
            </div>
          </div>

          <!-- 内容区：面板内可滚动的主备配置与外部服务器列表 -->
          <div class="wb-body external-body">
          <div class="routing-layout">
            <div class="surface-card routing-config" v-loading="failoverLoading">
              <div class="card-head">
                <div>
                  <div class="card-title">主备与自动回退</div>
                  <div class="card-sub">主用不可用时自动回退另一侧，主用恢复后自动切回</div>
                </div>
                <span class="state-pill ok"><i></i>主用 · {{ currentPrimaryLabel }}</span>
              </div>
              <div class="source-picker">
                <button
                  type="button"
                  class="source-card"
                  :class="{ active: failoverForm.primary_source === 'builtin' }"
                  @click="failoverForm.primary_source = 'builtin'"
                >
                  <span class="source-radio"><i></i></span>
                  <span class="source-copy">
                    <span class="source-name">内置 RADIUS</span>
                    <span class="source-desc">本地账号 / AD 域 + 授权策略，零外部依赖</span>
                  </span>
                  <el-tag :type="builtinStateTagType" size="small" effect="plain">{{ builtinStateLabel }}</el-tag>
                </button>
                <button
                  type="button"
                  class="source-card"
                  :class="{ active: failoverForm.primary_source === 'external' }"
                  @click="failoverForm.primary_source = 'external'"
                >
                  <span class="source-radio"><i></i></span>
                  <span class="source-copy">
                    <span class="source-name">外部 RADIUS</span>
                    <span class="source-desc">按优先级代理到多台外部服务器，支持主备切换</span>
                  </span>
                  <el-tag :type="externalStateTagType" size="small" effect="plain">{{ externalStateLabel }}</el-tag>
                </button>
              </div>
              <div class="form-grid cols-3">
                <el-form-item label="探测间隔（秒）">
                  <el-input-number v-model="failoverForm.probe_interval_seconds" :min="5" :max="3600" controls-position="right" style="width: 100%" />
                </el-form-item>
                <el-form-item label="单次探测超时（秒）">
                  <el-input-number v-model="failoverForm.probe_timeout_seconds" :min="1" :max="10" controls-position="right" style="width: 100%" />
                </el-form-item>
                <el-form-item label="单次转发超时（秒）">
                  <el-input-number v-model="failoverForm.proxy_timeout_seconds" :min="1" :max="30" controls-position="right" style="width: 100%" />
                </el-form-item>
                <el-form-item label="转发总超时（秒）">
                  <el-input-number v-model="failoverForm.proxy_total_timeout_seconds" :min="1" :max="60" controls-position="right" style="width: 100%" />
                </el-form-item>
                <el-form-item label="转发源 IP" class="span-2">
                  <el-input v-model="failoverForm.proxy_source_ip" placeholder="留空自动选择，例如 10.0.0.10" />
                </el-form-item>
              </div>
              <div class="routing-hints">
                <span>单次转发超时：等待单台外部服务器的上限</span>
                <span>转发总超时：多台外部服务器共享的整体预算，耗尽后回退另一侧</span>
                <span>源 IP：外部 RADIUS 按来源 IP 校验 NAS 时绑定本机出口 IP</span>
              </div>
              <div class="form-actions">
                <el-button type="primary" :loading="failoverSaving" @click="submitFailoverConfig">保存主备配置</el-button>
                <span class="muted action-hint">仅主动 UDP 探测判定在线状态；业务转发失败按指数退避熔断，探测恢复自动复位</span>
              </div>
            </div>

            <div class="surface-card route-health">
              <div class="card-head">
                <div>
                  <div class="card-title">当前可用性</div>
                  <div class="card-sub">主备选择与外部服务器实时健康状态</div>
                </div>
              </div>
              <div class="health-list">
                <div class="health-row">
                  <span class="health-icon blue"><el-icon><Monitor /></el-icon></span>
                  <div class="health-copy">
                    <div class="health-title">内置 RADIUS</div>
                    <div class="health-sub">认证源 · {{ configForm.allow_local ? '本地' : '' }}{{ configForm.allow_local && configForm.allow_ldap ? ' + ' : '' }}{{ configForm.allow_ldap ? 'AD 域' : '' }}{{ !configForm.allow_local && !configForm.allow_ldap ? '未启用' : '' }}</div>
                  </div>
                  <el-tag :type="builtinStateTagType" size="small" effect="plain">{{ builtinStateLabel }}</el-tag>
                </div>
                <div class="health-row">
                  <span class="health-icon teal"><el-icon><Connection /></el-icon></span>
                  <div class="health-copy">
                    <div class="health-title">外部 RADIUS 服务器</div>
                    <div class="health-sub">启用 {{ externalEnabledTotal }} 台 · 在线 {{ externalOnlineTotal }} 台</div>
                  </div>
                  <el-tag :type="externalStateTagType" size="small" effect="plain">{{ externalStateLabel }}</el-tag>
                </div>
              </div>
              <div class="tip-list">
                <div class="tip-item"><span class="tip-bullet"></span><span>探测优先发送 Status-Server，剩余预算内回退合成 Access-Request</span></div>
                <div class="tip-item"><span class="tip-bullet"></span><span>转发失败触发指数退避熔断（5~60 秒），探测成功自动复位</span></div>
                <div class="tip-item"><span class="tip-bullet"></span><span>主备双向回退：内置与外部任一侧不可用时自动切换另一侧</span></div>
              </div>
              <div v-if="priorityExternalServers.length" class="node-preview">
                <div class="node-preview-title">服务器优先级预览</div>
                <div v-for="node in priorityExternalServers" :key="node.id" class="preview-node">
                  <i class="preview-dot" :class="{ online: node.enabled && node.online }"></i>
                  <span class="preview-name">{{ node.name }}</span>
                  <span class="preview-meta">P{{ node.priority }} · {{ externalStatusLabel(node) }}</span>
                  <span class="preview-latency">{{ node.online && node.latency_ms ? node.latency_ms + ' ms' : '-' }}</span>
                </div>
              </div>
            </div>
          </div>

          <!-- 分组区：外部服务器列表，使用浅色工具栏 + 直线型表格 -->
          <div class="table-panel external-table-panel">
            <div class="wb-toolbar table-toolbar">
              <div class="table-heading">
                <div class="card-title">外部 RADIUS 服务器列表 <span class="count-chip">{{ externalServers.length }} 台</span></div>
                <div class="card-sub">按优先级从小到大尝试在线服务器；认证 / 计费请求按实时代理密钥重签转发</div>
              </div>
              <div class="wb-filters">
                <el-input
                  v-model="externalKeyword"
                  class="wb-filter-search"
                  placeholder="搜索名称 / 地址 / 状态"
                  clearable
                  :prefix-icon="Search"
                />
              </div>
            </div>
            <div class="wb-table-wrap external-table-wrap" v-loading="externalLoading">
              <el-table :data="filteredExternalServers" max-height="420">
                <el-table-column prop="name" label="名称" min-width="140" />
                <el-table-column label="地址 / 端口" min-width="200">
                  <template #default="{ row }">
                    <div class="cell-strong">{{ row.host }}</div>
                    <div class="cell-sub">认证 {{ row.auth_port }} / 计费 {{ row.acct_port }}</div>
                  </template>
                </el-table-column>
                <el-table-column prop="priority" label="优先级" width="80" align="center" />
                <el-table-column label="心跳状态" width="104">
                  <template #default="{ row }">
                    <span class="status-badge" :class="!row.enabled ? 'neutral' : row.online ? 'success' : 'danger'">
                      <i></i>{{ externalStatusLabel(row) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="延迟" width="86">
                  <template #default="{ row }">{{ row.online && row.latency_ms ? row.latency_ms + ' ms' : '-' }}</template>
                </el-table-column>
                <el-table-column label="探测方式" width="150">
                  <template #default="{ row }">
                    <el-tag v-if="row.online && row.probe_method" type="info" size="small" effect="plain">
                      {{ probeMethodLabel(row.probe_method) }}
                    </el-tag>
                    <span v-else class="muted">-</span>
                  </template>
                </el-table-column>
                <el-table-column label="最近心跳" min-width="160">
                  <template #default="{ row }">{{ formatTime(row.heartbeat_at) }}</template>
                </el-table-column>
                <el-table-column label="最近错误" min-width="170" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.last_error || '-' }}</template>
                </el-table-column>
                <el-table-column label="状态" width="82">
                  <template #default="{ row }">
                    <el-tag :type="row.enabled ? 'success' : 'info'" size="small" effect="light">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="description" label="描述" min-width="140" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.description || '-' }}</template>
                </el-table-column>
                <el-table-column label="操作" width="180" fixed="right">
                  <template #default="{ row }">
                    <!-- 行操作按钮紧凑排列 -->
                    <div class="row-actions">
                      <el-button link type="primary" :loading="probingId === row.id" @click="handleProbeExternal(row)">探测</el-button>
                      <el-button link type="primary" @click="openEditExternal(row)">编辑</el-button>
                      <el-button link type="danger" @click="handleDeleteExternal(row)">删除</el-button>
                    </div>
                  </template>
                </el-table-column>
                <!-- 空状态统一使用 el-empty -->
                <template #empty>
                  <el-empty description="暂无外部 RADIUS 服务器" :image-size="72" />
                </template>
              </el-table>
            </div>
          </div>
          </div>
        </div>
        <!-- NAS 客户端 -->
        <div v-if="activeTab === 'nas'" class="panel-fill">
          <!-- 工具栏：左侧页签说明与搜索筛选，右侧刷新 / 新增操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">NAS 客户端</h2>
                <p class="section-sub">按来源 IP / NAS-IP-Address 匹配网段（更具体前缀优先），独立密钥优先于全局默认密钥。</p>
              </div>
              <el-input
                v-model="nasKeyword"
                class="wb-filter-search"
                placeholder="搜索名称 / 网段 / 厂商"
                clearable
                :prefix-icon="Search"
              />
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadNasClients">刷新</el-button>
              <el-button type="primary" :icon="Plus" @click="openCreateNas">新增 NAS 客户端</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内直线型表格，去掉斑马纹与空提示文本 -->
          <div class="wb-table-wrap" v-loading="nasLoading">
            <el-table :data="filteredNasClients" height="100%">
                <el-table-column prop="name" label="名称" min-width="150" />
                <el-table-column label="IP / 网段" min-width="160">
                  <template #default="{ row }"><span class="mono-inline">{{ row.ip_cidr }}</span></template>
                </el-table-column>
                <el-table-column label="厂商" width="140">
                  <template #default="{ row }">{{ vendorLabel(row.vendor) }}</template>
                </el-table-column>
                <el-table-column label="共享密钥" width="110">
                  <template #default="{ row }">
                    <el-tag :type="row.has_shared_secret ? 'success' : 'info'" size="small" effect="plain">
                      {{ row.has_shared_secret ? '独立密钥' : '未配置' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="状态" width="90">
                  <template #default="{ row }">
                    <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="description" label="描述" min-width="160">
                  <template #default="{ row }">{{ row.description || '-' }}</template>
                </el-table-column>
                <el-table-column label="操作" width="140" fixed="right">
                  <template #default="{ row }">
                    <!-- 行操作按钮紧凑排列 -->
                    <div class="row-actions">
                      <el-button link type="primary" @click="openEditNas(row)">编辑</el-button>
                      <el-button link type="danger" @click="handleDeleteNas(row)">删除</el-button>
                    </div>
                  </template>
                </el-table-column>
                <!-- 空状态统一使用 el-empty -->
                <template #empty>
                  <el-empty description="暂无 NAS 客户端" :image-size="72" />
                </template>
              </el-table>
            </div>
          <!-- 底部：统计信息 -->
          <div class="wb-footer">
            <span class="wb-footer-info">NAS 客户端列表 · {{ filteredNasClients.length }} / {{ nasClients.length }} 台</span>
          </div>
        </div>

        <!-- 授权策略 -->
        <div v-if="activeTab === 'policies'" class="panel-fill">
          <!-- 工具栏：左侧页签说明与搜索筛选，右侧刷新 / 新增操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">授权策略</h2>
                <p class="section-sub">按优先级从小到大匹配；未命中任何策略时默认拒绝。放行策略可下发权限等级、VLAN、超时与自定义厂商属性。</p>
              </div>
              <el-input
                v-model="policyKeyword"
                class="wb-filter-search"
                placeholder="搜索名称 / 匹配内容 / 备注"
                clearable
                :prefix-icon="Search"
              />
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadPolicies">刷新</el-button>
              <el-button type="primary" :icon="Plus" @click="openCreatePolicy">新增策略</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内直线型表格，去掉斑马纹与空提示文本 -->
          <div class="wb-table-wrap" v-loading="policiesLoading">
            <el-table :data="filteredPolicies" height="100%">
                <el-table-column prop="priority" label="优先级" width="78" align="center" />
                <el-table-column prop="name" label="策略名称" min-width="140" />
                <el-table-column label="匹配方式" width="105">
                  <template #default="{ row }">{{ matchTypeLabel(row.match_type) }}</template>
                </el-table-column>
                <el-table-column label="匹配内容" min-width="140">
                  <template #default="{ row }">{{ row.match_value || '-' }}</template>
                </el-table-column>
                <el-table-column label="动作" width="82">
                  <template #default="{ row }">
                    <el-tag :type="row.action === 'allow' ? 'success' : 'danger'" size="small" effect="plain">
                      {{ row.action === 'allow' ? '放行' : '拒绝' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="权限等级" width="90" align="center">
                  <template #default="{ row }">{{ row.action === 'allow' ? row.privilege : '-' }}</template>
                </el-table-column>
                <el-table-column label="VLAN" width="76" align="center">
                  <template #default="{ row }">{{ row.action === 'allow' && row.vlan_id ? row.vlan_id : '-' }}</template>
                </el-table-column>
                <el-table-column label="超时（会话 / 空闲）" width="160">
                  <template #default="{ row }">
                    {{ row.action === 'allow' ? (row.session_timeout || 0) + ' / ' + (row.idle_timeout || 0) + ' 秒' : '-' }}
                  </template>
                </el-table-column>
                <el-table-column label="自定义属性" width="100">
                  <template #default="{ row }">{{ row.custom_attrs?.length || 0 }} 项</template>
                </el-table-column>
                <el-table-column label="状态" width="82">
                  <template #default="{ row }">
                    <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="remark" label="备注" min-width="130">
                  <template #default="{ row }">{{ row.remark || '-' }}</template>
                </el-table-column>
                <el-table-column label="操作" width="140" fixed="right">
                  <template #default="{ row }">
                    <!-- 行操作按钮紧凑排列 -->
                    <div class="row-actions">
                      <el-button link type="primary" @click="openEditPolicy(row)">编辑</el-button>
                      <el-button link type="danger" @click="handleDeletePolicy(row)">删除</el-button>
                    </div>
                  </template>
                </el-table-column>
                <!-- 空状态统一使用 el-empty -->
                <template #empty>
                  <el-empty description="暂无授权策略" :image-size="72" />
                </template>
              </el-table>
            </div>
          <!-- 底部：统计信息 -->
          <div class="wb-footer">
            <span class="wb-footer-info">策略列表 · {{ filteredPolicies.length }} / {{ policies.length }} 条</span>
          </div>
        </div>

        <!-- 认证测试 -->
        <div v-if="activeTab === 'test'" class="panel-fill">
          <!-- 工具栏：左侧页签说明，右侧刷新 NAS 列表 / 查看审计日志操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">认证测试</h2>
                <p class="section-sub">模拟模式复用内置认证逻辑，真实 UDP 模式验证监听端口、共享密钥、签名校验与当前主备回退完整链路。</p>
              </div>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadNasClients">刷新 NAS 列表</el-button>
              <el-button type="primary" plain :icon="Document" @click="goTab('audit')">查看审计日志</el-button>
            </div>
          </div>

          <!-- 内容区：面板内可滚动测试表单与链路说明 -->
          <div class="wb-body">
          <div class="test-layout">
            <div class="surface-card test-form-card">
              <div class="card-head">
                <div>
                  <div class="card-title">测试参数</div>
                  <div class="card-sub">测试在后台线程 / Celery 执行，结果写入审计日志</div>
                </div>
              </div>
              <el-form ref="testFormRef" :model="testForm" :rules="testRules" label-position="top" class="test-form">
                <div class="mode-picker">
                  <button
                    type="button"
                    class="mode-card"
                    :class="{ active: testForm.test_mode === 'simulate' }"
                    @click="testForm.test_mode = 'simulate'"
                  >
                    <span class="mode-icon"><el-icon><Odometer /></el-icon></span>
                    <span class="mode-copy">
                      <span class="mode-title">模拟内置逻辑</span>
                      <span class="mode-desc">不经过 UDP，直接复用内置认证 / 授权逻辑</span>
                    </span>
                  </button>
                  <button
                    type="button"
                    class="mode-card"
                    :class="{ active: testForm.test_mode === 'udp' }"
                    @click="testForm.test_mode = 'udp'"
                  >
                    <span class="mode-icon"><el-icon><Connection /></el-icon></span>
                    <span class="mode-copy">
                      <span class="mode-title">真实 UDP 测试</span>
                      <span class="mode-desc">发送标准 Access-Request，验证监听端口与主备链路</span>
                    </span>
                  </button>
                </div>
                <div class="muted form-tip mode-tip">
                  {{
                    testForm.test_mode === 'udp'
                      ? '通过本机 RADIUS 监听 UDP 发送标准 Access-Request（PAP + Message-Authenticator），验证共享密钥、端口可达与当前主备转发 / 自动回退完整链路；需独立 RADIUS 服务在线'
                      : '不经过 UDP，直接复用平台内置认证 / 授权逻辑；不验证独立服务进程、监听端口与外部转发链路'
                  }}
                </div>
                <div class="form-grid">
                  <el-form-item label="NAS 客户端（可选）" class="span-2">
                    <el-select v-model="testForm.nas_client_id" clearable placeholder="不选择时按 NAS IP / 全局默认密钥匹配" style="width: 100%">
                      <el-option
                        v-for="item in nasClients"
                        :key="item.id"
                        :label="item.name + ' (' + item.ip_cidr + ' / ' + vendorLabel(item.vendor) + ')'"
                        :value="item.id"
                      />
                    </el-select>
                  </el-form-item>
                  <el-form-item label="用户名" prop="username">
                    <el-input v-model="testForm.username" placeholder="本地用户名或 AD 账号（DOMAIN\user / user@domain）" />
                  </el-form-item>
                  <el-form-item label="密码" prop="password">
                    <el-input v-model="testForm.password" type="password" show-password placeholder="请输入待认证密码" />
                  </el-form-item>
                  <el-form-item label="NAS IP（可选）">
                    <el-input v-model="testForm.nas_ip" placeholder="例如 10.0.0.1" />
                  </el-form-item>
                  <el-form-item label="NAS 标识">
                    <el-input v-model="testForm.nas_identifier" placeholder="NAS-Identifier" />
                  </el-form-item>
                  <el-form-item label="主叫 ID（可选）">
                    <el-input v-model="testForm.calling_station_id" placeholder="Calling-Station-Id" />
                  </el-form-item>
                  <el-form-item label="被叫 ID（可选）">
                    <el-input v-model="testForm.called_station_id" placeholder="Called-Station-Id" />
                  </el-form-item>
                  <el-form-item label="AD 组（可选）" class="span-2">
                    <el-input v-model="testForm.groups" placeholder="留空则 AD 账号自动读取 memberOf；模拟多组用英文逗号分隔" />
                  </el-form-item>
                </div>
                <div class="form-actions">
                  <el-button type="primary" :loading="testSubmitting" @click="submitAuthTest">提交认证测试</el-button>
                  <span class="muted action-hint">
                    {{
                      testForm.test_mode === 'udp'
                        ? '真实 UDP 测试校验 Response Authenticator 后写入「审计日志」'
                        : '模拟测试复用真实 Access-Request 的认证 / 授权逻辑并写入「审计日志」'
                    }}
                  </span>
                </div>
              </el-form>
            </div>

            <div class="surface-card test-guide-card">
              <div class="card-head">
                <div class="guide-head">
                  <span class="guide-icon"><el-icon><Guide /></el-icon></span>
                  <div>
                    <div class="card-title">测试链路说明</div>
                    <div class="card-sub">当前方式：{{ testForm.test_mode === 'udp' ? '真实 UDP 测试' : '模拟内置逻辑' }}</div>
                  </div>
                </div>
                <span class="state-pill" :class="runtimeOnline ? 'ok' : 'off'">
                  <i></i>{{ runtimeOnline ? '服务在线' : '服务离线' }}
                </span>
              </div>
              <div class="step-list">
                <div class="step-item">
                  <span class="step-index">1</span>
                  <div>
                    <div class="step-title">构造标准 Access-Request</div>
                    <div class="step-desc">User-Password 按共享密钥加密；真实 UDP 模式附加 Message-Authenticator 签名。</div>
                  </div>
                </div>
                <div class="step-item">
                  <span class="step-index">2</span>
                  <div>
                    <div class="step-title">{{ testForm.test_mode === 'udp' ? '发送至本机监听端口' : '直接调用内置处理函数' }}</div>
                    <div class="step-desc">
                      {{
                        testForm.test_mode === 'udp'
                          ? '经过当前主备路由、外部代理转发与故障回退完整链路，等待标准 RADIUS 响应。'
                          : '不依赖独立进程与端口，按内置认证源顺序校验并评估授权策略。'
                      }}
                    </div>
                  </div>
                </div>
                <div class="step-item">
                  <span class="step-index">3</span>
                  <div>
                    <div class="step-title">校验响应并写入审计</div>
                    <div class="step-desc">校验 Response Authenticator，记录响应码、授权属性、耗时或失败原因，可在审计日志展开报文详情。</div>
                  </div>
                </div>
              </div>
              <div class="guide-facts">
                <div class="guide-fact"><el-icon><Key /></el-icon><span>按 NAS 客户端匹配独立密钥，未匹配时使用全局默认密钥</span></div>
                <div class="guide-fact"><el-icon><UserFilled /></el-icon><span>支持本地账号或 AD 域账号；选择 NAS 客户端时按厂商下发 VSA</span></div>
                <div class="guide-fact"><el-icon><Timer /></el-icon><span>后台任务异步执行，提交后可在「审计日志」查看最终结果</span></div>
              </div>
            </div>
          </div>
          </div>
        </div>
        <!-- 计费会话 -->
        <div v-if="activeTab === 'sessions'" class="panel-fill">
          <!-- 工具栏：左侧页签说明与筛选条件，右侧刷新会话操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">计费会话</h2>
                <p class="section-sub">记录 NAS 上报的计费开始 / 更新 / 停止报文，维护在线状态、帧 IP、流量与下线原因。</p>
              </div>
              <el-input
                v-model="sessionFilters.q"
                class="wb-filter-search"
                placeholder="搜索用户名 / 会话 ID / NAS / 帧 IP"
                clearable
                :prefix-icon="Search"
                @keyup.enter="searchSessions"
                @clear="searchSessions"
              />
              <el-select v-model="sessionFilters.status" placeholder="会话状态" clearable @change="searchSessions">
                <el-option label="在线" value="active" />
                <el-option label="已停止" value="stopped" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="searchSessions">查询</el-button>
              <el-button :icon="Refresh" @click="resetSessionFilters">重置</el-button>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadSessions()">刷新会话</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内直线型表格，去掉斑马纹与空提示文本 -->
          <div class="wb-table-wrap" v-loading="sessionsLoading">
            <el-table :data="sessions" height="100%">
                <el-table-column type="expand">
                  <template #default="{ row }">
                    <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                  </template>
                </el-table-column>
                <el-table-column prop="session_id" label="会话 ID" min-width="150" />
                <el-table-column prop="username" label="用户名" min-width="115" />
                <el-table-column label="NAS 客户端 / IP" min-width="160">
                  <template #default="{ row }">{{ row.nas_name || '-' }} / {{ row.nas_ip || '-' }}</template>
                </el-table-column>
                <el-table-column prop="framed_ip" label="帧 IP" width="125">
                  <template #default="{ row }">{{ row.framed_ip || '-' }}</template>
                </el-table-column>
                <el-table-column prop="calling_station_id" label="终端 MAC / 主叫" min-width="140">
                  <template #default="{ row }">{{ row.calling_station_id || '-' }}</template>
                </el-table-column>
                <el-table-column label="状态" width="88">
                  <template #default="{ row }">
                    <span class="status-badge" :class="row.status === 'active' ? 'success' : 'neutral'">
                      <i></i>{{ trashLabel(row.status) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="开始时间" min-width="158">
                  <template #default="{ row }">{{ formatTime(row.started_at) }}</template>
                </el-table-column>
                <el-table-column label="最近更新" min-width="158">
                  <template #default="{ row }">{{ formatTime(row.last_update_at) }}</template>
                </el-table-column>
                <el-table-column label="停止时间" min-width="158">
                  <template #default="{ row }">{{ formatTime(row.stopped_at) }}</template>
                </el-table-column>
                <el-table-column label="会话时长" width="96">
                  <template #default="{ row }">{{ row.acct_session_time || 0 }} 秒</template>
                </el-table-column>
                <el-table-column label="入 / 出流量" min-width="150">
                  <template #default="{ row }">{{ formatBytes(row.input_octets) }} / {{ formatBytes(row.output_octets) }}</template>
                </el-table-column>
                <el-table-column prop="terminate_cause" label="下线原因" min-width="125">
                  <template #default="{ row }">{{ row.terminate_cause || '-' }}</template>
                </el-table-column>
                <!-- 空状态统一使用 el-empty -->
                <template #empty>
                  <el-empty description="暂无计费会话" :image-size="72" />
                </template>
              </el-table>
            </div>
          <!-- 底部：左侧统计信息、右侧分页 -->
          <div class="wb-footer">
            <span class="wb-footer-info">会话记录 · 共 {{ formatCount(sessionsTotal) }} 条</span>
            <el-pagination
              v-model:current-page="sessionsPage"
              v-model:page-size="sessionsPageSize"
              :page-sizes="PAGE_SIZE_OPTIONS"
              :total="sessionsTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="() => loadSessions()"
              @size-change="onSessionsSizeChange"
            />
          </div>
        </div>

        <!-- 审计日志 -->
        <div v-if="activeTab === 'audit'" class="panel-fill">
          <!-- 工具栏：左侧页签说明与筛选条件，右侧刷新日志操作 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <div class="tab-heading">
                <h2 class="section-title">审计日志</h2>
                <p class="section-sub">完整记录认证、计费与平台登录事件，展开行可查看报文属性、授权结果与错误详情。</p>
              </div>
              <el-input
                v-model="logFilters.q"
                class="wb-filter-search"
                placeholder="搜索用户名 / NAS / 结果消息"
                clearable
                :prefix-icon="Search"
                @keyup.enter="searchLogs"
                @clear="searchLogs"
              />
              <el-select v-model="logFilters.event_type" placeholder="事件类型" clearable @change="searchLogs">
                <el-option label="认证 / 授权" value="auth" />
                <el-option label="计费" value="accounting" />
                <el-option label="平台登录" value="platform" />
              </el-select>
              <el-select v-model="logFilters.status" placeholder="状态" clearable @change="searchLogs">
                <el-option label="认证通过 / 成功" value="accept" />
                <el-option label="认证拒绝" value="reject" />
                <el-option label="异常 / 失败" value="error" />
                <el-option label="处理中" value="pending" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="searchLogs">查询</el-button>
              <el-button :icon="Refresh" @click="resetLogFilters">重置</el-button>
            </div>
            <div class="wb-actions head-actions">
              <el-button :icon="Refresh" @click="loadAuditLogs()">刷新日志</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内直线型表格，去掉斑马纹与空提示文本 -->
          <div class="wb-table-wrap" v-loading="logsLoading">
            <el-table :data="logs" height="100%">
                <el-table-column type="expand">
                  <template #default="{ row }">
                    <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                  </template>
                </el-table-column>
                <el-table-column label="时间" min-width="162">
                  <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
                </el-table-column>
                <el-table-column label="事件类型" width="98">
                  <template #default="{ row }">{{ eventTypeLabel(row.event_type) }}</template>
                </el-table-column>
                <el-table-column prop="username" label="用户名" min-width="115" />
                <el-table-column label="NAS 客户端" min-width="140">
                  <template #default="{ row }">{{ row.nas_name || '-' }}</template>
                </el-table-column>
                <el-table-column label="状态" width="108">
                  <template #default="{ row }">
                    <el-tag :type="statusTagType(row.status)" size="small" effect="light">{{ statusLabel(row.status) }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="reply_code" label="响应码" width="82" align="center">
                  <template #default="{ row }">{{ row.reply_code ?? '-' }}</template>
                </el-table-column>
                <el-table-column prop="reply_message" label="结果消息" min-width="200" show-overflow-tooltip />
                <el-table-column prop="nas_ip" label="NAS IP" width="125">
                  <template #default="{ row }">{{ row.nas_ip || '-' }}</template>
                </el-table-column>
                <el-table-column prop="session_id" label="会话 ID" min-width="130">
                  <template #default="{ row }">{{ row.session_id || '-' }}</template>
                </el-table-column>
                <el-table-column prop="created_by" label="发起人" width="100">
                  <template #default="{ row }">{{ row.created_by || '-' }}</template>
                </el-table-column>
                <!-- 空状态统一使用 el-empty -->
                <template #empty>
                  <el-empty description="暂无认证审计日志" :image-size="72" />
                </template>
              </el-table>
            </div>
          <!-- 底部：左侧统计信息、右侧分页 -->
          <div class="wb-footer">
            <span class="wb-footer-info">事件记录 · 共 {{ formatCount(logsTotal) }} 条</span>
            <el-pagination
              v-model:current-page="logsPage"
              v-model:page-size="logsPageSize"
              :page-sizes="LOG_PAGE_SIZE_OPTIONS"
              :total="logsTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="() => loadAuditLogs()"
              @size-change="onLogsSizeChange"
            />
          </div>
        </div>
      </section>
    </div>
    </div>

    <el-dialog
      v-model="nasDialogVisible"
      width="580px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="radius-dialog"
    >
      <template #header>
        <div class="dialog-heading">
          <span class="dialog-symbol blue"><el-icon><Link /></el-icon></span>
          <div>
            <div class="dialog-heading-title">{{ nasForm.id ? '编辑 NAS 客户端' : '新增 NAS 客户端' }}</div>
            <div class="dialog-heading-sub">按来源 IP / 网段匹配 NAS 并配置独立共享密钥</div>
          </div>
        </div>
      </template>
      <el-form ref="nasFormRef" :model="nasForm" :rules="nasRules" label-width="110px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="nasForm.name" placeholder="例如 核心交换机 / A 栋接入网段" />
        </el-form-item>
        <el-form-item label="IP / 网段" prop="ip_cidr">
          <el-input v-model="nasForm.ip_cidr" placeholder="单台 IP 或 CIDR 网段，例如 10.0.0.1 / 10.0.0.0/24" />
        </el-form-item>
        <el-form-item label="厂商">
          <el-select v-model="nasForm.vendor" style="width: 100%">
            <el-option v-for="item in vendorOptions" :key="item.value" :label="item.label" :value="item.value" />
          </el-select>
        </el-form-item>
        <el-form-item label="共享密钥" :required="!nasForm.id">
          <el-input
            v-model="nasForm.shared_secret"
            type="password"
            show-password
            :placeholder="nasForm.id && nasHasSecret ? '留空表示保持原密钥' : '请输入独立共享密钥'"
          />
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="nasForm.enabled" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="nasForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="nasDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="nasSaving" @click="submitNas">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="policyDialogVisible"
      width="660px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="radius-dialog"
    >
      <template #header>
        <div class="dialog-heading">
          <span class="dialog-symbol teal"><el-icon><Setting /></el-icon></span>
          <div>
            <div class="dialog-heading-title">{{ policyForm.id ? '编辑授权策略' : '新增授权策略' }}</div>
            <div class="dialog-heading-sub">优先级越小越先匹配，未命中任何策略时默认拒绝</div>
          </div>
        </div>
      </template>
      <el-form ref="policyFormRef" :model="policyForm" :rules="policyRules" label-width="120px">
        <el-form-item label="策略名称" prop="name">
          <el-input v-model="policyForm.name" placeholder="请输入策略名称" />
        </el-form-item>
        <el-form-item label="优先级">
          <el-input-number v-model="policyForm.priority" :min="1" :max="9999" controls-position="right" />
          <span class="ml-6 muted">数值越小越先匹配</span>
        </el-form-item>
        <el-form-item label="匹配方式">
          <el-select v-model="policyForm.match_type" style="width: 100%">
            <el-option label="全部用户" value="all" />
            <el-option label="按用户名" value="user" />
            <el-option label="按 AD 组" value="group" />
            <el-option label="按平台角色" value="role" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="policyForm.match_type !== 'all'" label="匹配内容" required>
          <el-input
            v-model="policyForm.match_value"
            :placeholder="
              policyForm.match_type === 'user'
                ? '用户名，不区分大小写'
                : policyForm.match_type === 'group'
                  ? 'AD 组名或 DN，例如 Network-Admins'
                  : '平台角色：admin / approver / viewer'
            "
          />
        </el-form-item>
        <el-form-item label="授权动作">
          <el-radio-group v-model="policyForm.action">
            <el-radio value="allow">放行</el-radio>
            <el-radio value="deny">拒绝</el-radio>
          </el-radio-group>
        </el-form-item>
        <template v-if="policyForm.action === 'allow'">
          <el-form-item label="权限等级">
            <el-input-number v-model="policyForm.privilege" :min="0" :max="15" controls-position="right" />
            <span class="ml-6 muted">0-15，按 NAS 厂商映射为 Cisco / 华为 / H3C 等 VSA 或 Exec-Privilege</span>
          </el-form-item>
          <el-form-item label="动态 VLAN">
            <el-input-number v-model="policyForm.vlan_id" :min="0" :max="4094" controls-position="right" />
            <span class="ml-6 muted">0 表示不下发；&gt;0 下发 RFC 3580 标准 Tunnel 属性</span>
          </el-form-item>
          <el-form-item label="Filter-Id">
            <el-input v-model="policyForm.filter_id" placeholder="标准属性 Filter-Id (11)，留空不下发" />
          </el-form-item>
          <el-form-item label="会话 / 空闲超时">
            <el-input-number v-model="policyForm.session_timeout" :min="0" :max="86400" controls-position="right" />
            <span class="ml-6 muted">Session-Timeout 秒</span>
            <el-input-number v-model="policyForm.idle_timeout" :min="0" :max="86400" controls-position="right" style="margin-left: 16px" />
            <span class="ml-6 muted">Idle-Timeout 秒</span>
          </el-form-item>
          <el-form-item label="自定义厂商属性">
            <el-input
              v-model="policyForm.custom_attrs_text"
              type="textarea"
              :rows="4"
              placeholder='数组格式，例如 [{"vendor": 4881, "attr": 1, "type": "string", "value": "shell:priv-lvl=15"}]；vendor=0 表示标准属性'
            />
            <div class="muted form-tip">type 支持 string / integer / ipaddr，用于未知或特殊厂商属性覆盖（如锐捷）。</div>
          </el-form-item>
        </template>
        <el-form-item label="启用">
          <el-switch v-model="policyForm.enabled" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="policyForm.remark" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="policyDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="policySaving" @click="submitPolicy">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="externalDialogVisible"
      width="580px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="radius-dialog"
    >
      <template #header>
        <div class="dialog-heading">
          <span class="dialog-symbol amber"><el-icon><Connection /></el-icon></span>
          <div>
            <div class="dialog-heading-title">{{ externalForm.id ? '编辑外部 RADIUS 服务器' : '新增外部 RADIUS 服务器' }}</div>
            <div class="dialog-heading-sub">配置主备代理目标，按优先级与在线状态转发认证 / 计费请求</div>
          </div>
        </div>
      </template>
      <el-form ref="externalFormRef" :model="externalForm" :rules="externalRules" label-width="120px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="externalForm.name" placeholder="例如 总部 RADIUS / 灾备 RADIUS" />
        </el-form-item>
        <el-form-item label="服务器地址" prop="host">
          <el-input v-model="externalForm.host" placeholder="外部 RADIUS IP 或域名" />
        </el-form-item>
        <el-form-item label="认证 / 计费端口">
          <el-input-number v-model="externalForm.auth_port" :min="1" :max="65535" controls-position="right" />
          <span class="ml-6 muted">认证 UDP</span>
          <el-input-number v-model="externalForm.acct_port" :min="1" :max="65535" controls-position="right" style="margin-left: 16px" />
          <span class="ml-6 muted">计费 UDP</span>
        </el-form-item>
        <el-form-item label="共享密钥" :required="!externalForm.id">
          <el-input
            v-model="externalForm.shared_secret"
            type="password"
            show-password
            :placeholder="externalForm.id && externalHasSecret ? '已配置，留空表示保持原密钥' : '请输入与外部 RADIUS 约定的共享密钥'"
          />
        </el-form-item>
        <el-form-item label="优先级">
          <el-input-number v-model="externalForm.priority" :min="1" :max="9999" controls-position="right" />
          <span class="ml-6 muted">数值越小越优先</span>
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="externalForm.enabled" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="externalForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="externalDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="externalSaving" @click="submitExternal">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>
<style scoped>
.radius-page {
  display: flex;
  flex-direction: column;
  gap: 10px;
  overflow: hidden;
  --r-blue: #3b82f6;
  --r-teal: #0d9488;
  --r-amber: #d97706;
  --r-violet: #7c3aed;
  --r-rose: #e11d48;
}

/* ---------- 顶部状态 Hero ---------- */
.hero-card {
  position: relative;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 16px 20px;
  border-radius: 16px;
  overflow: hidden;
  color: #fff;
  background:
    radial-gradient(circle at 88% -30%, rgba(93, 178, 255, 0.42), transparent 46%),
    radial-gradient(circle at 8% 130%, rgba(45, 212, 191, 0.22), transparent 44%),
    linear-gradient(118deg, #14243f 0%, #1a3c69 52%, #1c5878 100%);
  box-shadow: 0 10px 26px rgba(15, 35, 68, 0.18);
}

.hero-card::after {
  content: '';
  position: absolute;
  inset: 0;
  pointer-events: none;
  background-image:
    linear-gradient(rgba(255, 255, 255, 0.045) 1px, transparent 1px),
    linear-gradient(90deg, rgba(255, 255, 255, 0.045) 1px, transparent 1px);
  background-size: 28px 28px;
  mask-image: linear-gradient(90deg, transparent, rgba(0, 0, 0, 0.75));
}

.hero-copy,
.hero-side {
  position: relative;
  z-index: 1;
}

.hero-copy {
  min-width: 0;
  flex: 1 1 520px;
}

.hero-eyebrow {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.16);
  background: rgba(255, 255, 255, 0.08);
  font-size: 11px;
  letter-spacing: 0.08em;
  color: rgba(255, 255, 255, 0.82);
}

.hero-pulse {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #4ade80;
  box-shadow: 0 0 0 3px rgba(74, 222, 128, 0.2);
}

.hero-pulse.offline {
  background: #94a3b8;
  box-shadow: 0 0 0 3px rgba(148, 163, 184, 0.18);
}

.hero-card h1 {
  margin: 8px 0 4px;
  font-size: 22px;
  font-weight: 700;
  line-height: 1.3;
  letter-spacing: 0.01em;
}

.hero-desc {
  margin: 0;
  max-width: 780px;
  font-size: 12px;
  line-height: 1.7;
  color: rgba(226, 238, 255, 0.78);
}

.hero-chips {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

.hero-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.1);
  border: 1px solid rgba(255, 255, 255, 0.12);
  font-size: 11px;
  color: rgba(240, 247, 255, 0.9);
  white-space: nowrap;
}

.chip-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #4ade80;
}

.chip-dot.off {
  background: #94a3b8;
}

.hero-side {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-left: auto;
}

.hero-live {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 7px 11px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.09);
  border: 1px solid rgba(255, 255, 255, 0.14);
}

.hero-live-orb {
  width: 32px;
  height: 32px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 16px;
  color: #4ade80;
  background: rgba(74, 222, 128, 0.14);
}

.hero-live-orb.offline {
  color: #cbd5e1;
  background: rgba(203, 213, 225, 0.12);
}

.hero-live-label {
  font-size: 11px;
  color: rgba(226, 238, 255, 0.68);
}

.hero-live-value {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.35;
}

.hero-buttons {
  display: flex;
  align-items: center;
  gap: 8px;
}

.hero-card :deep(.hero-btn) {
  height: 34px;
  padding: 0 13px;
  border-radius: 9px;
  border: 1px solid rgba(255, 255, 255, 0.22);
  background: rgba(255, 255, 255, 0.1);
  color: #fff;
}

.hero-card :deep(.hero-btn:hover) {
  background: rgba(255, 255, 255, 0.18);
  border-color: rgba(255, 255, 255, 0.35);
  color: #fff;
}

.hero-card :deep(.hero-btn.primary-btn) {
  background: #fff;
  border-color: #fff;
  color: #17345f;
  font-weight: 600;
}

.hero-card :deep(.hero-btn.primary-btn:hover) {
  background: #eaf3ff;
  border-color: #fff;
  color: #17345f;
}

/* ---------- 工作区：左侧导航 + 右侧面板 ---------- */
.workspace {
  flex: 1;
  min-height: 0;
  display: flex;
  gap: 10px;
}

.nav-rail {
  width: 212px;
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 9px;
  overflow-y: auto;
  border-radius: 14px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03), 0 8px 24px rgba(15, 23, 42, 0.04);
}

.nav-caption {
  padding: 8px 8px 3px;
  font-size: 11px;
  letter-spacing: 0.08em;
  color: var(--el-text-color-placeholder);
}

.nav-item {
  position: relative;
  width: 100%;
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 8px 9px;
  border: 0;
  border-radius: 10px;
  background: transparent;
  color: var(--el-text-color-regular);
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  transition: background 0.18s ease, color 0.18s ease, box-shadow 0.18s ease;
}

.nav-item:hover {
  background: var(--el-fill-color-light);
}

.nav-item.active {
  color: #fff;
  background: linear-gradient(120deg, var(--el-color-primary), var(--el-color-primary-light-3));
  box-shadow: 0 6px 14px rgba(64, 158, 255, 0.26);
}

.nav-icon {
  width: 28px;
  height: 28px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 8px;
  font-size: 15px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color);
}

.nav-item.active .nav-icon {
  color: #fff;
  background: rgba(255, 255, 255, 0.18);
}

.nav-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.nav-label {
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

.nav-desc {
  font-size: 11px;
  line-height: 1.35;
  color: var(--el-text-color-placeholder);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.nav-item.active .nav-desc {
  color: rgba(255, 255, 255, 0.82);
}

.nav-badge {
  margin-left: auto;
  min-width: 20px;
  height: 18px;
  padding: 0 6px;
  display: grid;
  place-items: center;
  border-radius: 999px;
  background: var(--el-fill-color-dark);
  color: var(--el-text-color-secondary);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}

.nav-item.active .nav-badge {
  background: rgba(255, 255, 255, 0.22);
  color: #fff;
}

.nav-live-dot {
  width: 8px;
  height: 8px;
  margin-left: auto;
  border-radius: 50%;
  background: #22c55e;
  box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.16);
}

.nav-live-dot.off {
  background: #94a3b8;
  box-shadow: none;
}

.nav-foot {
  margin-top: auto;
  padding: 10px 8px 3px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.nav-foot-label {
  margin-bottom: 4px;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

.nav-foot-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 2px 0;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.nav-foot-row b {
  font-weight: 600;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}

.panel-area {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

.panel-scroll {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 11px;
  padding-right: 2px;
  overflow-y: auto;
}

.panel-fill {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.section-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.section-title {
  margin: 0;
  font-size: 17px;
  font-weight: 650;
  color: var(--el-text-color-primary);
}

.section-sub {
  margin: 4px 0 0;
  max-width: 820px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}

.head-actions,
.table-tools {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

/* ---------- 通用卡片 ---------- */
.surface-card {
  padding: 14px;
  border-radius: 14px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03), 0 8px 24px rgba(15, 23, 42, 0.04);
}

.card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.card-title {
  font-size: 14px;
  font-weight: 650;
  color: var(--el-text-color-primary);
}

.card-sub {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.state-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
}

.state-pill i {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.state-pill.ok {
  color: #15803d;
  background: #dcfce7;
}

.state-pill.off {
  color: #64748b;
  background: #f1f5f9;
}

.count-chip {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--el-fill-color);
  color: var(--el-text-color-secondary);
  font-size: 11px;
  font-weight: 400;
  vertical-align: 1px;
}

/* ---------- 运行总览 ---------- */
.overview-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.metric-card {
  position: relative;
  display: flex;
  gap: 11px;
  padding: 13px 13px 12px 16px;
  border-radius: 14px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03), 0 8px 22px rgba(15, 23, 42, 0.035);
  overflow: hidden;
}

.metric-card::before {
  content: '';
  position: absolute;
  left: 0;
  top: 14px;
  bottom: 14px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: var(--accent);
}

.accent-blue { --accent: var(--r-blue); --accent-soft: rgba(59, 130, 246, 0.12); }
.accent-teal { --accent: var(--r-teal); --accent-soft: rgba(13, 148, 136, 0.12); }
.accent-amber { --accent: var(--r-amber); --accent-soft: rgba(217, 119, 6, 0.12); }
.accent-violet { --accent: var(--r-violet); --accent-soft: rgba(124, 58, 237, 0.12); }

.metric-icon {
  width: 38px;
  height: 38px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 11px;
  font-size: 18px;
  color: var(--accent);
  background: var(--accent-soft);
}

.metric-body {
  flex: 1;
  min-width: 0;
}

.metric-label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.metric-value {
  margin-top: 1px;
  font-size: 24px;
  font-weight: 700;
  line-height: 1.25;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.01em;
}

.metric-value small {
  font-size: 13px;
  font-weight: 500;
  color: var(--el-text-color-secondary);
}

.metric-sub {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 9px;
  margin-top: 4px;
  font-size: 11px;
  line-height: 1.55;
  color: var(--el-text-color-secondary);
}

.metric-progress {
  height: 5px;
  margin-top: 8px;
  border-radius: 999px;
  background: var(--el-fill-color);
  overflow: hidden;
}

.metric-progress span {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--accent);
  transition: width 0.3s ease;
}

.metric-caption {
  margin-top: 4px;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
  line-height: 1.45;
}

.overview-main-row {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.85fr);
  gap: 10px;
  align-items: stretch;
}

.route-card,
.activity-card {
  min-width: 0;
}

.route-map {
  display: grid;
  grid-template-columns: minmax(118px, 0.9fr) 22px minmax(150px, 0.95fr) 22px minmax(0, 1.15fr);
  align-items: center;
  gap: 4px;
  margin-top: 2px;
}

.route-node {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 10px 11px;
  border-radius: 12px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-extra-light);
  min-height: 92px;
}

.route-node.proxy-node {
  border-color: transparent;
  background: linear-gradient(135deg, #eff6ff, #ecfeff);
}

.node-icon {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 9px;
  font-size: 15px;
  color: #fff;
  background: #475569;
}

.proxy-node .node-icon {
  background: linear-gradient(135deg, var(--el-color-primary), #0ea5e9);
}

.node-copy {
  min-width: 0;
}

.node-title {
  font-size: 12px;
  font-weight: 650;
  color: var(--el-text-color-primary);
  line-height: 1.4;
}

.node-sub {
  margin-top: 2px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--el-text-color-secondary);
}

.node-ports {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.node-ports span {
  padding: 2px 6px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.72);
  border: 1px solid var(--el-border-color-lighter);
  font-size: 10px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.route-arrow {
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--el-text-color-placeholder);
  font-size: 16px;
}

.route-branches {
  display: flex;
  flex-direction: column;
  gap: 7px;
  min-width: 0;
}

.branch-card {
  padding: 8px 10px;
  border-radius: 11px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  transition: border-color 0.18s ease, box-shadow 0.18s ease, opacity 0.18s ease;
}

.branch-card.is-primary {
  border-color: var(--el-color-primary-light-5);
  box-shadow: 0 0 0 2px var(--el-color-primary-light-9);
}

.branch-card.is-unavailable {
  opacity: 0.72;
}

.branch-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.branch-role {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--el-text-color-secondary);
}

.branch-title {
  margin-top: 3px;
  font-size: 12px;
  font-weight: 650;
  color: var(--el-text-color-primary);
}

.branch-desc {
  margin-top: 1px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--el-text-color-secondary);
}

.route-foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.foot-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border-radius: 999px;
  background: var(--el-fill-color-light);
  font-size: 11px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.foot-link {
  margin-left: auto;
  font-size: 12px;
}

.activity-card {
  display: flex;
  flex-direction: column;
}

.activity-list {
  display: flex;
  flex-direction: column;
  max-height: 264px;
  overflow-y: auto;
  margin-right: -4px;
  padding-right: 4px;
}

.activity-item {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
}

.activity-item:first-child {
  padding-top: 2px;
}

.activity-item:last-child {
  border-bottom: 0;
  padding-bottom: 2px;
}

.activity-mark {
  width: 26px;
  height: 26px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 8px;
  font-size: 14px;
  color: #16a34a;
  background: rgba(22, 163, 74, 0.1);
}

.activity-mark.mark-danger {
  color: #dc2626;
  background: rgba(220, 38, 38, 0.1);
}

.activity-mark.mark-warning {
  color: #d97706;
  background: rgba(217, 119, 6, 0.12);
}

.activity-main {
  flex: 1;
  min-width: 0;
}

.activity-title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-primary);
}

.activity-msg {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-regular);
  word-break: break-word;
}

.activity-meta {
  margin-top: 2px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--el-text-color-placeholder);
}

.empty-block {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  min-height: 150px;
  padding: 18px;
  border-radius: 12px;
  background: var(--el-fill-color-extra-light);
  font-size: 12px;
  color: var(--el-text-color-secondary);
  text-align: center;
}

.empty-block .el-icon {
  font-size: 24px;
  color: var(--el-text-color-placeholder);
}

.resource-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.resource-card {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 12px 13px;
  border-radius: 14px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.03);
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  transition: transform 0.18s ease, border-color 0.18s ease, box-shadow 0.18s ease;
}

.resource-card:hover {
  transform: translateY(-1px);
  border-color: var(--el-color-primary-light-5);
  box-shadow: 0 8px 18px rgba(15, 23, 42, 0.06);
}

.res-icon {
  width: 36px;
  height: 36px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 11px;
  font-size: 17px;
}

.res-blue { color: var(--r-blue); background: rgba(59, 130, 246, 0.12); }
.res-teal { color: var(--r-teal); background: rgba(13, 148, 136, 0.12); }
.res-amber { color: var(--r-amber); background: rgba(217, 119, 6, 0.12); }
.res-violet { color: var(--r-violet); background: rgba(124, 58, 237, 0.12); }

.res-copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.res-label {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.res-value {
  font-size: 20px;
  font-weight: 700;
  line-height: 1.3;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}

.res-sub {
  font-size: 11px;
  line-height: 1.45;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.res-arrow {
  margin-left: auto;
  flex-shrink: 0;
  color: var(--el-text-color-placeholder);
}
/* ---------- 内置服务 ---------- */
.server-grid {
  display: grid;
  grid-template-columns: minmax(0, 0.95fr) minmax(0, 1.05fr);
  gap: 11px;
  align-items: start;
}

.runtime-banner {
  display: flex;
  align-items: center;
  gap: 11px;
  margin-bottom: 10px;
  padding: 11px 12px;
  border-radius: 12px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-extra-light);
}

.runtime-banner.ok {
  border-color: rgba(34, 197, 94, 0.24);
  background: linear-gradient(135deg, rgba(34, 197, 94, 0.1), rgba(20, 184, 166, 0.05));
}

.runtime-orb {
  width: 38px;
  height: 38px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 50%;
  font-size: 17px;
  color: var(--el-color-primary);
  background: #fff;
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.08);
}

.runtime-banner.ok .runtime-orb {
  color: #16a34a;
}

.runtime-banner-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.runtime-banner-sub {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.reload-warn {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  margin-bottom: 10px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid #fde68a;
  background: #fffbeb;
  color: #92400e;
  font-size: 12px;
  line-height: 1.5;
}

.reload-warn .el-icon {
  margin-top: 2px;
  flex-shrink: 0;
}

.runtime-info-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 7px;
  margin-bottom: 9px;
}

.info-cell {
  min-width: 0;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-extra-light);
}

.info-cell label {
  display: block;
  margin-bottom: 2px;
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.info-cell span {
  display: block;
  font-size: 12px;
  font-weight: 550;
  line-height: 1.45;
  color: var(--el-text-color-primary);
  word-break: break-all;
}

.metric-grid.compact {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 7px;
}

.mini-metric {
  padding: 9px 11px;
  border-radius: 10px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-bg-color);
}

.mini-metric-title {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.mini-metric-value {
  margin: 1px 0;
  font-size: 20px;
  font-weight: 700;
  line-height: 1.35;
  color: var(--el-text-color-primary);
  font-variant-numeric: tabular-nums;
}

.mini-metric-sub {
  font-size: 11px;
  line-height: 1.55;
  color: var(--el-text-color-secondary);
}

.form-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
}

.form-grid.cols-3 {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

.form-grid .span-2 {
  grid-column: span 2;
}

.form-grid .span-3 {
  grid-column: span 3;
}

.config-form :deep(.el-form-item),
.test-form :deep(.el-form-item) {
  margin-bottom: 11px;
}

.config-form :deep(.el-form-item__label),
.test-form :deep(.el-form-item__label) {
  padding-bottom: 4px;
  font-size: 12px;
  line-height: 1.4;
  color: var(--el-text-color-regular);
}

.switch-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 9px;
  min-height: 32px;
}

.switch-line .muted {
  font-size: 12px;
}

.form-tip {
  width: 100%;
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.55;
}

.form-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 2px;
  padding-top: 10px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.action-hint {
  font-size: 12px;
  line-height: 1.5;
}

/* ---------- 外部 RADIUS 服务器与主备路由 ---------- */
.routing-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(0, 0.8fr);
  gap: 11px;
  align-items: stretch;
}

.source-picker {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 9px;
  margin-bottom: 12px;
}

.source-card {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 10px 11px;
  border: 1px solid var(--el-border-color);
  border-radius: 12px;
  background: var(--el-bg-color);
  color: inherit;
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.18s ease, background 0.18s ease, box-shadow 0.18s ease;
}

.source-card:hover {
  border-color: var(--el-color-primary-light-5);
}

.source-card.active {
  border-color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  box-shadow: 0 0 0 1px var(--el-color-primary-light-7);
}

.source-radio {
  width: 16px;
  height: 16px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 50%;
  border: 1.5px solid var(--el-border-color-darker);
}

.source-card.active .source-radio {
  border-color: var(--el-color-primary);
}

.source-radio i {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: transparent;
}

.source-card.active .source-radio i {
  background: var(--el-color-primary);
}

.source-copy {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.source-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.source-desc {
  font-size: 11px;
  line-height: 1.4;
  color: var(--el-text-color-secondary);
}

.source-card .el-tag {
  margin-left: auto;
  flex-shrink: 0;
}

.routing-hints {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin: 0 0 8px;
  padding: 8px 10px;
  border-radius: 9px;
  background: var(--el-fill-color-extra-light);
  font-size: 11px;
  line-height: 1.55;
  color: var(--el-text-color-secondary);
}

.health-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.health-row {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 8px 10px;
  border-radius: 10px;
  border: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-extra-light);
}

.health-icon {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 9px;
  font-size: 15px;
}

.health-icon.blue {
  color: var(--r-blue);
  background: rgba(59, 130, 246, 0.12);
}

.health-icon.teal {
  color: var(--r-teal);
  background: rgba(13, 148, 136, 0.12);
}

.health-copy {
  flex: 1;
  min-width: 0;
}

.health-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  line-height: 1.4;
}

.health-sub {
  margin-top: 1px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--el-text-color-secondary);
}

.tip-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 10px;
}

.tip-item {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--el-text-color-secondary);
}

.tip-bullet {
  width: 5px;
  height: 5px;
  flex-shrink: 0;
  margin-top: 6px;
  border-radius: 50%;
  background: var(--el-color-primary);
}

.node-preview {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.node-preview-title {
  margin-bottom: 3px;
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

.preview-node {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 4px 0;
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.preview-dot {
  width: 7px;
  height: 7px;
  flex-shrink: 0;
  border-radius: 50%;
  background: #cbd5e1;
}

.preview-dot.online {
  background: #22c55e;
}

.preview-name {
  font-weight: 550;
  color: var(--el-text-color-primary);
}

.preview-meta {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.preview-latency {
  margin-left: auto;
  font-size: 11px;
  color: var(--el-text-color-secondary);
  font-variant-numeric: tabular-nums;
}

/* ---------- 认证测试 ---------- */
.test-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.85fr);
  gap: 11px;
  align-items: start;
}

.mode-picker {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 9px;
}

.mode-card {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 10px 11px;
  border: 1px solid var(--el-border-color);
  border-radius: 12px;
  background: var(--el-bg-color);
  color: inherit;
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.18s ease, background 0.18s ease, box-shadow 0.18s ease;
}

.mode-card:hover {
  border-color: var(--el-color-primary-light-5);
}

.mode-card.active {
  border-color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  box-shadow: 0 0 0 1px var(--el-color-primary-light-7);
}

.mode-icon {
  width: 30px;
  height: 30px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 9px;
  font-size: 15px;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color);
}

.mode-card.active .mode-icon {
  color: var(--el-color-primary);
  background: rgba(64, 158, 255, 0.14);
}

.mode-copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.mode-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
}

.mode-desc {
  margin-top: 2px;
  font-size: 11px;
  line-height: 1.45;
  color: var(--el-text-color-secondary);
}

.mode-tip {
  margin: 8px 0 12px;
  padding: 8px 10px;
  border-radius: 9px;
  background: var(--el-fill-color-extra-light);
}

.guide-head {
  display: flex;
  align-items: center;
  gap: 9px;
}

.guide-icon {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 10px;
  font-size: 16px;
  color: var(--el-color-primary);
  background: rgba(64, 158, 255, 0.12);
}

.step-list {
  display: flex;
  flex-direction: column;
  margin-top: 2px;
}

.step-item {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 8px 0;
  border-bottom: 1px dashed var(--el-border-color-lighter);
}

.step-index {
  width: 21px;
  height: 21px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 50%;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  font-size: 11px;
  font-weight: 600;
}

.step-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  line-height: 1.5;
}

.step-desc {
  margin-top: 1px;
  font-size: 11px;
  line-height: 1.55;
  color: var(--el-text-color-secondary);
}

.guide-facts {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 10px;
}

.guide-fact {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.guide-fact .el-icon {
  margin-top: 2px;
  flex-shrink: 0;
  color: var(--el-color-primary);
}

/* ---------- 表格区 ---------- */
.table-card {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 0;
  overflow: hidden;
}

.table-card .card-head {
  align-items: center;
  padding: 11px 14px 10px;
  margin-bottom: 0;
}

.table-card > .table-wrap {
  flex: 1;
  min-height: 0;
}

.table-card > .pagination {
  flex-shrink: 0;
  margin-top: 0;
  padding: 8px 14px 10px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.external-table-card {
  flex: 0 0 auto;
  min-height: 0;
}

.external-table-card > .table-wrap {
  flex: none;
  overflow: visible;
}

.external-table-card > .table-wrap > .el-table {
  height: auto;
}

.surface-card :deep(.el-table) {
  --el-table-border-color: var(--el-border-color-lighter);
  --el-table-header-bg-color: var(--el-fill-color-light);
  font-size: 12px;
}

.surface-card :deep(.el-table th.el-table__cell) {
  font-weight: 600;
  color: var(--el-text-color-regular);
}

.surface-card :deep(.el-table .el-table__cell) {
  padding: 7px 0;
}

.surface-card :deep(.el-table__expanded-cell) {
  padding: 4px 8px 10px;
}

.cell-strong {
  font-weight: 550;
  color: var(--el-text-color-primary);
  line-height: 1.45;
}

.cell-sub {
  margin-top: 1px;
  font-size: 11px;
  line-height: 1.4;
  color: var(--el-text-color-secondary);
}

.mono-inline {
  font-family: Consolas, Monaco, 'Courier New', monospace;
  font-size: 12px;
  color: var(--el-text-color-primary);
}

.status-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  white-space: nowrap;
  color: var(--el-text-color-secondary);
}

.status-badge i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}

.status-badge.success {
  color: #15803d;
}

.status-badge.danger {
  color: #dc2626;
}

.status-badge.warning {
  color: #b45309;
}

.status-badge.neutral {
  color: #64748b;
}

.filter-tools {
  justify-content: flex-end;
}

.ml-6 {
  margin-left: 6px;
}

.detail-json {
  margin: 4px 10px;
  padding: 10px 12px;
  max-height: 260px;
  overflow: auto;
  border-radius: 8px;
  background: #0f172a;
  color: #e2e8f0;
  font-family: Consolas, Monaco, 'Courier New', monospace;
  font-size: 12px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-all;
}

/* ---------- 弹窗头部 ---------- */
.dialog-heading {
  display: flex;
  align-items: center;
  gap: 11px;
  padding-right: 22px;
}

.dialog-symbol {
  width: 36px;
  height: 36px;
  flex-shrink: 0;
  display: grid;
  place-items: center;
  border-radius: 11px;
  font-size: 17px;
  color: #fff;
  box-shadow: 0 6px 14px rgba(64, 158, 255, 0.22);
}

.dialog-symbol.blue { background: linear-gradient(135deg, #3b82f6, #60a5fa); box-shadow: 0 6px 14px rgba(59, 130, 246, 0.24); }
.dialog-symbol.teal { background: linear-gradient(135deg, #0d9488, #2dd4bf); box-shadow: 0 6px 14px rgba(13, 148, 136, 0.24); }
.dialog-symbol.amber { background: linear-gradient(135deg, #d97706, #fbbf24); box-shadow: 0 6px 14px rgba(217, 119, 6, 0.24); }

.dialog-heading-title {
  font-size: 16px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--el-text-color-primary);
}

.dialog-heading-sub {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

:global(.radius-dialog) {
  border-radius: 14px;
  overflow: hidden;
}

:global(.radius-dialog .el-dialog__header) {
  padding: 15px 20px 10px;
  margin-right: 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

:global(.radius-dialog .el-dialog__body) {
  padding: 12px 20px 4px;
}

:global(.radius-dialog .el-dialog__footer) {
  padding: 8px 20px 14px;
  border-top: 1px solid var(--el-border-color-lighter);
}

/* ---------- 响应式适配 ---------- */
@media (max-width: 1180px) {
  .overview-metrics,
  .resource-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .overview-main-row,
  .server-grid,
  .routing-layout,
  .test-layout {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 960px) {
  .workspace {
    flex-direction: column;
  }
  .nav-rail {
    width: auto;
    flex-direction: row;
    align-items: center;
    overflow-x: auto;
    overflow-y: hidden;
    padding: 6px;
    gap: 4px;
  }
  .nav-caption,
  .nav-foot {
    display: none;
  }
  .nav-item {
    width: auto;
    flex-shrink: 0;
    padding: 7px 10px;
  }
  .nav-desc {
    display: none;
  }
  .nav-icon {
    width: 24px;
    height: 24px;
    font-size: 14px;
  }
  .route-map {
    grid-template-columns: 1fr;
  }
  .route-arrow {
    height: 18px;
    transform: rotate(90deg);
  }
  .route-node {
    min-height: 0;
  }
  .filter-tools {
    justify-content: flex-start;
  }
}

@media (max-width: 640px) {
  .hero-card {
    padding: 14px;
  }
  .hero-card h1 {
    font-size: 18px;
  }
  .hero-side {
    width: 100%;
    margin-left: 0;
    justify-content: space-between;
  }
  .overview-metrics,
  .resource-grid,
  .runtime-info-grid,
  .metric-grid.compact,
  .source-picker,
  .mode-picker {
    grid-template-columns: 1fr;
  }
  .form-grid,
  .form-grid.cols-3 {
    grid-template-columns: 1fr;
  }
  .form-grid .span-2,
  .form-grid .span-3 {
    grid-column: auto;
  }
  .table-card .card-head {
    align-items: flex-start;
  }
  .table-tools {
    width: 100%;
  }
  .table-tools .el-input,
  .table-tools .el-select {
    width: 100% !important;
  }
}

@media (max-width: 420px) {
  .hero-buttons {
    width: 100%;
  }
  .hero-buttons .el-button {
    flex: 1;
  }
}

/* ==========================================================================
   方案 D：单卡一体化现代浅色工作台覆盖样式
   仅调整布局与视觉：去除旧深色 Hero / 独立导航卡片 / 嵌套表格卡片，
   所有实时状态信息、操作绑定与弹窗结构保持不变
   ========================================================================== */
.radius-page.workbench-page {
  gap: 0;
}

/* 工作区：左侧导航与右侧面板贴合在统一面板内，去掉外层间距 */
.radius-page .workspace {
  flex: 1;
  min-height: 0;
  gap: 0;
}

/* 页签主体：工具栏 / 表格区 / 分页底栏直接贴合，不再使用旧版 gap 撑开 */
.radius-page .panel-fill {
  gap: 0;
}

/* 侧边导航：改为面板内浅色栏目，去掉独立卡片外框与渐变选中态 */
.radius-page .nav-rail {
  width: 204px;
  padding: 10px 8px;
  border: 0;
  border-right: 1px solid var(--na-border-soft);
  border-radius: 0;
  background: var(--el-fill-color-extra-light);
  box-shadow: none;
}

.radius-page .nav-item.active {
  color: var(--na-primary);
  background: var(--el-color-primary-light-9);
  box-shadow: none;
}

.radius-page .nav-item.active .nav-icon {
  color: var(--na-primary);
  background: rgba(37, 99, 235, 0.12);
}

.radius-page .nav-item.active .nav-desc {
  color: var(--na-text-secondary);
}

.radius-page .nav-item.active .nav-badge {
  color: var(--na-primary);
  background: var(--el-color-primary-light-8);
}

/* 顶部 Hero 收进 wb-toolbar：浅色背景、弱边框，不再使用深色渐变与大圆角外框 */
.radius-page .hero-card.wb-toolbar {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 16px;
  padding: var(--na-panel-padding-y) var(--na-panel-padding-x);
  border: 0;
  border-bottom: 1px solid var(--na-border-soft);
  border-radius: 0;
  overflow: visible;
  color: var(--na-text-primary);
  background: var(--na-surface);
  box-shadow: none;
}

.hero-card::after {
  display: none;
}

.hero-copy {
  flex: 1 1 520px;
  min-width: 0;
}

.hero-eyebrow {
  padding: 2px 8px;
  border-color: var(--na-border-soft);
  background: var(--el-fill-color-extra-light);
  color: var(--na-text-secondary);
  letter-spacing: 0.04em;
}

.hero-card h1 {
  margin: 4px 0 2px;
  font-size: 18px;
  color: var(--na-text-primary);
}

.hero-desc {
  max-width: 840px;
  color: var(--na-text-secondary);
  line-height: 1.6;
}

.hero-chips {
  gap: 6px;
  margin-top: 6px;
}

.hero-chip {
  border-color: var(--na-border-soft);
  background: var(--el-fill-color-extra-light);
  color: var(--na-text-regular);
}

.hero-pulse {
  background: #22c55e;
  box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.16);
}

.hero-pulse.offline,
.chip-dot.off {
  background: #94a3b8;
  box-shadow: none;
}

.chip-dot {
  background: #22c55e;
}

.hero-side {
  margin-left: auto;
  gap: 10px;
}

.hero-live {
  padding: 6px 10px;
  border-color: var(--na-border-soft);
  border-radius: 10px;
  background: var(--el-fill-color-extra-light);
}

.hero-live-orb {
  color: #16a34a;
  background: rgba(34, 197, 94, 0.12);
}

.hero-live-orb.offline {
  color: #94a3b8;
  background: var(--el-fill-color);
}

.hero-live-label {
  color: var(--na-text-secondary);
}

.hero-live-value {
  color: var(--na-text-primary);
  font-size: 13px;
}

.hero-card :deep(.hero-btn) {
  height: 32px;
  border-color: var(--na-border);
  border-radius: var(--na-radius-control);
  background: var(--na-surface);
  color: var(--na-text-regular);
}

.hero-card :deep(.hero-btn:hover) {
  border-color: var(--el-color-primary-light-5);
  background: var(--el-color-primary-light-9);
  color: var(--na-primary);
}

.hero-card :deep(.hero-btn.primary-btn) {
  border-color: var(--na-primary);
  background: var(--na-primary);
  color: #fff;
  font-weight: 500;
}

.hero-card :deep(.hero-btn.primary-btn:hover) {
  border-color: var(--el-color-primary-light-3);
  background: var(--el-color-primary-light-3);
  color: #fff;
}

/* 页签工具栏：说明文字与筛选控件、操作按钮统一在同一行并允许换行 */
.tab-heading,
.table-heading {
  min-width: 0;
}

.tab-heading {
  flex: 1 1 240px;
}

.tab-heading .section-title {
  font-size: 15px;
}

.tab-heading .section-sub {
  margin: 2px 0 0;
  max-width: 760px;
}

.table-heading .card-sub {
  max-width: 720px;
}

.wb-toolbar .head-actions {
  margin-left: auto;
}

/* 内容区：沿用 wb-body 滚动留白，内部功能分组卡片弱化边框与阴影，避免单卡内嵌套重卡片 */
.wb-body {
  display: flex;
  flex-direction: column;
  gap: 11px;
}

.wb-body .surface-card,
.wb-body .metric-card {
  border-color: var(--na-border-soft);
  border-radius: var(--na-radius-card);
  box-shadow: none;
}

/* 外部服务器列表分组：轻边框区块 + 内部 wb-toolbar 表头，不再叠加旧卡片外框 */
.table-panel {
  border: 1px solid var(--na-border-soft);
  border-radius: var(--na-radius-card);
  background: var(--na-surface);
  overflow: hidden;
}

.table-panel .table-toolbar {
  align-items: center;
  padding: 10px 14px;
}

.table-toolbar .wb-filters {
  margin-left: auto;
}

.external-table-wrap {
  overflow: visible;
}

.external-table-wrap > .el-table {
  height: auto;
}

/* 表格视觉统一：单元格左右收紧到 12px，表头与行高轻量收敛 */
.radius-page .wb-table-wrap {
  overflow: auto;
}

.radius-page :deep(.el-table) {
  font-size: 12px;
  --el-table-header-bg-color: var(--el-fill-color-light);
}

.radius-page :deep(.el-table .cell) {
  padding: 0 12px;
}

.radius-page :deep(.el-table th.el-table__cell) {
  font-weight: 600;
  color: var(--na-text-regular);
}

.radius-page :deep(.el-table .el-table__cell) {
  padding: 7px 0;
}

/* 行操作按钮紧凑排列，统一使用 gap 控制间距 */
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

@media (max-width: 960px) {
  .radius-page .nav-rail {
    width: auto;
    border-right: 0;
    border-bottom: 1px solid var(--na-border-soft);
  }
}
</style>
