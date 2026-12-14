<script setup lang="ts">
import International from './International.vue'
import IpBinding from './IpBinding.vue'
import MacWhitelist from './MacWhitelist.vue'
import { useTabQuery } from '../../utils/tabQuery'

type ApplyTab = 'mac_whitelist' | 'ip_binding' | 'international'

const TAB_NAMES: ApplyTab[] = ['mac_whitelist', 'ip_binding', 'international']

// 标签页与 URL 查询参数 tab 双向同步，刷新页面或从仪表盘跳转时保持当前申请类型
const activeTab = useTabQuery<ApplyTab>(TAB_NAMES, 'mac_whitelist')
</script>

<template>
  <div class="page">
    <!-- 当前标签页的页头（筛选 + 操作区）通过 Teleport 渲染到标签页上方；
         子页面的 Teleport 带 defer，等本节点随首次渲染插入文档后再挂载，保证刷新后页头仍然在标签页上方 -->
    <div id="apply-page-header"></div>
    <el-tabs v-model="activeTab" class="page-tabs">
      <el-tab-pane label="MAC白名单" name="mac_whitelist" lazy>
        <MacWhitelist :embedded="activeTab === 'mac_whitelist'" />
      </el-tab-pane>
      <el-tab-pane label="IP-MAC绑定" name="ip_binding" lazy>
        <IpBinding :embedded="activeTab === 'ip_binding'" />
      </el-tab-pane>
      <el-tab-pane label="国际网权限" name="international" lazy>
        <International :embedded="activeTab === 'international'" />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
