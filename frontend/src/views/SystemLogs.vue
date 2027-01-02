<script setup lang="ts">
import { formatTime } from '../utils/format'
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh, RefreshLeft, Search } from '@element-plus/icons-vue'
import {
  getNetworkBusinessLogs,
  getRuntimeLogs,
  getSystemLogs,
  getErrorMessage
} from '../api'
import { useAuthStore } from '../stores/auth'
import { type NetworkBusinessLogItem, type RuntimeLogItem, type SystemLog } from '../types'
import { formatNetworkStatusText, localizeNetworkLogText } from '../utils/network'
import { useListPagination } from '../composables/useListPagination'
import PaginationBar from '../components/PaginationBar.vue'
import SearchInput from '../components/SearchInput.vue'
import { useTabQuery } from '../utils/tabQuery'
import { useRealtime } from '../utils/realtime'

const auth = useAuthStore()
// 业务日志与运行日志仅管理员可读，非管理员不展示对应 Tab；兼容旧链接中的 ?tab=deploy
const activeTab = useTabQuery<'audit' | 'business' | 'runtime'>(
  ['audit', 'business', 'runtime'],
  'audit',
  { deploy: 'business' }
)

// 非管理员带 ?tab=business 或 ?tab=runtime 进入时统一回退到系统日志
if (!auth.isAdmin && (activeTab.value === 'business' || activeTab.value === 'runtime')) {
  activeTab.value = 'audit'
}

const loading = ref(false)
const logs = ref<SystemLog[]>([])
const total = ref(0)
// 三个标签页各自工具栏内的搜索框共用同一关键词，按当前标签页匹配不同字段
const keyword = ref('')
const searchPlaceholder = computed(() => {
  if (activeTab.value === 'business') {
    return '搜索时间 / 模块 / 操作人 / 设备 / 命令 / 信息'
  }
  if (activeTab.value === 'runtime') {
    return '搜索时间 / 服务 / 级别 / 关键信息'
  }
  return '搜索操作 / 用户 / 对象类型 / 详情 / IP'
})

// 服务器管理 RADIUS 动作码；旧 server_config.radius.* 历史日志通过映射兼容展示
const SERVER_MANAGE_LOG_ACTIONS = [
  'server_manage.radius.update',
  'server_manage.radius.builtin.update',
  'server_manage.radius.failover.update',
  'server_manage.radius.external_server.create',
  'server_manage.radius.external_server.update',
  'server_manage.radius.external_server.delete',
  'server_manage.radius.external_server.probe',
  'server_manage.radius.nas_client.create',
  'server_manage.radius.nas_client.update',
  'server_manage.radius.nas_client.delete',
  'server_manage.radius.auth_test',
  'server_manage.radius.policy.create',
  'server_manage.radius.policy.update',
  'server_manage.radius.policy.delete'
]

// 白名单内的操作才会展示；template.generate、collector.run 等内部步骤不显示。
// 白名单通过接口 actions 参数下传到后端，在分页前过滤，保证 total 与列表分页口径一致。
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
  'collection.edit',
  'collection.delete',
  'collection.export',
  'batch_deploy.create',
  'batch_deploy.edit',
  'batch_deploy.delete',
  'batch_deploy.cancel',
  'batch_deploy.retry',
  'transfer.create',
  'transfer.edit',
  'transfer.delete',
  'transfer.download',
  'transfer.cancel',
  'transfer.retry',
  'config_check.run',
  'config_check.run_edit',
  'config_check.run_delete',
  'config_check.rule_create',
  'config_check.rule_update',
  'config_check.rule_delete',
  'scheduled_task.create',
  'scheduled_task.update',
  'scheduled_task.delete',
  'backup.create',
  'backup.download',
  'device.backup',
  'user.create',
  'user.update',
  'user.delete',
  'ldap.config_update',
  'ldap.sync',
  'ldap.batch_update',
  'ldap.batch_delete',
  'settings.update',
  'ldap.sync_auto',
  // 服务器管理：RADIUS 服务器与文件服务器（新动作码）
  ...SERVER_MANAGE_LOG_ACTIONS,
  // 兼容历史系统日志中的旧 server_config.radius.* 动作码
  ...SERVER_MANAGE_LOG_ACTIONS.map((action) => action.replace('server_manage.', 'server_config.')),
  'file_server.config_update',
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

