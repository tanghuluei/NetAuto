<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Connection, FolderOpened, Refresh, Search } from '@element-plus/icons-vue'
import {
  batchDeleteSyncUsers,
  batchUpdateSyncUsers,
  browseLdapDirectory,
  getErrorMessage,
  getLdapConfig,
  getLdapSyncRun,
  getSyncUsers,
  runLdapSync,
  saveLdapConfig
} from '../api'
import {
  formatTime,
  type LdapBrowseNode,
  type LdapConfig,
  type LdapSyncRun,
  type Role,
  type User
} from '../types'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const activeTab = ref<'users' | 'config'>('users')

const loading = ref(false)
const users = ref<User[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('users.sync', 30, PAGE_SIZE_OPTIONS))
const keyword = ref('')

// 手动同步改为后台任务：提交后轮询运行记录状态，期间按钮显示“同步中”
const syncing = ref(false)
let syncPollTimer: number | undefined
let syncPollStopped = false
const SYNC_POLL_INTERVAL_MS = 1500
const SYNC_POLL_MAX_ATTEMPTS = 160
const configLoading = ref(false)
const savingConfig = ref(false)
const hasBindPassword = ref(false)
const configForm = reactive({
  enabled: false,
  server_url: '',
  base_dn: '',
  bind_dn: '',
  bind_password: '',
  user_filter: '(&(objectCategory=person)(objectClass=user))',
  username_attribute: 'sAMAccountName',
  display_name_attribute: 'displayName',
  email_attribute: 'mail',
  default_role: 'viewer' as Role,
  connect_timeout: 1,
  // 同步范围：多选 OU / 容器、AD 组与指定用户，全部为空表示同步 Base DN 下全部用户
  sync_ous: [] as string[],
  sync_groups: [] as string[],
  sync_users: [] as string[],
  // 每个同步范围单独指定的角色，键为规范化后的 DN
  scope_roles: {} as Record<string, Role>
})

// 恢复默认配置时清空已保存绑定密码（仅在用户确认恢复默认并保存时生效）
const clearBindPassword = ref(false)

// 与后端 LDAP_DEFAULTS 保持一致的默认配置
const LDAP_DEFAULT_FORM = {
  enabled: false,
  server_url: 'ldap://localhost:389',
  base_dn: '',
  bind_dn: '',
  bind_password: '',
  user_filter: '(&(objectCategory=person)(objectClass=user))',
  username_attribute: 'sAMAccountName',
  display_name_attribute: 'displayName',
  email_attribute: 'mail',
  default_role: 'viewer' as Role,
  connect_timeout: 1,
  sync_ous: [] as string[],
  sync_groups: [] as string[],
  sync_users: [] as string[],
  scope_roles: {} as Record<string, Role>
}

// 同步用户批量操作：仅操作平台本地同步账号记录，绝不修改 AD 域
const selectedUsers = ref<User[]>([])
const batchEditVisible = ref(false)
const batchEditSubmitting = ref(false)
const batchEditForm = reactive({
  role: '' as Role | '',
  is_active: '' as '' | 'active' | 'inactive'
})

// AD 目录树选择同步范围（只读浏览）
const scopeDialogVisible = ref(false)
const scopeDraftOus = ref<string[]>([])
const scopeDraftGroups = ref<string[]>([])
const scopeDraftUsers = ref<string[]>([])
// 弹框内新用户默认角色与各同步范围的专属角色草稿
const scopeDraftDefaultRole = ref<Role>('viewer')
const scopeDraftRoles = ref<Record<string, Role>>({})
const scopeTreeProps = { label: 'name', children: 'children', isLeaf: 'is_leaf' }
// 目录弹框关键词搜索（在整个 Base DN 下按名称 / 账号 / 邮箱只读搜索）
const scopeKeyword = ref('')
const scopeSearching = ref(false)
const scopeSearchActive = ref(false)
const scopeSearchResults = ref<LdapBrowseNode[]>([])
const scopeSearchTruncated = ref(false)
// 记录最近一次读取 / 保存后的配置快照，用于判断配置是否有未保存修改
let configSnapshot = ''
function configFormSnapshot() {
  return JSON.stringify(Object.keys(configForm).sort().map((key) => [key, (configForm as Record<string, any>)[key]]))
}
function isConfigDirty() {
  return configFormSnapshot() !== configSnapshot
}

// 角色与本地用户页面保持一致
const roleOptions: Array<{ value: Role; label: string; type: TagType }> = [
  { value: 'admin', label: '管理员', type: 'danger' },
  { value: 'approver', label: '审批用户', type: 'warning' },
  { value: 'viewer', label: '普通用户', type: 'info' }
]

function roleLabel(role: string) {
  return roleOptions.find((item) => item.value === role)?.label || role || '-'
}

