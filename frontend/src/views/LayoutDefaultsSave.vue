<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { getErrorMessage, saveLayoutDefaults } from '../api'
import type { UiLayoutDefaults } from '../types'
import { applyLayoutDefaults, collectCurrentLayout, invalidateLayoutDefaultsCache } from '../utils/uiLayoutDefaults'

// 隐藏的管理员地址：不在菜单显示，访问后自动把当前浏览器里的全部列宽和分页大小保存为全局默认值
const loading = ref(true)
const status = ref<'loading' | 'success' | 'error'>('loading')
const message = ref('正在读取当前浏览器布局并保存为全局默认值...')
const saved = ref<UiLayoutDefaults | null>(null)
const pageSizeCount = ref(0)
const tableCount = ref(0)

async function saveCurrentLayout(): Promise<void> {
  loading.value = true
  status.value = 'loading'
  try {
    const payload = collectCurrentLayout()
    if (
      Object.keys(payload.page_sizes).length === 0 &&
      Object.keys(payload.table_widths).length === 0
    ) {
      throw new Error(
        '当前浏览器没有可保存的布局记录，请先在页面调整表格列宽或分页大小后再访问本地址'
      )
    }
    const result = await saveLayoutDefaults(payload)
    // 保存成功后同步本浏览器的版本号与布局，并清空路由层的布局接口缓存
    applyLayoutDefaults(result)
    invalidateLayoutDefaultsCache()
    saved.value = result
    pageSizeCount.value = Object.keys(result.page_sizes || {}).length
    tableCount.value = Object.keys(result.table_widths || {}).length
    status.value = 'success'
    message.value = '已保存为全局默认值，其他用户刷新页面或切换页面后会自动覆盖本地记录。'
    ElMessage.success('全局默认布局已保存')
  } catch (error) {
    status.value = 'error'
    message.value = getErrorMessage(error)
    ElMessage.error(message.value)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void saveCurrentLayout()
})
</script>

<template>
  <div v-loading="loading" class="layout-defaults-page">
    <el-result
      v-if="status === 'success'"
      icon="success"
      title="默认布局已保存"
      :sub-title="message"
    >
      <template #extra>
        <el-descriptions :column="1" border size="small" class="saved-detail">
          <el-descriptions-item label="分页配置数">{{ pageSizeCount }}</el-descriptions-item>
          <el-descriptions-item label="表格列宽配置数">{{ tableCount }}</el-descriptions-item>
          <el-descriptions-item label="版本号">{{ saved?.version }}</el-descriptions-item>
          <el-descriptions-item label="操作人">{{ saved?.updated_by || '-' }}</el-descriptions-item>
        </el-descriptions>
      </template>
    </el-result>
    <el-result
      v-else-if="status === 'error'"
      icon="error"
      title="保存失败"
      :sub-title="message"
    />
    <div v-else class="loading-text">正在保存当前布局为全局默认值...</div>
  </div>
</template>

<style scoped>
.layout-defaults-page {
  min-height: 360px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--el-bg-color);
  border-radius: 8px;
}

.saved-detail {
  width: 360px;
  max-width: 100%;
}

.loading-text {
  color: var(--el-text-color-regular);
  font-size: 14px;
}
</style>
