<script setup lang="ts">
import { computed, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { Monitor } from '@element-plus/icons-vue'
import {
  deployNetworkRequest,
  getErrorMessage,
  previewNetworkDeploy
} from '../../api'
import type { NetworkDeployPreview, NetworkModule } from '../../types'

const props = defineProps<{ module: NetworkModule }>()
const visible = defineModel<boolean>({ default: false })
const emit = defineEmits<{ (e: 'success'): void }>()

const recordId = ref<number | null>(null)
const loading = ref(false)
const deploying = ref(false)
const preview = ref<NetworkDeployPreview | null>(null)
const results = ref<Array<Record<string, any>>>([])
const error = ref('')

const moduleLabel = computed(() => {
  if (props.module === 'mac_whitelist') return 'MAC白名单'
  if (props.module === 'ip_binding') return 'IP-MAC绑定'
  return '国际网权限'
})

/** 打开弹窗并加载预览；父页面通过 ref.open(id) 调用 */
function open(id: number) {
  recordId.value = id
  preview.value = null
  results.value = []
  error.value = ''
  visible.value = true
}

async function loadPreview() {
  if (!recordId.value) return
  loading.value = true
  error.value = ''
  try {
    preview.value = await previewNetworkDeploy(props.module, recordId.value)
  } catch (e) {
    error.value = getErrorMessage(e)
  } finally {
    loading.value = false
  }
}

async function doDeploy() {
  if (!recordId.value) return
  deploying.value = true
  try {
    const data = await deployNetworkRequest(props.module, recordId.value)
    results.value = data.results || []
    ElMessage.success(
      `下发完成, 状态: ${data.status === 'deployed' ? '已生效' : '下发失败'}`
    )
    emit('success')
  } catch (e) {
    error.value = getErrorMessage(e)
    ElMessage.error(error.value)
  } finally {
    deploying.value = false
  }
}

defineExpose({ open })
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="`下发确认 - ${moduleLabel}命令预览`"
    width="760px"
    top="6vh"
    destroy-on-close
    :close-on-click-modal="false"
    @open="loadPreview"
  >
    <div v-loading="loading">
      <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" class="mb12" />
      <template v-if="preview">
        <el-descriptions :column="2" size="small" border class="mb12">
          <el-descriptions-item label="工单ID">#{{ preview.item.id }}</el-descriptions-item>
          <el-descriptions-item label="目标设备数">{{ preview.commands?.length || 0 }}</el-descriptions-item>
          <template v-if="module === 'ip_binding'">
            <el-descriptions-item label="IP / MAC">
              {{ preview.item.ip_address }} / {{ preview.item.mac_address }}
            </el-descriptions-item>
            <el-descriptions-item label="DHCP服务器">
              {{ preview.dhcp_config?.server_name || '-' }} (Scope: {{ preview.dhcp_config?.scope_id || '-' }})
            </el-descriptions-item>
          </template>
          <template v-else>
            <el-descriptions-item label="MAC">{{ preview.item.mac_address }}</el-descriptions-item>
            <el-descriptions-item label="WiFi">{{ preview.item.wifi_name }}</el-descriptions-item>
          </template>
        </el-descriptions>

        <div v-for="devCmds in preview.commands" :key="devCmds.device_id" class="dev-cmd-block">
          <div class="dev-cmd-title">
            <el-icon><Monitor /></el-icon>
            {{ devCmds.device_name }} ({{ devCmds.management_ip }})
          </div>
          <div v-for="c in devCmds.commands" :key="c.template_name" class="cmd-block">
            <div class="cmd-tpl">{{ c.template_name }}</div>
            <pre class="cmd-content">{{ c.command }}</pre>
          </div>
        </div>
      </template>

      <div v-if="results.length" class="result-block">
        <el-divider content-position="left">下发结果</el-divider>
        <el-table :data="results" size="small" border>
          <el-table-column prop="device_name" label="设备" min-width="150" show-overflow-tooltip />
          <el-table-column prop="template_name" label="模板" min-width="110" show-overflow-tooltip />
          <el-table-column label="结果" width="90" align="center">
            <template #default="{ row }">
              <el-tag :type="row.status === 'success' ? 'success' : 'danger'" size="small">
                {{ row.status === 'success' ? '成功' : '失败' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="message" label="回显/错误" min-width="220" show-overflow-tooltip />
        </el-table>
      </div>
    </div>
    <template #footer>
      <el-button @click="visible = false">关闭</el-button>
      <el-button type="primary" :loading="deploying" :disabled="!preview" @click="doDeploy">
        确认下发
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mb12 {
  margin-bottom: 12px;
}

.dev-cmd-block {
  margin-bottom: 14px;
}

.dev-cmd-title {
  font-weight: 600;
  color: var(--el-text-color-primary);
  margin-bottom: 6px;
  display: flex;
  align-items: center;
  gap: 6px;
}

.cmd-block {
  margin-bottom: 8px;
}

.cmd-tpl {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  margin-bottom: 2px;
}

.cmd-content {
  background: #1e1e28;
  color: #d4d4d4;
  padding: 10px 12px;
  border-radius: 6px;
  font-size: 12px;
  line-height: 1.6;
  margin: 0;
  white-space: pre-wrap;
  word-break: break-all;
}

.result-block {
  margin-top: 8px;
}
</style>
