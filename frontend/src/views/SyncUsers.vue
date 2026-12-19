<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Connection, Refresh, Search } from '@element-plus/icons-vue'
import {
  getErrorMessage,
  getLdapConfig,
  getSyncUsers,
  runLdapSync,
  saveLdapConfig
} from '../api'
import { formatTime, type LdapConfig, type Role, type User } from '../types'
import { readPageSize, savePageSize } from '../utils/pageSize'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { useAutoRefresh } from '../utils/useAutoRefresh'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const activeTab = ref<'users' | 'config'>('users')

const loading = ref(false)
const users = ref<User[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('users.sync', 30))
const keyword = ref('')

const syncing = ref(false)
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
  connect_timeout: 5
})
// 记录最近一次读取 / 保存后的配置快照，用户正在编辑时暂停自动刷新配置，避免覆盖输入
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
  } catch (error) {
    if (showLoading) {
      users.value = []
      total.value = 0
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
  configForm.bind_password = ''
  configForm.user_filter = config.user_filter || ''
  configForm.username_attribute = config.username_attribute || 'sAMAccountName'
  configForm.display_name_attribute = config.display_name_attribute || 'displayName'
  configForm.email_attribute = config.email_attribute || 'mail'
  configForm.default_role = (config.default_role || 'viewer') as Role
  configForm.connect_timeout = config.connect_timeout || 5
  hasBindPassword.value = !!config.has_bind_password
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

async function refreshCurrent(showLoading = true) {
  if (activeTab.value === 'config') {
    // 自动刷新时若用户正在编辑配置，不覆盖未保存输入
    if (!showLoading && (configLoading.value || savingConfig.value || isConfigDirty())) return
    await loadConfig(showLoading)
  } else {
    if (!showLoading && (loading.value || syncing.value)) return
    await loadUsers(showLoading)
  }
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
      connect_timeout: configForm.connect_timeout
    }
    // 留空时不下发密码，后端保持原绑定密码
    if (configForm.bind_password) payload.bind_password = configForm.bind_password
    const result = await saveLdapConfig(payload)
    applyConfig(result)
    ElMessage.success('AD 域同步配置已保存')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    savingConfig.value = false
  }
}

async function handleSync() {
  if (syncing.value) return
  syncing.value = true
  try {
    const result = await runLdapSync()
    const stats = result.stats
    ElMessage.success(
      `同步完成：新增 ${stats.created} 个，更新 ${stats.updated} 个，停用 ${stats.disabled} 个，跳过同名本地账号 ${stats.conflicts} 个`
    )
    activeTab.value = 'users'
    page.value = 1
    await loadUsers()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    syncing.value = false
  }
}

onMounted(async () => {
  await Promise.all([loadUsers(), loadConfig()])
})

// 仅当前页面可见时每 5 秒静默刷新当前标签页：同步用户列表 / AD 域配置
useAutoRefresh(() => refreshCurrent(false))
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
        <el-button type="primary" :icon="Connection" :loading="syncing" @click="handleSync">
          立即同步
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
            >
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
              :page-sizes="[30, 100, 200]"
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
                <el-col :span="12">
                  <el-form-item label="启用 AD 域同步">
                    <el-switch v-model="configForm.enabled" />
                  </el-form-item>
                </el-col>
                <el-col :span="12">
                  <el-form-item label="新用户默认角色">
                    <el-select v-model="configForm.default_role" style="width: 100%">
                      <el-option
                        v-for="item in roleOptions"
                        :key="item.value"
                        :label="item.label"
                        :value="item.value"
                      />
                    </el-select>
                  </el-form-item>
                </el-col>
              </el-row>

              <el-form-item label="服务器地址">
                <el-input
                  v-model="configForm.server_url"
                  placeholder="ldap://ad.example.com:389 或 ldaps://ad.example.com:636"
                />
                <div class="field-hint">仅支持 ldap:// 或 ldaps:// 协议，启用时必填。</div>
              </el-form-item>

              <el-row :gutter="16">
                <el-col :span="12">
                  <el-form-item label="Base DN">
                    <el-input v-model="configForm.base_dn" placeholder="dc=example,dc=com" />
                  </el-form-item>
                </el-col>
                <el-col :span="12">
                  <el-form-item label="绑定 DN">
                    <el-input
                      v-model="configForm.bind_dn"
                      placeholder="cn=sync,ou=Users,dc=example,dc=com"
                    />
                  </el-form-item>
                </el-col>
              </el-row>

              <el-row :gutter="16">
                <el-col :span="12">
                  <el-form-item label="绑定密码">
                    <MaskedPasswordInput
                      v-model="configForm.bind_password"
                      placeholder="留空表示保持原密码"
                      autocomplete="new-password"
                    />
                    <div class="field-hint">
                      {{ hasBindPassword ? '已设置绑定密码，留空保存表示保持不变。' : '尚未设置绑定密码。' }}
                    </div>
                  </el-form-item>
                </el-col>
                <el-col :span="12">
                  <el-form-item label="连接超时（秒）">
                    <el-input-number v-model="configForm.connect_timeout" :min="1" :max="60" />
                  </el-form-item>
                </el-col>
              </el-row>

              <el-form-item label="用户过滤条件">
                <el-input
                  v-model="configForm.user_filter"
                  placeholder="(&(objectCategory=person)(objectClass=user))"
                />
                <div class="field-hint">完整的 LDAP 过滤表达式，用于筛选需要同步的域用户。</div>
              </el-form-item>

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

              <div class="config-actions">
                <el-button :disabled="savingConfig" @click="loadConfig()">重新读取</el-button>
                <el-button type="primary" :loading="savingConfig" @click="saveConfig">
                  保存配置
                </el-button>
              </div>
            </el-form>
          </div>
        </el-card>
      </el-tab-pane>
    </el-tabs>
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
  width: 180px;
}

.field-hint {
  width: 100%;
  margin-top: 2px;
  color: #909399;
  font-size: 12px;
  line-height: 1.4;
}

.config-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding-top: 4px;
  padding-bottom: 8px;
}
</style>
