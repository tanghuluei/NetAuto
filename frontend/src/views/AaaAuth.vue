<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createRadiusPolicy,
  createRadiusServer,
  deleteRadiusPolicy,
  deleteRadiusServer,
  getErrorMessage,
  getRadiusAuditLogs,
  getRadiusPolicies,
  getRadiusServers,
  recordRadiusAccounting,
  testRadiusAuth,
  updateRadiusPolicy,
  updateRadiusServer
} from '../api'
import { formatJson, formatTime, type RadiusAuditLog, type RadiusPolicy, type RadiusServer } from '../types'
import { useAutoRefresh } from '../utils/useAutoRefresh'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const activeTab = ref('servers')

// ---------- RADIUS 服务器 ----------
const servers = ref<RadiusServer[]>([])
const serversLoading = ref(false)
const serverDialogVisible = ref(false)
const serverSaving = ref(false)
const serverFormRef = ref<FormInstance>()
const serverForm = reactive({
  id: null as number | null,
  name: '',
  host: '',
  auth_port: 1812,
  acct_port: 1813,
  shared_secret: '',
  timeout: 3,
  retries: 2,
  enabled: true,
  description: ''
})
const serverHasSecret = ref(false)
const serverRules: FormRules = {
  name: [{ required: true, message: '请输入服务器名称', trigger: 'blur' }],
  host: [{ required: true, message: '请输入服务器地址', trigger: 'blur' }]
}

async function loadServers() {
  serversLoading.value = true
  try {
    const result = await getRadiusServers()
    servers.value = result.items || []
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    serversLoading.value = false
  }
}

function openCreateServer() {
  serverHasSecret.value = false
  Object.assign(serverForm, {
    id: null,
    name: '',
    host: '',
    auth_port: 1812,
    acct_port: 1813,
    shared_secret: '',
    timeout: 3,
    retries: 2,
    enabled: true,
    description: ''
  })
  serverDialogVisible.value = true
}

function openEditServer(row: RadiusServer) {
  serverHasSecret.value = !!row.has_shared_secret
  Object.assign(serverForm, {
    id: row.id,
    name: row.name,
    host: row.host,
    auth_port: row.auth_port,
    acct_port: row.acct_port,
    shared_secret: '',
    timeout: row.timeout,
    retries: row.retries,
    enabled: row.enabled,
    description: row.description || ''
  })
  serverDialogVisible.value = true
}

async function submitServer() {
  if (!serverFormRef.value || serverSaving.value) return
  try {
    await serverFormRef.value.validate()
  } catch {
    return
  }
  if (!serverForm.id && !serverForm.shared_secret) {
    ElMessage.warning('新增服务器时必须填写共享密钥')
    return
  }
  serverSaving.value = true
  const payload: Record<string, any> = {
    name: serverForm.name.trim(),
    host: serverForm.host.trim(),
    auth_port: serverForm.auth_port,
    acct_port: serverForm.acct_port,
    timeout: serverForm.timeout,
    retries: serverForm.retries,
    enabled: serverForm.enabled,
    description: serverForm.description.trim()
  }
  if (serverForm.shared_secret) payload.shared_secret = serverForm.shared_secret
  try {
    if (serverForm.id) {
      await updateRadiusServer(serverForm.id, payload)
      ElMessage.success('RADIUS 服务器已更新')
    } else {
      await createRadiusServer(payload)
      ElMessage.success('RADIUS 服务器已创建')
    }
    serverDialogVisible.value = false
    await loadServers()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    serverSaving.value = false
  }
}

