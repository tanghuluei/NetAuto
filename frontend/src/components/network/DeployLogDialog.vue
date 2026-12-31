<script setup lang="ts">
import { computed, ref } from 'vue'
import type { NetworkDeployResult } from '../../types'

const visible = defineModel<boolean>({ default: false })
const log = ref<NetworkDeployResult[] | null>(null)

const allSuccess = computed(
  () =>
    Array.isArray(log.value) &&
    log.value.length > 0 &&
    log.value.every((item) => item.status === 'success')
)

function open(deployLog?: NetworkDeployResult[] | null) {
  log.value = Array.isArray(deployLog) && deployLog.length ? deployLog : null
  visible.value = true
}

defineExpose({ open })
</script>

<template>
  <el-dialog
    v-model="visible"
    title="下发执行详情"
    width="760px"
    top="6vh"
    destroy-on-close
    :close-on-click-modal="false"
  >
    <template v-if="log">
      <el-alert
        :type="allSuccess ? 'success' : 'error'"
        :closable="false"
        show-icon
        class="deploy-alert"
        :title="allSuccess ? '全部设备下发成功' : '部分或全部设备下发失败，详见下方逐台结果'"
      />
      <div
        v-for="(item, index) in log"
        :key="`${item.device_id ?? 'device'}-${item.template_name ?? ''}-${index}`"
        class="deploy-item"
      >
        <div class="deploy-head">
          <el-tag :type="item.status === 'success' ? 'success' : 'danger'" size="small">
            {{ item.status === 'success' ? '成功' : '失败' }}
          </el-tag>
          <span class="deploy-device">{{ item.device_name || '目标设备' }}</span>
          <span v-if="item.template_name" class="deploy-meta">
            模板：{{ item.template_name }}
          </span>
        </div>
        <div v-if="item.command" class="deploy-block">
          <div class="deploy-caption">下发命令</div>
          <pre class="cmd-pre">{{ item.command }}</pre>
        </div>
        <div class="deploy-block">
          <div class="deploy-caption">执行结果{{ item.message ? '' : '（无回显）' }}</div>
          <pre class="cmd-pre">{{ item.message || '-' }}</pre>
        </div>
      </div>
    </template>
    <el-empty v-else description="暂无下发记录(该工单尚未执行过下发)" :image-size="60" />
    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.deploy-item {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  padding: 10px 12px;
  margin-bottom: 10px;
}

.deploy-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.deploy-block + .deploy-block {
  margin-top: 6px;
}

.deploy-alert {
  margin-bottom: 12px;
}

.deploy-device {
  font-weight: 500;
  color: var(--el-text-color-primary);
}

.deploy-meta {
  margin-left: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.deploy-caption {
  margin-bottom: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.cmd-pre {
  background: var(--el-fill-color-light);
  border-radius: 4px;
  padding: 8px 10px;
  font-size: 12px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
  max-height: 160px;
  overflow: auto;
  margin: 0;
}

</style>
