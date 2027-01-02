<script setup lang="ts">
import { formatBytes, formatTime } from '../utils/format'
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import { Refresh, RefreshRight } from '@element-plus/icons-vue'
import SettingFieldControl from '../components/SettingFieldControl.vue'
import {
  getErrorMessage,
  getLogInfo,
  getSystemInfo,
  getSystemSettings,
  restartSystemServices,
  saveSystemSettings
} from '../api'
import { useAppSettingsStore } from '../stores/appSettings'
import { useRealtime, useServerClock } from '../utils/realtime'
import { type LogInfo, type SystemInfo, type SystemSettingItem } from '../types'

const appSettings = useAppSettingsStore()
const route = useRoute()
const router = useRouter()
const loading = ref(false)
const saving = ref(false)
const restarting = ref(false)
const items = ref<SystemSettingItem[]>([])
const systemInfo = ref<SystemInfo | null>(null)
// 服务器时钟：SSE 心跳中的 server_time 持续校准，每秒本地推进，不产生额外接口请求
const { now: serverNow, syncFromServer } = useServerClock()
const liveServerTime = computed(() => formatTime(new Date(serverNow.value).toISOString()))
const liveUptimeText = computed(() => {
  const info = systemInfo.value
  if (!info) return '-'
  const started = info.started_at ? Date.parse(info.started_at) : Number.NaN
  if (!Number.isFinite(started)) return formatDuration(info.uptime_seconds)
  return formatDuration(Math.max(0, Math.floor((serverNow.value - started) / 1000)))
})
const logInfo = ref<LogInfo | null>(null)
// 记录「恢复默认」后待清空的密钥字段，保存时传 null 清除
const clearedSecrets = reactive<Record<string, boolean>>({})
// 标签页从空值开始，待分组加载完成后按 ?tab= 或默认分组赋值，避免覆盖 URL 中的标签
const activeTab = ref('')
const form = reactive<Record<string, any>>({})
function applySettingsToForm(list: SystemSettingItem[]) {
  for (const item of list) {
    form[item.key] = settingToFormValue(item, item.value)
    if (item.type === 'password') {
      clearedSecrets[item.key] = false
    }
  }
}

// 兼容旧链接中的分组参数：设备连接 / 安全 → 超时设置，日志轮转 / 备份保留 → 日志和备份
const LEGACY_GROUP_TABS: Record<string, string> = {
  device: 'timeout',
  security: 'timeout',
  log: 'log_backup',
  backup: 'log_backup'
}

const groups = computed(() => {
  const map = new Map<string, { label: string; items: SystemSettingItem[] }>()
  for (const item of items.value) {
    if (!map.has(item.group)) {
      map.set(item.group, { label: item.group_label, items: [] })
    }
    map.get(item.group)!.items.push(item)
  }
  return Array.from(map.entries()).map(([key, value]) => ({
    key,
    label: value.label,
    items: value.items
  }))
})

type SettingSection = {
  key: string
  label: string
  items: SystemSettingItem[]
}

// 业务工单分组按功能拆分子分组：按配置 key 后缀归类，
// 后续新增同类配置项会自动进入对应子分组，未匹配项归入“其他设置”。
const NETWORK_SECTION_RULES: Array<{
  key: string
  label: string
  match: (item: SystemSettingItem) => boolean
}> = [
  { key: 'approval', label: '审批设置', match: (item) => item.key.endsWith('_require_approval') },
  { key: 'deploy_confirm', label: '下发前确认', match: (item) => item.key.endsWith('_deploy_confirm') },
  { key: 'approvers', label: '审批人', match: (item) => item.key.endsWith('_approvers') }
]

const networkSections = computed<SettingSection[]>(() => {
  const group = groups.value.find((entry) => entry.key === 'network')
  if (!group) return []
  const sections: SettingSection[] = NETWORK_SECTION_RULES.map((rule) => ({
    key: rule.key,
    label: rule.label,
    items: group.items.filter((item) => rule.match(item))
  }))
  const matchedKeys = new Set(sections.flatMap((section) => section.items.map((item) => item.key)))
  const others = group.items.filter((item) => !matchedKeys.has(item.key))
  if (others.length) sections.push({ key: 'other', label: '其他设置', items: others })
  return sections.filter((section) => section.items.length > 0)
})

