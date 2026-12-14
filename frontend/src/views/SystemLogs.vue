<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Search } from '@element-plus/icons-vue'
import {
  clearNetworkDeployLogs,
  getNetworkDeployLogs,
  getSystemLogs,
  getErrorMessage
} from '../api'
import { useAuthStore } from '../stores/auth'
import { formatTime, type SystemLog } from '../types'
import { readPageSize, savePageSize } from '../utils/pageSize'
import { useTabQuery } from '../utils/tabQuery'

const auth = useAuthStore()
// 业务下发日志仅管理员可读，非管理员不展示该 Tab
const activeTab = useTabQuery<'audit' | 'deploy'>(['audit', 'deploy'], 'audit')

// 业务下发日志仅管理员可见，非管理员带 ?tab=deploy 进入时回退到系统日志
if (!auth.isAdmin && activeTab.value === 'deploy') activeTab.value = 'audit'

const loading = ref(false)
const logs = ref<SystemLog[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('system-logs', 20))
const filters = reactive({ action: '', username: '' })

// 白名单内的操作才会展示；template.generate、collector.run 等内部步骤不显示
const SYSTEM_LOG_WHITELIST = [
  'login',
  'logout',
  'device.create',
  'device.update',
  'device.delete',
  'template.create',
  'template.update',
  'template.delete',
  'collector.create',
  'collector.update',
  'collector.delete',
  'collection.create',
  'batch_deploy.create',
  'batch_deploy.edit',
  'batch_deploy.cancel',
  'batch_deploy.retry',
  'transfer.create',
  'transfer.cancel',
  'transfer.download',
  'schedule.create',
  'schedule.update',
  'schedule.delete',
  'backup.create',
  'backup.download',
  'device.backup',
  'user.create',
  'user.update',
  'user.delete',
  'settings.update',
  // 业务工单审计（写入 network.<action>）
  'network.create',
  'network.update',
  'network.delete',
  'network.import',
  'network.export',
  'network.submit',
  'network.approve',
  'network.reject',
  'network.deploy',
  'network.undo'
]

const visibleLogs = computed(() =>
  logs.value.filter((log) => SYSTEM_LOG_WHITELIST.includes(log.action))
)

// 下发日志(deploy.log)：读取接口按时间倒序返回，最新在最上
const deployLoading = ref(false)
const deployKeyword = ref('')
const deployLevel = ref('')
const deployLines = ref(200)
const deployText = ref('')
const deployMeta = reactive({ total_lines: 0, matched_lines: 0 })
const clearVisible = ref(false)
const clearBeforeDays = ref(0)
const clearing = ref(false)

