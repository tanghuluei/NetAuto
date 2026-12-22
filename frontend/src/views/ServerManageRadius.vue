<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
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

const activeTab = ref('server')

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
    ElMessage.success('内置 RADIUS 配置已保存；监听地址 / 端口变更需重启独立 RADIUS 服务进程生效')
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
  proxy_timeout_seconds: 3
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
      proxy_timeout_seconds: data.proxy_timeout_seconds || 3
    })
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    failoverLoading.value = false
  }
}

async function submitFailoverConfig() {
  if (failoverSaving.value) return
  failoverSaving.value = true
  try {
    const data = await updateRadiusFailoverConfig({ ...failoverForm })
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

async function handleProbeExternal(row: RadiusExternalServer) {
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
  }
}

function externalStatusLabel(row: RadiusExternalServer) {
  if (!row.enabled) return '已停用'
  return row.online ? '在线' : '离线'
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

function refreshAll() {
  loadBuiltinConfig()
  loadExternalTab()
  loadNasClients()
  loadPolicies()
  loadSessions(false)
  loadAuditLogs(false)
}

watch(activeTab, (tab) => {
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
  if (activeTab.value === 'server') {
    try {
      const data = await getRadiusBuiltinConfig()
      if (builtinConfig.value) {
        builtinConfig.value = {
          ...builtinConfig.value,
          runtime: data.runtime,
          has_default_secret: data.has_default_secret
        }
      }
    } catch {
      // 状态查询失败保留上一次快照
    }
  } else if (activeTab.value === 'external') {
    try {
      const data = await getRadiusFailoverConfig()
      failoverConfig.value = data
    } catch {
      // 主备状态查询失败保留上一次快照
    }
  }
}

// RADIUS 会话 / 审计日志 / 服务状态变化时由 SSE 推送静默刷新当前标签；有编辑表单的配置页不自动覆盖输入
useRealtime(
  'radius',
  () => {
    const tab = activeTab.value
    refreshRadiusRuntime()
    if (tab === 'external') {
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
  loadBuiltinConfig()
})
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div class="header-filters">
        <span class="muted">平台 RADIUS 前置代理：内置 RADIUS 认证 / 授权 / 计费，支持多台外部 RADIUS 对接、主动心跳探测与双向自动回退</span>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="refreshAll">刷新</el-button>
      </div>
    </div>

    <el-card shadow="never">
      <el-tabs v-model="activeTab" class="page-tabs">
        <el-tab-pane label="内置 RADIUS" name="server">
          <el-form ref="configFormRef" v-loading="configLoading" :model="configForm" label-width="140px" class="form-card config-form">
            <el-divider content-position="left">服务运行状态</el-divider>
            <el-form-item label="心跳状态">
              <el-tag :type="builtinConfig?.runtime.online ? 'success' : 'info'" size="small">
                {{ builtinConfig?.runtime.online ? '在线' : '离线' }}
              </el-tag>
              <span class="ml-6 muted">{{ builtinConfig?.runtime.message || '正在读取运行状态' }}</span>
            </el-form-item>
            <el-form-item v-if="builtinConfig?.runtime.online" label="运行信息">
              <span class="muted">
                主机 {{ builtinConfig.runtime.hostname || '-' }} / PID {{ builtinConfig.runtime.pid || '-' }} /
                认证 UDP {{ builtinConfig.runtime.auth_port }} / 计费 UDP {{ builtinConfig.runtime.acct_port }} /
                最近心跳 {{ formatTime(builtinConfig.runtime.heartbeat_at) }}
              </span>
            </el-form-item>
            <el-form-item v-if="builtinConfig" label="请求计数">
              <span class="muted">
                认证请求 {{ builtinConfig.runtime.auth_requests }}（通过 {{ builtinConfig.runtime.auth_accepts }} / 拒绝 {{ builtinConfig.runtime.auth_rejects }}），
                计费请求 {{ builtinConfig.runtime.acct_requests }}
              </span>
            </el-form-item>

            <el-divider content-position="left">内置 RADIUS 配置</el-divider>
            <el-form-item label="启用内置 RADIUS">
              <el-switch v-model="configForm.enabled" />
            </el-form-item>
            <el-form-item label="监听地址">
              <el-input v-model="configForm.bind_host" placeholder="0.0.0.0" />
            </el-form-item>
            <el-form-item label="认证 / 计费端口">
              <el-input-number v-model="configForm.auth_port" :min="1" :max="65535" />
              <span class="ml-6 muted">认证 UDP</span>
              <el-input-number v-model="configForm.acct_port" :min="1" :max="65535" style="margin-left: 16px" />
              <span class="ml-6 muted">计费 UDP</span>
            </el-form-item>
            <el-form-item label="全局默认共享密钥" :required="!builtinConfig?.has_default_secret">
              <el-input
                v-model="configForm.default_secret"
                type="password"
                show-password
                :placeholder="builtinConfig?.has_default_secret ? '已配置，留空表示保持原密钥' : '首次配置必须填写全局默认共享密钥'"
              />
              <div class="muted form-tip">未匹配到 NAS 客户端独立密钥时使用；各台 / 各网段可在「NAS 客户端」配置独立密钥。</div>
            </el-form-item>
            <el-form-item label="默认厂商">
              <el-select v-model="configForm.default_vendor" style="width: 100%">
                <el-option v-for="item in vendorOptions" :key="item.value" :label="item.label" :value="item.value" />
              </el-select>
              <div class="muted form-tip">用于未配置 NAS 客户端或按默认厂商生成授权 VSA。</div>
            </el-form-item>
            <el-form-item label="本地用户认证">
              <el-switch v-model="configForm.allow_local" />
              <span class="ml-6 muted">使用平台 users 表中的本地账号校验</span>
            </el-form-item>
            <el-form-item label="AD 域认证">
              <el-switch v-model="configForm.allow_ldap" />
              <span class="ml-6 muted">复用「系统设置 - LDAP / AD 域」配置，任意 AD 账号绑定校验</span>
            </el-form-item>
            <el-form-item label="认证源顺序">
              <el-select v-model="configForm.auth_order" style="width: 100%">
                <el-option label="先本地用户，后 AD 域" value="local_first" />
                <el-option label="先 AD 域，后本地用户" value="ldap_first" />
              </el-select>
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :loading="configSaving" @click="submitBuiltinConfig">保存配置</el-button>
              <span class="ml-6 muted">监听地址 / 端口变更需同步容器端口映射并重启独立 RADIUS 服务进程</span>
            </el-form-item>
          </el-form>
        </el-tab-pane>

        <el-tab-pane label="外部 RADIUS" name="external">
          <el-form v-loading="failoverLoading" :model="failoverForm" label-width="140px" class="form-card config-form external-config-form">
            <el-divider content-position="left">主备与自动回退</el-divider>
            <el-form-item label="当前主用侧">
              <el-radio-group v-model="failoverForm.primary_source">
                <el-radio value="builtin">内置 RADIUS</el-radio>
                <el-radio value="external">外部 RADIUS</el-radio>
              </el-radio-group>
              <div class="muted form-tip">
                交换机统一指向平台 RADIUS 端口；当前主用侧不可用时自动回退到另一侧，主用恢复后自动切回。当前主用为内置且内置不可用时临时兜底外部离线服务器。
              </div>
            </el-form-item>
            <el-form-item label="当前可用状态">
              <el-tag :type="failoverConfig?.builtin_available ? 'success' : 'info'" size="small">
                内置 {{ failoverConfig?.builtin_available ? '可用' : (failoverConfig?.builtin_enabled ? '不可用' : '已停用') }}
              </el-tag>
              <el-tag
                :type="failoverConfig && failoverConfig.external_online_total > 0 ? 'success' : 'info'"
                size="small"
                style="margin-left: 8px"
              >
                外部在线 {{ failoverConfig?.external_online_total ?? 0 }} / 启用 {{ failoverConfig?.external_enabled_total ?? 0 }}
              </el-tag>
            </el-form-item>
            <el-form-item label="主动心跳探测">
              <el-input-number v-model="failoverForm.probe_interval_seconds" :min="5" :max="3600" />
              <span class="ml-6 muted">探测间隔（秒）</span>
              <el-input-number v-model="failoverForm.probe_timeout_seconds" :min="1" :max="10" style="margin-left: 16px" />
              <span class="ml-6 muted">单次探测超时（秒）</span>
            </el-form-item>
            <el-form-item label="转发等待超时">
              <el-input-number v-model="failoverForm.proxy_timeout_seconds" :min="1" :max="30" />
              <span class="ml-6 muted">秒，超时视为该外部服务器不可用并尝试下一台 / 回退另一侧</span>
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :loading="failoverSaving" @click="submitFailoverConfig">保存主备配置</el-button>
              <span class="ml-6 muted">仅主动 UDP 探测判定外部在线状态；认证 / 计费业务失败不会改写探测结论</span>
            </el-form-item>
          </el-form>

          <div class="tab-toolbar">
            <el-button type="primary" :icon="Plus" @click="openCreateExternal">新增外部 RADIUS 服务器</el-button>
            <el-button :icon="Refresh" @click="loadExternalTab">刷新状态</el-button>
            <span class="muted">按优先级从小到大（数值越小越优先）尝试在线服务器；认证 / 计费请求按实时代理密钥重签转发</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="externalLoading" :data="externalServers" height="100%" border stripe empty-text="暂无外部 RADIUS 服务器">
              <el-table-column prop="name" label="名称" min-width="150" />
              <el-table-column label="地址 / 端口" min-width="200">
                <template #default="{ row }">
                  {{ row.host }} / 认证 {{ row.auth_port }} / 计费 {{ row.acct_port }}
                </template>
              </el-table-column>
              <el-table-column prop="priority" label="优先级" width="85" />
              <el-table-column label="心跳状态" width="105">
                <template #default="{ row }">
                  <el-tag :type="!row.enabled ? 'info' : row.online ? 'success' : 'danger'" size="small">
                    {{ externalStatusLabel(row) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="延迟" width="90">
                <template #default="{ row }">{{ row.online && row.latency_ms ? row.latency_ms + ' ms' : '-' }}</template>
              </el-table-column>
              <el-table-column label="最近心跳" min-width="165">
                <template #default="{ row }">{{ formatTime(row.heartbeat_at) }}</template>
              </el-table-column>
              <el-table-column label="最近错误" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.last_error || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="85">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="描述" min-width="150" show-overflow-tooltip>
                <template #default="{ row }">{{ row.description || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="190" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" @click="handleProbeExternal(row)">探测</el-button>
                  <el-button link type="primary" @click="openEditExternal(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDeleteExternal(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane label="NAS 客户端" name="nas">
          <div class="tab-toolbar">
            <el-button type="primary" :icon="Plus" @click="openCreateNas">新增 NAS 客户端</el-button>
            <span class="muted">按来源 IP / NAS-IP-Address 匹配网段（更具体前缀优先），独立密钥优先于全局默认密钥</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="nasLoading" :data="nasClients" height="100%" border stripe empty-text="暂无 NAS 客户端">
              <el-table-column prop="name" label="名称" min-width="150" />
              <el-table-column prop="ip_cidr" label="IP / 网段" min-width="160" />
              <el-table-column label="厂商" width="140">
                <template #default="{ row }">{{ vendorLabel(row.vendor) }}</template>
              </el-table-column>
              <el-table-column label="共享密钥" width="110">
                <template #default="{ row }">
                  <el-tag :type="row.has_shared_secret ? 'success' : 'info'" size="small">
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
              <el-table-column label="操作" width="140">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openEditNas(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDeleteNas(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane label="授权策略" name="policies">
          <div class="tab-toolbar">
            <el-button type="primary" :icon="Plus" @click="openCreatePolicy">新增策略</el-button>
            <span class="muted">按优先级从小到大匹配；未命中任何策略时默认拒绝</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="policiesLoading" :data="policies" height="100%" border stripe empty-text="暂无授权策略">
              <el-table-column prop="priority" label="优先级" width="85" />
              <el-table-column prop="name" label="策略名称" min-width="140" />
              <el-table-column label="匹配方式" width="105">
                <template #default="{ row }">{{ matchTypeLabel(row.match_type) }}</template>
              </el-table-column>
              <el-table-column label="匹配内容" min-width="150">
                <template #default="{ row }">{{ row.match_value || '-' }}</template>
              </el-table-column>
              <el-table-column label="动作" width="85">
                <template #default="{ row }">
                  <el-tag :type="row.action === 'allow' ? 'success' : 'danger'" size="small">
                    {{ row.action === 'allow' ? '放行' : '拒绝' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="权限等级" width="95">
                <template #default="{ row }">{{ row.action === 'allow' ? row.privilege : '-' }}</template>
              </el-table-column>
              <el-table-column label="VLAN" width="80">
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
              <el-table-column label="状态" width="85">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="remark" label="备注" min-width="140">
                <template #default="{ row }">{{ row.remark || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <el-button link type="primary" @click="openEditPolicy(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDeletePolicy(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane label="认证测试" name="test">
          <el-form ref="testFormRef" :model="testForm" :rules="testRules" label-width="130px" class="form-card">
            <el-form-item label="NAS 客户端">
              <el-select v-model="testForm.nas_client_id" clearable placeholder="可选，选择后按其厂商生成授权属性" style="width: 100%">
                <el-option
                  v-for="item in nasClients"
                  :key="item.id"
                  :label="item.name + ' (' + item.ip_cidr + ' / ' + vendorLabel(item.vendor) + ')'"
                  :value="item.id"
                />
              </el-select>
            </el-form-item>
            <el-form-item label="用户名" prop="username">
              <el-input v-model="testForm.username" placeholder="本地用户名或 AD 账号（支持 DOMAIN\\user / user@domain）" />
            </el-form-item>
            <el-form-item label="密码" prop="password">
              <el-input v-model="testForm.password" type="password" show-password placeholder="请输入待认证密码" />
            </el-form-item>
            <el-form-item label="NAS IP">
              <el-input v-model="testForm.nas_ip" placeholder="可选，例如 10.0.0.1" />
            </el-form-item>
            <el-form-item label="NAS 标识">
              <el-input v-model="testForm.nas_identifier" placeholder="NAS-Identifier" />
            </el-form-item>
            <el-form-item label="AD 组（可选）">
              <el-input v-model="testForm.groups" placeholder="留空则 AD 账号自动读取 memberOf；模拟多组用英文逗号分隔" />
            </el-form-item>
            <el-form-item label="主叫 / 被叫 ID">
              <el-input v-model="testForm.calling_station_id" placeholder="Calling-Station-Id" style="width: 48%" />
              <el-input v-model="testForm.called_station_id" placeholder="Called-Station-Id" style="width: 48%; margin-left: 4%" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :loading="testSubmitting" @click="submitAuthTest">提交认证测试</el-button>
              <span class="ml-6 muted">测试在后台执行，按与真实 Access-Request 相同的认证 / 授权逻辑，结果写入「审计日志」</span>
            </el-form-item>
          </el-form>
        </el-tab-pane>

        <el-tab-pane label="计费会话" name="sessions">
          <div class="toolbar audit-filters">
            <el-input v-model="sessionFilters.q" placeholder="搜索用户名 / 会话 ID / NAS / 帧 IP" clearable :prefix-icon="Search" @keyup.enter="searchSessions" @clear="searchSessions" />
            <el-select v-model="sessionFilters.status" placeholder="会话状态" clearable @change="searchSessions">
              <el-option label="在线" value="active" />
              <el-option label="已停止" value="stopped" />
            </el-select>
            <el-button type="primary" :icon="Search" @click="searchSessions">查询</el-button>
            <el-button :icon="Refresh" @click="resetSessionFilters">重置</el-button>
            <span class="muted">共 {{ sessionsTotal }} 条</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="sessionsLoading" :data="sessions" height="100%" border stripe empty-text="暂无计费会话">
              <el-table-column type="expand">
                <template #default="{ row }">
                  <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                </template>
              </el-table-column>
              <el-table-column prop="session_id" label="会话 ID" min-width="150" />
              <el-table-column prop="username" label="用户名" min-width="120" />
              <el-table-column label="NAS 客户端 / IP" min-width="160">
                <template #default="{ row }">{{ row.nas_name || '-' }} / {{ row.nas_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="framed_ip" label="帧 IP" width="130">
                <template #default="{ row }">{{ row.framed_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="calling_station_id" label="终端 MAC / 主叫" min-width="140">
                <template #default="{ row }">{{ row.calling_station_id || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.status === 'active' ? 'success' : 'info'" size="small">{{ trashLabel(row.status) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="开始时间" min-width="160">
                <template #default="{ row }">{{ formatTime(row.started_at) }}</template>
              </el-table-column>
              <el-table-column label="最近更新" min-width="160">
                <template #default="{ row }">{{ formatTime(row.last_update_at) }}</template>
              </el-table-column>
              <el-table-column label="停止时间" min-width="160">
                <template #default="{ row }">{{ formatTime(row.stopped_at) }}</template>
              </el-table-column>
              <el-table-column label="会话时长" width="100">
                <template #default="{ row }">{{ row.acct_session_time || 0 }} 秒</template>
              </el-table-column>
              <el-table-column label="入 / 出流量" min-width="150">
                <template #default="{ row }">{{ formatBytes(row.input_octets) }} / {{ formatBytes(row.output_octets) }}</template>
              </el-table-column>
              <el-table-column prop="terminate_cause" label="下线原因" min-width="130">
                <template #default="{ row }">{{ row.terminate_cause || '-' }}</template>
              </el-table-column>
            </el-table>
          </div>
          <div class="pagination">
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

        <el-tab-pane label="审计日志" name="audit">
          <div class="toolbar audit-filters">
            <el-input v-model="logFilters.q" placeholder="搜索用户名 / NAS / 结果消息" clearable :prefix-icon="Search" @keyup.enter="searchLogs" @clear="searchLogs" />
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
            <span class="muted">共 {{ logsTotal }} 条</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="logsLoading" :data="logs" height="100%" border stripe empty-text="暂无认证审计日志">
              <el-table-column type="expand">
                <template #default="{ row }">
                  <pre class="detail-json">{{ formatJson(row.detail) }}</pre>
                </template>
              </el-table-column>
              <el-table-column label="时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="事件类型" width="100">
                <template #default="{ row }">{{ eventTypeLabel(row.event_type) }}</template>
              </el-table-column>
              <el-table-column prop="username" label="用户名" min-width="120" />
              <el-table-column label="NAS 客户端" min-width="150">
                <template #default="{ row }">{{ row.nas_name || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }">
                  <el-tag :type="statusTagType(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="reply_code" label="响应码" width="85">
                <template #default="{ row }">{{ row.reply_code ?? '-' }}</template>
              </el-table-column>
              <el-table-column prop="reply_message" label="结果消息" min-width="200" show-overflow-tooltip />
              <el-table-column prop="nas_ip" label="NAS IP" width="130">
                <template #default="{ row }">{{ row.nas_ip || '-' }}</template>
              </el-table-column>
              <el-table-column prop="session_id" label="会话 ID" min-width="130">
                <template #default="{ row }">{{ row.session_id || '-' }}</template>
              </el-table-column>
              <el-table-column prop="created_by" label="发起人" width="100">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
            </el-table>
          </div>
          <div class="pagination">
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
    </el-card>

    <el-dialog
      v-model="nasDialogVisible"
      :title="nasForm.id ? '编辑 NAS 客户端' : '新增 NAS 客户端'"
      width="560px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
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
      :title="policyForm.id ? '编辑授权策略' : '新增授权策略'"
      width="640px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="policyFormRef" :model="policyForm" :rules="policyRules" label-width="120px">
        <el-form-item label="策略名称" prop="name">
          <el-input v-model="policyForm.name" placeholder="请输入策略名称" />
        </el-form-item>
        <el-form-item label="优先级">
          <el-input-number v-model="policyForm.priority" :min="1" :max="9999" />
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
            <el-input-number v-model="policyForm.privilege" :min="0" :max="15" />
            <span class="ml-6 muted">0-15，按 NAS 厂商映射为 Cisco / 华为 / H3C 等 VSA 或 Exec-Privilege</span>
          </el-form-item>
          <el-form-item label="动态 VLAN">
            <el-input-number v-model="policyForm.vlan_id" :min="0" :max="4094" />
            <span class="ml-6 muted">0 表示不下发；>0 下发 RFC 3580 标准 Tunnel 属性</span>
          </el-form-item>
          <el-form-item label="Filter-Id">
            <el-input v-model="policyForm.filter_id" placeholder="标准属性 Filter-Id (11)，留空不下发" />
          </el-form-item>
          <el-form-item label="会话 / 空闲超时">
            <el-input-number v-model="policyForm.session_timeout" :min="0" :max="86400" />
            <span class="ml-6 muted">Session-Timeout 秒</span>
            <el-input-number v-model="policyForm.idle_timeout" :min="0" :max="86400" style="margin-left: 16px" />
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
      :title="externalForm.id ? '编辑外部 RADIUS 服务器' : '新增外部 RADIUS 服务器'"
      width="560px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="externalFormRef" :model="externalForm" :rules="externalRules" label-width="120px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="externalForm.name" placeholder="例如 总部 RADIUS / 灾备 RADIUS" />
        </el-form-item>
        <el-form-item label="服务器地址" prop="host">
          <el-input v-model="externalForm.host" placeholder="外部 RADIUS IP 或域名" />
        </el-form-item>
        <el-form-item label="认证 / 计费端口">
          <el-input-number v-model="externalForm.auth_port" :min="1" :max="65535" />
          <span class="ml-6 muted">认证 UDP</span>
          <el-input-number v-model="externalForm.acct_port" :min="1" :max="65535" style="margin-left: 16px" />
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
          <el-input-number v-model="externalForm.priority" :min="1" :max="9999" />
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
.audit-filters {
  margin-bottom: 10px;
}

.audit-filters .el-select {
  width: 150px;
}

.form-card {
  max-width: 820px;
  overflow: auto;
}

.config-form {
  padding-right: 12px;
}

.external-config-form {
  flex-shrink: 0;
  margin-bottom: 12px;
}

.form-tip {
  width: 100%;
  font-size: 12px;
  line-height: 1.6;
  margin-top: 4px;
}

.detail-json {
  margin: 0;
  padding: 12px;
  max-height: 260px;
  overflow: auto;
  background: var(--el-fill-color-light);
  border-radius: 4px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}

</style>