// 业务日志：读取接口按时间倒序返回，最新在最上
const businessLoading = ref(false)
const businessLogs = ref<NetworkBusinessLogItem[]>([])
const businessTotal = ref(0)
const businessLevel = ref('')

// 运行日志：只读展示 backend.log 各服务关键信息（不写数据库），读取接口已按时间倒序
const RUNTIME_LOG_SERVICES = [
  { value: 'api', label: 'API 服务' },
  { value: 'file-server', label: '文件服务器' },
  { value: 'radius-server', label: 'RADIUS 服务器' },
  { value: 'celery-worker', label: 'Celery Worker' },
  { value: 'celery-beat', label: 'Celery Beat' },
  { value: 'watchdog', label: '看门狗' }
]
const runtimeLoading = ref(false)
const runtimeLogs = ref<RuntimeLogItem[]>([])
const runtimeTotal = ref(0)
const runtimeService = ref('')
const runtimeLevel = ref('')

async function loadLogs(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const params: {
      page: number
      page_size: number
      q?: string
      actions?: string
    } = {
      page: page.value,
      page_size: pageSize.value,
      actions: SYSTEM_LOG_WHITELIST.join(',')
    }
    if (keyword.value.trim()) params.q = keyword.value.trim()
    const result = await getSystemLogs(params)
    logs.value = result.items
    total.value = result.total
  } catch (error) {
    if (showLoading) {
      logs.value = []
      total.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

// 审计日志分页：公共分页逻辑统一处理页码、页大小持久化与加载
const {
  page,
  pageSize,
  reloadFirstPage: reloadAuditFirstPage,
  handlePageChange,
  handleSizeChange
} = useListPagination({
  storageKey: 'system-logs',
  load: () => loadLogs()
})

// 业务日志分页：同为服务端分页，使用全站统一分页选项
const {
  page: businessPage,
  pageSize: businessPageSize,
  reloadFirstPage: reloadBusinessFirstPage,
  handlePageChange: handleBusinessPageChange,
  handleSizeChange: handleBusinessSizeChange
} = useListPagination({
  storageKey: 'business-logs',
  load: () => loadBusinessLogs()
})

// 运行日志分页：同为服务端分页，使用全站统一分页选项
const {
  page: runtimePage,
  pageSize: runtimePageSize,
  reloadFirstPage: reloadRuntimeFirstPage,
  handlePageChange: handleRuntimePageChange,
  handleSizeChange: handleRuntimeSizeChange
} = useListPagination({
  storageKey: 'runtime-logs',
  load: () => loadRuntimeLogs()
})

function search() {
  if (activeTab.value === 'business') {
    reloadBusinessFirstPage()
  } else if (activeTab.value === 'runtime') {
    reloadRuntimeFirstPage()
  } else {
    reloadAuditFirstPage()
  }
}

function resetFilters() {
  keyword.value = ''
  if (activeTab.value === 'business') {
    businessLevel.value = ''
    reloadBusinessFirstPage()
  } else if (activeTab.value === 'runtime') {
    runtimeService.value = ''
    runtimeLevel.value = ''
    reloadRuntimeFirstPage()
  } else {
    reloadAuditFirstPage()
  }
}

/** 运行日志级别标签类型：错误 / 严重红色，警告橙色，关键信息蓝色 */
function runtimeLevelTagType(level?: string): 'danger' | 'warning' | 'info' | 'success' {
  const value = (level || '').toUpperCase()
  if (value === 'ERROR' || value === 'CRITICAL' || value === 'FATAL') return 'danger'
  if (value === 'WARNING' || value === 'WARN') return 'warning'
  return 'info'
}

function formatSystemLogValue(value: unknown): string {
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
  user: '用户',
  network_device: '网络设备',
  dhcp_server: 'DHCP服务器',
  command_template: '命令模板',
  mac_whitelist: 'MAC白名单',
  ip_binding: 'IP-MAC绑定',
  international: '国际网权限',
  radius_server_config: 'RADIUS 服务器配置',
  radius_builtin_config: '内置 RADIUS 配置',
  radius_routing_config: 'RADIUS 主备路由配置',
  radius_external_server: '外部 RADIUS 服务器',
  radius_nas_client: 'RADIUS NAS 客户端',
  radius_policy: 'RADIUS 授权策略',
  file_server: '文件服务器'
}

function formatTargetType(value?: string): string {
  if (!value) return '-'
  return TARGET_TYPE_LABELS[value] || value
}

const BUSINESS_MODULE_LABELS: Record<string, string> = {
  mac_whitelist: 'MAC白名单',
  ip_binding: 'IP-MAC绑定',
  international: '国际网权限'
}

function formatBusinessModule(value?: string): string {
  if (!value) return '-'
  return BUSINESS_MODULE_LABELS[value] || value
}

function businessLevelTagType(level?: string): 'danger' | 'warning' | 'info' | 'success' {
  const value = (level || '').toUpperCase()
  if (value === 'ERROR') return 'danger'
  if (value === 'WARN' || value === 'WARNING') return 'warning'
  return 'info'
}

/** 业务日志级别中文展示，避免系统日志页出现英文级别 */
function formatBusinessLevel(level?: string): string {
  const value = (level || '').toUpperCase()
  if (value === 'ERROR') return '错误'
  if (value === 'WARN' || value === 'WARNING') return '警告'
  if (value === 'INFO') return '信息'
  return level || '-'
}

function businessStatusTagType(status?: string): 'danger' | 'warning' | 'info' | 'success' {
  const value = (status || '').toLowerCase()
  if (value === 'success') return 'success'
  if (
    value === 'failed' ||
    value === 'fail' ||
    value === 'error' ||
    value === 'undo_failed'
  ) {
    return 'danger'
  }
  if (
    value === 'partial' ||
    value === 'skipped' ||
    value === 'undoing' ||
    value === 'pending' ||
    value === 'deploying'
  ) {
    return 'warning'
  }
  return 'info'
}

/** 业务日志状态列统一中文展示（优先使用后端返回的中文状态，兼容历史英文记录） */
function formatBusinessStatus(status?: string, statusLabel?: string): string {
  if (statusLabel) return statusLabel
  return formatNetworkStatusText(status)
}

// 兼容历史系统日志：旧 server_config.radius.* 动作码按新 server_manage.radius.* 展示
function normalizeSystemLogAction(action: string): string {
  return action.startsWith('server_config.')
    ? 'server_manage.' + action.slice('server_config.'.length)
    : action
}

// 业务工单审计动作中文展示（仍保留原始 action 用于筛选与详情解析）
const NETWORK_LOG_ACTION_LABELS: Record<string, string> = {
  'network.create': '创建',
  'network.update': '编辑',
  'network.delete': '删除',
  'network.import': '导入',
  'network.export': '导出',
  'network.submit': '提交申请',
  'network.approve': '审批通过',
  'network.reject': '审批驳回',
  'network.deploy': '下发',
  'network.undo': '撤销'
}

function formatSystemLogAction(action: string): string {
  return NETWORK_LOG_ACTION_LABELS[action] || normalizeSystemLogAction(action)
}

// 系统日志 detail 为动态审计附加字段：用索引签名约束为未知值，避免 any 绕过类型检查
type SystemLogDetail = Record<string, unknown> & {
  message?: string
  success?: boolean
  protocol?: string
  trigger?: string
  stats?: Record<string, unknown>
}

function formatSystemLogDetail(action: string, detail: SystemLogDetail | string | null | undefined): string {
  if (detail === null || detail === undefined || detail === '') return '无'
  if (typeof detail !== 'object') return formatSystemLogValue(detail)
  // 业务工单审计统一写入 { message }，直接展示后端生成的中文描述；
  // 历史日志中可能残留英文状态码，展示层统一转换为中文
  if (action.startsWith('network.')) {
    return detail.message
      ? localizeNetworkLogText(String(detail.message))
      : formatSystemLogValue(detail)
  }
  switch (normalizeSystemLogAction(action)) {
    case 'login':
      if (detail.success === false) {
        return detail.message ? `登录失败：${detail.message}` : '登录失败'
      }
      return detail.success === true ? '登录成功' : '登录'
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
    case 'collection.edit':
      return detail.name ? `编辑信息采集 ${detail.name}` : '编辑信息采集'
    case 'collection.delete':
      return detail.name ? `删除信息采集 ${detail.name}` : '删除信息采集'
    case 'collection.export':
      return `导出采集结果（${detail.rows ?? 0} 行）`
    case 'batch_deploy.create':
      return detail.name ? `创建批量下发 ${detail.name}` : '创建批量下发'
    case 'batch_deploy.edit':
      return detail.name ? `编辑批量下发 ${detail.name}` : '编辑批量下发'
    case 'batch_deploy.delete':
      return detail.name ? `删除批量下发 ${detail.name}` : '删除批量下发'
    case 'batch_deploy.cancel':
      return '取消批量下发'
    case 'batch_deploy.retry':
      return '重试批量下发'
    case 'transfer.create':
      return detail.remote_path
        ? `创建文件传输 ${detail.protocol?.toUpperCase?.() || ''} → ${detail.remote_path}`
        : '创建文件传输'
    case 'transfer.edit':
      return detail.remote_path
        ? `编辑文件传输 ${detail.protocol?.toUpperCase?.() || ''} → ${detail.remote_path}`
        : '编辑文件传输'
    case 'transfer.delete':
      return detail.name ? `删除文件传输 ${detail.name}` : '删除文件传输'
    case 'transfer.download':
      return detail.file ? `下载文件 ${detail.file}` : '下载传输文件'
    case 'transfer.cancel':
      return '取消文件传输'
    case 'transfer.retry':
      return '重试文件传输'
    case 'config_check.run':
      return detail.rule ? `发起配置检查 ${detail.rule}` : '发起配置检查'
    case 'config_check.run_edit':
      return detail.rule ? `编辑配置检查 ${detail.rule}` : '编辑配置检查'
    case 'config_check.run_delete':
      return detail.rule ? `删除检查记录 ${detail.rule}` : '删除检查记录'
    case 'config_check.rule_create':
      return detail.name ? `创建检查规则 ${detail.name}` : '创建检查规则'
    case 'config_check.rule_update':
      return detail.name ? `编辑检查规则 ${detail.name}` : '编辑检查规则'
    case 'config_check.rule_delete':
      return detail.name ? `删除检查规则 ${detail.name}` : '删除检查规则'
    case 'scheduled_task.create':
      return detail.name ? `创建定时任务 ${detail.name}` : '创建定时任务'
    case 'scheduled_task.update':
      return detail.name ? `更新定时任务 ${detail.name}` : '更新定时任务'
    case 'scheduled_task.delete':
      return detail.name ? `删除定时任务 ${detail.name}` : '删除定时任务'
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
    case 'ldap.config_update':
      return '更新 AD 域同步配置'
    case 'ldap.sync': {
      // 手动同步已改为后台执行：提交记录 pending=true，完成后记录统计或失败原因
      if (detail.pending) {
        return detail.run_id ? `提交 AD 域后台同步（记录 #${detail.run_id}）` : '提交 AD 域后台同步'
      }
      if (detail.ok === false) {
        return `AD 域后台同步失败：${detail.error || '未知错误'}`
      }
      return `AD 域同步完成（新增 ${detail.created ?? 0}，更新 ${detail.updated ?? 0}，删除范围外 ${detail.deleted ?? 0}，停用 ${detail.disabled ?? 0}）`
    }
    case 'ldap.sync_auto': {
      const trigger = detail.trigger === 'cron' ? 'AD 域自动同步' : 'AD 域后台同步'
      if (detail.ok === false) {
        return `${trigger}失败：${detail.error || '未知错误'}`
      }
      const stats: Record<string, unknown> = detail.stats || {}
      return `${trigger}（新增 ${stats.created ?? 0}，更新 ${stats.updated ?? 0}，删除范围外 ${stats.deleted ?? 0}，停用 ${stats.disabled ?? 0}）`
    }
    case 'ldap.batch_update':
      return '批量修改同步用户（' + (detail.count ?? 0) + ' 个）'
    case 'ldap.batch_delete':
      return '批量删除同步用户（' + (detail.count ?? 0) + ' 个，仅平台记录）'
    case 'settings.update':
      return '更新设置'
    case 'server_manage.radius.update':
      return '更新 RADIUS 服务器配置'
    case 'server_manage.radius.builtin.update':
      return '更新内置 RADIUS 配置'
    case 'server_manage.radius.failover.update':
      return detail.primary_source === 'external' ? '更新 RADIUS 主备配置：主用外部 RADIUS' : '更新 RADIUS 主备配置：主用内置 RADIUS'
    case 'server_manage.radius.external_server.create':
      return detail.name ? `创建外部 RADIUS 服务器 ${detail.name}` : '创建外部 RADIUS 服务器'
    case 'server_manage.radius.external_server.update':
      return detail.name ? `更新外部 RADIUS 服务器 ${detail.name}` : '更新外部 RADIUS 服务器'
    case 'server_manage.radius.external_server.delete':
      return detail.name ? `删除外部 RADIUS 服务器 ${detail.name}` : '删除外部 RADIUS 服务器'
    case 'server_manage.radius.external_server.probe':
      return detail.name ? `发起外部 RADIUS 心跳探测 ${detail.name}` : '发起外部 RADIUS 心跳探测'
    case 'server_manage.radius.nas_client.create':
      return detail.name ? `创建 RADIUS NAS 客户端 ${detail.name}` : '创建 RADIUS NAS 客户端'
    case 'server_manage.radius.nas_client.update':
      return detail.name ? `更新 RADIUS NAS 客户端 ${detail.name}` : '更新 RADIUS NAS 客户端'
    case 'server_manage.radius.nas_client.delete':
      return detail.name ? `删除 RADIUS NAS 客户端 ${detail.name}` : '删除 RADIUS NAS 客户端'
    case 'server_manage.radius.auth_test':
      return detail.username ? `发起 RADIUS 认证测试 ${detail.username}` : '发起 RADIUS 认证测试'
    case 'server_manage.radius.policy.create':
      return detail.name ? `创建 RADIUS 授权策略 ${detail.name}` : '创建 RADIUS 授权策略'
    case 'server_manage.radius.policy.update':
      return detail.name ? `更新 RADIUS 授权策略 ${detail.name}` : '更新 RADIUS 授权策略'
    case 'server_manage.radius.policy.delete':
      return detail.name ? `删除 RADIUS 授权策略 ${detail.name}` : '删除 RADIUS 授权策略'
    case 'file_server.config_update':
      return '更新文件服务器配置'
    default:
      break
  }
  const entries = Object.entries(detail).map(([key, value]) => `${key}: ${formatSystemLogValue(value)}`)
  return '操作详情: ' + (entries.length ? entries.join(', ') : '无')
}

async function loadBusinessLogs(showLoading = true) {
  if (showLoading) businessLoading.value = true
  try {
    const result = await getNetworkBusinessLogs({
      page: businessPage.value,
      page_size: businessPageSize.value,
      q: keyword.value.trim() || undefined,
      level: businessLevel.value || undefined
    })
    businessLogs.value = result.items
    businessTotal.value = result.total
  } catch (error) {
    if (showLoading) {
      businessLogs.value = []
      businessTotal.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) businessLoading.value = false
  }
}

/**
 * 读取运行日志（只读接口，不写数据库）。
 * 运行日志不做 SSE 自动刷新，由用户点击“刷新”或查询条件变化时手动获取。
 */
async function loadRuntimeLogs(showLoading = true) {
  if (showLoading) runtimeLoading.value = true
  try {
    const result = await getRuntimeLogs({
      page: runtimePage.value,
      page_size: runtimePageSize.value,
      q: keyword.value.trim() || undefined,
      service: runtimeService.value || undefined,
      level: runtimeLevel.value || undefined
    })
    runtimeLogs.value = result.items
    runtimeTotal.value = result.total
  } catch (error) {
    if (showLoading) {
      runtimeLogs.value = []
      runtimeTotal.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) runtimeLoading.value = false
  }
}

function onTabChange(tab: string | number) {
  // 搜索框共用，切换标签页时清空关键词并刷新当前标签页数据
  keyword.value = ''
  if (tab === 'business') {
    reloadBusinessFirstPage()
  } else if (tab === 'runtime') {
    reloadRuntimeFirstPage()
  } else {
    reloadAuditFirstPage()
  }
}

function reloadActive(showLoading = true) {
  if (activeTab.value === 'business') {
    loadBusinessLogs(showLoading)
  } else if (activeTab.value === 'runtime') {
    loadRuntimeLogs(showLoading)
  } else {
    loadLogs(showLoading)
  }
}

/**
 * 实时刷新回调：新写入的系统日志 / 业务日志由 SSE 推送触发静默刷新；
 * 运行日志仅读取日志文件、约定手动刷新，避免与 SSE 无关刷新互相覆盖。
 */
function handleRealtimeRefresh() {
  if (activeTab.value === 'runtime') return
  reloadActive(false)
}

useRealtime('system_logs', handleRealtimeRefresh, { debounceMs: 600 })

// 首次进入按 URL 中的 tab 加载对应日志，避免刷新后仍显示默认标签的数据
onMounted(reloadActive)
</script>

<template>
  <!-- 单卡一体化工作台：页签在面板顶部，各页签内独立工具栏、表格与底栏 -->
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <el-tabs v-model="activeTab" class="page-tabs" @tab-change="onTabChange">
        <el-tab-pane label="系统日志" name="audit">
          <div class="wb-toolbar">
            <div class="wb-filters">
              <SearchInput
                v-model="keyword"
                class="wb-filter-search"
                :placeholder="searchPlaceholder"
                @search="search"
              />
              <el-button type="primary" :icon="Search" @click="search">查询</el-button>
              <el-button :icon="RefreshLeft" @click="resetFilters">重置</el-button>
            </div>
            <div class="wb-actions">
              <el-button :icon="Refresh" @click="reloadActive">刷新</el-button>
            </div>
          </div>
          <div class="wb-table-wrap">
            <el-table
              v-loading="loading"
              :data="logs"
              height="100%"
            >
              <el-table-column prop="id" label="ID" width="80" />
              <el-table-column prop="username" label="用户" width="130">
                <template #default="{ row }">{{ row.username || '-' }}</template>
              </el-table-column>
              <el-table-column prop="action" label="操作" min-width="150">
                <template #default="{ row }">
                  <el-tag size="small" effect="plain">{{ formatSystemLogAction(row.action) || '-' }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="对象类型" width="120">
                <template #default="{ row }">{{ formatTargetType(row.target_type) }}</template>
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
              <!-- 空状态统一使用 el-empty -->
              <template #empty>
                <el-empty description="暂无系统日志" :image-size="72" />
              </template>
            </el-table>
          </div>

          <!-- 底栏：公共分页组件统一左侧统计与右侧分页 -->
          <PaginationBar
            v-model:page="page"
            v-model:page-size="pageSize"
            :total="total"
            variant="footer"
            :info="`共 ${total} 条系统日志`"
            @page-change="handlePageChange"
            @size-change="handleSizeChange"
          />
        </el-tab-pane>

        <el-tab-pane v-if="auth.isAdmin" label="业务日志" name="business">
          <div class="wb-toolbar">
            <div class="wb-filters">
              <SearchInput
                v-model="keyword"
                class="wb-filter-search"
                :placeholder="searchPlaceholder"
                @search="search"
              />
              <el-select
                v-model="businessLevel"
                class="level-select"
                placeholder="告警级别"
                @change="search"
              >
                <el-option label="全部级别" value="" />
                <el-option label="仅错误" value="error" />
                <el-option label="仅信息" value="info" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="search">查询</el-button>
              <el-button :icon="RefreshLeft" @click="resetFilters">重置</el-button>
            </div>
            <div class="wb-actions">
              <el-button :icon="Refresh" @click="reloadActive">刷新</el-button>
            </div>
          </div>
          <div class="wb-table-wrap">
            <el-table
              v-loading="businessLoading"
              :data="businessLogs"
              height="100%"
            >
              <el-table-column prop="timestamp" label="时间" width="165" />
              <el-table-column prop="level" label="级别" width="85" align="center">
                <template #default="{ row }">
                  <el-tag :type="businessLevelTagType(row.level)" size="small">
                    {{ formatBusinessLevel(row.level) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="模块" width="120">
                <template #default="{ row }">{{ formatBusinessModule(row.module) }}</template>
              </el-table-column>
              <el-table-column label="操作人" width="100">
                <template #default="{ row }">{{ row.operator || '-' }}</template>
              </el-table-column>
              <el-table-column label="设备" min-width="140" show-overflow-tooltip>
                <template #default="{ row }">{{ row.device || '-' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="90">
                <template #default="{ row }">
                  <el-tag v-if="row.status" :type="businessStatusTagType(row.status)" size="small">
                    {{ formatBusinessStatus(row.status, row.status_label) }}
                  </el-tag>
                  <span v-else>-</span>
                </template>
              </el-table-column>
              <el-table-column label="命令" min-width="190">
                <template #default="{ row }">
                  <div class="detail-cell">{{ row.command || '-' }}</div>
                </template>
              </el-table-column>
              <el-table-column label="信息" min-width="240">
                <template #default="{ row }">
                  <div class="detail-cell">{{ row.message || '-' }}</div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无业务日志" :image-size="72" />
              </template>
            </el-table>
          </div>

          <!-- 底栏：公共分页组件统一左侧统计与右侧分页 -->
          <PaginationBar
            v-model:page="businessPage"
            v-model:page-size="businessPageSize"
            :total="businessTotal"
            variant="footer"
            :info="`共 ${businessTotal} 条业务日志`"
            @page-change="handleBusinessPageChange"
            @size-change="handleBusinessSizeChange"
          />
        </el-tab-pane>

        <el-tab-pane v-if="auth.isAdmin" label="运行日志" name="runtime">
          <div class="wb-toolbar">
            <div class="wb-filters">
              <SearchInput
                v-model="keyword"
                class="wb-filter-search"
                :placeholder="searchPlaceholder"
                @search="search"
              />
              <el-select
                v-model="runtimeService"
                class="runtime-service-select"
                placeholder="全部服务"
                @change="search"
              >
                <el-option label="全部服务" value="" />
                <el-option
                  v-for="item in RUNTIME_LOG_SERVICES"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
              <el-select
                v-model="runtimeLevel"
                class="level-select"
                placeholder="全部关键"
                @change="search"
              >
                <el-option label="全部关键" value="" />
                <el-option label="警告" value="warning" />
                <el-option label="错误" value="error" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="search">查询</el-button>
              <el-button :icon="RefreshLeft" @click="resetFilters">重置</el-button>
            </div>
            <div class="wb-actions">
              <el-button :icon="Refresh" @click="reloadActive">刷新</el-button>
            </div>
          </div>
          <!-- 运行日志说明条：向用户解释关键日志过滤范围、看门狗仅按进程退出拉起、应用内自愈超时以退出码 75 主动退出后等待拉起 -->
          <div class="runtime-log-note" role="note">
            <div>
              <strong>说明：</strong>本页只读展示 <span class="mono-inline">logs/backend.log</span> 下 6 个后端服务当前活跃日志中的关键信息（不写数据库，点击“刷新”重新读取），保留全部警告 / 错误 / 严重日志及服务启停、进程退出拉起、启动失败重试、API 代码变更重启、手动重启、应用内自愈主动退出等关键事件。
            </div>
            <div>
              本地看门狗仅负责启动阶段就绪等待与“进程退出 → 拉起”，不做运行期健康探测；服务主循环卡死时由应用内自愈在超过阈值（默认 300 秒）无有效推进后记录严重日志并以退出码 75 主动退出，再由看门狗或 Docker 重新拉起（前端 Vite 与 Docker Nginx 无应用内自愈，仅依赖进程退出后拉起）。
            </div>
          </div>

          <div class="wb-table-wrap">
            <el-table
              v-loading="runtimeLoading"
              :data="runtimeLogs"
              height="100%"
            >
              <el-table-column prop="timestamp" label="时间" width="170" />
              <el-table-column label="服务" width="125">
                <template #default="{ row }">
                  {{ row.service_label || row.service || '-' }}
                </template>
              </el-table-column>
              <el-table-column prop="level" label="级别" width="85" align="center">
                <template #default="{ row }">
                  <el-tag :type="runtimeLevelTagType(row.level)" size="small">
                    {{ row.level_label || row.level || '-' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="关键信息" min-width="480">
                <template #default="{ row }">
                  <div class="detail-cell runtime-message">{{ row.message || '-' }}</div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无运行日志" :image-size="72" />
              </template>
            </el-table>
          </div>

          <!-- 底栏：公共分页组件统一左侧统计与右侧分页 -->
          <PaginationBar
            v-model:page="runtimePage"
            v-model:page-size="runtimePageSize"
            :total="runtimeTotal"
            variant="footer"
            :info="`共 ${runtimeTotal} 条运行日志`"
            @page-change="handleRuntimePageChange"
            @size-change="handleRuntimeSizeChange"
          />
        </el-tab-pane>
      </el-tabs>
    </div>
  </div>
</template>

<style scoped>
/* 级别下拉保持窄宽度，避免筛选栏占用过多横向空间 */
.wb-filters .level-select {
  width: 120px;
}

/* 运行日志服务筛选：6 个服务的显示名较长，下拉框略宽避免文字截断 */
.wb-filters .runtime-service-select {
  width: 170px;
}

.detail-cell {
  max-height: 120px;
  overflow: auto;
  padding-right: 4px;
  line-height: 1.5;
}

/* 运行日志多行异常堆栈合并展示：保留换行并在单元格内滚动查看 */
.runtime-message {
  white-space: pre-wrap;
  word-break: break-word;
  font-family: Consolas, 'Courier New', monospace;
  font-size: 12px;
}

/* 运行日志说明条：浅色提示样式固定在表格上方，向用户解释关键日志范围、看门狗仅按进程退出拉起与应用内自愈退出码 75 */
.runtime-log-note {
  flex-shrink: 0;
  margin: 8px var(--na-panel-padding-x);
  padding: 8px 12px;
  border: 1px solid var(--el-color-primary-light-8);
  border-left: 3px solid var(--el-color-primary);
  border-radius: 6px;
  background: var(--el-color-primary-light-9);
  color: var(--na-text-regular);
  font-size: 12px;
  line-height: 1.65;
}

.runtime-log-note strong {
  color: var(--na-text-primary);
  font-weight: 600;
}

/* 日志路径使用等宽字体，避免与中文说明混排时难以辨认 */
.mono-inline {
  font-family: Consolas, 'Courier New', monospace;
}
</style>
