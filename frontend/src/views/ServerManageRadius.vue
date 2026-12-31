<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import {
  Connection,
  Document,
  Link,
  Plus,
  Promotion,
  Refresh,
  Search,
  Setting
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
let probeRefreshTimer: number | null = null

function clearProbeRefreshTimer() {
  if (probeRefreshTimer !== null) {
    window.clearTimeout(probeRefreshTimer)
    probeRefreshTimer = null
  }
}

async function handleProbeExternal(row: RadiusExternalServer) {
  probingId.value = row.id
  try {
    const res = await probeRadiusExternalServer(row.id)
    ElMessage.success(res.message || '已提交后台心跳探测')
    // 主动探测在后台线程 / Celery 执行，稍后刷新列表与在线统计；
    // 复用单个定时器并在页面卸载时清理，避免连续点击堆积请求或卸载后仍触发刷新
    clearProbeRefreshTimer()
    probeRefreshTimer = window.setTimeout(() => {
      probeRefreshTimer = null
      loadExternalServers()
      loadFailoverConfig()
    }, 1200)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    probingId.value = null
  }
}

onBeforeUnmount(() => {
  clearProbeRefreshTimer()
})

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

// 认证 / 计费请求悬停明细：运行状态卡片仅显示主值，细分统计收纳在悬停提示中
const authDetailText = computed(() => {
  const runtime = builtinConfig.value?.runtime
  if (!runtime) return '暂无认证请求明细'
  return `通过 ${formatCount(runtime.auth_accepts)} · 拒绝 ${formatCount(runtime.auth_rejects)} · 挑战 ${formatCount(runtime.auth_challenges)} · 异常 ${formatCount(runtime.auth_errors)} · 通过率 ${authAcceptRate.value}%`
})

const acctDetailText = computed(() => {
  const runtime = builtinConfig.value?.runtime
  if (!runtime) return '暂无计费请求明细'
  return `成功 ${formatCount(runtime.acct_accepts)} · 异常 ${formatCount(runtime.acct_errors)} · 成功率 ${acctAcceptRate.value}%`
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
  <!-- 单卡一体化工作台（与文件服务器等页面统一），弹窗保留为 wb-panel 的兄弟节点 -->
  <div class="page page-fill workbench-page radius-page">
    <div class="wb-panel">
      <!-- 顶部工具栏：按当前标签页展示说明与筛选条件，右侧展示当前页操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <span v-if="activeTab === 'overview'" class="muted">
            RADIUS 前置代理概览：内置服务、主备路由、外部服务器与近期审计事件
          </span>
          <span v-else-if="activeTab === 'server'" class="muted">
            平台自身作为 RADIUS 服务端提供认证、授权与计费；监听配置保存后独立进程自动热重载
          </span>
          <template v-else-if="activeTab === 'external'">
            <span class="muted">主备与自动回退、探测与转发超时；交换机始终只需指向平台端口</span>
            <el-input
              v-model="externalKeyword"
              class="wb-filter-search"
              placeholder="搜索名称 / 地址 / 状态"
              clearable
              :prefix-icon="Search"
            />
          </template>
          <template v-else-if="activeTab === 'nas'">
            <span class="muted">按来源 IP / NAS-IP-Address 匹配网段（更具体前缀优先），独立密钥优先于全局默认密钥</span>
            <el-input
              v-model="nasKeyword"
              class="wb-filter-search"
              placeholder="搜索名称 / 网段 / 厂商"
              clearable
              :prefix-icon="Search"
            />
          </template>
          <template v-else-if="activeTab === 'policies'">
            <span class="muted">按优先级从小到大匹配，未命中任何策略时默认拒绝</span>
            <el-input
              v-model="policyKeyword"
              class="wb-filter-search"
              placeholder="搜索名称 / 匹配内容 / 备注"
              clearable
              :prefix-icon="Search"
            />
          </template>
          <span v-else-if="activeTab === 'test'" class="muted">
            模拟模式复用内置认证逻辑，真实 UDP 模式验证监听端口、共享密钥、签名校验与主备回退完整链路
          </span>
          <template v-else-if="activeTab === 'sessions'">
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
          </template>
          <template v-else-if="activeTab === 'audit'">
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
          </template>
        </div>
        <div class="wb-actions">
          <template v-if="activeTab === 'overview'">
            <el-button :icon="Refresh" @click="loadOverview">刷新总览</el-button>
            <el-button :icon="Promotion" @click="goTab('test')">发起认证测试</el-button>
            <el-button type="primary" :icon="Setting" @click="goTab('server')">服务配置</el-button>
          </template>
          <el-button v-else-if="activeTab === 'server'" :icon="Refresh" @click="loadBuiltinConfig">刷新状态</el-button>
          <template v-else-if="activeTab === 'external'">
            <el-button :icon="Refresh" @click="loadExternalTab">刷新状态</el-button>
            <el-button type="primary" :icon="Plus" @click="openCreateExternal">新增外部 RADIUS 服务器</el-button>
          </template>
          <template v-else-if="activeTab === 'nas'">
            <el-button :icon="Refresh" @click="loadNasClients">刷新</el-button>
            <el-button type="primary" :icon="Plus" @click="openCreateNas">新增 NAS 客户端</el-button>
          </template>
          <template v-else-if="activeTab === 'policies'">
            <el-button :icon="Refresh" @click="loadPolicies">刷新</el-button>
            <el-button type="primary" :icon="Plus" @click="openCreatePolicy">新增策略</el-button>
          </template>
          <template v-else-if="activeTab === 'test'">
            <el-button :icon="Refresh" @click="loadNasClients">刷新 NAS 列表</el-button>
            <el-button type="primary" plain :icon="Document" @click="goTab('audit')">查看审计日志</el-button>
          </template>
          <el-button v-else-if="activeTab === 'sessions'" :icon="Refresh" @click="loadSessions()">刷新会话</el-button>
          <el-button v-else-if="activeTab === 'audit'" :icon="Refresh" @click="loadAuditLogs()">刷新日志</el-button>
        </div>
      </div>

      <!-- 标签页导航：沿用全站 wb-panel > el-tabs 规范，8 个模块横向切换 -->
      <el-tabs v-model="activeTab" class="page-tabs">
        <!-- 运行总览 -->
        <el-tab-pane label="运行总览" name="overview">
          <div class="wb-body" v-loading="overviewLoading">
            <el-card shadow="never" class="mb-16 radius-status-card">
              <template #header>
                <span class="card-header">运行状态</span>
              </template>
              <!-- 紧凑指标网格：每行 4 格，仅展示主值，详细统计收纳在悬停提示中 -->
              <el-descriptions :column="4" border size="small">
                <el-descriptions-item label="服务状态">
                  <el-tooltip :content="runtimeMessage" placement="top">
                    <el-tag :type="runtimeOnline ? 'success' : 'danger'" size="small">
                      {{ runtimeOnline ? '在线' : '离线' }}
                    </el-tag>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="当前主用">
                  <el-tooltip content="按主备偏好与实时可用性自动调度" placement="top">
                    <el-tag type="primary" size="small" effect="plain">{{ currentPrimaryLabel }}</el-tag>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="监听端口">
                  <el-tooltip
                    :content="'监听地址：' + (builtinConfig?.runtime.bind_host || configForm.bind_host)"
                    placement="top"
                  >
                    <span>
                      UDP {{ builtinConfig?.runtime.auth_port || configForm.auth_port }} /
                      {{ builtinConfig?.runtime.acct_port || configForm.acct_port }}
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="外部 RADIUS 服务器">
                  <el-tooltip
                    :content="`启用 ${externalEnabledTotal} 台 · 在线 ${externalOnlineTotal} 台`"
                    placement="top"
                  >
                    <el-tag :type="externalStateTagType" size="small" effect="plain">
                      {{ externalStateLabel }}
                    </el-tag>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="认证请求">
                  <el-tooltip :content="authDetailText" placement="top">
                    <span>
                      {{ formatCount(builtinConfig?.runtime.auth_requests) }}（{{ authAcceptRate }}%）
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="计费请求">
                  <el-tooltip
                    :content="acctDetailText + ' · 会话总数 ' + formatCount(overviewSessionsTotal)"
                    placement="top"
                  >
                    <span>
                      {{ formatCount(builtinConfig?.runtime.acct_requests) }}（{{ acctAcceptRate }}%）
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="重传去重命中">
                  <el-tooltip content="相同来源与报文在 TTL 内回放缓存的响应" placement="top">
                    <span>{{ formatCount(builtinConfig?.runtime.dedup_hits) }}</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="限流 / 过载丢弃">
                  <el-tooltip content="单 IP 每秒限流 / 共享并发槽位已满" placement="top">
                    <span>
                      {{ formatCount(builtinConfig?.runtime.dropped_rate_limit) }} /
                      {{ formatCount(builtinConfig?.runtime.dropped_overload) }}
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="外部在线率">
                  <el-tooltip content="Status-Server 优先探测，启用服务器在线比例" placement="top">
                    <span>{{ externalEnabledTotal ? externalOnlineRate + '%' : '-' }}</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="探测间隔">
                  <el-tooltip content="后台主动 UDP 探测周期" placement="top">
                    <span>{{ failoverConfig?.probe_interval_seconds ?? '-' }} 秒</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="探测超时">
                  <el-tooltip content="Status-Server 优先，剩余预算内回退合成 Access-Request" placement="top">
                    <span>{{ failoverConfig?.probe_timeout_seconds ?? '-' }} 秒</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="单次 / 总超时">
                  <el-tooltip
                    content="单次等待单台服务器上限 / 多台共享整体预算，耗尽后回退另一侧"
                    placement="top"
                  >
                    <span>
                      {{ failoverConfig?.proxy_timeout_seconds ?? '-' }} /
                      {{ failoverConfig?.proxy_total_timeout_seconds ?? '-' }} 秒
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="转发源 IP">
                  <el-tooltip content="外部 RADIUS 按来源 IP 校验 NAS 时绑定本机出口 IP" placement="top">
                    <span>{{ failoverConfig?.proxy_source_ip || '自动' }}</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="主机">
                  {{ builtinConfig?.runtime.hostname || '-' }}
                </el-descriptions-item>
                <el-descriptions-item label="进程 PID">
                  {{ builtinConfig?.runtime.pid || '-' }}
                </el-descriptions-item>
                <el-descriptions-item label="最近热重载">
                  {{
                    builtinConfig?.runtime.config_reloaded_at
                      ? formatTime(builtinConfig.runtime.config_reloaded_at)
                      : '-'
                  }}
                </el-descriptions-item>
              </el-descriptions>
              <div v-if="builtinConfig?.runtime.last_reload_error" class="server-error status-card-error">
                热重载失败：{{ builtinConfig.runtime.last_reload_error }}
              </div>
            </el-card>

            <el-card shadow="never" class="mb-16">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">最近审计事件</span>
                  <el-button link type="primary" @click="goTab('audit')">
                    全部 {{ formatCount(overviewLogsTotal) }} 条
                  </el-button>
                </div>
              </template>
              <el-table :data="overviewLogs" size="small">
                <el-table-column label="时间" min-width="160">
                  <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
                </el-table-column>
                <el-table-column label="用户名" min-width="110">
                  <template #default="{ row }">{{ row.username || '匿名用户' }}</template>
                </el-table-column>
                <el-table-column label="事件类型" width="100">
                  <template #default="{ row }">{{ eventTypeLabel(row.event_type) }}</template>
                </el-table-column>
                <el-table-column label="状态" width="110">
                  <template #default="{ row }">
                    <el-tag :type="statusTagType(row.status)" size="small" effect="plain">
                      {{ statusLabel(row.status) }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="结果消息" min-width="200" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.reply_message || '无结果消息' }}</template>
                </el-table-column>
                <el-table-column label="NAS 客户端" min-width="140">
                  <template #default="{ row }">{{ row.nas_name || row.nas_ip || '未知 NAS' }}</template>
                </el-table-column>
                <template #empty>
                  <el-empty description="暂无审计事件，发起一次认证测试即可看到结果" :image-size="72" />
                </template>
              </el-table>
            </el-card>

            <el-card shadow="never">
              <template #header>
                <span class="card-header">资源概览</span>
              </template>
              <el-descriptions :column="4" border size="small">
                <el-descriptions-item label="NAS 客户端">
                  {{ nasClients.length }} 台（启用 {{ enabledNasCount }}）
                  <el-button link type="primary" @click="goTab('nas')">查看</el-button>
                </el-descriptions-item>
                <el-descriptions-item label="授权策略">
                  {{ policies.length }} 条（启用 {{ enabledPolicyCount }}）
                  <el-button link type="primary" @click="goTab('policies')">查看</el-button>
                </el-descriptions-item>
                <el-descriptions-item label="计费会话">
                  {{ formatCount(overviewSessionsTotal) }} 条
                  <el-button link type="primary" @click="goTab('sessions')">查看</el-button>
                </el-descriptions-item>
                <el-descriptions-item label="审计日志">
                  {{ formatCount(overviewLogsTotal) }} 条
                  <el-button link type="primary" @click="goTab('audit')">查看</el-button>
                </el-descriptions-item>
              </el-descriptions>
              <div v-if="overviewSessions.length" class="muted overview-latest">
                最近会话：{{ overviewSessions[0].username }} /
                {{ overviewSessions[0].framed_ip || overviewSessions[0].nas_ip || '-' }}
              </div>
            </el-card>
          </div>
        </el-tab-pane>

        <!-- 内置 RADIUS 服务 -->
        <el-tab-pane label="内置服务" name="server">
          <div class="wb-body" v-loading="configLoading">
            <el-card shadow="never" class="mb-16 radius-status-card">
              <template #header>
                <span class="card-header">运行状态</span>
              </template>
              <!-- 紧凑指标网格：每行 4 格，仅展示主值，详细统计收纳在悬停提示中 -->
              <el-descriptions :column="4" border size="small">
                <el-descriptions-item label="服务状态">
                  <el-tooltip :content="runtimeMessage" placement="top">
                    <el-tag :type="runtimeOnline ? 'success' : 'danger'" size="small">
                      {{ runtimeOnline ? '在线' : '离线' }}
                    </el-tag>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="主机">
                  {{ builtinConfig?.runtime.hostname || '-' }}
                </el-descriptions-item>
                <el-descriptions-item label="进程 PID">
                  {{ builtinConfig?.runtime.pid || '-' }}
                </el-descriptions-item>
                <el-descriptions-item label="监听地址">
                  <el-tooltip content="监听地址变更将自动热重载；容器部署需同步端口映射" placement="top">
                    <span>{{ builtinConfig?.runtime.bind_host || configForm.bind_host }}</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="监听端口">
                  <el-tooltip content="认证 / 计费 UDP 监听端口" placement="top">
                    <span>
                      UDP {{ builtinConfig?.runtime.auth_port || configForm.auth_port }} /
                      {{ builtinConfig?.runtime.acct_port || configForm.acct_port }}
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="最近心跳">
                  {{ formatTime(builtinConfig?.runtime.heartbeat_at) }}
                </el-descriptions-item>
                <el-descriptions-item label="最近热重载">
                  {{
                    builtinConfig?.runtime.config_reloaded_at
                      ? formatTime(builtinConfig.runtime.config_reloaded_at)
                      : '-'
                  }}
                </el-descriptions-item>
                <el-descriptions-item label="配置摘要">
                  <el-tooltip
                    v-if="builtinConfig?.runtime.listen_config_hash"
                    :content="builtinConfig.runtime.listen_config_hash"
                    placement="top"
                  >
                    <span>{{ builtinConfig.runtime.listen_config_hash.slice(0, 12) }}</span>
                  </el-tooltip>
                  <span v-else>-</span>
                </el-descriptions-item>
                <el-descriptions-item label="认证请求">
                  <el-tooltip :content="authDetailText" placement="top">
                    <span>
                      {{ formatCount(builtinConfig?.runtime.auth_requests) }}（{{ authAcceptRate }}%）
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="计费请求">
                  <el-tooltip :content="acctDetailText" placement="top">
                    <span>
                      {{ formatCount(builtinConfig?.runtime.acct_requests) }}（{{ acctAcceptRate }}%）
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="重传去重命中">
                  <el-tooltip content="相同来源与原始报文直接回放缓存响应" placement="top">
                    <span>{{ formatCount(builtinConfig?.runtime.dedup_hits) }}</span>
                  </el-tooltip>
                </el-descriptions-item>
                <el-descriptions-item label="限流 / 过载丢弃">
                  <el-tooltip content="单 IP 每秒限流 / 共享并发槽位已满丢弃" placement="top">
                    <span>
                      {{ formatCount(builtinConfig?.runtime.dropped_rate_limit) }} /
                      {{ formatCount(builtinConfig?.runtime.dropped_overload) }}
                    </span>
                  </el-tooltip>
                </el-descriptions-item>
              </el-descriptions>
              <div v-if="builtinConfig?.runtime.last_reload_error" class="server-error status-card-error">
                热重载失败：{{ builtinConfig.runtime.last_reload_error }}
              </div>
            </el-card>

            <el-card shadow="never">
              <template #header>
                <span class="card-header">监听与认证配置</span>
              </template>
              <el-form ref="configFormRef" :model="configForm" label-width="180px" class="setting-form">
                <el-form-item label="启用内置 RADIUS">
                  <div class="setting-row">
                    <el-switch v-model="configForm.enabled" />
                    <span class="setting-tip">关闭后内置侧拒绝认证请求，仍可作为外部 RADIUS 前置代理</span>
                  </div>
                </el-form-item>
                <el-form-item label="监听地址">
                  <div class="setting-row">
                    <el-input v-model="configForm.bind_host" placeholder="0.0.0.0" style="width: 260px" />
                    <span class="setting-tip">监听地址 / 端口变更将自动热重载；容器部署需同步端口映射</span>
                  </div>
                </el-form-item>
                <el-form-item label="默认厂商">
                  <div class="setting-row">
                    <el-select v-model="configForm.default_vendor" style="width: 260px">
                      <el-option
                        v-for="item in vendorOptions"
                        :key="item.value"
                        :label="item.label"
                        :value="item.value"
                      />
                    </el-select>
                    <span class="setting-tip">用于未配置 NAS 客户端或按厂商生成授权 VSA</span>
                  </div>
                </el-form-item>
                <el-form-item label="认证 UDP 端口">
                  <div class="setting-row">
                    <el-input-number
                      v-model="configForm.auth_port"
                      :min="1"
                      :max="65535"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">标准 RADIUS Authentication 端口，默认 1812</span>
                  </div>
                </el-form-item>
                <el-form-item label="计费 UDP 端口">
                  <div class="setting-row">
                    <el-input-number
                      v-model="configForm.acct_port"
                      :min="1"
                      :max="65535"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">标准 RADIUS Accounting 端口，默认 1813，不能与认证端口相同</span>
                  </div>
                </el-form-item>
                <el-form-item label="全局默认共享密钥" :required="!builtinConfig?.has_default_secret">
                  <div class="setting-row">
                    <el-input
                      v-model="configForm.default_secret"
                      type="password"
                      show-password
                      style="width: 260px"
                      :placeholder="
                        builtinConfig?.has_default_secret
                          ? '已配置，留空表示保持原密钥'
                          : '首次配置必须填写全局默认共享密钥'
                      "
                    />
                    <span class="setting-tip">
                      未匹配到 NAS 客户端独立密钥时使用；各台 / 各网段可在「NAS 客户端」配置独立密钥
                    </span>
                  </div>
                </el-form-item>
                <el-form-item label="本地用户认证">
                  <div class="setting-row">
                    <el-switch v-model="configForm.allow_local" />
                    <span class="setting-tip">使用平台 users 表本地账号校验</span>
                  </div>
                </el-form-item>
                <el-form-item label="AD 域认证">
                  <div class="setting-row">
                    <el-switch v-model="configForm.allow_ldap" />
                    <span class="setting-tip">复用系统设置中的 LDAP / AD 配置</span>
                  </div>
                </el-form-item>
                <el-form-item label="认证源顺序">
                  <div class="setting-row">
                    <el-select v-model="configForm.auth_order" style="width: 260px">
                      <el-option label="先本地用户，后 AD 域" value="local_first" />
                      <el-option label="先 AD 域，后本地用户" value="ldap_first" />
                    </el-select>
                    <span class="setting-tip">至少启用一种认证源</span>
                  </div>
                </el-form-item>
                <div class="form-actions">
                  <el-button type="primary" :loading="configSaving" @click="submitBuiltinConfig">
                    保存配置
                  </el-button>
                  <span class="muted action-hint">保存后独立 RADIUS 服务进程将自动热重载并回写生效端口</span>
                </div>
              </el-form>
            </el-card>
          </div>
        </el-tab-pane>

        <!-- 外部 RADIUS 服务器与主备路由 -->
        <el-tab-pane label="外部 RADIUS" name="external">
          <div class="wb-body">
            <el-card shadow="never" class="mb-16" v-loading="failoverLoading">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">主备与自动回退</span>
                  <span class="muted">主用不可用时自动回退另一侧，主用恢复后自动切回</span>
                </div>
              </template>
              <el-form :model="failoverForm" label-width="180px" class="setting-form">
                <el-form-item label="主用来源">
                  <div class="setting-column">
                    <el-radio-group v-model="failoverForm.primary_source">
                      <el-radio-button value="builtin">内置 RADIUS</el-radio-button>
                      <el-radio-button value="external">外部 RADIUS</el-radio-button>
                    </el-radio-group>
                    <div class="server-status-row source-status-row">
                      <el-tag :type="builtinStateTagType" size="small" effect="plain">
                        内置 · {{ builtinStateLabel }}
                      </el-tag>
                      <el-tag :type="externalStateTagType" size="small" effect="plain">
                        外部 · {{ externalStateLabel }}
                      </el-tag>
                      <span class="muted">
                        当前主用：{{ currentPrimaryLabel }}；交换机始终只需指向平台监听端口
                      </span>
                    </div>
                    <div class="muted form-tip">
                      内置：本地账号 / AD 域 + 授权策略，零外部依赖；外部：按优先级代理到多台外部服务器
                    </div>
                  </div>
                </el-form-item>
                <el-form-item label="探测间隔（秒）">
                  <div class="setting-row">
                    <el-input-number
                      v-model="failoverForm.probe_interval_seconds"
                      :min="5"
                      :max="3600"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">后台主动 UDP 探测周期，用于判定外部服务器在线状态</span>
                  </div>
                </el-form-item>
                <el-form-item label="单次探测超时（秒）">
                  <div class="setting-row">
                    <el-input-number
                      v-model="failoverForm.probe_timeout_seconds"
                      :min="1"
                      :max="10"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">优先发送 Status-Server，剩余预算内回退合成 Access-Request</span>
                  </div>
                </el-form-item>
                <el-form-item label="单次转发超时（秒）">
                  <div class="setting-row">
                    <el-input-number
                      v-model="failoverForm.proxy_timeout_seconds"
                      :min="1"
                      :max="30"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">等待单台外部服务器的上限</span>
                  </div>
                </el-form-item>
                <el-form-item label="转发总超时（秒）">
                  <div class="setting-row">
                    <el-input-number
                      v-model="failoverForm.proxy_total_timeout_seconds"
                      :min="1"
                      :max="60"
                      controls-position="right"
                      style="width: 160px"
                    />
                    <span class="setting-tip">多台外部服务器共享的整体预算，耗尽后回退另一侧</span>
                  </div>
                </el-form-item>
                <el-form-item label="转发源 IP">
                  <div class="setting-row">
                    <el-input
                      v-model="failoverForm.proxy_source_ip"
                      placeholder="留空自动选择，例如 10.0.0.10"
                      style="width: 260px"
                    />
                    <span class="setting-tip">外部 RADIUS 按来源 IP 校验 NAS 时绑定本机出口 IP</span>
                  </div>
                </el-form-item>
                <div class="form-actions">
                  <el-button type="primary" :loading="failoverSaving" @click="submitFailoverConfig">
                    保存主备配置
                  </el-button>
                  <span class="muted action-hint">
                    仅主动 UDP 探测判定在线状态；业务转发失败按指数退避熔断，探测恢复自动复位
                  </span>
                </div>
              </el-form>
            </el-card>

            <el-card shadow="never" class="mb-16">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">当前可用性</span>
                  <span class="muted">主备选择与外部服务器实时健康状态</span>
                </div>
              </template>
              <el-descriptions :column="2" border size="small">
                <el-descriptions-item label="内置 RADIUS">
                  <div class="server-status-row">
                    <el-tag :type="builtinStateTagType" size="small" effect="plain">
                      {{ builtinStateLabel }}
                    </el-tag>
                    <span class="muted">
                      认证源 · {{ configForm.allow_local ? '本地' : ''
                      }}{{ configForm.allow_local && configForm.allow_ldap ? ' + ' : ''
                      }}{{ configForm.allow_ldap ? 'AD 域' : ''
                      }}{{ !configForm.allow_local && !configForm.allow_ldap ? '未启用' : '' }}
                    </span>
                  </div>
                </el-descriptions-item>
                <el-descriptions-item label="外部 RADIUS 服务器">
                  <div class="server-status-row">
                    <el-tag :type="externalStateTagType" size="small" effect="plain">
                      {{ externalStateLabel }}
                    </el-tag>
                    <span class="muted">启用 {{ externalEnabledTotal }} 台 · 在线 {{ externalOnlineTotal }} 台</span>
                  </div>
                </el-descriptions-item>
                <el-descriptions-item label="探测策略" :span="2">
                  Status-Server 优先，剩余预算内回退合成 Access-Request；探测间隔
                  {{ failoverConfig?.probe_interval_seconds ?? '-' }}s / 超时
                  {{ failoverConfig?.probe_timeout_seconds ?? '-' }}s
                </el-descriptions-item>
                <el-descriptions-item label="熔断与回退" :span="2">
                  转发失败触发指数退避熔断（5~60 秒），探测成功自动复位；主备双向回退，任一侧不可用时自动切换另一侧
                </el-descriptions-item>
                <el-descriptions-item v-if="priorityExternalServers.length" label="服务器优先级预览" :span="2">
                  <div class="priority-list">
                    <div v-for="node in priorityExternalServers" :key="node.id" class="priority-row">
                      <el-tag
                        :type="node.enabled && node.online ? 'success' : 'info'"
                        size="small"
                        effect="plain"
                      >
                        {{ externalStatusLabel(node) }}
                      </el-tag>
                      <span class="priority-name">{{ node.name }}</span>
                      <span class="muted">
                        P{{ node.priority }} · 延迟
                        {{ node.online && node.latency_ms ? node.latency_ms + ' ms' : '-' }}
                      </span>
                    </div>
                  </div>
                </el-descriptions-item>
              </el-descriptions>
            </el-card>

            <el-card shadow="never">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">外部 RADIUS 服务器列表</span>
                  <span class="muted">
                    共 {{ filteredExternalServers.length }} / {{ externalServers.length }} 台 · 按优先级从小到大尝试在线服务器
                  </span>
                </div>
              </template>
              <div class="wb-table-wrap table-inner" v-loading="externalLoading">
                <!-- 外部 RADIUS 表格在卡片内宽度较窄，列宽按 1440 视口收紧并固定操作列 -->
                <el-table :data="filteredExternalServers" max-height="420">
                  <el-table-column prop="name" label="名称" min-width="100" show-overflow-tooltip />
                  <el-table-column label="地址 / 端口" min-width="134">
                    <template #default="{ row }">
                      <div class="cell-strong">{{ row.host }}</div>
                      <div class="cell-sub">认证 {{ row.auth_port }} / 计费 {{ row.acct_port }}</div>
                    </template>
                  </el-table-column>
                  <el-table-column prop="priority" label="优先级" width="58" align="center" />
                  <el-table-column label="心跳状态" width="80">
                    <template #default="{ row }">
                      <el-tag
                        :type="!row.enabled ? 'info' : row.online ? 'success' : 'danger'"
                        size="small"
                      >
                        {{ externalStatusLabel(row) }}
                      </el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column label="延迟" width="60">
                    <template #default="{ row }">
                      {{ row.online && row.latency_ms ? row.latency_ms + ' ms' : '-' }}
                    </template>
                  </el-table-column>
                  <el-table-column label="探测方式" width="146">
                    <template #default="{ row }">
                      <el-tag v-if="row.online && row.probe_method" type="info" size="small" effect="plain">
                        {{ probeMethodLabel(row.probe_method) }}
                      </el-tag>
                      <span v-else class="muted">-</span>
                    </template>
                  </el-table-column>
                  <el-table-column label="最近心跳" min-width="136">
                    <template #default="{ row }">{{ formatTime(row.heartbeat_at) }}</template>
                  </el-table-column>
                  <el-table-column label="最近错误" min-width="90" show-overflow-tooltip>
                    <template #default="{ row }">{{ row.last_error || '-' }}</template>
                  </el-table-column>
                  <el-table-column label="状态" width="62">
                    <template #default="{ row }">
                      <el-tag :type="row.enabled ? 'success' : 'info'" size="small" effect="light">
                        {{ row.enabled ? '启用' : '停用' }}
                      </el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column prop="description" label="描述" min-width="80" show-overflow-tooltip>
                    <template #default="{ row }">{{ row.description || '-' }}</template>
                  </el-table-column>
                  <el-table-column label="操作" width="114" fixed="right">
                    <template #default="{ row }">
                      <div class="row-actions">
                        <el-button
                          link
                          type="primary"
                          :loading="probingId === row.id"
                          @click="handleProbeExternal(row)"
                        >
                          探测
                        </el-button>
                        <el-button link type="primary" @click="openEditExternal(row)">编辑</el-button>
                        <el-button link type="danger" @click="handleDeleteExternal(row)">删除</el-button>
                      </div>
                    </template>
                  </el-table-column>
                  <template #empty>
                    <el-empty description="暂无外部 RADIUS 服务器" :image-size="72" />
                  </template>
                </el-table>
              </div>
            </el-card>
          </div>
        </el-tab-pane>

        <!-- NAS 客户端 -->
        <el-tab-pane label="NAS 客户端" name="nas">
          <div class="wb-table-wrap" v-loading="nasLoading">
            <el-table :data="filteredNasClients" height="100%">
              <el-table-column prop="name" label="名称" min-width="150" />
              <el-table-column label="IP / 网段" min-width="160">
                <template #default="{ row }">
                  <span class="mono-inline">{{ row.ip_cidr }}</span>
                </template>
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
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">
                    {{ row.enabled ? '启用' : '停用' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="描述" min-width="160">
                <template #default="{ row }">{{ row.description || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <div class="row-actions">
                    <el-button link type="primary" @click="openEditNas(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDeleteNas(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无 NAS 客户端" :image-size="72" />
              </template>
            </el-table>
          </div>
          <div class="wb-footer">
            <span class="wb-footer-info">
              NAS 客户端列表 · {{ filteredNasClients.length }} / {{ nasClients.length }} 台
            </span>
          </div>
        </el-tab-pane>

        <!-- 授权策略 -->
        <el-tab-pane label="授权策略" name="policies">
          <div class="wb-table-wrap dense-table" v-loading="policiesLoading">
            <!-- 授权策略列宽按 1440 视口压缩，操作列固定右侧 -->
            <el-table :data="filteredPolicies" height="100%">
              <el-table-column prop="priority" label="优先级" width="70" align="center" />
              <el-table-column prop="name" label="策略名称" min-width="130" show-overflow-tooltip />
              <el-table-column label="匹配方式" width="96">
                <template #default="{ row }">{{ matchTypeLabel(row.match_type) }}</template>
              </el-table-column>
              <el-table-column label="匹配内容" min-width="110" show-overflow-tooltip>
                <template #default="{ row }">{{ row.match_value || '-' }}</template>
              </el-table-column>
              <el-table-column label="动作" width="70">
                <template #default="{ row }">
                  <el-tag
                    :type="row.action === 'allow' ? 'success' : 'danger'"
                    size="small"
                    effect="plain"
                  >
                    {{ row.action === 'allow' ? '放行' : '拒绝' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="权限等级" width="78" align="center">
                <template #default="{ row }">
                  {{ row.action === 'allow' ? row.privilege : '-' }}
                </template>
              </el-table-column>
              <el-table-column label="VLAN" width="68" align="center">
                <template #default="{ row }">
                  {{ row.action === 'allow' && row.vlan_id ? row.vlan_id : '-' }}
                </template>
              </el-table-column>
              <el-table-column label="超时（会话 / 空闲）" width="134">
                <template #default="{ row }">
                  {{
                    row.action === 'allow'
                      ? (row.session_timeout || 0) + ' / ' + (row.idle_timeout || 0) + ' 秒'
                      : '-'
                  }}
                </template>
              </el-table-column>
              <el-table-column label="自定义属性" width="90">
                <template #default="{ row }">{{ row.custom_attrs?.length || 0 }} 项</template>
              </el-table-column>
              <el-table-column label="状态" width="72">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">
                    {{ row.enabled ? '启用' : '停用' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="remark" label="备注" min-width="100" show-overflow-tooltip>
                <template #default="{ row }">{{ row.remark || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="104" fixed="right">
                <template #default="{ row }">
                  <div class="row-actions">
                    <el-button link type="primary" @click="openEditPolicy(row)">编辑</el-button>
                    <el-button link type="danger" @click="handleDeletePolicy(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无授权策略" :image-size="72" />
              </template>
            </el-table>
          </div>
          <div class="wb-footer">
            <span class="wb-footer-info">
              策略列表 · {{ filteredPolicies.length }} / {{ policies.length }} 条
            </span>
          </div>
        </el-tab-pane>

        <!-- 认证测试 -->
        <el-tab-pane label="认证测试" name="test">
          <div class="wb-body">
            <el-card shadow="never" class="mb-16">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">测试参数</span>
                  <span class="muted">测试在后台线程 / Celery 执行，结果写入审计日志</span>
                </div>
              </template>
              <el-form
                ref="testFormRef"
                :model="testForm"
                :rules="testRules"
                label-width="180px"
                class="setting-form"
              >
                <el-form-item label="测试方式">
                  <div class="setting-column">
                    <el-radio-group v-model="testForm.test_mode">
                      <el-radio-button value="simulate">模拟内置逻辑</el-radio-button>
                      <el-radio-button value="udp">真实 UDP 测试</el-radio-button>
                    </el-radio-group>
                    <div class="muted form-tip">
                      {{
                        testForm.test_mode === 'udp'
                          ? '通过本机 RADIUS 监听 UDP 发送标准 Access-Request（PAP + Message-Authenticator），验证共享密钥、端口可达与当前主备转发 / 自动回退完整链路；需独立 RADIUS 服务在线'
                          : '不经过 UDP，直接复用平台内置认证 / 授权逻辑；不验证独立服务进程、监听端口与外部转发链路'
                      }}
                    </div>
                  </div>
                </el-form-item>
                <el-form-item label="NAS 客户端（可选）">
                  <el-select
                    v-model="testForm.nas_client_id"
                    clearable
                    placeholder="不选择时按 NAS IP / 全局默认密钥匹配"
                    style="width: 520px"
                  >
                    <el-option
                      v-for="item in nasClients"
                      :key="item.id"
                      :label="
                        item.name + ' (' + item.ip_cidr + ' / ' + vendorLabel(item.vendor) + ')'
                      "
                      :value="item.id"
                    />
                  </el-select>
                </el-form-item>
                <el-form-item label="用户名" prop="username">
                  <el-input
                    v-model="testForm.username"
                    style="width: 420px"
                    placeholder="本地用户名或 AD 账号（DOMAIN\user / user@domain）"
                  />
                </el-form-item>
                <el-form-item label="密码" prop="password">
                  <el-input
                    v-model="testForm.password"
                    type="password"
                    show-password
                    style="width: 420px"
                    placeholder="请输入待认证密码"
                  />
                </el-form-item>
                <el-form-item label="NAS IP（可选）">
                  <el-input
                    v-model="testForm.nas_ip"
                    style="width: 420px"
                    placeholder="例如 10.0.0.1"
                  />
                </el-form-item>
                <el-form-item label="NAS 标识">
                  <el-input
                    v-model="testForm.nas_identifier"
                    style="width: 420px"
                    placeholder="NAS-Identifier"
                  />
                </el-form-item>
                <el-form-item label="主叫 ID（可选）">
                  <el-input
                    v-model="testForm.calling_station_id"
                    style="width: 420px"
                    placeholder="Calling-Station-Id"
                  />
                </el-form-item>
                <el-form-item label="被叫 ID（可选）">
                  <el-input
                    v-model="testForm.called_station_id"
                    style="width: 420px"
                    placeholder="Called-Station-Id"
                  />
                </el-form-item>
                <el-form-item label="AD 组（可选）">
                  <el-input
                    v-model="testForm.groups"
                    style="width: 520px"
                    placeholder="留空则 AD 账号自动读取 memberOf；模拟多组用英文逗号分隔"
                  />
                </el-form-item>
                <div class="form-actions">
                  <el-button type="primary" :loading="testSubmitting" @click="submitAuthTest">
                    提交认证测试
                  </el-button>
                  <span class="muted action-hint">
                    {{
                      testForm.test_mode === 'udp'
                        ? '真实 UDP 测试校验 Response Authenticator 后写入「审计日志」'
                        : '模拟测试复用真实 Access-Request 的认证 / 授权逻辑并写入「审计日志」'
                    }}
                  </span>
                </div>
              </el-form>
            </el-card>

            <el-card shadow="never">
              <template #header>
                <div class="card-header-row">
                  <span class="card-header">
                    测试链路说明 · {{ testForm.test_mode === 'udp' ? '真实 UDP 测试' : '模拟内置逻辑' }}
                  </span>
                  <el-tag :type="runtimeOnline ? 'success' : 'danger'" size="small">
                    {{ runtimeOnline ? '服务在线' : '服务离线' }}
                  </el-tag>
                </div>
              </template>
              <el-descriptions :column="1" border size="small">
                <el-descriptions-item label="步骤 1 · 构造标准 Access-Request">
                  User-Password 按共享密钥加密；真实 UDP 模式附加 Message-Authenticator 签名。
                </el-descriptions-item>
                <el-descriptions-item
                  :label="
                    '步骤 2 · ' +
                    (testForm.test_mode === 'udp' ? '发送至本机监听端口' : '直接调用内置处理函数')
                  "
                >
                  {{
                    testForm.test_mode === 'udp'
                      ? '经过当前主备路由、外部代理转发与故障回退完整链路，等待标准 RADIUS 响应。'
                      : '不依赖独立进程与端口，按内置认证源顺序校验并评估授权策略。'
                  }}
                </el-descriptions-item>
                <el-descriptions-item label="步骤 3 · 校验响应并写入审计">
                  校验 Response Authenticator，记录响应码、授权属性、耗时或失败原因，可在审计日志展开报文详情。
                </el-descriptions-item>
                <el-descriptions-item label="关键说明">
                  <div class="guide-facts">
                    <div>· 按 NAS 客户端匹配独立密钥，未匹配时使用全局默认密钥</div>
                    <div>· 支持本地账号或 AD 域账号；选择 NAS 客户端时按厂商下发 VSA</div>
                    <div>· 后台任务异步执行，提交后可在「审计日志」查看最终结果</div>
                  </div>
                </el-descriptions-item>
              </el-descriptions>
            </el-card>
          </div>
        </el-tab-pane>

        <!-- 计费会话 -->
        <el-tab-pane label="计费会话" name="sessions">
          <div class="wb-table-wrap dense-table" v-loading="sessionsLoading">
            <!-- 计费会话无操作列，压缩时间 / 流量等列宽使最右侧停止时间与下线原因在 1440 视口可见 -->
            <el-table :data="sessions" height="100%">
              <el-table-column type="expand" width="36">
                <template #default="{ row }">
                  <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                </template>
              </el-table-column>
              <el-table-column prop="session_id" label="会话 ID" min-width="84" show-overflow-tooltip />
              <el-table-column prop="username" label="用户名" min-width="66" show-overflow-tooltip />
              <el-table-column label="NAS 客户端 / IP" min-width="108" show-overflow-tooltip>
                <template #default="{ row }">{{ row.nas_name || '-' }} / {{ row.nas_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="framed_ip" label="帧 IP" width="96" show-overflow-tooltip>
                <template #default="{ row }">{{ row.framed_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="calling_station_id" label="终端 MAC / 主叫" min-width="112" show-overflow-tooltip>
                <template #default="{ row }">{{ row.calling_station_id || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="68">
                <template #default="{ row }">
                  <el-tag :type="row.status === 'active' ? 'success' : 'info'" size="small">
                    {{ trashLabel(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="开始时间" min-width="132">
                <template #default="{ row }">{{ formatTime(row.started_at) }}</template>
              </el-table-column>
              <el-table-column label="最近更新" min-width="132">
                <template #default="{ row }">{{ formatTime(row.last_update_at) }}</template>
              </el-table-column>
              <el-table-column label="停止时间" min-width="132">
                <template #default="{ row }">{{ formatTime(row.stopped_at) }}</template>
              </el-table-column>
              <el-table-column label="会话时长" width="72">
                <template #default="{ row }">{{ row.acct_session_time || 0 }} 秒</template>
              </el-table-column>
              <el-table-column label="入 / 出流量" min-width="98" show-overflow-tooltip>
                <template #default="{ row }">
                  {{ formatBytes(row.input_octets) }} / {{ formatBytes(row.output_octets) }}
                </template>
              </el-table-column>
              <el-table-column prop="terminate_cause" label="下线原因" min-width="68" show-overflow-tooltip>
                <template #default="{ row }">{{ row.terminate_cause || '-' }}</template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无计费会话" :image-size="72" />
              </template>
            </el-table>
          </div>
          <div class="wb-footer">
            <span class="wb-footer-info">
              会话记录 · 共 {{ formatCount(sessionsTotal) }} 条
            </span>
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
        </el-tab-pane>

        <!-- 审计日志 -->
        <el-tab-pane label="审计日志" name="audit">
          <div class="wb-table-wrap dense-table" v-loading="logsLoading">
            <!-- 审计日志压缩列宽与单元格左右间距，确保 1440 视口下 11 列完整展示 -->
            <el-table :data="logs" height="100%">
              <el-table-column type="expand" width="36">
                <template #default="{ row }">
                  <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                </template>
              </el-table-column>
              <el-table-column label="时间" min-width="146">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="事件类型" width="84">
                <template #default="{ row }">{{ eventTypeLabel(row.event_type) }}</template>
              </el-table-column>
              <el-table-column prop="username" label="用户名" min-width="90" show-overflow-tooltip />
              <el-table-column label="NAS 客户端" min-width="110" show-overflow-tooltip>
                <template #default="{ row }">{{ row.nas_name || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="88">
                <template #default="{ row }">
                  <el-tag :type="statusTagType(row.status)" size="small" effect="light">
                    {{ statusLabel(row.status) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="reply_code" label="响应码" width="66" align="center">
                <template #default="{ row }">{{ row.reply_code ?? '-' }}</template>
              </el-table-column>
              <el-table-column prop="reply_message" label="结果消息" min-width="190" show-overflow-tooltip />
              <el-table-column prop="nas_ip" label="NAS IP" width="116" show-overflow-tooltip>
                <template #default="{ row }">{{ row.nas_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="session_id" label="会话 ID" min-width="120" show-overflow-tooltip>
                <template #default="{ row }">{{ row.session_id || '-' }}</template>
              </el-table-column>
              <el-table-column prop="created_by" label="发起人" width="76" show-overflow-tooltip>
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无认证审计日志" :image-size="72" />
              </template>
            </el-table>
          </div>
          <div class="wb-footer">
            <span class="wb-footer-info">
              事件记录 · 共 {{ formatCount(logsTotal) }} 条
            </span>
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
        </el-tab-pane>
      </el-tabs>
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
          <!-- 会话 / 空闲超时拆成独立两行，避免弹窗宽度不足时单位说明换行错位 -->
          <el-form-item label="会话超时">
            <el-input-number v-model="policyForm.session_timeout" :min="0" :max="86400" controls-position="right" />
            <span class="ml-6 muted">Session-Timeout（秒）</span>
          </el-form-item>
          <el-form-item label="空闲超时">
            <el-input-number v-model="policyForm.idle_timeout" :min="0" :max="86400" controls-position="right" />
            <span class="ml-6 muted">Idle-Timeout（秒）</span>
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
        <!-- 认证 / 计费端口拆成独立两行，避免弹窗宽度不足时说明换行错位 -->
        <el-form-item label="认证端口">
          <el-input-number v-model="externalForm.auth_port" :min="1" :max="65535" controls-position="right" />
          <span class="ml-6 muted">UDP · Authentication</span>
        </el-form-item>
        <el-form-item label="计费端口">
          <el-input-number v-model="externalForm.acct_port" :min="1" :max="65535" controls-position="right" />
          <span class="ml-6 muted">UDP · Accounting</span>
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
/* 根节点：与文件服务器一致的 wb-panel 单卡布局，去掉多余间距 */
.radius-page {
  gap: 0;
}

/* 卡片头部：标题与右侧说明 / 链接同一行展示 */
.card-header-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

/* 运行状态卡片：参考系统设置紧凑风格，每行 4 个等宽指标格 */
.radius-status-card :deep(.el-card__body) {
  padding: 0;
}

.radius-status-card :deep(.el-descriptions__table) {
  width: 100%;
  table-layout: fixed;
}

.radius-status-card :deep(.el-descriptions__cell) {
  padding: 3px 10px;
  line-height: 20px;
  overflow-wrap: anywhere;
}

.radius-status-card :deep(.el-descriptions__label) {
  width: 150px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.status-card-error {
  margin-top: 0;
  padding: 4px 10px 8px;
}

/* 运行状态行：标签与补充说明横向排列，窄屏自动换行 */
.server-status-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.descriptor-tip {
  margin-left: 7px;
}

.server-error {
  margin-top: 6px;
  color: var(--el-color-danger);
  font-size: 12px;
  line-height: 1.5;
  word-break: break-all;
}

.overview-latest {
  margin-top: 10px;
  font-size: 12px;
}

/* 配置表单：与文件服务器一致的横向设置行样式 */
.setting-form {
  max-width: none;
}

.setting-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: nowrap;
}

.setting-column {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

/* 配置说明文字单行展示，超出时省略并通过 title 查看全文 */
.setting-tip {
  flex: 1;
  min-width: 0;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.form-tip {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
}

.form-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.action-hint {
  font-size: 12px;
  line-height: 1.5;
}

.source-status-row {
  margin-top: 2px;
}

/* 服务器优先级预览列表 */
.priority-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.priority-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.priority-name {
  font-weight: 550;
  color: var(--el-text-color-primary);
}

/* 卡片内嵌表格：使用表格自身 max-height 滚动，不再撑满容器 */
.table-inner {
  overflow: visible;
}

/* 宽表（外部服务器 / 授权策略 / 计费会话 / 审计日志）单元格左右间距收紧到 8px，配合压缩列宽实现 1440 全可见 */
.table-inner :deep(.el-table .cell),
.dense-table :deep(.el-table .cell) {
  padding: 0 8px;
}

.table-inner > .el-table {
  height: auto;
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

.guide-facts {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  line-height: 1.6;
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
@media (max-width: 960px) {
  .setting-row {
    flex-wrap: wrap;
  }
  .setting-tip {
    white-space: normal;
  }
}

@media (max-width: 640px) {
  .setting-form :deep(.el-input),
  .setting-form :deep(.el-select),
  .setting-form :deep(.el-input-number) {
    max-width: 100%;
  }
  .setting-row > :deep(.el-input),
  .setting-row > :deep(.el-select) {
    width: 100% !important;
  }
  .form-actions {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>