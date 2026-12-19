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
import { useAutoRefresh } from '../../utils/useAutoRefresh'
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

// 待审批列表由后端按状态返回，关键词过滤在前端完成，切换标签后仍保留查询条件
const currentRows = computed(() => {
  const rows = pending.value[activeTab.value] || []
  const keyword = appliedKeyword.value.trim().toLowerCase()
  if (!keyword) return rows
  return rows.filter((row) =>
    [row.mac_address, row.ip_address, row.user_name, row.applicant_name, row.reason]
      .filter(Boolean)
      .some((value) => String(value).toLowerCase().includes(keyword))
  )
})

function search() {
  appliedKeyword.value = filters.keyword.trim()
}

function resetFilters() {
  filters.keyword = ''
  appliedKeyword.value = ''
}

async function loadAll(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const modules: NetworkModule[] = ['mac_whitelist', 'ip_binding', 'international']
    // allSettled: 某模块无审批权限(403)时不影响其它模块
    const results = await Promise.allSettled(
      modules.map((module) => getPendingNetworkRequests(module))
    )
    const next: Record<NetworkModule, NetworkRequest[]> = {
      mac_whitelist: [],
      ip_binding: [],
      international: []
    }
    results.forEach((result, index) => {
      if (result.status === 'fulfilled') {
        next[modules[index]] = result.value
      } else if (!showLoading) {
        // 自动刷新部分模块失败时保留上一次数据，避免列表被清空
        next[modules[index]] = pending.value[modules[index]] || []
      }
    })
    pending.value = next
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

onMounted(async () => {
  await appSettings.load()
  if (!tabs.value.some((tab) => tab.module === activeTab.value) && tabs.value.length) {
    activeTab.value = tabs.value[0].module
  }
  loadAll()
})

// 仅当前页面可见时每 5 秒静默刷新待审批列表；审批弹窗打开 / 提交期间暂停
useAutoRefresh(
  async () => {
    if (loading.value || approving.value) return
    await loadAll(false)
  },
  { enabled: () => !dialogVisible.value }
)
</script>

<template>
  <div class="page page-fill">
    <div class="page-header">
      <div class="header-filters">
        <el-input
          v-model="filters.keyword"
          placeholder="搜索 MAC / IP / 使用人 / 申请人"
          clearable
          :prefix-icon="Search"
          @keyup.enter="search"
          @clear="search"
        />
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadAll">刷新</el-button>
      </div>
    </div>

    <el-alert
      v-if="!tabs.length"
      title="当前账号没有业务工单的审批权限，请联系管理员在系统设置中配置审批人。"
      type="warning"
      :closable="false"
      show-icon
    />
    <el-tabs v-else v-model="activeTab" class="page-tabs">
      <el-tab-pane
        v-for="tab in tabs"
        :key="tab.module"
        :label="`${tab.label} (${pending[tab.module].length})`"
        :name="tab.module"
      >
        <el-card shadow="never">
          <div class="table-wrap">
            <el-table :data="currentRows" v-loading="loading" height="100%" border stripe>
              <el-table-column prop="id" label="ID" width="60" />
              <template v-if="tab.module === 'ip_binding'">
                <el-table-column prop="ip_address" label="IP地址" width="140" />
                <el-table-column prop="mac_address" label="MAC地址" width="160" />
                <el-table-column prop="user_name" label="使用人" width="100" />
                <el-table-column prop="campus" label="所属园区" width="110" />
                <el-table-column prop="scope_id" label="Scope ID" width="130">
                  <template #default="{ row }">{{ row.scope_id || '-' }}</template>
                </el-table-column>
                <el-table-column prop="dhcp_server_name" label="DHCP服务器" width="140" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.dhcp_server_name || '-' }}</template>
                </el-table-column>
              </template>
              <template v-else>
                <el-table-column prop="mac_address" label="MAC地址" width="170" />
                <el-table-column
                  v-if="tab.module === 'mac_whitelist'"
                  prop="user_name"
                  label="使用人"
                  width="100"
                />
                <el-table-column prop="biz_type" label="业务类型" width="100">
                  <template #default="{ row }">
                    <el-tag v-if="row.biz_type" size="small" type="info" class="tag-gap">
                      {{ row.biz_type }}
                    </el-tag>
                    <span v-else>-</span>
                  </template>
                </el-table-column>
                <el-table-column label="楼栋/位置" min-width="140">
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
                <el-table-column prop="wifi_name" label="WiFi名称" width="130" show-overflow-tooltip />
              </template>
              <el-table-column prop="reason" label="事由" min-width="120" show-overflow-tooltip />
              <el-table-column prop="applicant_name" label="申请人" width="100" />
              <el-table-column label="提交时间" width="160">
                <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
              </el-table-column>
              <el-table-column label="操作" width="150">
                <template #default="{ row }">
                  <el-button size="small" type="success" @click="openApprove(tab.module, row, true)">
                    通过
                  </el-button>
                  <el-button size="small" type="danger" plain @click="openApprove(tab.module, row, false)">
                    驳回
                  </el-button>
                </template>
              </el-table-column>
            </el-table>
          </div>
          <el-empty
            v-if="!loading && !currentRows.length"
            description="暂无待审批申请"
            :image-size="70"
          />
        </el-card>
      </el-tab-pane>
      </el-tabs>

    <el-dialog v-model="dialogVisible" title="审批意见" width="480px" destroy-on-close>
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
</style>