function roleType(role: string): TagType {
  return roleOptions.find((item) => item.value === role)?.type || 'info'
}

async function loadUsers(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const result = await getSyncUsers({
      page: page.value,
      page_size: pageSize.value,
      q: keyword.value || undefined
    })
    users.value = result.items
    total.value = result.total
    selectedUsers.value = []
  } catch (error) {
    if (showLoading) {
      users.value = []
      total.value = 0
      selectedUsers.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

function applyConfig(config: LdapConfig) {
  configForm.enabled = !!config.enabled
  configForm.server_url = config.server_url || ''
  configForm.base_dn = config.base_dn || ''
  configForm.bind_dn = config.bind_dn || ''
  configForm.bind_password = config.bind_password || ''
  configForm.user_filter = config.user_filter || ''
  configForm.username_attribute = config.username_attribute || 'sAMAccountName'
  configForm.display_name_attribute = config.display_name_attribute || 'displayName'
  configForm.email_attribute = config.email_attribute || 'mail'
  configForm.default_role = (config.default_role || 'viewer') as Role
  configForm.connect_timeout = config.connect_timeout || 1
  configForm.sync_ous = Array.isArray(config.sync_ous) ? [...config.sync_ous] : []
  configForm.sync_groups = Array.isArray(config.sync_groups) ? [...config.sync_groups] : []
  configForm.sync_users = Array.isArray(config.sync_users) ? [...config.sync_users] : []
  configForm.scope_roles = Object.fromEntries(
    Object.entries(config.scope_roles || {}).map(([dn, role]) => [
      scopeRoleKey(dn),
      (role || 'viewer') as Role
    ])
  )
  hasBindPassword.value = !!config.has_bind_password
  clearBindPassword.value = false
  configSnapshot = configFormSnapshot()
}

async function loadConfig(showLoading = true) {
  if (showLoading) configLoading.value = true
  try {
    applyConfig(await getLdapConfig())
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) configLoading.value = false
  }
}

function search() {
  page.value = 1
  activeTab.value = 'users'
  loadUsers()
}

function resetFilters() {
  keyword.value = ''
  page.value = 1
  activeTab.value = 'users'
  loadUsers()
}

function handlePageChange(value: number) {
  page.value = value
  loadUsers()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('users.sync', value)
  page.value = 1
  loadUsers()
}

async function refreshCurrent() {
  if (activeTab.value === 'config') {
    await loadConfig()
  } else {
    await loadUsers()
  }
}

async function resetConfigDefaults() {
  try {
    await ElMessageBox.confirm(
      '确定将 AD 域配置恢复为默认值吗？恢复后需点击「保存配置」才会生效。',
      '恢复默认配置',
      { type: 'warning', confirmButtonText: '恢复默认', cancelButtonText: '取消' }
    )
  } catch {
    return
  }
  Object.assign(configForm, {
    ...LDAP_DEFAULT_FORM,
    sync_ous: [],
    sync_groups: [],
    sync_users: [],
    scope_roles: {}
  })
  clearBindPassword.value = true
  hasBindPassword.value = false
  ElMessage.info('已恢复默认配置，请点击「保存配置」保存')
}

function handleBindPasswordInput() {
  clearBindPassword.value = false
}

async function saveConfig() {
  if (savingConfig.value) return
  if (configForm.enabled && !configForm.server_url.trim()) {
    ElMessage.warning('启用 AD 域同步时必须填写服务器地址')
    return
  }
  savingConfig.value = true
  try {
    const payload: Record<string, any> = {
      enabled: configForm.enabled,
      server_url: configForm.server_url.trim(),
      base_dn: configForm.base_dn.trim(),
      bind_dn: configForm.bind_dn.trim(),
      user_filter: configForm.user_filter.trim(),
      username_attribute: configForm.username_attribute.trim(),
      display_name_attribute: configForm.display_name_attribute.trim(),
      email_attribute: configForm.email_attribute.trim(),
      default_role: configForm.default_role,
      connect_timeout: configForm.connect_timeout,
      sync_ous: [...configForm.sync_ous],
      sync_groups: [...configForm.sync_groups],
      sync_users: [...configForm.sync_users],
      scope_roles: { ...configForm.scope_roles }
    }
    // 留空时不下发密码，后端保持原绑定密码；恢复默认配置时为显式清空
    if (configForm.bind_password) {
      payload.bind_password = configForm.bind_password
      clearBindPassword.value = false
    } else if (clearBindPassword.value) {
      payload.clear_bind_password = true
    }
    const result = await saveLdapConfig(payload)
    applyConfig(result)
    ElMessage.success('AD 域同步配置已保存')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    savingConfig.value = false
  }
}

function stopSyncPolling() {
  syncPollStopped = true
  if (syncPollTimer !== undefined) {
    window.clearTimeout(syncPollTimer)
    syncPollTimer = undefined
  }
}

// 根据终态运行记录提示同步结果并刷新同步用户列表
async function finishSyncRun(run: LdapSyncRun) {
  syncing.value = false
  if (run.status === 'success') {
    const stats = (run.stats || {}) as Record<string, any>
    ElMessage.success(
      `同步完成：新增 ${stats.created ?? 0} 个，更新 ${stats.updated ?? 0} 个，删除范围外 ${stats.deleted ?? 0} 个，停用 ${stats.disabled ?? 0} 个，跳过同名本地账号 ${stats.conflicts ?? 0} 个`
    )
    activeTab.value = 'users'
    page.value = 1
    await loadUsers()
  } else {
    ElMessage.error(run.error || 'AD 域同步失败')
  }
}

// 轮询后台同步运行状态，直到进入终态或达到最大等待次数
async function pollSyncRun(runId: number, attempts = 0) {
  if (syncPollStopped || attempts >= SYNC_POLL_MAX_ATTEMPTS) {
    if (!syncPollStopped) {
      syncing.value = false
      ElMessage.warning('同步仍在后台执行，请稍后点击「刷新」查看结果')
    }
    return
  }
  try {
    const run = await getLdapSyncRun(runId)
    if (syncPollStopped) return
    if (run.status === 'success' || run.status === 'failed') {
      await finishSyncRun(run)
      return
    }
  } catch (error) {
    if (syncPollStopped) return
    // 查询失败时继续重试，网络恢复后可拿回结果
    if (attempts >= 5) {
      syncing.value = false
      ElMessage.error(getErrorMessage(error))
      return
    }
  }
  syncPollTimer = window.setTimeout(() => {
    pollSyncRun(runId, attempts + 1)
  }, SYNC_POLL_INTERVAL_MS)
}

async function handleSync() {
  if (syncing.value) return
  syncing.value = true
  stopSyncPolling()
  syncPollStopped = false
  try {
    const result = await runLdapSync()
    if (!result.run_id) {
      // 兼容旧版同步返回结构
      syncing.value = false
      if (result.stats) {
        const stats = result.stats
        ElMessage.success(
          `同步完成：新增 ${stats.created} 个，更新 ${stats.updated} 个，删除范围外 ${stats.deleted} 个，停用 ${stats.disabled} 个，跳过同名本地账号 ${stats.conflicts} 个`
        )
        activeTab.value = 'users'
        page.value = 1
        await loadUsers()
      }
      return
    }
    ElMessage.success(result.message || '同步已提交后台执行')
    pollSyncRun(result.run_id)
  } catch (error) {
    syncing.value = false
    ElMessage.error(getErrorMessage(error))
  }
}

function handleUserSelectionChange(rows: User[]) {
  selectedUsers.value = rows
}

function openBatchEditDialog() {
  if (!selectedUsers.value.length) {
    ElMessage.warning('请先勾选需要修改的同步用户')
    return
  }
  batchEditForm.role = ''
  batchEditForm.is_active = ''
  batchEditVisible.value = true
}

async function submitBatchEdit() {
  if (batchEditSubmitting.value) return
  if (!batchEditForm.role && !batchEditForm.is_active) {
    ElMessage.warning('请至少选择一项要批量修改的内容（角色 / 启用状态）')
    return
  }
  const payload: { ids: number[]; role?: Role; is_active?: boolean } = {
    ids: selectedUsers.value.map((item) => item.id)
  }
  if (batchEditForm.role) payload.role = batchEditForm.role
  if (batchEditForm.is_active) payload.is_active = batchEditForm.is_active === 'active'
  batchEditSubmitting.value = true
  try {
    const result = await batchUpdateSyncUsers(payload)
    batchEditVisible.value = false
    ElMessage.success('已修改 ' + result.updated + ' 个同步用户的平台信息（不会修改 AD 域）')
    await loadUsers()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    batchEditSubmitting.value = false
  }
}

async function handleBatchDelete() {
  if (!selectedUsers.value.length) {
    ElMessage.warning('请先勾选需要删除的同步用户')
    return
  }
  const ids = selectedUsers.value.map((item) => item.id)
  try {
    await ElMessageBox.confirm(
      '确定批量删除选中的 ' + ids.length + ' 个同步用户吗？仅删除平台中的同步账号记录，不会删除或修改 AD 域中的任何账号；若账号仍在同步范围内，下次同步会重新创建。',
      '批量删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    const result = await batchDeleteSyncUsers(ids)
    ElMessage.success('已删除 ' + result.deleted + ' 个平台同步账号（未修改 AD 域）')
    if (users.value.length <= ids.length && page.value > 1) page.value -= 1
    await loadUsers()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// ---------- 同步范围选择（只读浏览 AD 目录） ----------
const hasScopes = computed(
  () =>
    configForm.sync_ous.length > 0 ||
    configForm.sync_groups.length > 0 ||
    configForm.sync_users.length > 0
)

function dnShortName(dn: string) {
  const first = String(dn || '').split(',')[0] || ''
  const index = first.indexOf('=')
  return index >= 0 ? first.slice(index + 1).trim() : first || dn
}

function scopeTypeLabel(type: string) {
  if (type === 'root') return '根'
  if (type === 'ou') return 'OU'
  if (type === 'container') return '容器'
  if (type === 'user') return '用户'
  if (type === 'user_count') return '统计'
  return '组'
}

function scopeTagType(type: string) {
  if (type === 'group') return 'warning'
  if (type === 'user') return 'success'
  if (type === 'root' || type === 'container' || type === 'user_count') return 'info'
  return 'primary'
}

// 与后端 _dn_key 保持一致：忽略大小写与逗号两侧空白，作为范围角色映射键
function scopeRoleKey(dn: string) {
  return String(dn || '')
    .split(',')
    .map((part) => part.trim())
    .filter(Boolean)
    .join(',')
    .toLowerCase()
}

function configScopeRole(dn: string): Role {
  return configForm.scope_roles[scopeRoleKey(dn)] || configForm.default_role
}

function draftScopeRole(dn: string): Role {
  return scopeDraftRoles.value[scopeRoleKey(dn)] || scopeDraftDefaultRole.value
}

function setDraftScopeRole(dn: string, role: string) {
  scopeDraftRoles.value = {
    ...scopeDraftRoles.value,
    [scopeRoleKey(dn)]: role as Role
  }
}

function openScopeDialog() {
  if (isConfigDirty()) {
    ElMessage.warning('请先保存 AD 域配置后再读取 AD 目录')
    return
  }
  if (!configForm.server_url.trim() || !configForm.base_dn.trim()) {
    ElMessage.warning('请先配置并保存服务器地址与 Base DN')
    return
  }
  scopeDraftOus.value = [...configForm.sync_ous]
  scopeDraftGroups.value = [...configForm.sync_groups]
  scopeDraftUsers.value = [...configForm.sync_users]
  scopeDraftDefaultRole.value = configForm.default_role
  const roles: Record<string, Role> = { ...configForm.scope_roles }
  for (const dn of [
    ...scopeDraftOus.value,
    ...scopeDraftGroups.value,
    ...scopeDraftUsers.value
  ]) {
    const key = scopeRoleKey(dn)
    if (!roles[key]) roles[key] = configForm.default_role
  }
  scopeDraftRoles.value = roles
  resetScopeSearch()
  scopeDialogVisible.value = true
}

function resetScopeSearch() {
  scopeKeyword.value = ''
  scopeSearchResults.value = []
  scopeSearchActive.value = false
  scopeSearchTruncated.value = false
  scopeSearching.value = false
}

async function searchScopeDirectory() {
  const keyword = scopeKeyword.value.trim()
  if (!keyword) {
    resetScopeSearch()
    return
  }
  if (scopeSearching.value) return
  scopeSearching.value = true
  try {
    const result = await browseLdapDirectory('', keyword)
    scopeSearchResults.value = result.items || []
    scopeSearchTruncated.value = !!result.truncated
    scopeSearchActive.value = true
  } catch (error) {
    scopeSearchResults.value = []
    scopeSearchTruncated.value = false
    scopeSearchActive.value = true
    ElMessage.error(getErrorMessage(error))
  } finally {
    scopeSearching.value = false
  }
}

async function loadScopeNode(node: any, resolve: (data: LdapBrowseNode[]) => void) {
  if (node.level === 0) {
    resolve([
      {
        dn: configForm.base_dn.trim(),
        name: configForm.base_dn.trim(),
        type: 'root',
        is_leaf: false,
        description: 'Base DN'
      }
    ])
    return
  }
  const data = node.data as LdapBrowseNode
  if (data.type === 'group' || data.type === 'user' || data.is_leaf) {
    resolve([])
    return
  }
  try {
    const result = await browseLdapDirectory(data.dn)
    resolve(result.items)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
    resolve([])
  }
}

function scopeDraftList(type: string) {
  if (type === 'group') return scopeDraftGroups.value
  if (type === 'user') return scopeDraftUsers.value
  return scopeDraftOus.value
}

function isScopeSelected(data: LdapBrowseNode) {
  const list = scopeDraftList(data.type)
  const key = scopeRoleKey(data.dn)
  return list.some((item) => scopeRoleKey(item) === key)
}

function toggleScope(data: LdapBrowseNode) {
  // 用户数量统计节点仅用于展示，不参与同步范围勾选
  if (data.type === 'user_count' || data.type === 'root') return
  const list = scopeDraftList(data.type)
  const key = scopeRoleKey(data.dn)
  const index = list.findIndex((item) => scopeRoleKey(item) === key)
  if (index >= 0) {
    list.splice(index, 1)
    const next = { ...scopeDraftRoles.value }
    delete next[key]
    scopeDraftRoles.value = next
  } else {
    list.push(data.dn)
    setDraftScopeRole(data.dn, scopeDraftDefaultRole.value)
  }
}

function clearScopeDraft() {
  scopeDraftOus.value = []
  scopeDraftGroups.value = []
  scopeDraftUsers.value = []
  scopeDraftRoles.value = {}
}

function confirmScopeDialog() {
  configForm.sync_ous = [...scopeDraftOus.value]
  configForm.sync_groups = [...scopeDraftGroups.value]
  configForm.sync_users = [...scopeDraftUsers.value]
  configForm.default_role = scopeDraftDefaultRole.value
  const roles: Record<string, Role> = {}
  for (const dn of [
    ...configForm.sync_ous,
    ...configForm.sync_groups,
    ...configForm.sync_users
  ]) {
    const key = scopeRoleKey(dn)
    roles[key] = scopeDraftRoles.value[key] || scopeDraftDefaultRole.value
  }
  configForm.scope_roles = roles
  scopeDialogVisible.value = false
}

function removeScope(kind: 'ous' | 'groups' | 'users', dn: string) {
  const list =
    kind === 'ous'
      ? configForm.sync_ous
      : kind === 'groups'
        ? configForm.sync_groups
        : configForm.sync_users
  const key = scopeRoleKey(dn)
  const index = list.findIndex((item) => scopeRoleKey(item) === key)
  if (index >= 0) list.splice(index, 1)
  const next = { ...configForm.scope_roles }
  delete next[key]
  configForm.scope_roles = next
}

function clearScopes() {
  configForm.sync_ous = []
  configForm.sync_groups = []
  configForm.sync_users = []
  configForm.scope_roles = {}
}

onMounted(async () => {
  await Promise.all([loadUsers(), loadConfig()])
})

onUnmounted(() => {
  stopSyncPolling()
})
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div v-if="activeTab === 'users'" class="header-filters">
        <el-input
          v-model="keyword"
          placeholder="搜索用户名 / 姓名 / 邮箱"
          clearable
          :prefix-icon="Search"
          @keyup.enter="search"
          @clear="search"
        />
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        <span class="muted">共 {{ total }} 个同步用户</span>
      </div>
      <div v-else class="header-filters">
        <span class="muted">配置 AD 域（LDAP）连接信息并保存，随后在「同步用户」页执行同步</span>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="refreshCurrent">刷新</el-button>
        <el-button
          v-if="activeTab === 'users'"
          :disabled="!selectedUsers.length"
          @click="openBatchEditDialog"
        >
          批量编辑（{{ selectedUsers.length }}）
        </el-button>
        <el-button
          v-if="activeTab === 'users'"
          type="danger"
          plain
          :disabled="!selectedUsers.length"
          @click="handleBatchDelete"
        >
          批量删除（{{ selectedUsers.length }}）
        </el-button>
        <el-button type="primary" :icon="Connection" :loading="syncing" @click="handleSync">
          {{ syncing ? '同步中…' : '立即同步' }}
        </el-button>
      </div>
    </div>

    <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="同步用户" name="users">
        <el-card shadow="never">
          <div class="table-wrap">
            <el-table
              v-loading="loading"
              :data="users"
              height="100%"
              border
              stripe
              empty-text="暂无同步用户，请先配置 AD 域并点击「立即同步」"
              @selection-change="handleUserSelectionChange"
            >
              <el-table-column type="selection" width="46" />
              <el-table-column prop="username" label="用户名" min-width="140" show-overflow-tooltip />
              <el-table-column label="姓名" min-width="130" show-overflow-tooltip>
                <template #default="{ row }">{{ row.full_name || '-' }}</template>
              </el-table-column>
              <el-table-column label="邮箱" min-width="190" show-overflow-tooltip>
                <template #default="{ row }">{{ row.email || '-' }}</template>
              </el-table-column>
              <el-table-column label="角色" width="110">
                <template #default="{ row }">
                  <el-tag :type="roleType(row.role)" size="small">{{ roleLabel(row.role) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="状态" width="100">
                <template #default="{ row }">
                  <el-tag v-if="row.is_active" type="success" size="small">启用</el-tag>
                  <el-tag v-else type="info" size="small">停用</el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="ldap_dn" label="LDAP DN" min-width="260" show-overflow-tooltip>
                <template #default="{ row }">{{ row.ldap_dn || '-' }}</template>
              </el-table-column>
              <el-table-column label="创建时间" min-width="165">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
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
              @current-change="handlePageChange"
              @size-change="handleSizeChange"
            />
          </div>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="AD 域配置" name="config">
        <el-card v-loading="configLoading" shadow="never">
          <div class="config-form-wrap">
            <el-form label-position="top" class="config-form">
              <el-row :gutter="16">
                <el-col :span="8">
                  <el-form-item label="服务器地址">
                    <el-input
                      v-model="configForm.server_url"
                      placeholder="ldap://ad.example.com:389"
                    />
                    <div class="field-hint">仅支持 ldap:// 或 ldaps:// 协议，启用时必填。</div>
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="Base DN">
                    <el-input v-model="configForm.base_dn" placeholder="dc=example,dc=com" />
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="连接超时（秒）">
                    <el-input-number v-model="configForm.connect_timeout" :min="1" :max="60" />
                  </el-form-item>
                </el-col>
              </el-row>

              <el-row :gutter="16">
                <el-col :span="8">
                  <el-form-item label="绑定 DN（认证用户名）">
                    <el-input
                      v-model="configForm.bind_dn"
                      placeholder="cn=sync,ou=Users,dc=example,dc=com"
                    />
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="绑定密码">
                    <MaskedPasswordInput
                      v-model="configForm.bind_password"
                      hold-reveal
                      placeholder="请输入绑定密码"
                      autocomplete="new-password"
                      @update:model-value="handleBindPasswordInput"
                    />
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="用户过滤条件">
                    <el-input
                      v-model="configForm.user_filter"
                      placeholder="(&(objectCategory=person)(objectClass=user))"
                    />
                    <div class="field-hint">完整的 LDAP 过滤表达式，用于筛选需要同步的域用户。</div>
                  </el-form-item>
                </el-col>
              </el-row>

              <el-row :gutter="16">
                <el-col :span="8">
                  <el-form-item label="用户名属性">
                    <el-input v-model="configForm.username_attribute" placeholder="sAMAccountName" />
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="显示名称属性">
                    <el-input v-model="configForm.display_name_attribute" placeholder="displayName" />
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="邮箱属性">
                    <el-input v-model="configForm.email_attribute" placeholder="mail" />
                  </el-form-item>
                </el-col>
              </el-row>

              <el-row :gutter="16">
                <el-col :span="8">
                  <el-form-item label="同步范围（可选）">
                    <div class="scope-field">
                      <div class="scope-toolbar">
                        <el-button :icon="FolderOpened" @click="openScopeDialog">
                          浏览 AD 目录选择范围
                        </el-button>
                        <el-button v-if="hasScopes" link type="danger" @click="clearScopes">
                          清空
                        </el-button>
                      </div>
                      <div class="field-hint">
                        默认角色：{{ roleLabel(configForm.default_role) }}；未选择范围时同步 Base DN 下全部用户，目录浏览为实时只读，不会修改 AD 域。
                      </div>
                      <div v-if="hasScopes" class="scope-tags">
                        <el-tag
                          v-for="dn in configForm.sync_ous"
                          :key="'ou:' + dn"
                          :title="dn"
                          closable
                          @close="removeScope('ous', dn)"
                        >
                          OU / 容器：{{ dnShortName(dn) }}（{{ roleLabel(configScopeRole(dn)) }}）
                        </el-tag>
                        <el-tag
                          v-for="dn in configForm.sync_groups"
                          :key="'group:' + dn"
                          type="warning"
                          :title="dn"
                          closable
                          @close="removeScope('groups', dn)"
                        >
                          组：{{ dnShortName(dn) }}（{{ roleLabel(configScopeRole(dn)) }}）
                        </el-tag>
                        <el-tag
                          v-for="dn in configForm.sync_users"
                          :key="'user:' + dn"
                          type="success"
                          :title="dn"
                          closable
                          @close="removeScope('users', dn)"
                        >
                          用户：{{ dnShortName(dn) }}（{{ roleLabel(configScopeRole(dn)) }}）
                        </el-tag>
                      </div>
                    </div>
                  </el-form-item>
                </el-col>
                <el-col :span="8">
                  <el-form-item label="自动同步">
                    <div class="field-hint">
                      自动同步已统一到「系统管理 → 定时任务」，请新建或编辑类型为「AD 域同步」的任务配置 Cron 表达式与启停。
                    </div>
                  </el-form-item>
                </el-col>
              </el-row>

              <div class="config-actions">
                <div class="config-enable">
                  <span>启用 AD 域同步</span>
                  <el-switch v-model="configForm.enabled" />
                </div>
                <el-button :disabled="savingConfig" @click="resetConfigDefaults">
                  恢复默认配置
                </el-button>
                <el-button type="primary" :loading="savingConfig" @click="saveConfig">
                  保存配置
                </el-button>
              </div>
            </el-form>
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog
      v-model="batchEditVisible"
      title="批量修改同步用户"
      width="520px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form label-width="90px">
        <el-form-item label="已选用户">
          <span>{{ selectedUsers.length }} 个</span>
        </el-form-item>
        <el-form-item label="角色">
          <el-select v-model="batchEditForm.role" clearable placeholder="不修改请留空" style="width: 100%">
            <el-option
              v-for="item in roleOptions"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="状态">
          <el-select v-model="batchEditForm.is_active" clearable placeholder="不修改请留空" style="width: 100%">
            <el-option label="启用" value="active" />
            <el-option label="停用" value="inactive" />
          </el-select>
        </el-form-item>
        <div class="field-hint">
          仅修改平台中同步账号的角色 / 启用状态，不会修改或删除 AD 域中的用户信息；停用只影响平台登录。
        </div>
      </el-form>
      <template #footer>
        <el-button @click="batchEditVisible = false">取消</el-button>
        <el-button type="primary" :loading="batchEditSubmitting" @click="submitBatchEdit">
          确认修改
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="scopeDialogVisible"
      title="选择同步范围（只读浏览 AD）"
      width="min(1200px, 94vw)"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div class="scope-dialog-tip">
        目录树从 AD 实时只读读取，列出 OU、容器与组；每个目录下的用户仅显示数量统计，不逐条展示用户明细，不读取密码等敏感属性；不会新增、修改或删除 AD 中的任何对象。勾选 OU / 容器同步该目录下用户，勾选组同步组成员（含嵌套子组）；关键词搜索可定位指定用户并仅同步该用户；勾选后可在条目旁为该范围单独指定同步用户的平台角色。
      </div>
      <div class="scope-default-role-bar">
        <span class="scope-default-role-label">新用户默认角色</span>
        <el-select v-model="scopeDraftDefaultRole" size="small" style="width: 140px">
          <el-option
            v-for="item in roleOptions"
            :key="item.value"
            :label="item.label"
            :value="item.value"
          />
        </el-select>
        <span class="muted">
          未单独指定角色的范围或未选择同步范围时，新建同步账号使用该角色；范围角色优先级：指定用户 > 组 > OU / 容器。
        </span>
      </div>
      <div class="scope-search-bar">
        <el-input
          v-model="scopeKeyword"
          placeholder="搜索 OU / 容器 / 组 / 用户（名称 / 账号 / 邮箱）"
          clearable
          :prefix-icon="Search"
          @keyup.enter="searchScopeDirectory"
          @clear="resetScopeSearch"
        />
        <el-button type="primary" :icon="Search" :loading="scopeSearching" @click="searchScopeDirectory">
          查询
        </el-button>
        <el-button :icon="Refresh" @click="resetScopeSearch">重置</el-button>
      </div>
      <div class="scope-dialog-selected">
        <span class="muted">
          已选：OU / 容器 {{ scopeDraftOus.length }} 个，组 {{ scopeDraftGroups.length }} 个，用户 {{ scopeDraftUsers.length }} 个
          <template v-if="scopeSearchActive">
            ，搜索结果 {{ scopeSearchResults.length }} 条{{ scopeSearchTruncated ? '（仅显示前 300 条，请细化关键词）' : '' }}
          </template>
        </span>
        <el-button
          v-if="scopeDraftOus.length || scopeDraftGroups.length || scopeDraftUsers.length"
          link
          type="danger"
          @click="clearScopeDraft"
        >
          清空
        </el-button>
      </div>
      <div v-loading="scopeSearching" class="scope-tree-wrap">
        <template v-if="scopeSearchActive">
          <div v-if="!scopeSearchResults.length" class="scope-search-empty">
            未找到匹配的 OU / 容器 / 组 / 用户，请调整关键词后重试
          </div>
          <div
            v-for="data in scopeSearchResults"
            :key="'search:' + data.dn"
            class="scope-search-item"
            @click="toggleScope(data)"
          >
            <div class="scope-node">
              <el-checkbox
                :model-value="isScopeSelected(data)"
                @click.stop
                @change="toggleScope(data)"
              />
              <el-tag size="small" :type="scopeTagType(data.type)">{{ scopeTypeLabel(data.type) }}</el-tag>
              <span class="scope-name" :title="data.dn">{{ data.name }}</span>
              <template v-if="data.type === 'user'">
                <span v-if="data.username" class="scope-detail">账号：{{ data.username }}</span>
                <span v-if="data.email" class="scope-detail">{{ data.email }}</span>
                <el-tag v-if="data.disabled" size="small" type="danger" effect="plain">已禁用</el-tag>
              </template>
              <span v-else-if="data.description" class="scope-desc">{{ data.description }}</span>
              <span
                v-if="isScopeSelected(data)"
                class="scope-role-select-wrap"
                @click.stop
              >
                <span class="scope-role-label">角色</span>
                <el-select
                  :model-value="draftScopeRole(data.dn)"
                  size="small"
                  class="scope-role-select"
                  @change="(value: string) => setDraftScopeRole(data.dn, value)"
                >
                  <el-option
                    v-for="item in roleOptions"
                    :key="item.value"
                    :label="item.label"
                    :value="item.value"
                  />
                </el-select>
              </span>
            </div>
            <div class="scope-search-dn" :title="data.dn">{{ data.dn }}</div>
          </div>
        </template>
        <el-tree
          v-else
          :props="scopeTreeProps"
          lazy
          node-key="dn"
          :load="loadScopeNode"
          :expand-on-click-node="false"
        >
          <template #default="{ data }">
            <span
              class="scope-node"
              :class="{ 'scope-node-static': data.type === 'root' || data.type === 'user_count' }"
              @click="toggleScope(data)"
            >
              <el-checkbox
                v-if="data.type !== 'root' && data.type !== 'user_count'"
                :model-value="isScopeSelected(data)"
                @click.stop
                @change="toggleScope(data)"
              />
              <el-tag size="small" :type="scopeTagType(data.type)">{{ scopeTypeLabel(data.type) }}</el-tag>
              <span class="scope-name" :title="data.dn">
                {{ data.type === 'root' ? data.dn : data.name }}
              </span>
              <template v-if="data.type === 'user_count'">
                <span class="scope-detail">仅统计数量，不逐条展示用户</span>
              </template>
              <template v-else-if="data.type === 'user'">
                <span v-if="data.username" class="scope-detail">账号：{{ data.username }}</span>
                <span v-if="data.email" class="scope-detail">{{ data.email }}</span>
                <el-tag v-if="data.disabled" size="small" type="danger" effect="plain">已禁用</el-tag>
              </template>
              <span v-else-if="data.description && data.type !== 'root'" class="scope-desc">
                {{ data.description }}
              </span>
              <span
                v-if="isScopeSelected(data)"
                class="scope-role-select-wrap"
                @click.stop
              >
                <span class="scope-role-label">角色</span>
                <el-select
                  :model-value="draftScopeRole(data.dn)"
                  size="small"
                  class="scope-role-select"
                  @change="(value: string) => setDraftScopeRole(data.dn, value)"
                >
                  <el-option
                    v-for="item in roleOptions"
                    :key="item.value"
                    :label="item.label"
                    :value="item.value"
                  />
                </el-select>
              </span>
            </span>
          </template>
        </el-tree>
      </div>
      <template #footer>
        <el-button @click="scopeDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="confirmScopeDialog">确定</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.config-form-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
  padding: 14px 16px;
}

.config-form :deep(.el-form-item) {
  margin-bottom: 14px;
}

.config-form :deep(.el-input-number) {
  width: 100%;
}

.field-hint {
  width: 100%;
  margin-top: 2px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.4;
}

.config-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  padding-top: 4px;
  padding-bottom: 8px;
}

.config-enable {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  margin-right: 4px;
  color: var(--el-text-color-regular);
  font-size: 13px;
}

.scope-field {
  width: 100%;
}

.scope-toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
}

.scope-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

.scope-dialog-tip {
  margin-bottom: 10px;
  padding: 8px 10px;
  border-radius: 4px;
  background: var(--el-color-primary-light-9);
  color: var(--el-text-color-regular);
  font-size: 12px;
  line-height: 1.6;
}

.scope-default-role-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
  color: var(--el-text-color-regular);
  font-size: 13px;
}

.scope-default-role-label {
  font-weight: 500;
}

.scope-search-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.scope-search-bar :deep(.el-input) {
  flex: 1;
}

.scope-dialog-selected {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}

.scope-tree-wrap {
  height: 58vh;
  min-height: 420px;
  max-height: 720px;
  overflow: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  padding: 6px;
}

.scope-search-empty {
  padding: 60px 0;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.scope-search-item {
  padding: 7px 8px;
  border-bottom: 1px solid var(--el-border-color-extra-light);
  cursor: pointer;
}

.scope-search-item:hover {
  background: #f5f9ff;
}

.scope-search-dn {
  margin: 2px 0 0 26px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  word-break: break-all;
}

.scope-node-static {
  cursor: default;
}

.scope-node {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  max-width: 100%;
}

.scope-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.scope-detail {
  color: var(--el-text-color-regular);
  font-size: 12px;
  white-space: nowrap;
}

.scope-desc {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.scope-role-select-wrap {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-left: 6px;
  flex-shrink: 0;
}

.scope-role-label {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.scope-role-select {
  width: 112px;
}
</style>