async function load(showLoading = true) {
  // 防止加载中重复触发（如连续点击刷新）：请求未结束前直接忽略新的刷新调用
  if (loading.value) return
  if (showLoading) loading.value = true
  try {
    const [settingResult, info, log] = await Promise.all([
      getSystemSettings(),
      getSystemInfo(),
      getLogInfo()
    ])
    items.value = settingResult.items
    systemInfo.value = info
    // 用接口返回的服务器时间校准本地时钟偏移，随后由本地每秒递增显示服务器时间与运行时长
    syncFromServer(info.server_time)
    logInfo.value = log
    applySettingsToForm(settingResult.items)
    const rawRequested = typeof route.query.tab === 'string' ? route.query.tab : ''
    const requested = LEGACY_GROUP_TABS[rawRequested] || rawRequested
    if (groups.value.length) {
      activeTab.value = groups.value.some((group) => group.key === requested)
        ? requested
        : groups.value[0].key
    }
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) loading.value = false
  }
}

async function save() {
  if (saving.value) return
  saving.value = true
  try {
    const payload: Record<string, unknown> = {}
    for (const item of items.value) {
      if (item.type === 'password') {
        const rawValue = form[item.key]
        if (rawValue) {
          payload[item.key] = String(rawValue)
        } else if (clearedSecrets[item.key]) {
          payload[item.key] = null
        }
        // 留空且未点击「恢复默认」时不下发该字段，后端保持原密码
        continue
      }
      payload[item.key] = formToSettingValue(item, form[item.key])
    }
    const result = await saveSystemSettings(payload)
    items.value = result.items
    applySettingsToForm(result.items)
    await appSettings.load(true)
    ElMessage.success('系统设置已保存，新的任务会立即使用这些配置')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

// 重启服务等待恢复期间组件卸载（如退出登录 / 切页）时停止轮询，避免后台定时器继续请求
let restartWaitCancelled = false

/** 固定延迟，用于重启后轮询服务恢复状态 */
function wait(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

/** 前端 Vite 实例标识：PID + 监听启动时间，重启后至少一项会变化 */
function frontendInstanceKey(info: SystemInfo | null | undefined): string {
  if (!info?.frontend_started_at) return ''
  return `${info.frontend_pid ?? ''}:${info.frontend_started_at}`
}

/**
 * 等待 Web 与 API 重启完成，成功后整页刷新加载最新前端资源。
 *
 * 第一阶段轮询系统信息接口：以启动时间变化判定新 API 已就绪（未取到旧启动时间时
 * 以运行时长回到 30 秒内判定）；第二阶段继续轮询前端 Vite 心跳状态（PID / 监听启动
 * 时间变化），确认前端新进程已就绪后再刷新，避免在旧前端仍存活或新前端未监听时刷新。
 */
async function waitForServicesRestarted(
  previousStartedAt?: string,
  previousFrontendKey = ''
): Promise<boolean> {
  const deadline = Date.now() + 60000
  let apiRecovered = false
  while (!restartWaitCancelled && Date.now() < deadline) {
    await wait(1000)
    if (restartWaitCancelled) return false
    try {
      const info = await getSystemInfo()
      const restarted = previousStartedAt
        ? info.started_at !== previousStartedAt
        : (info.uptime_seconds ?? 999) <= 30
      if (restarted) {
        apiRecovered = true
        break
      }
    } catch {
      // API 正在停止或启动中，继续等待下一轮
    }
  }
  if (!apiRecovered || restartWaitCancelled) return false
  while (!restartWaitCancelled && Date.now() < deadline) {
    await wait(800)
    if (restartWaitCancelled) return false
    try {
      const info = await getSystemInfo()
      const currentFrontendKey = frontendInstanceKey(info)
      if (currentFrontendKey && currentFrontendKey !== previousFrontendKey) {
        if (!restartWaitCancelled) {
          window.location.reload()
          return true
        }
        return false
      }
    } catch {
      // API 或前端重启过渡期，继续等待下一轮
    }
  }
  return false
}

/** 页头「重启服务」：二次确认后提交看门狗重启请求，并等待 Web / API 恢复后自动刷新 */
async function restartServices() {
  if (restarting.value || saving.value) return
  try {
    await ElMessageBox.confirm(
      '确定重启前端 Web 与后端 API 服务吗？重启期间页面会短暂无法访问，完成后将自动刷新页面。',
      '重启服务',
      {
        confirmButtonText: '确认重启',
        cancelButtonText: '取消',
        type: 'warning'
      }
    )
  } catch {
    return
  }
  const previousStartedAt = systemInfo.value?.started_at
  const previousFrontendKey = frontendInstanceKey(systemInfo.value)
  restarting.value = true
  restartWaitCancelled = false
  try {
    await restartSystemServices()
    ElMessage.info('已提交重启请求，正在等待 Web 与 API 服务恢复...')
    const restored = await waitForServicesRestarted(previousStartedAt, previousFrontendKey)
    if (!restored && !restartWaitCancelled) {
      restarting.value = false
      ElMessage.warning('服务重启等待超时，请稍后手动刷新页面查看服务状态')
    }
  } catch (error) {
    restarting.value = false
    ElMessage.error(getErrorMessage(error))
  }
}

// 多选设置后端按逗号分隔字符串存储，前端表单使用数组以便 el-select 多选
function parseMultiValue(value: unknown): string[] {
  if (Array.isArray(value)) return value.map((item) => String(item)).filter(Boolean)
  return String(value ?? '')
    .replace(/，/g, ',')
    .split(',')
    .map((item) => item.trim())
    .filter(Boolean)
}

function onPasswordModelUpdate(item: SystemSettingItem, value: string) {
  clearedSecrets[item.key] = false
  form[item.key] = value
}

// 表单项控件更新统一入口：密码类字段继续复用 clearedSecrets 逻辑，其余直接写回表单
function updateSettingValue(item: SystemSettingItem, value: unknown) {
  if (item.type === 'password') {
    onPasswordModelUpdate(item, String(value ?? ''))
    return
  }
  form[item.key] = value
}

function settingToFormValue(item: SystemSettingItem, value: unknown): unknown {
  // 密码类配置由管理员设置接口返回明文，页面默认以 * 掩码展示，按住眼睛图标查看明文
  if (item.type === 'password') return value == null ? '' : String(value)
  if (item.type !== 'multi_select') return value
  const allowed = new Set(item.options || [])
  // 历史配置中若包含非审批角色账号，下拉框不展示也不保留
  return parseMultiValue(value).filter((name) => allowed.has(name))
}

function formToSettingValue(item: SystemSettingItem, value: unknown): unknown {
  if (item.type !== 'multi_select') return value
  return parseMultiValue(value).join(',')
}

function resetItem(item: SystemSettingItem) {
  if (item.type === 'password') {
    // 非空默认密码直接回填默认值，保存后写入数据库；默认值为空时按清空处理
    if (item.default) {
      form[item.key] = String(item.default)
      clearedSecrets[item.key] = false
    } else {
      form[item.key] = ''
      clearedSecrets[item.key] = true
    }
    return
  }
  form[item.key] = settingToFormValue(item, item.default)
}


// 服务日志汇总：后端各服务日志已生成数量 + 总大小，前端日志单独统计
const logSummaryText = computed(() => {
  const info = logInfo.value
  if (!info) return '-'
  const backendLogs = info.service_logs || []
  const existing = backendLogs.filter((item) => item.exists)
  const backendSize = existing.reduce((sum, item) => sum + (item.size || 0), 0)
  const frontendSize = info.frontend_log_exists ? info.frontend_log_size || 0 : 0
  const parts: string[] = []
  if (existing.length) {
    parts.push(`后端 ${existing.length}/${backendLogs.length} 个（${formatBytes(backendSize)}）`)
  }
  parts.push(info.frontend_log_exists ? `前端 ${formatBytes(frontendSize)}` : '前端未生成')
  return parts.join(' / ')
})

// 悬停查看每个后端服务日志与前端日志的路径和大小
const logSummaryDetail = computed(() => {
  const info = logInfo.value
  if (!info) return ''
  const lines = (info.service_logs || []).map((item) =>
    item.exists
      ? `${item.service}：${formatBytes(item.size)}（${item.path}）`
      : `${item.service}：未生成（${item.path}）`
  )
  lines.push(
    info.frontend_log_exists
      ? `前端：${formatBytes(info.frontend_log_size)}（${info.frontend_log}）`
      : `前端：未生成（${info.frontend_log}）`
  )
  return lines.join('\n')
})

// 运行时长按「天 / 小时 / 分」展示，不足 1 分钟显示秒，便于观察 API 进程是否刚重启
function formatDuration(seconds?: number | null): string {
  if (seconds == null) return '-'
  const total = Math.max(0, Math.floor(seconds))
  const days = Math.floor(total / 86400)
  const hours = Math.floor((total % 86400) / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  if (days > 0) return `${days} 天 ${hours} 小时 ${minutes} 分`
  if (hours > 0) return `${hours} 小时 ${minutes} 分`
  if (minutes > 0) return `${minutes} 分`
  return `${total} 秒`
}

// 统一任务模式：runtime_mode 是配置值（eager / celery），task_mode 是分发 / 调度 / 设备锁实际遵循的状态
const taskModeText = computed(() => {
  const info = systemInfo.value
  if (!info) return '-'
  if (info.runtime_mode !== 'celery') return '本地线程（eager）'
  if (info.task_mode === 'celery') return 'Celery'
  if (info.task_mode === 'recovering') return '恢复中（recovering）'
  if (info.task_mode === 'degraded_local') return '本地降级（degraded_local）'
  return info.task_mode || '-'
})

const taskModeTagType = computed<'success' | 'warning' | 'danger' | 'info'>(() => {
  const info = systemInfo.value
  if (!info || info.runtime_mode !== 'celery') return 'info'
  if (info.task_mode === 'celery') return 'success'
  if (info.task_mode === 'recovering') return 'warning'
  return 'danger'
})

const taskModeDetail = computed(() => {
  const info = systemInfo.value
  if (!info) return ''
  const parts: string[] = []
  if (info.task_reason) parts.push(info.task_reason)
  if (info.task_grace_remaining_seconds) {
    parts.push(`设备锁宽限期剩余 ${info.task_grace_remaining_seconds} 秒`)
  }
  if (info.fallback_pending) parts.push(`本地待处理任务 ${info.fallback_pending} 个`)
  if (info.local_scheduler_running && info.runtime_mode === 'celery') {
    parts.push('本地定时调度线程运行中')
  }
  return parts.join('；')
})

// 设备锁实际后端：降级时只有仍为 Redis 锁才可跨 API 实例安全并发，单独用标签突出
const lockBackendText = computed(() => {
  const backend = systemInfo.value?.lock_backend
  if (backend === 'redis') return 'Redis 锁'
  if (backend === 'local') return '进程内锁'
  if (backend === 'blocked') return '等待收尾（blocked）'
  return backend || '-'
})

const lockBackendTagType = computed<'success' | 'warning' | 'danger' | 'info'>(() => {
  const backend = systemInfo.value?.lock_backend
  if (backend === 'redis') return 'success'
  if (backend === 'blocked') return 'danger'
  if (backend === 'local') return 'warning'
  return 'info'
})

// Celery Beat 心跳：eager 模式后端返回 null，视为不适用
const beatText = computed(() => {
  const alive = systemInfo.value?.beat_alive
  if (alive === null || alive === undefined) return '不适用'
  return alive ? '存活' : '未检测到心跳'
})

const beatTagType = computed<'success' | 'danger' | 'info'>(() => {
  const alive = systemInfo.value?.beat_alive
  if (alive === null || alive === undefined) return 'info'
  return alive ? 'success' : 'danger'
})

// Redis 连接：显示 host:port 与可达性，后端不返回账号密码
const redisText = computed(() => {
  const reachable = systemInfo.value?.redis_reachable
  if (reachable === null || reachable === undefined) return '不适用'
  return reachable ? '可达' : '不可达'
})

const redisTagType = computed<'success' | 'danger' | 'info'>(() => {
  const reachable = systemInfo.value?.redis_reachable
  if (reachable === null || reachable === undefined) return 'info'
  return reachable ? 'success' : 'danger'
})

// 数据库类型 + SQLite 文件大小（PostgreSQL 不采集库大小）
const databaseText = computed(() => {
  const info = systemInfo.value
  if (!info) return '-'
  if (info.database_size_bytes == null) return info.database
  return `${info.database}（${formatBytes(info.database_size_bytes)}）`
})

// 用户数按「启用 / 总数」展示
const userCountText = computed(() => {
  const info = systemInfo.value
  if (!info) return '-'
  return `${info.active_user_count ?? '-'} / ${info.user_count ?? '-'}`
})

// 数据目录所在分区剩余 / 总容量
const diskFreeText = computed(() => {
  const info = systemInfo.value
  if (!info || info.disk_free_bytes == null || info.disk_total_bytes == null) return '-'
  return `${formatBytes(info.disk_free_bytes)} 可用 / 共 ${formatBytes(info.disk_total_bytes)}`
})

// 切换设置分组时同步到 URL，刷新或分享后仍停留在同一分组
watch(activeTab, (tab) => {
  if (!tab || route.query.tab === tab) return
  router.replace({ path: route.path, query: { ...route.query, tab } })
})

/** SSE 收到 system_info 事件时仅刷新系统信息卡，不覆盖正在编辑的系统设置表单 */
async function refreshSystemInfo(): Promise<void> {
  try {
    const [info, log] = await Promise.all([
      getSystemInfo(),
      getLogInfo().catch(() => null)
    ])
    systemInfo.value = info
    // 用接口返回的服务器时间校准本地时钟偏移
    syncFromServer(info.server_time)
    if (log) logInfo.value = log
  } catch {
    // 静默失败：保留上一次系统信息快照，下一轮事件重试
  }
}

// 系统状态（运行时模式 / Celery / Redis / 任务数 / 磁盘）与服务器时间由 SSE 推送触发刷新
useRealtime('system_info', refreshSystemInfo, { debounceMs: 500 })

onMounted(() => {
  load()
})

onBeforeUnmount(() => {
  restartWaitCancelled = true
})
</script>

<template>
  <!-- 单卡一体化工作台：工具栏固定顶部，系统信息与设置页签在 wb-body 内整体纵向滚动 -->
  <div class="page page-fill workbench-page" v-loading="loading">
    <div class="wb-panel">
      <div class="wb-toolbar">
        <div class="wb-filters">
          <span class="muted">运行参数修改后立即生效，仅前端 / API 更新后需重启服务</span>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="load()">刷新</el-button>
          <el-button
            type="warning"
            plain
            :icon="RefreshRight"
            :loading="restarting"
            :disabled="saving"
            title="重启前端 Web 与后端 API 服务"
            @click="restartServices"
          >
            {{ restarting ? '重启中...' : '重启服务' }}
          </el-button>
          <el-button type="primary" :loading="saving" @click="save">保存设置</el-button>
        </div>
      </div>
      <div class="wb-body settings-body">
        <section v-if="systemInfo" class="system-info-section">
          <div class="system-info-heading">系统信息</div>
          <!-- 运行状态：运行模式（配置值 runtime_mode：eager / celery）、任务模式（实际运行状态 task_mode：celery / degraded_local / recovering）、Celery / Redis / 设备锁健康与任务积压，故障时一眼定位 -->
      <div class="system-info-section-title">运行状态</div>
      <el-descriptions :column="4" border size="small">
        <el-descriptions-item label="运行模式">{{ systemInfo.runtime_mode }}</el-descriptions-item>
        <el-descriptions-item label="任务模式">
          <el-tooltip v-if="taskModeDetail" :content="taskModeDetail" placement="top">
            <el-tag :type="taskModeTagType" size="small">{{ taskModeText }}</el-tag>
          </el-tooltip>
          <el-tag v-else :type="taskModeTagType" size="small">{{ taskModeText }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="Celery Beat">
          <el-tooltip
            v-if="systemInfo.beat_detail"
            :content="systemInfo.beat_detail"
            placement="top"
            popper-class="system-info-tooltip"
          >
            <el-tag :type="beatTagType" size="small">{{ beatText }}</el-tag>
          </el-tooltip>
          <el-tag v-else :type="beatTagType" size="small">{{ beatText }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="Redis">
          <el-tooltip
            v-if="systemInfo.redis_address"
            :content="`消息代理 / 设备锁地址：${systemInfo.redis_address}`"
            placement="top"
          >
            <el-tag :type="redisTagType" size="small">{{ redisText }}</el-tag>
          </el-tooltip>
          <el-tag v-else :type="redisTagType" size="small">{{ redisText }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="设备锁">
          <el-tooltip v-if="systemInfo.lock_reason" :content="systemInfo.lock_reason" placement="top">
            <el-tag :type="lockBackendTagType" size="small">{{ lockBackendText }}</el-tag>
          </el-tooltip>
          <el-tag v-else :type="lockBackendTagType" size="small">{{ lockBackendText }}</el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="降级开始时间">
          {{ formatTime(systemInfo.task_degraded_since) }}
        </el-descriptions-item>
        <el-descriptions-item label="设备锁宽限期">
          {{ systemInfo.task_grace_remaining_seconds ? `${systemInfo.task_grace_remaining_seconds} 秒` : '-' }}
        </el-descriptions-item>
        <el-descriptions-item label="本地待处理任务">{{ systemInfo.fallback_pending ?? 0 }}</el-descriptions-item>
        <el-descriptions-item label="本地调度线程">
          {{ systemInfo.local_scheduler_running ? '运行中' : '未启动' }}
        </el-descriptions-item>
        <el-descriptions-item label="进行中任务">{{ systemInfo.active_task_count ?? 0 }}</el-descriptions-item>
        <el-descriptions-item label="启用定时任务">{{ systemInfo.scheduled_enabled_count ?? 0 }}</el-descriptions-item>
        <el-descriptions-item label="最近触发时间">
          {{ formatTime(systemInfo.scheduled_last_run_at) }}
        </el-descriptions-item>
      </el-descriptions>
      <!-- 数据规模：业务数据量概览 -->
      <div class="system-info-section-title">数据规模</div>
      <el-descriptions :column="4" border size="small">
        <el-descriptions-item label="设备数">{{ systemInfo.device_count }}</el-descriptions-item>
        <el-descriptions-item label="备份数">{{ systemInfo.backup_count }}</el-descriptions-item>
        <el-descriptions-item label="用户数（启用/总数）">{{ userCountText }}</el-descriptions-item>
        <el-descriptions-item label="数据库">{{ databaseText }}</el-descriptions-item>
      </el-descriptions>

      <!-- 运行环境：服务版本、宿主与进程基础信息、日志与磁盘 -->
      <div class="system-info-section-title">运行环境</div>
      <el-descriptions :column="4" border size="small">
        <el-descriptions-item label="服务">{{ systemInfo.app_name }}</el-descriptions-item>
        <el-descriptions-item label="版本">{{ systemInfo.version }}</el-descriptions-item>
        <el-descriptions-item label="环境">{{ systemInfo.app_env }}</el-descriptions-item>
        <el-descriptions-item label="Mock 驱动">
          {{ systemInfo.mock_driver_enabled ? '已启用' : '已关闭' }}
        </el-descriptions-item>
        <el-descriptions-item label="主机名">{{ systemInfo.hostname || '-' }}</el-descriptions-item>
        <el-descriptions-item label="进程 PID">{{ systemInfo.pid ?? '-' }}</el-descriptions-item>
        <el-descriptions-item label="操作系统">{{ systemInfo.os_info || '-' }}</el-descriptions-item>
        <el-descriptions-item label="Python">{{ systemInfo.python_version || '-' }}</el-descriptions-item>
        <el-descriptions-item label="时区">{{ systemInfo.timezone }}</el-descriptions-item>
        <el-descriptions-item label="已运行时长">{{ liveUptimeText }}</el-descriptions-item>
        <el-descriptions-item label="服务器时间">{{ liveServerTime }}</el-descriptions-item>
        <el-descriptions-item label="启动时间">{{ formatTime(systemInfo.started_at) }}</el-descriptions-item>
      </el-descriptions>
      <!-- 路径 / 磁盘信息单行四列展示，紧接运行环境表并保持列线对齐；长路径 / 容量单行省略，悬停标题查看完整内容 -->
      <el-descriptions :column="4" border size="small" class="system-info-path-table">
        <el-descriptions-item label="日志目录">
          <span class="path-value" :title="logInfo?.log_dir || '-'">{{ logInfo?.log_dir || '-' }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="服务日志">
          <el-tooltip
            v-if="logSummaryDetail"
            :content="logSummaryDetail"
            placement="top"
            popper-class="log-summary-tooltip"
          >
            <span class="path-value" :title="logSummaryDetail">{{ logSummaryText }}</span>
          </el-tooltip>
          <span v-else class="path-value">{{ logSummaryText }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="数据目录">
          <span class="path-value" :title="systemInfo.data_dir || '-'">{{ systemInfo.data_dir || '-' }}</span>
        </el-descriptions-item>
        <el-descriptions-item label="数据盘可用">
          <span class="path-value" :title="diskFreeText">{{ diskFreeText }}</span>
        </el-descriptions-item>
      </el-descriptions>
        </section>

        <el-tabs v-model="activeTab" class="page-tabs settings-tabs">
        <el-tab-pane
          v-for="group in groups"
          :key="group.key"
          :label="group.label"
          :name="group.key"
        >
          <!-- 业务工单分组项较多：按功能拆分子分组并两列卡片展示，说明文字完整换行，随 wb-body 整体纵向滚动 -->
          <div v-if="group.key === 'network'" class="network-settings">
            <section
              v-for="section in networkSections"
              :key="section.key"
              class="network-setting-section"
            >
              <div class="network-setting-section-title">{{ section.label }}</div>
              <div class="network-setting-list">
                <div v-for="item in section.items" :key="item.key" class="network-setting-item">
                  <!-- 布尔开关：标签 + 同行说明 + 开关；输入 / 下拉控件：说明直接作为控件占位文字放进框内，行更紧凑 -->
                  <div class="network-setting-row network-setting-row--inline">
                    <span class="network-setting-label">{{ item.label }}</span>
                    <span
                      v-if="item.type === 'bool'"
                      class="network-setting-desc"
                      :title="item.description"
                    >
                      {{ item.description }}
                      <span class="muted">（默认 {{ item.default }}）</span>
                    </span>
                    <div class="network-setting-controls">
                      <span
                        v-if="item.type !== 'bool'"
                        class="setting-control-wrap"
                        :title="item.description"
                      >
                        <SettingFieldControl
                          :item="item"
                          :model-value="form[item.key]"
                          :placeholder="item.description"
                          @update:model-value="updateSettingValue(item, $event)"
                        />
                      </span>
                      <SettingFieldControl
                        v-else
                        :item="item"
                        :model-value="form[item.key]"
                        @update:model-value="updateSettingValue(item, $event)"
                      />
                      <el-button link type="primary" @click="resetItem(item)">
                        恢复默认
                      </el-button>
                    </div>
                  </div>
                </div>
              </div>
            </section>
          </div>
          <el-form v-else label-width="220px" class="setting-form">
            <el-form-item
              v-for="item in group.items"
              :key="item.key"
              :label="item.label"
            >
              <div class="setting-row">
                <SettingFieldControl
                  :item="item"
                  :model-value="form[item.key]"
                  @update:model-value="updateSettingValue(item, $event)"
                />
                <el-button link type="primary" @click="resetItem(item)">
                  恢复默认
                </el-button>
                <span class="setting-tip" :title="item.description">
                  {{ item.description }}
                  <span v-if="item.type !== 'password' || item.default" class="muted">
                    （默认 {{ item.default }}）
                  </span>
                  <span v-else class="muted">（默认未设置）</span>
                </span>
              </div>
            </el-form-item>
          </el-form>
        </el-tab-pane>
        </el-tabs>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 系统信息块按内容自适应高度，作为 wb-body 内第一个分组 */
.system-info-section {
  flex: 0 0 auto;
  margin-bottom: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  overflow: hidden;
  background: var(--el-bg-color);
}

.system-info-heading {
  padding: 8px 12px;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  border-bottom: 1px solid var(--el-border-color-lighter);
  background: var(--el-fill-color-light);
}

/* 设置页内容整体在 wb-body 内纵向滚动：取消全局标签页固定高度弹性布局，避免内容被裁剪 */
.settings-body {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.wb-body.settings-body :deep(.el-tabs) {
  flex: 0 0 auto;
  min-height: auto;
  display: block;
  margin: 0;
}

.wb-body.settings-body :deep(.el-tabs__header) {
  margin: 0;
  padding: 0;
}

.wb-body.settings-body :deep(.el-tabs__content) {
  display: block;
  overflow: visible;
}

.wb-body.settings-body :deep(.el-tab-pane) {
  display: block;
  height: auto;
  overflow: visible;
  padding-top: 10px;
}

/* 各描述表共用固定列宽：标签列定宽、其余值列等宽，table-layout: fixed 保证跨表列线纵向对齐 */
.system-info-section :deep(.el-descriptions__table) {
  width: 100%;
  table-layout: fixed;
}

.system-info-section :deep(.el-descriptions__cell) {
  padding: 3px 10px;
  line-height: 20px;
  overflow-wrap: anywhere;
}

.system-info-section :deep(.el-descriptions__label) {
  width: 150px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 路径表格紧贴运行环境主表，去掉顶边重复边框形成连续表格观感 */
.system-info-path-table :deep(.el-descriptions__table tr:first-child .el-descriptions__cell) {
  border-top: 0;
}

/* 长路径 / 磁盘容量单行省略，完整内容通过 title 查看 */
.system-info-section :deep(.path-value) {
  display: block;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* 系统信息分组标题：沿用设置页紧凑风格，浅色底紧贴上方描述表边框 */
.system-info-section-title {
  padding: 6px 10px;
  font-size: 13px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  background: var(--el-fill-color-light);
}

/* 普通分组表单区：随 wb-body 整体滚动，短屏 / 较长分组不会被裁剪 */
.setting-form {
  max-width: none;
  padding-right: 2px;
}

/* 业务工单分组：四个子分组按两列卡片排布，随 wb-body 整体滚动兼容窄屏与矮屏 */
.network-settings {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  align-content: start;
  gap: 10px 12px;
  padding: 0;
}

.network-setting-section {
  min-width: 0;
  padding: 8px 12px 6px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  background: var(--el-fill-color-blank);
}

.network-setting-section-title {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

/* 子分组标题前的小竖条，沿用页面主色方便快速区分分组 */
.network-setting-section-title::before {
  content: '';
  width: 3px;
  height: 12px;
  border-radius: 2px;
  background: var(--el-color-primary);
}

.network-setting-list {
  display: flex;
  flex-direction: column;
}

.network-setting-item {
  padding: 5px 0;
}

.network-setting-item + .network-setting-item {
  border-top: 1px dashed var(--el-border-color-lighter);
}

.network-setting-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-height: 28px;
}

.network-setting-label {
  flex-shrink: 0;
  font-size: 13px;
  color: var(--el-text-color-regular);
}

/* 说明文字与标签同行展示：占据剩余宽度并可完整换行，不再另起一行占高度 */
.network-setting-desc {
  display: block;
  flex: 1;
  min-width: 120px;
  font-size: 12px;
  line-height: 1.45;
  color: var(--el-text-color-secondary);
  white-space: normal;
  overflow: visible;
  text-overflow: clip;
}

.network-setting-controls {
  flex-shrink: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  max-width: 100%;
  margin-left: auto;
}

.network-setting-controls :deep(.el-button) {
  margin-left: 0 !important;
}

.network-setting-controls :deep(.setting-control) {
  max-width: 100%;
}

.network-setting-controls .setting-control-wrap {
  display: inline-flex;
  min-width: 0;
}

/* 窄屏 / 平板自动降为单列，避免两列卡片挤压控件 */
@media (max-width: 1100px) {
  .network-settings {
    grid-template-columns: 1fr;
  }
}

/* 系统设置标签统一单行展示，避免长标签（如“自动发现最长执行时长（小时）”）换行挤压行高 */
.setting-form :deep(.el-form-item__label) {
  white-space: nowrap;
}

.setting-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: nowrap;
}

/* 所有设置分组的说明文字均单行展示，避免换行挤占垂直空间；超出时省略并通过 title 查看全文 */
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

</style>