async function handleDeleteServer(row: RadiusServer) {
  try {
    await ElMessageBox.confirm(
      `确定删除 RADIUS 服务器「${row.name}」吗？相关审计日志会保留。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteRadiusServer(row.id)
    ElMessage.success('删除成功')
    await loadServers()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') ElMessage.error(getErrorMessage(error))
  }
}

// ---------- 认证分权策略 ----------
const policies = ref<RadiusPolicy[]>([])
const policiesLoading = ref(false)
const policyDialogVisible = ref(false)
const policySaving = ref(false)
const policyFormRef = ref<FormInstance>()
const policyForm = reactive({
  id: null as number | null,
  name: '',
  priority: 100,
  match_type: 'all' as 'all' | 'user' | 'group',
  match_value: '',
  action: 'allow' as 'allow' | 'deny',
  role: 'viewer' as 'admin' | 'approver' | 'viewer',
  scope: '',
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
    role: 'viewer',
    scope: '',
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
    role: row.role,
    scope: row.scope || '',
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
    ElMessage.warning('按用户或组匹配时必须填写匹配内容')
    return
  }
  policySaving.value = true
  const payload = {
    name: policyForm.name.trim(),
    priority: policyForm.priority,
    match_type: policyForm.match_type,
    match_value: policyForm.match_type === 'all' ? '' : policyForm.match_value.trim(),
    action: policyForm.action,
    role: policyForm.role,
    scope: policyForm.scope.trim(),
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
      `确定删除认证分权策略「${row.name}」吗？`,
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

// ---------- 认证测试 / 计费事件 ----------
const testFormRef = ref<FormInstance>()
const testSubmitting = ref(false)
const testForm = reactive({
  server_id: null as number | null,
  username: '',
  password: '',
  nas_ip: '',
  nas_identifier: 'netauto',
  calling_station_id: '',
  called_station_id: '',
  groups: ''
})
const testRules: FormRules = {
  server_id: [{ required: true, message: '请选择 RADIUS 服务器', trigger: 'change' }],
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
  if (!testForm.server_id) return
  testSubmitting.value = true
  try {
    const result = await testRadiusAuth({
      server_id: testForm.server_id,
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
    await loadAuditLogs()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    testSubmitting.value = false
  }
}

const accountingDialogVisible = ref(false)
const accountingSaving = ref(false)
const accountingForm = reactive({
  server_id: null as number | null,
  username: '',
  status: 'start' as 'start' | 'interim' | 'stop',
  nas_ip: '',
  session_id: '',
  calling_station_id: '',
  called_station_id: ''
})

function openAccountingDialog() {
  Object.assign(accountingForm, {
    server_id: servers.value[0]?.id ?? null,
    username: '',
    status: 'start',
    nas_ip: '',
    session_id: '',
    calling_station_id: '',
    called_station_id: ''
  })
  accountingDialogVisible.value = true
}

async function submitAccounting() {
  if (!accountingForm.username.trim()) {
    ElMessage.warning('请输入用户名')
    return
  }
  accountingSaving.value = true
  try {
    await recordRadiusAccounting({
      server_id: accountingForm.server_id || null,
      username: accountingForm.username.trim(),
      status: accountingForm.status,
      nas_ip: accountingForm.nas_ip.trim(),
      session_id: accountingForm.session_id.trim(),
      calling_station_id: accountingForm.calling_station_id.trim(),
      called_station_id: accountingForm.called_station_id.trim(),
      detail: {}
    })
    ElMessage.success('计费事件已记录')
    accountingDialogVisible.value = false
    await loadAuditLogs()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    accountingSaving.value = false
  }
}

// ---------- 审计日志 ----------
const logs = ref<RadiusAuditLog[]>([])
const logsLoading = ref(false)
const logsTotal = ref(0)
const logsPage = ref(1)
const logsPageSize = ref(30)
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

function eventTypeLabel(value: string) {
  return { auth: '认证', accounting: '计费', platform: '平台登录' }[value] || value || '-'
}

function statusTagType(value: string): TagType {
  if (value === 'accept' || value === 'success') return 'success'
  if (value === 'reject' || value === 'failed' || value === 'error') return 'danger'
  if (value === 'challenge') return 'warning'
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
  return { all: '全部用户', user: '按用户名', group: '按AD组' }[value] || value
}

function roleLabel(value: string) {
  return { admin: '管理员', approver: '审批用户', viewer: '普通用户' }[value] || value
}

watch(activeTab, (tab) => {
  if (tab === 'servers') loadServers()
  if (tab === 'policies') loadPolicies()
  if (tab === 'test') loadServers()
  if (tab === 'audit') loadAuditLogs()
})

onMounted(() => {
  loadServers()
})

// 后台认证测试完成后自动刷新审计日志
useAutoRefresh(() => loadAuditLogs(false), {
  interval: 5000,
  enabled: () => activeTab.value === 'audit'
})
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div class="header-filters">
        <span class="muted">Radius 认证、分权授权与认证 / 计费审计统一管理</span>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="() => { loadServers(); loadPolicies(); loadAuditLogs() }">刷新</el-button>
      </div>
    </div>

    <el-card shadow="never">
      <el-tabs v-model="activeTab" class="aaa-tabs">
        <el-tab-pane label="RADIUS 服务器" name="servers">
          <div class="tab-toolbar">
            <el-button type="primary" :icon="Plus" @click="openCreateServer">新增服务器</el-button>
          </div>
          <div class="table-wrap">
            <el-table v-loading="serversLoading" :data="servers" height="100%" border stripe empty-text="暂无 RADIUS 服务器">
              <el-table-column prop="name" label="名称" min-width="150" />
              <el-table-column label="服务器地址" min-width="170">
                <template #default="{ row }">{{ row.host }}:{{ row.auth_port }}</template>
              </el-table-column>
              <el-table-column prop="acct_port" label="计费端口" width="100" />
              <el-table-column label="超时 / 重试" width="120">
                <template #default="{ row }">{{ row.timeout }} 秒 / {{ row.retries }} 次</template>
              </el-table-column>
              <el-table-column label="共享密钥" width="110">
                <template #default="{ row }">
                  <el-tag :type="row.has_shared_secret ? 'success' : 'info'" size="small">
                    {{ row.has_shared_secret ? '已配置' : '未配置' }}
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
                  <el-button link type="primary" @click="openEditServer(row)">编辑</el-button>
                  <el-button link type="danger" @click="handleDeleteServer(row)">删除</el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane label="认证分权策略" name="policies">
          <div class="tab-toolbar">
            <el-button type="primary" :icon="Plus" @click="openCreatePolicy">新增策略</el-button>
            <span class="muted">按优先级从小到大匹配；未命中任何策略时默认拒绝</span>
          </div>
          <div class="table-wrap">
            <el-table v-loading="policiesLoading" :data="policies" height="100%" border stripe empty-text="暂无认证分权策略">
              <el-table-column prop="priority" label="优先级" width="90" />
              <el-table-column prop="name" label="策略名称" min-width="150" />
              <el-table-column label="匹配方式" width="110">
                <template #default="{ row }">{{ matchTypeLabel(row.match_type) }}</template>
              </el-table-column>
              <el-table-column label="匹配内容" min-width="160">
                <template #default="{ row }">{{ row.match_value || '-' }}</template>
              </el-table-column>
              <el-table-column label="动作" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.action === 'allow' ? 'success' : 'danger'" size="small">
                    {{ row.action === 'allow' ? '放行' : '拒绝' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="授权角色" width="110">
                <template #default="{ row }">{{ row.action === 'allow' ? roleLabel(row.role) : '-' }}</template>
              </el-table-column>
              <el-table-column prop="scope" label="授权范围" min-width="150">
                <template #default="{ row }">{{ row.scope || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="remark" label="备注" min-width="150">
                <template #default="{ row }">{{ row.remark || '-' }}</template>
              </el-table-column>
              <el-table-column label="操作" width="140">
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
            <el-form-item label="RADIUS 服务器" prop="server_id">
              <el-select v-model="testForm.server_id" placeholder="请选择 RADIUS 服务器" style="width: 100%">
                <el-option v-for="item in servers" :key="item.id" :label="item.name + ' (' + item.host + ')'" :value="item.id" />
              </el-select>
            </el-form-item>
            <el-form-item label="用户名" prop="username">
              <el-input v-model="testForm.username" placeholder="请输入待认证用户名" />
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
              <el-input v-model="testForm.groups" placeholder="多个组用英文逗号分隔，用于按组匹配分权策略" />
            </el-form-item>
            <el-form-item label="主叫 / 被叫 ID">
              <el-input v-model="testForm.calling_station_id" placeholder="Calling-Station-Id" style="width: 48%" />
              <el-input v-model="testForm.called_station_id" placeholder="Called-Station-Id" style="width: 48%; margin-left: 4%" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" :loading="testSubmitting" @click="submitAuthTest">提交认证测试</el-button>
              <span class="muted ml-6">认证测试在后台执行，结果写入「认证审计」</span>
            </el-form-item>
          </el-form>
        </el-tab-pane>

        <el-tab-pane label="认证审计" name="audit">
          <div class="header-filters audit-filters">
            <el-input v-model="logFilters.q" placeholder="搜索用户名 / 服务器 / 结果" clearable :prefix-icon="Search" @keyup.enter="searchLogs" @clear="searchLogs" />
            <el-select v-model="logFilters.event_type" placeholder="事件类型" clearable style="width: 140px" @change="searchLogs">
              <el-option label="认证" value="auth" />
              <el-option label="计费" value="accounting" />
              <el-option label="平台登录" value="platform" />
            </el-select>
            <el-select v-model="logFilters.status" placeholder="状态" clearable style="width: 130px" @change="searchLogs">
              <el-option label="认证通过 / 成功" value="accept" />
              <el-option label="认证拒绝" value="reject" />
              <el-option label="异常 / 失败" value="error" />
              <el-option label="挑战认证" value="challenge" />
            </el-select>
            <el-button type="primary" :icon="Search" @click="searchLogs">查询</el-button>
            <el-button :icon="Refresh" @click="resetLogFilters">重置</el-button>
            <el-button type="primary" plain @click="openAccountingDialog">记录计费事件</el-button>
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
              <el-table-column prop="server_name" label="RADIUS 服务器" min-width="140">
                <template #default="{ row }">{{ row.server_name || '-' }}</template>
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
              <el-table-column prop="created_by" label="发起人" width="100">
                <template #default="{ row }">{{ row.created_by || '-' }}</template>
              </el-table-column>
            </el-table>
          </div>
          <div class="pagination">
            <el-pagination
              v-model:current-page="logsPage"
              v-model:page-size="logsPageSize"
              :page-sizes="[30, 100, 200]"
              :total="logsTotal"
              layout="total, sizes, prev, pager, next"
              @current-change="() => loadAuditLogs()"
              @size-change="(size: number) => { logsPageSize = size; logsPage = 1; loadAuditLogs() }"
            />
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-dialog v-model="serverDialogVisible" :title="serverForm.id ? '编辑 RADIUS 服务器' : '新增 RADIUS 服务器'" width="560px">
      <el-form ref="serverFormRef" :model="serverForm" :rules="serverRules" label-width="110px">
        <el-form-item label="名称" prop="name">
          <el-input v-model="serverForm.name" placeholder="请输入服务器名称" />
        </el-form-item>
        <el-form-item label="服务器地址" prop="host">
          <el-input v-model="serverForm.host" placeholder="IP 或域名" />
        </el-form-item>
        <el-form-item label="认证端口">
          <el-input-number v-model="serverForm.auth_port" :min="1" :max="65535" />
        </el-form-item>
        <el-form-item label="计费端口">
          <el-input-number v-model="serverForm.acct_port" :min="1" :max="65535" />
        </el-form-item>
        <el-form-item label="共享密钥" :required="!serverForm.id">
          <el-input v-model="serverForm.shared_secret" type="password" show-password :placeholder="serverForm.id && serverHasSecret ? '留空表示保持原密钥' : '请输入共享密钥'" />
        </el-form-item>
        <el-form-item label="超时 / 重试">
          <el-input-number v-model="serverForm.timeout" :min="1" :max="60" />
          <span class="ml-6 muted">秒</span>
          <el-input-number v-model="serverForm.retries" :min="0" :max="10" style="margin-left: 16px" />
          <span class="ml-6 muted">次</span>
        </el-form-item>
        <el-form-item label="启用">
          <el-switch v-model="serverForm.enabled" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="serverForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="serverDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="serverSaving" @click="submitServer">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="policyDialogVisible" :title="policyForm.id ? '编辑认证分权策略' : '新增认证分权策略'" width="600px">
      <el-form ref="policyFormRef" :model="policyForm" :rules="policyRules" label-width="110px">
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
          </el-select>
        </el-form-item>
        <el-form-item v-if="policyForm.match_type !== 'all'" label="匹配内容" required>
          <el-input v-model="policyForm.match_value" :placeholder="policyForm.match_type === 'user' ? '用户名，不区分大小写' : 'AD 组名或 DN'" />
        </el-form-item>
        <el-form-item label="授权动作">
          <el-radio-group v-model="policyForm.action">
            <el-radio value="allow">放行</el-radio>
            <el-radio value="deny">拒绝</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="policyForm.action === 'allow'" label="授权角色">
          <el-select v-model="policyForm.role" style="width: 100%">
            <el-option label="管理员" value="admin" />
            <el-option label="审批用户" value="approver" />
            <el-option label="普通用户" value="viewer" />
          </el-select>
        </el-form-item>
        <el-form-item label="授权范围">
          <el-input v-model="policyForm.scope" placeholder="可填写设备范围 / 命令权限等说明" />
        </el-form-item>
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

    <el-dialog v-model="accountingDialogVisible" title="记录计费事件" width="520px">
      <el-form :model="accountingForm" label-width="100px">
        <el-form-item label="RADIUS 服务器">
          <el-select v-model="accountingForm.server_id" clearable placeholder="可选" style="width: 100%">
            <el-option v-for="item in servers" :key="item.id" :label="item.name" :value="item.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="用户名" required>
          <el-input v-model="accountingForm.username" placeholder="请输入用户名" />
        </el-form-item>
        <el-form-item label="计费状态">
          <el-select v-model="accountingForm.status" style="width: 100%">
            <el-option label="计费开始" value="start" />
            <el-option label="计费更新" value="interim" />
            <el-option label="计费停止" value="stop" />
          </el-select>
        </el-form-item>
        <el-form-item label="NAS IP">
          <el-input v-model="accountingForm.nas_ip" />
        </el-form-item>
        <el-form-item label="会话 ID">
          <el-input v-model="accountingForm.session_id" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="accountingDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="accountingSaving" @click="submitAccounting">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.aaa-tabs {
  height: 100%;
  display: flex;
  flex-direction: column;
}

.aaa-tabs :deep(.el-tabs__content) {
  flex: 1;
  min-height: 0;
}

.aaa-tabs :deep(.el-tab-pane) {
  height: 100%;
  display: flex;
  flex-direction: column;
}

.tab-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
}

.audit-filters {
  margin-bottom: 12px;
}

.form-card {
  max-width: 760px;
}

.detail-json {
  margin: 0;
  padding: 12px;
  max-height: 260px;
  overflow: auto;
  background: #f5f7fa;
  border-radius: 4px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-all;
}

.table-wrap {
  flex: 1;
  min-height: 0;
}
</style>
