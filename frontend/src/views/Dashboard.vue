<script setup lang="ts">
import { formatTime } from '../utils/format'
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { CircleCheck, FolderOpened, Monitor, Refresh, Tickets } from '@element-plus/icons-vue'
import { getDashboardSummary, getErrorMessage } from '../api'
import { useRealtime } from '../utils/realtime'
import { type BatchDeployTask, type DashboardSummary, type NetworkTaskItem } from '../types'
import {
  networkModuleRoute,
  networkRowStatusLabel,
  networkRowStatusType
} from '../utils/network'

const router = useRouter()

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const loading = ref(false)
const summary = ref<DashboardSummary | null>(null)
const lastUpdated = ref('')

const devices = computed(
  () => summary.value?.devices ?? { total: 0 }
)
const tasks = computed(
  () => summary.value?.tasks ?? { total: 0, running: 0, success: 0, failed: 0 }
)
const vendors = computed(() => summary.value?.vendors ?? [])
const recentTasks = computed(() => summary.value?.recent_tasks ?? [])
const recentBackups = computed(() => summary.value?.recent_backups ?? [])
const today = computed(() => summary.value?.today ?? { tasks: 0, backups: 0 })

// 业务工单概览：scope=all 表示管理员/审批人看到全量统计，mine 表示只看本人
const network = computed(() => summary.value?.network)
const networkTotals = computed(
  () =>
    network.value?.totals ?? {
      pending: 0,
      approved: 0,
      deploying: 0,
      deployed: 0,
      failed: 0,
      rejected: 0,
      total: 0
    }
)
const networkMyRequests = computed<NetworkTaskItem[]>(() => network.value?.my_requests ?? [])
const networkPendingTasks = computed<NetworkTaskItem[]>(() => network.value?.pending_tasks ?? [])

const successRate = computed(() => {
  // 后端按“已结束任务”计算成功率；旧数据没有该字段时回退为粗略估算
  if (typeof summary.value?.success_rate === 'number') {
    return Math.round(summary.value.success_rate)
  }
  const value = tasks.value
  const finished = value.success + value.failed
  return finished ? Math.round((value.success / finished) * 100) : 0
})

const maxVendorCount = computed(() => {
  const counts = vendors.value.map((item) => item.count)
  return Math.max(1, ...counts)
})

const taskStatusMap: Record<string, { label: string; type: TagType }> = {
  pending: { label: '等待中', type: 'info' },
  queued: { label: '排队中', type: 'info' },
  running: { label: '执行中', type: 'warning' },
  success: { label: '成功', type: 'success' },
  succeeded: { label: '成功', type: 'success' },
  failed: { label: '失败', type: 'danger' },
  partial: { label: '部分成功', type: 'warning' },
  cancelled: { label: '已取消', type: 'info' }
}

function taskStatus(status: string) {
  return taskStatusMap[status] || { label: status || '未知', type: 'info' as TagType }
}

function taskPercent(task: BatchDeployTask) {
  if (!task.total) return 0
  return Math.min(100, Math.round(((task.succeeded || 0) + (task.failed || 0)) / task.total * 100))
}

function goNetworkTask(task: NetworkTaskItem) {
  if (task.action === 'approve') {
    router.push('/network/approval')
    return
  }
  router.push(networkModuleRoute(task.module))
}

function sourceLabel(source?: string) {
  const map: Record<string, string> = {
    manual: '手动备份',
    pre_deploy: '下发前备份',
    scheduled: '定时备份'
  }
  return source ? map[source] || source : '-'
}

async function load(showLoading = true) {
  // SSE 推送触发的静默刷新不显示整页遮罩，避免运行中任务频繁刷新造成闪烁
  if (showLoading) loading.value = true
  try {
    summary.value = await getDashboardSummary()
    lastUpdated.value = new Date().toLocaleTimeString()
  } catch (error) {
    if (showLoading) ElMessage.error(getErrorMessage(error))
  } finally {
    if (showLoading) loading.value = false
  }
}

// 设备 / 任务 / 备份 / 工单数据变化时由 SSE 推送触发静默刷新
useRealtime(['dashboard', 'network'], () => load(false), { debounceMs: 500 })

onMounted(() => {
  load()
})
</script>

