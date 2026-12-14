<script setup lang="ts">
import { ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import International from './International.vue'
import IpBinding from './IpBinding.vue'
import MacWhitelist from './MacWhitelist.vue'

type ApplyTab = 'mac_whitelist' | 'ip_binding' | 'international'

const TAB_NAMES: ApplyTab[] = ['mac_whitelist', 'ip_binding', 'international']

const route = useRoute()
const router = useRouter()
const activeTab = ref<ApplyTab>(resolveTab(route.query.tab))

function resolveTab(value: unknown): ApplyTab {
  const name = typeof value === 'string' ? value : ''
  return (TAB_NAMES as string[]).includes(name) ? (name as ApplyTab) : 'mac_whitelist'
}

// 标签页与 URL 查询参数双向同步，刷新页面或从仪表盘跳转时保持当前申请类型
watch(activeTab, (tab) => {
  if (resolveTab(route.query.tab) === tab) return
  router.replace({ path: route.path, query: { ...route.query, tab } })
})

watch(
  () => route.query.tab,
  (value) => {
    const tab = resolveTab(value)
    if (tab !== activeTab.value) activeTab.value = tab
  }
)
</script>

<template>
  <div class="page">
    <el-tabs v-model="activeTab">
      <el-tab-pane label="MAC白名单" name="mac_whitelist" lazy>
        <MacWhitelist />
      </el-tab-pane>
      <el-tab-pane label="IP-MAC绑定" name="ip_binding" lazy>
        <IpBinding />
      </el-tab-pane>
      <el-tab-pane label="国际网权限" name="international" lazy>
        <International />
      </el-tab-pane>
    </el-tabs>
  </div>
</template>
