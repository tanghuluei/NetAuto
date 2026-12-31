<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Refresh, Search } from '@element-plus/icons-vue'
import {
  approveNetworkRequest,
  getErrorMessage,
  getPendingNetworkRequests
} from '../../api'
import { useAppSettingsStore } from '../../stores/appSettings'
import { useTabQuery } from '../../utils/tabQuery'
import { useRealtime } from '../../utils/realtime'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../../utils/pageSize'
import { formatTime, type NetworkModule, type NetworkRequest } from '../../types'

const appSettings = useAppSettingsStore()

const activeTab = useTabQuery<NetworkModule>(
  ['mac_whitelist', 'ip_binding', 'international'],
  'mac_whitelist'
)
const loading = ref(false)
const pending = ref<Record<NetworkModule, NetworkRequest[]>>({
  mac_whitelist: [],
  ip_binding: [],
  international: []
})
// 各模块单独维护总数与当前页，切换页签不会丢失分页位置
const totals = reactive<Record<NetworkModule, number>>({
  mac_whitelist: 0,
  ip_binding: 0,
  international: 0
})
const pages = reactive<Record<NetworkModule, number>>({
  mac_whitelist: 1,
  ip_binding: 1,
  international: 1
})
const pageSize = ref(readPageSize('network-approval', 30, PAGE_SIZE_OPTIONS))

const dialogVisible = ref(false)
const comment = ref('')
const approveTitle = ref('')
const approving = ref(false)
let currentAction: (() => Promise<void>) | null = null

const tabs = computed(() => {
  const all: Array<{ module: NetworkModule; label: string }> = [
    { module: 'mac_whitelist', label: 'MAC白名单审批' },
    { module: 'ip_binding', label: 'IP-MAC绑定审批' },
    { module: 'international', label: '国际网权限审批' }
  ]
  return all.filter((tab) => appSettings.canApprove(tab.module))
})

const filters = reactive({ keyword: '' })
const appliedKeyword = ref('')

// 待审批列表由后端分页并按关键词过滤，切换标签/翻页保持查询条件
const currentRows = computed(() => pending.value[activeTab.value] || [])

async function loadModule(module: NetworkModule): Promise<void> {
  const keyword = appliedKeyword.value.trim()
  const result = await getPendingNetworkRequests(module, {
    keyword: keyword || undefined,
    page: pages[module],
    page_size: pageSize.value
  })
  pending.value[module] = result.items
  totals[module] = result.total
  const maxPage = Math.max(1, Math.ceil(result.total / pageSize.value))
  if (pages[module] > maxPage) {
    pages[module] = maxPage
    // 审批后当前页可能已无数据，回退到最后一页并重新拉取
    if (result.total > 0) await loadModule(module)
  }
}

function resetAllPages() {
  pages.mac_whitelist = 1
  pages.ip_binding = 1
  pages.international = 1
}

function search() {
  appliedKeyword.value = filters.keyword.trim()
  resetAllPages()
  loadAll()
}

function resetFilters() {
  filters.keyword = ''
  appliedKeyword.value = ''
  resetAllPages()
  loadAll()
}

function handlePageChange(module: NetworkModule, value: number) {
  pages[module] = value
  loading.value = true
  loadModule(module)
    .catch((error) => ElMessage.error(getErrorMessage(error)))
    .finally(() => {
      loading.value = false
    })
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('network-approval', value)
  resetAllPages()
  loadAll()
}