<template>
  <!-- 根节点：看板页采用单卡一体化工作台布局 -->
  <div class="page workbench-page" v-loading="loading">
    <div class="wb-panel">
      <!-- 工具栏：左侧更新时间、右侧刷新按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <span v-if="lastUpdated" class="muted">更新于 {{ lastUpdated }}</span>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="load()">刷新</el-button>
        </div>
      </div>

      <!-- 内容区：沿用原有统计卡片、业务面板与表格数据，在面板内统一滚动 -->
      <div class="wb-body">
        <el-row :gutter="16">
          <el-col :xs="24" :sm="12" :lg="6">
            <el-card shadow="never" class="stat-card">
              <div class="stat-head">
                <span class="stat-label">设备总数</span>
                <el-icon class="stat-icon blue"><Monitor /></el-icon>
              </div>
              <div class="stat-value">{{ devices.total }}</div>
            </el-card>
          </el-col>
          <el-col :xs="24" :sm="12" :lg="6">
            <el-card shadow="never" class="stat-card">
              <div class="stat-head">
                <span class="stat-label">今日下发</span>
                <el-icon class="stat-icon purple"><Tickets /></el-icon>
              </div>
              <div class="stat-value">{{ today.tasks }}</div>
              <div class="stat-extra">
                <span>累计 {{ tasks.total }}</span>
                <span>运行中 {{ tasks.running }}</span>
              </div>
            </el-card>
          </el-col>
          <el-col :xs="24" :sm="12" :lg="6">
            <el-card shadow="never" class="stat-card">
              <div class="stat-head">
                <span class="stat-label">下发成功率</span>
                <el-icon class="stat-icon green"><CircleCheck /></el-icon>
              </div>
              <div class="stat-value">{{ successRate }}<small>%</small></div>
              <div class="stat-extra">
                <span>成功 {{ tasks.success }}</span>
                <span>失败 {{ tasks.failed }}</span>
              </div>
            </el-card>
          </el-col>
          <el-col :xs="24" :sm="12" :lg="6">
            <el-card shadow="never" class="stat-card">
              <div class="stat-head">
                <span class="stat-label">今日备份</span>
                <el-icon class="stat-icon orange"><FolderOpened /></el-icon>
              </div>
              <div class="stat-value">{{ today.backups }}</div>
              <div class="stat-extra">
                <span>配置变更自动留档</span>
              </div>
            </el-card>
          </el-col>
        </el-row>

        <el-row v-if="network" :gutter="16" class="mt-16">
          <el-col :xs="12" :sm="6">
            <el-card shadow="never" class="stat-card network-card">
              <div class="stat-head">
                <span class="stat-label">工单待审批</span>
              </div>
              <div class="stat-value warning">{{ networkTotals.pending }}</div>
              <div class="stat-extra">
                <span>工单总数 {{ networkTotals.total }}</span>
              </div>
            </el-card>
          </el-col>
          <el-col :xs="12" :sm="6">
            <el-card shadow="never" class="stat-card network-card">
              <div class="stat-head">
                <span class="stat-label">工单待下发</span>
              </div>
              <div class="stat-value primary">{{ networkTotals.approved }}</div>
              <div class="stat-extra">
                <span>审批通过后等待管理员下发 · 下发中 {{ networkTotals.deploying }} 条</span>
              </div>
            </el-card>
          </el-col>
          <el-col :xs="12" :sm="6">
            <el-card shadow="never" class="stat-card network-card">
              <div class="stat-head">
                <span class="stat-label">工单已生效</span>
              </div>
              <div class="stat-value success">{{ networkTotals.deployed }}</div>
              <div class="stat-extra">
                <span>下发成功并生效</span>
              </div>
            </el-card>
          </el-col>
          <el-col :xs="12" :sm="6">
            <el-card shadow="never" class="stat-card network-card">
              <div class="stat-head">
                <span class="stat-label">工单下发失败</span>
              </div>
              <div class="stat-value danger">{{ networkTotals.failed }}</div>
              <div class="stat-extra">
                <span>可在对应页面重试</span>
              </div>
            </el-card>
          </el-col>
        </el-row>

        <!-- 工单卡片响应式：1440 等中等屏幕上下整行展示避免表格裁切，≥1920 宽屏并排 -->
        <el-row v-if="network" :gutter="16" class="mt-16">
          <el-col :xs="24" :lg="24" :xl="12">
            <el-card shadow="never" class="panel-card">
              <template #header>
                <div class="card-header">
                  <span>业务工单待办</span>
                  <span class="muted">{{ network.scope === 'all' ? '全部工单' : '本人工单' }}</span>
                </div>
              </template>
              <el-table :data="networkPendingTasks" size="small">
                <!-- 任务类型列预留足够宽度，避免“MAC白名单下发”等标签折行 -->
                <el-table-column prop="type_label" label="任务类型" width="126" />
                <el-table-column prop="title" label="内容" min-width="140" show-overflow-tooltip />
                <el-table-column prop="biz_type" label="业务类型" width="80">
                  <template #default="{ row }">
                    <el-tag v-if="row.biz_type" size="small" type="info">{{ row.biz_type }}</el-tag>
                    <span v-else>-</span>
                  </template>
                </el-table-column>
                <el-table-column label="时间" width="150">
                  <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
                </el-table-column>
                <!-- 操作列固定在右侧，窄屏横向滚动时仍可直接操作 -->
                <el-table-column label="操作" width="80" fixed="right">
                  <template #default="{ row }">
                    <el-button type="primary" link size="small" @click="goNetworkTask(row)">
                      {{ row.action === 'approve' ? '去审批' : '去下发' }}
                    </el-button>
                  </template>
                </el-table-column>
                <template #empty>
                  <el-empty description="暂无待办事项" :image-size="72" />
                </template>
              </el-table>
            </el-card>
          </el-col>

          <el-col :xs="24" :lg="24" :xl="12" class="workorder-gap">
            <el-card shadow="never" class="panel-card">
              <template #header>
                <div class="card-header">
                  <span>我的工单申请</span>
                </div>
              </template>
              <el-table :data="networkMyRequests" size="small">
                <!-- 类型列预留足够宽度，避免“MAC白名单”等标签折行 -->
                <el-table-column prop="type_label" label="类型" width="112" />
                <el-table-column prop="title" label="内容" min-width="130" show-overflow-tooltip />
                <el-table-column prop="location" label="位置 / 园区" width="105" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.location || '-' }}</template>
                </el-table-column>
                <el-table-column label="状态" width="85">
                  <template #default="{ row }">
                    <el-tag :type="networkRowStatusType(row)" size="small">
                      {{ networkRowStatusLabel(row) }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="提交时间" width="150">
                  <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
                </el-table-column>
                <!-- 操作列固定在右侧，窄屏横向滚动时仍可直接操作 -->
                <el-table-column label="操作" width="75" fixed="right">
                  <template #default="{ row }">
                    <el-button type="primary" link size="small" @click="goNetworkTask(row)">查看</el-button>
                  </template>
                </el-table-column>
                <template #empty>
                  <el-empty description="暂无申请记录" :image-size="72" />
                </template>
              </el-table>
            </el-card>
          </el-col>
        </el-row>

        <el-row :gutter="16" class="mt-16">
          <el-col :xs="24" :lg="10">
            <el-card shadow="never" class="panel-card">
              <template #header>
                <div class="card-header">
                  <span>厂商分布</span>
                  <span class="muted">共 {{ vendors.length }} 家</span>
                </div>
              </template>
              <el-empty v-if="!vendors.length" description="暂无设备数据" :image-size="70" />
              <div v-else class="vendor-list">
                <div v-for="item in vendors" :key="item.vendor" class="vendor-item">
                  <div class="vendor-meta">
                    <span>{{ item.vendor }}</span>
                    <span class="muted">{{ item.count }} 台</span>
                  </div>
                  <el-progress
                    :percentage="Math.round(item.count / maxVendorCount * 100)"
                    :show-text="false"
                    :stroke-width="10"
                  />
                </div>
              </div>
            </el-card>
          </el-col>

          <el-col :xs="24" :lg="14" class="col-gap">
            <el-card shadow="never" class="panel-card">
              <template #header>
                <div class="card-header">
                  <span>最近备份</span>
                </div>
              </template>
              <el-table :data="recentBackups" size="small">
                <el-table-column prop="device_name" label="设备" min-width="130">
                  <template #default="{ row }">{{ row.device_name || row.device_id }}</template>
                </el-table-column>
                <el-table-column prop="source" label="来源" width="100">
                  <template #default="{ row }">{{ sourceLabel(row.source) }}</template>
                </el-table-column>
                <el-table-column label="变更" width="90">
                  <template #default="{ row }">
                    <el-tag v-if="row.is_changed" type="warning" size="small">有变更</el-tag>
                    <el-tag v-else type="info" size="small" effect="plain">无变更</el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="备份时间" min-width="160">
                  <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
                </el-table-column>
                <el-table-column label="创建人" width="100">
                  <template #default="{ row }">{{ row.created_by || '-' }}</template>
                </el-table-column>
                <template #empty>
                  <el-empty description="暂无备份记录" :image-size="72" />
                </template>
              </el-table>
            </el-card>
          </el-col>
        </el-row>

        <el-card shadow="never" class="mt-16 panel-card">
          <template #header>
            <div class="card-header">
              <span>最近下发</span>
              <router-link to="/config/batch-deploy" class="more-link">查看全部</router-link>
            </div>
          </template>
          <el-table :data="recentTasks" size="small">
            <el-table-column prop="name" label="下发名称" min-width="180" show-overflow-tooltip />
            <el-table-column label="状态" width="100">
              <template #default="{ row }">
                <el-tag :type="taskStatus(row.status).type" size="small">
                  {{ taskStatus(row.status).label }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="进度" width="200">
              <template #default="{ row }">
                <el-progress :percentage="taskPercent(row)" :stroke-width="8">
                  <template #default>{{ taskPercent(row) }}%</template>
                </el-progress>
              </template>
            </el-table-column>
            <el-table-column label="目标数" width="80">
              <template #default="{ row }">{{ row.total }}</template>
            </el-table-column>
            <el-table-column label="创建时间" min-width="160">
              <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="创建人" width="100">
              <template #default="{ row }">{{ row.created_by || '-' }}</template>
            </el-table-column>
            <template #empty>
              <el-empty description="暂无下发记录" :image-size="72" />
            </template>
          </el-table>
        </el-card>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 统计卡片沿用全局设计变量，统一圆角、边框与阴影 */
.stat-card {
  margin-bottom: 10px;
  border-color: var(--na-border);
  border-radius: var(--na-radius-card);
  box-shadow: var(--na-shadow-card);
}

.stat-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.stat-label {
  font-size: 14px;
  color: var(--el-text-color-regular);
}

.stat-icon {
  font-size: 22px;
  padding: 8px;
  border-radius: 8px;
  box-sizing: content-box;
}

.stat-icon.blue {
  color: #2563eb;
  background: #e8f1ff;
}

.stat-icon.purple {
  color: #7c3aed;
  background: #f1ebff;
}

.stat-icon.green {
  color: #16a34a;
  background: #e8f7ee;
}

.stat-icon.orange {
  color: #ea580c;
  background: #fff1e6;
}

.stat-card.network-card .stat-value {
  font-size: 28px;
}

.stat-card.network-card .stat-value.warning {
  color: var(--el-color-warning);
}

.stat-card.network-card .stat-value.primary {
  color: var(--el-color-primary);
}

.stat-card.network-card .stat-value.success {
  color: var(--el-color-success);
}

.stat-card.network-card .stat-value.danger {
  color: var(--el-color-danger);
}

.stat-value {
  margin-top: 8px;
  font-size: 32px;
  font-weight: 700;
  color: var(--el-text-color-primary);
  line-height: 1.1;
}

.stat-value small {
  font-size: 16px;
  margin-left: 2px;
}

.stat-extra {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.panel-card {
  height: 100%;
}

.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-weight: 600;
}

.more-link {
  font-size: 12px;
  color: var(--el-color-primary);
  text-decoration: none;
  font-weight: 400;
}

.vendor-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 4px 0;
}

.vendor-meta {
  display: flex;
  justify-content: space-between;
  font-size: 13px;
  margin-bottom: 6px;
}

@media (max-width: 1199px) {
  .col-gap {
    margin-top: 10px;
  }
}

/* 工单两张卡片在 1200~1919px 竖排时保留卡片间距，避免上下贴在一起 */
@media (max-width: 1919px) {
  .workorder-gap {
    margin-top: 12px;
  }
}
</style>
