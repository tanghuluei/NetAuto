<script setup lang="ts">
import { onMounted, ref } from 'vue'
import International from './International.vue'
import IpBinding from './IpBinding.vue'
import MacWhitelist from './MacWhitelist.vue'
import { getNetworkStats } from '../../api'
import { useTabQuery } from '../../utils/tabQuery'
import { useRealtime } from '../../utils/realtime'

type ApplyTab = 'mac_whitelist' | 'ip_binding' | 'international'

const TAB_NAMES: ApplyTab[] = ['mac_whitelist', 'ip_binding', 'international']

// 标签页与 URL 查询参数 tab 双向同步，刷新页面或从仪表盘跳转时保持当前申请类型
const activeTab = useTabQuery<ApplyTab>(TAB_NAMES, 'mac_whitelist')

const counts = ref<Record<ApplyTab, number>>({
  mac_whitelist: 0,
  ip_binding: 0,
  international: 0
})

// 标签页数字展示各工单类型的全部记录数（按当前账号可见范围统计）
async function loadCounts() {
  try {
    const stats = await getNetworkStats()
    counts.value = {
      mac_whitelist: stats.modules.mac_whitelist?.total ?? 0,
      ip_binding: stats.modules.ip_binding?.total ?? 0,
      international: stats.modules.international?.total ?? 0
    }
  } catch {
    // 统计失败时保留上一次的数字，不影响列表使用
  }
}

// 网络工单数量变化时由 SSE 推送刷新标签页计数
useRealtime('network', loadCounts, { debounceMs: 600 })

onMounted(loadCounts)
</script>

<template>
  <div class="page page-fill workbench-page">
    <div class="wb-panel">
      <!-- 当前标签页的页头（筛选 + 操作区）通过 Teleport 渲染到标签页上方；
           子页面的 Teleport 带 defer，等本节点随首次渲染插入文档后再挂载，保证刷新后页头仍然在标签页上方 -->
      <div id="apply-page-header"></div>
      <el-tabs v-model="activeTab" class="page-tabs">
        <el-tab-pane :label="`MAC白名单 (${counts.mac_whitelist})`" name="mac_whitelist" lazy>
          <MacWhitelist :embedded="activeTab === 'mac_whitelist'" @changed="loadCounts" />
        </el-tab-pane>
        <el-tab-pane :label="`IP-MAC绑定 (${counts.ip_binding})`" name="ip_binding" lazy>
          <IpBinding :embedded="activeTab === 'ip_binding'" @changed="loadCounts" />
        </el-tab-pane>
        <el-tab-pane :label="`国际网权限 (${counts.international})`" name="international" lazy>
          <International :embedded="activeTab === 'international'" @changed="loadCounts" />
        </el-tab-pane>
      </el-tabs>
    </div>
  </div>
</template>

<style scoped>
/* 嵌入标签页的子页面自带 .wb-panel，在工单申请页统一面板内去掉重复外框，避免单卡内嵌套卡片 */
:deep(.el-tab-pane .workbench-page > .wb-panel) {
  border: 0;
  border-radius: 0;
  box-shadow: none;
  background: transparent;
}
</style>