async function loadLogs() {
  loading.value = true
  try {
    const params: Record<string, any> = {
      page: page.value,
      page_size: pageSize.value
    }
    if (filters.action.trim()) params.action = filters.action.trim()
    if (filters.username.trim()) params.username = filters.username.trim()
    const result = await getSystemLogs(params)
    logs.value = result.items
    total.value = result.total
  } catch (error) {
    logs.value = []
    total.value = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

function search() {
  page.value = 1
  loadLogs()
}

function resetFilters() {
  filters.action = ''
  filters.username = ''
  page.value = 1
  loadLogs()
}

function resetDeployFilters() {
  deployKeyword.value = ''
  deployLevel.value = ''
  deployLines.value = 200
  loadDeployLog()
}

function handlePageChange(value: number) {
  page.value = value
  loadLogs()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('system-logs', value)
  page.value = 1
  loadLogs()
}

function formatSystemLogValue(value: any): string {
  if (value === null || value === undefined || value === '') return '-'
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}

const TARGET_TYPE_LABELS: Record<string, string> = {
  network_device: '网络设备',
  dhcp_server: 'DHCP服务器',
  command_template: '命令模板',
  mac_whitelist: 'MAC白名单',
  ip_binding: 'IP-MAC绑定',
  international: '国际网权限'
}

function formatTargetType(value?: string): string {
  if (!value) return '-'
  return TARGET_TYPE_LABELS[value] || value
}

function formatSystemLogDetail(action: string, detail: any): string {
  if (detail === null || detail === undefined || detail === '') return '无'
  if (typeof detail !== 'object') return formatSystemLogValue(detail)
  // 业务工单审计统一写入 { message }，直接展示后端生成的中文描述
  if (action.startsWith('network.')) {
    return detail.message ? String(detail.message) : formatSystemLogValue(detail)
  }
  switch (action) {
    case 'login':
      return '登录'
    case 'logout':
      return '退出登录'
    case 'device.create':
      return detail.name ? `创建设备 ${detail.name}` : '创建设备'
    case 'device.update':
      return detail.name ? `更新设备 ${detail.name}` : '更新设备'
    case 'device.delete':
      return detail.name ? `删除设备 ${detail.name}` : '删除设备'
    case 'template.create':
      return detail.name ? `创建模板 ${detail.name}` : '创建模板'
    case 'template.update':
      return detail.name ? `更新模板 ${detail.name}` : '更新模板'
    case 'template.delete':
      return detail.name ? `删除模板 ${detail.name}` : '删除模板'
    case 'collector.create':
      return detail.name ? `创建采集模板 ${detail.name}` : '创建采集模板'
    case 'collector.update':
      return detail.name ? `更新采集模板 ${detail.name}` : '更新采集模板'
    case 'collector.delete':
      return detail.name ? `删除采集模板 ${detail.name}` : '删除采集模板'
    case 'collection.create':
      return detail.name ? `创建信息采集 ${detail.name}` : '创建信息采集'
    case 'batch_deploy.create':
      return detail.name ? `创建批量下发 ${detail.name}` : '创建批量下发'
    case 'batch_deploy.edit':
      return detail.name ? `编辑批量下发 ${detail.name}` : '编辑批量下发'
    case 'batch_deploy.cancel':
      return '取消批量下发'
    case 'batch_deploy.retry':
      return '重试批量下发'
    case 'transfer.create':
      return detail.remote_path
        ? `创建文件传输 ${detail.protocol?.toUpperCase?.() || ''} → ${detail.remote_path}`
        : '创建文件传输'
    case 'transfer.cancel':
      return '取消文件传输'
    case 'transfer.download':
      return detail.file ? `下载文件 ${detail.file}` : '下载传输文件'
    case 'schedule.create':
      return detail.name ? `创建任务 ${detail.name}` : '创建任务'
    case 'schedule.update':
      return detail.name ? `更新任务 ${detail.name}` : '更新任务'
    case 'schedule.delete':
      return detail.name ? `删除任务 ${detail.name}` : '删除任务'
    case 'backup.create':
      return '创建备份'
    case 'backup.download':
      return '下载备份'
    case 'device.backup':
      return '手动备份'
    case 'user.create':
      return detail.username ? `创建用户 ${detail.username}` : '创建用户'
    case 'user.update':
      return detail.username ? `更新用户 ${detail.username}` : '更新用户'
    case 'user.delete':
      return detail.username ? `删除用户 ${detail.username}` : '删除用户'
    case 'settings.update':
      return '更新设置'
    default:
      break
  }
  const entries = Object.entries(detail).map(([key, value]) => `${key}: ${formatSystemLogValue(value)}`)
  return '操作详情: ' + (entries.length ? entries.join(', ') : '无')
}

async function loadDeployLog() {
  deployLoading.value = true
  try {
    const result = await getNetworkDeployLogs({
      lines: deployLines.value,
      keyword: deployKeyword.value.trim() || undefined,
      level: deployLevel.value || undefined
    })
    deployText.value = result.items.join('\n')
    deployMeta.total_lines = result.total_lines
    deployMeta.matched_lines = result.matched_lines
  } catch (error) {
    deployText.value = ''
    deployMeta.total_lines = 0
    deployMeta.matched_lines = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    deployLoading.value = false
  }
}

function onTabChange(tab: string | number) {
  if (tab === 'deploy') {
    loadDeployLog()
  } else {
    loadLogs()
  }
}

function reloadActive() {
  if (activeTab.value === 'deploy') {
    loadDeployLog()
  } else {
    loadLogs()
  }
}

function openClear() {
  clearBeforeDays.value = 0
  clearVisible.value = true
}

async function doClear() {
  try {
    await ElMessageBox.confirm(
      clearBeforeDays.value === 0
        ? '确认清理全部下发日志? 该操作不可恢复。'
        : `确认清理 ${clearBeforeDays.value} 天之前的下发日志?`,
      '清理下发日志',
      { type: 'warning' }
    )
  } catch {
    return
  }
  clearing.value = true
  try {
    const result = await clearNetworkDeployLogs(clearBeforeDays.value)
    ElMessage.success(result.message || '清理完成')
    clearVisible.value = false
    await loadDeployLog()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    clearing.value = false
  }
}

// 首次进入按 URL 中的 tab 加载对应日志，避免刷新后仍显示默认标签的数据
onMounted(reloadActive)
</script>

<template>
  <div class="page">
    <el-card shadow="never">
      <template #header>
        <div class="card-header">
          <span>系统日志</span>
          <div class="header-actions">
            <el-button :icon="Refresh" @click="reloadActive">刷新</el-button>
            <el-button v-if="activeTab === 'deploy'" type="danger" plain @click="openClear">
              清理下发日志
            </el-button>
          </div>
        </div>
      </template>

      <el-tabs v-model="activeTab" @tab-change="onTabChange">
        <el-tab-pane label="系统日志" name="audit">
          <div class="toolbar">
            <el-input
              v-model="filters.action"
              placeholder="按 action 过滤，例如 network.deploy"
              clearable
              :prefix-icon="Search"
              @keyup.enter="search"
              @clear="search"
            />
            <el-input
              v-model="filters.username"
              placeholder="按用户名过滤"
              clearable
              style="width: 160px"
              @keyup.enter="search"
              @clear="search"
            />
            <el-button type="primary" :icon="Search" @click="search">查询</el-button>
            <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
          </div>

          <el-table
            v-loading="loading"
            :data="visibleLogs"
            border
            stripe
            empty-text="暂无系统日志"
          >
            <el-table-column prop="id" label="ID" width="80" />
            <el-table-column prop="username" label="用户" width="130">
              <template #default="{ row }">{{ row.username || '-' }}</template>
            </el-table-column>
            <el-table-column prop="action" label="操作" min-width="150">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ row.action || '-' }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="对象类型" width="120">
              <template #default="{ row }">{{ formatTargetType(row.target_type) }}</template>
            </el-table-column>
            <el-table-column label="对象 ID" width="110">
              <template #default="{ row }">{{ row.target_id ?? '-' }}</template>
            </el-table-column>
            <el-table-column label="详情" min-width="320">
              <template #default="{ row }">
                <div class="detail-cell">{{ formatSystemLogDetail(row.action, row.detail) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="客户端 IP" width="130">
              <template #default="{ row }">{{ row.ip || '-' }}</template>
            </el-table-column>
            <el-table-column label="时间" min-width="165">
              <template #default="{ row }">{{ formatTime(row.timestamp) }}</template>
            </el-table-column>
          </el-table>

          <div class="pagination">
            <el-pagination
              v-model:current-page="page"
              v-model:page-size="pageSize"
              :page-sizes="[10, 20, 50, 100]"
              :total="total"
              layout="total, sizes, prev, pager, next, jumper"
              @current-change="handlePageChange"
              @size-change="handleSizeChange"
            />
          </div>
        </el-tab-pane>

        <el-tab-pane v-if="auth.isAdmin" label="业务下发日志" name="deploy">
          <div class="toolbar">
            <el-input
              v-model="deployKeyword"
              placeholder="按关键字过滤(设备名/MAC/错误信息)"
              clearable
              style="width: 260px"
              @keyup.enter="loadDeployLog"
              @clear="loadDeployLog"
            />
            <el-select v-model="deployLevel" style="width: 120px" @change="loadDeployLog">
              <el-option label="全部级别" value="" />
              <el-option label="仅错误" value="error" />
              <el-option label="仅信息" value="info" />
            </el-select>
            <el-select v-model="deployLines" style="width: 140px" @change="loadDeployLog">
              <el-option label="最近200行" :value="200" />
              <el-option label="最近500行" :value="500" />
              <el-option label="最近1000行" :value="1000" />
            </el-select>
            <el-button type="primary" :icon="Search" @click="loadDeployLog">查询</el-button>
            <el-button :icon="Refresh" @click="resetDeployFilters">重置</el-button>
            <span class="muted">
              共 {{ deployMeta.total_lines }} 行, 命中 {{ deployMeta.matched_lines }} 行
            </span>
          </div>
          <div v-loading="deployLoading">
            <pre v-if="deployText" class="log-pre">{{ deployText }}</pre>
            <el-empty
              v-else
              description="暂无下发日志(执行一次下发后此处将展示连接、命令与回显详情)"
              :image-size="70"
            />
          </div>
        </el-tab-pane>
      </el-tabs>
    </el-card>

    <el-dialog v-model="clearVisible" title="清理下发日志" width="460px">
      <el-alert
        type="warning"
        :closable="false"
        title="清理操作不可恢复，清理动作本身会记入系统日志"
        style="margin-bottom: 14px"
      />
      <el-form label-width="100px">
        <el-form-item label="清理范围">
          <el-select v-model="clearBeforeDays" style="width: 100%">
            <el-option label="全部清理" :value="0" />
            <el-option label="清理7天之前" :value="7" />
            <el-option label="清理30天之前" :value="30" />
            <el-option label="清理90天之前" :value="90" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="clearVisible = false">取消</el-button>
        <el-button type="danger" :loading="clearing" @click="doClear">确认清理</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.detail-cell {
  max-height: 120px;
  overflow: auto;
  padding-right: 4px;
  line-height: 1.5;
}

.log-pre {
  background: #1e1e28;
  color: #d6e2f0;
  border-radius: 6px;
  padding: 12px 14px;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 560px;
  overflow: auto;
  margin: 0;
}
</style>