async function loadAll(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const modules = tabs.value.map((tab) => tab.module)
    // allSettled: 某模块无审批权限(403)时不影响其它模块
    const results = await Promise.allSettled(modules.map((module) => loadModule(module)))
    if (showLoading && results.some((result) => result.status === 'rejected')) {
      ElMessage.warning('部分模块无审批权限或加载失败')
    }
    if (!tabs.value.some((tab) => tab.module === activeTab.value) && tabs.value.length) {
      activeTab.value = tabs.value[0].module
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

function moduleTitle(module: NetworkModule, row: NetworkRequest): string {
  if (module === 'mac_whitelist') {
    return `MAC白名单申请 #${row.id}: ${row.mac_address} (${row.user_name})`
  }
  if (module === 'ip_binding') {
    return `IP绑定申请 #${row.id}: ${row.ip_address} (${row.mac_address})`
  }
  return `国际网权限申请 #${row.id}: ${row.mac_address}`
}

function openApprove(module: NetworkModule, row: NetworkRequest, approved: boolean) {
  approveTitle.value = `${moduleTitle(module, row)} - ${approved ? '审批通过' : '驳回'}`
  comment.value = ''
  currentAction = async () => {
    const result = await approveNetworkRequest(module, row.id, {
      approved,
      comment: comment.value
    })
    if (approved && result?.auto_deployed) {
      ElMessage.success(result.message || '审批通过并已自动下发')
    } else if (approved && result?.auto_deployed === false) {
      ElMessage.warning(result.message || '审批通过, 但自动下发失败')
    } else {
      ElMessage.success(approved ? '审批通过' : '已驳回')
    }
    dialogVisible.value = false
    await loadAll()
  }
  dialogVisible.value = true
}

async function confirmApprove() {
  if (!currentAction) return
  approving.value = true
  try {
    await currentAction()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    approving.value = false
  }
}

// 网络工单提交 / 审批 / 下发状态变化时由 SSE 推送静默刷新待审批列表
useRealtime('network', () => loadAll(false), { debounceMs: 600 })

onMounted(async () => {
  await appSettings.load()
  if (!tabs.value.some((tab) => tab.module === activeTab.value) && tabs.value.length) {
    activeTab.value = tabs.value[0].module
  }
  loadAll()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 顶部工具栏：左侧筛选条件、右侧刷新按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-input
            v-model="filters.keyword"
            class="wb-filter-search"
            placeholder="搜索 MAC / IP / 使用人 / 申请人"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadAll">刷新</el-button>
        </div>
      </div>

      <!-- 无审批权限提示放在面板内，保持可见 -->
      <el-alert
        v-if="!tabs.length"
        class="approval-alert"
        title="当前账号没有业务工单的审批权限，请联系管理员在系统设置中配置审批人。"
        type="warning"
        :closable="false"
        show-icon
      />
      <el-tabs v-else v-model="activeTab" class="page-tabs">
      <el-tab-pane
        v-for="tab in tabs"
        :key="tab.module"
        :label="`${tab.label} (${totals[tab.module]})`"
        :name="tab.module"
      >
        <!-- 每个页签：表格区 → 底部统计 -->
        <div class="wb-table-wrap">
            <!-- 审批表列宽压缩到 1440 视口全可见；操作列固定右侧且不遮挡提交时间 -->
            <el-table :data="currentRows" v-loading="loading" height="100%">
              <el-table-column prop="id" label="ID" width="50" />
              <template v-if="tab.module === 'ip_binding'">
                <el-table-column prop="ip_address" label="IP地址" width="110" show-overflow-tooltip />
                <el-table-column prop="mac_address" label="MAC地址" width="138" show-overflow-tooltip />
                <el-table-column prop="user_name" label="使用人" width="80" show-overflow-tooltip />
                <el-table-column prop="campus" label="所属园区" width="88" show-overflow-tooltip />
                <el-table-column prop="scope_id" label="Scope ID" width="86">
                  <template #default="{ row }">{{ row.scope_id || '-' }}</template>
                </el-table-column>
                <el-table-column prop="dhcp_server_name" label="DHCP服务器" width="105" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.dhcp_server_name || '-' }}</template>
                </el-table-column>
              </template>
              <template v-else>
                <el-table-column prop="mac_address" label="MAC地址" width="138" show-overflow-tooltip />
                <el-table-column
                  v-if="tab.module === 'mac_whitelist'"
                  prop="user_name"
                  label="使用人"
                  width="80"
                  show-overflow-tooltip
                />
                <el-table-column prop="biz_type" label="业务类型" width="86">
                  <template #default="{ row }">
                    <el-tag v-if="row.biz_type" size="small" type="info" class="tag-gap">
                      {{ row.biz_type }}
                    </el-tag>
                    <span v-else>-</span>
                  </template>
                </el-table-column>
                <el-table-column label="楼栋/位置" min-width="110">
                  <template #default="{ row }">
                    <el-tag
                      v-for="loc in row.locations || []"
                      :key="loc"
                      size="small"
                      type="info"
                      class="tag-gap"
                    >
                      {{ loc }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="wifi_name" label="WiFi名称" width="100" show-overflow-tooltip />
              </template>
              <el-table-column prop="reason" label="事由" min-width="105" show-overflow-tooltip />
              <el-table-column prop="applicant_name" label="申请人" width="84" show-overflow-tooltip />
              <el-table-column label="提交时间" width="148" show-overflow-tooltip>
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <!-- 操作列固定在右侧，宽表横向滚动时仍可直接操作 -->
              <!-- 操作列需容纳两个 small 按钮并留出安全余量，避免 1440 视口下按钮换行或溢出 -->
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加撑宽操作列 -->
                  <div class="row-actions">
                    <el-button size="small" type="success" @click="openApprove(tab.module, row, true)">
                      通过
                    </el-button>
                    <el-button size="small" type="danger" plain @click="openApprove(tab.module, row, false)">
                      驳回
                    </el-button>
                  </div>
                </template>
              </el-table-column>
              <!-- 空状态统一使用 el-empty -->
              <template #empty>
                <el-empty description="暂无待审批申请" :image-size="72" />
              </template>
            </el-table>
        </div>
        <!-- 底部：统计当前页签待审批数量并提供后端分页 -->
        <div class="wb-footer">
          <span class="wb-footer-info">共 {{ totals[tab.module] }} 条待审批申请</span>
          <el-pagination
            :current-page="pages[tab.module]"
            :page-size="pageSize"
            :page-sizes="PAGE_SIZE_OPTIONS"
            :total="totals[tab.module]"
            layout="total, sizes, prev, pager, next, jumper"
            @current-change="(value: number) => handlePageChange(tab.module, value)"
            @size-change="handleSizeChange"
          />
        </div>
      </el-tab-pane>
      </el-tabs>
    </div>

    <el-dialog
      v-model="dialogVisible"
      title="审批意见"
      width="480px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-alert :title="approveTitle" type="info" :closable="false" style="margin-bottom: 12px" />
      <el-input
        v-model="comment"
        type="textarea"
        :rows="3"
        placeholder="填写审批意见（选填，驳回建议说明原因）"
      />
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="success" :loading="approving" @click="confirmApprove">确认</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.tag-gap {
  margin-right: 4px;
  margin-bottom: 2px;
}

/* 表格外层横向滚动：窄屏保持列宽不被压缩，单元格左右间距收紧到 12px 避免文字挤压 */
.wb-table-wrap {
  overflow: auto;
}

.wb-table-wrap :deep(.el-table .cell) {
  padding: 0 12px;
}

/* 行操作按钮紧凑排列，保留原有按钮内边距与尺寸 */
.row-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.row-actions .el-button {
  margin-left: 0 !important;
}

/* 无权限提示保留面板左右留白并避免被压缩；宽度 auto + stretch 防止 100% 宽度叠加左右外边距后溢出 3px */
.approval-alert {
  flex-shrink: 0;
  width: auto;
  max-width: 100%;
  min-width: 0;
  margin: 12px 20px;
  box-sizing: border-box;
}

.approval-alert :deep(.el-alert__content) {
  min-width: 0;
}
</style>
