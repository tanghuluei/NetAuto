<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Download, Upload } from '@element-plus/icons-vue'
import {
  exportNetworkData,
  exportNetworkDatabase,
  getErrorMessage,
  importNetworkData,
  importNetworkDatabase
} from '../../api'
import type { NetworkImportKind } from '../../api'
import type { NetworkImportResult } from '../../types'
import { useAppSettingsStore } from '../../stores/appSettings'

const appSettings = useAppSettingsStore()

type WorkOrderKind = 'mac-whitelist' | 'ip-binding' | 'international'

const importType = ref<WorkOrderKind>('mac-whitelist')
const importFile = ref<File | null>(null)
const importFileName = ref('')
const importing = ref(false)
const importResult = ref<NetworkImportResult | null>(null)

const exportType = ref<WorkOrderKind>('mac-whitelist')
const exportStatus = ref('')

const exportingDb = ref(false)
const dbFile = ref<File | null>(null)
const dbFileName = ref('')
const importingDb = ref(false)
const restoreResult = ref<{
  message: string
  restored_rows: number
  backup_before_restore: string
} | null>(null)

const TYPE_LABELS: Record<WorkOrderKind, string> = {
  'mac-whitelist': 'MAC白名单',
  'ip-binding': 'IP-MAC绑定',
  international: '国际网权限申请'
}

function handleFileChange(uploadFile: any) {
  importFile.value = uploadFile?.raw || null
  importFileName.value = uploadFile?.name || ''
  importResult.value = null
}

function handleRemove() {
  importFile.value = null
  importFileName.value = ''
}

function handleDbFileChange(uploadFile: any) {
  dbFile.value = uploadFile?.raw || null
  dbFileName.value = uploadFile?.name || ''
  restoreResult.value = null
}

function handleDbRemove() {
  dbFile.value = null
  dbFileName.value = ''
}

async function doImport() {
  if (!importFile.value) return
  importing.value = true
  importResult.value = null
  try {
    importResult.value = await importNetworkData(
      importType.value as NetworkImportKind,
      importFile.value
    )
    const result = importResult.value
    if (result.success_count > 0) {
      ElMessage.success(`成功导入 ${result.success_count} 条数据`)
    }
    if (result.error_count > 0) {
      ElMessage.warning(`${result.error_count} 条数据导入失败，请查看详情`)
    }
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    importing.value = false
  }
}

async function doExport() {
  try {
    await exportNetworkData(exportType.value as NetworkImportKind, {
      status: exportStatus.value || undefined
    })
    ElMessage.success('导出已开始')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function exportDatabase() {
  exportingDb.value = true
  try {
    await exportNetworkDatabase()
    ElMessage.success('数据库备份导出成功')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    exportingDb.value = false
  }
}

async function confirmRestore() {
  if (!dbFile.value) return
  try {
    await ElMessageBox.confirm(
      '还原将清空当前平台全部数据（用户、设置、设备、工单、系统日志等）并使用备份文件内容整体覆盖，该操作不可撤销。确定继续吗?',
      '高危操作确认',
      {
        type: 'warning',
        confirmButtonText: '确认还原',
        cancelButtonText: '取消'
      }
    )
  } catch {
    return
  }
  importingDb.value = true
  try {
    restoreResult.value = await importNetworkDatabase(dbFile.value)
    ElMessage.success('数据库还原成功, 即将跳转登录页')
    window.setTimeout(() => {
      window.location.href = '/login'
    }, 1500)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    importingDb.value = false
  }
}
</script>

<template>
  <div class="page">
    <el-alert
      v-if="!appSettings.network.import_export_enabled"
      title="工单数据导入导出已在系统设置中关闭；设备清单导入导出与整库备份不受影响。"
      type="warning"
      :closable="false"
      show-icon
      style="margin-bottom: 10px"
    />

    <el-row :gutter="16">
      <el-col :xs="24" :lg="12">
        <el-card shadow="never">
          <template #header>
            <div class="card-header"><span>工单数据导入</span></div>
          </template>
          <el-form label-width="100px">
            <el-form-item label="导入类型">
              <el-select v-model="importType" style="width: 100%">
                <el-option label="MAC白名单" value="mac-whitelist" />
                <el-option label="IP-MAC绑定" value="ip-binding" />
                <el-option label="国际网权限申请" value="international" />
              </el-select>
            </el-form-item>
            <el-form-item label="选择文件">
              <el-upload
                :auto-upload="false"
                :limit="1"
                accept=".xlsx,.xls,.csv"
                :on-change="handleFileChange"
                :on-remove="handleRemove"
              >
                <el-button type="primary">选择文件</el-button>
                <template #tip>
                  <div class="el-upload__tip">支持 Excel(.xlsx/.xls) 和 CSV；WiFi名称为必填列。</div>
                </template>
              </el-upload>
            </el-form-item>
            <el-form-item v-if="importFileName" label="已选文件">
              <span class="muted">{{ importFileName }}</span>
            </el-form-item>
            <el-form-item>
              <el-button
                type="primary"
                :loading="importing"
                :disabled="!importFile"
                @click="doImport"
              >
                开始导入
              </el-button>
            </el-form-item>
          </el-form>

          <div v-if="importResult" style="margin-top: 12px">
            <el-alert
              :title="`导入完成: 成功 ${importResult.success_count} 条, 失败 ${importResult.error_count} 条`"
              :type="importResult.error_count > 0 ? 'warning' : 'success'"
              :closable="false"
            />
            <div v-if="importResult.errors.length" class="import-errors">
              <div
                v-for="(err, index) in importResult.errors.slice(0, 50)"
                :key="index"
                class="error-row"
              >
                <strong>第{{ err.row }}行:</strong> {{ err.errors.join('; ') }}
              </div>
            </div>
          </div>
        </el-card>
      </el-col>

      <el-col :xs="24" :lg="12">
        <el-card shadow="never">
          <template #header>
            <div class="card-header"><span>工单数据导出</span></div>
          </template>
          <el-form label-width="100px">
            <el-form-item label="导出类型">
              <el-select v-model="exportType" style="width: 100%">
                <el-option label="MAC白名单" value="mac-whitelist" />
                <el-option label="IP-MAC绑定" value="ip-binding" />
                <el-option label="国际网权限申请" value="international" />
              </el-select>
            </el-form-item>
            <el-form-item label="状态筛选">
              <el-select v-model="exportStatus" clearable style="width: 100%">
                <el-option label="全部" value="" />
                <el-option label="待审批" value="pending" />
                <el-option label="待下发" value="approved" />
                <el-option label="已生效" value="deployed" />
                <el-option label="下发失败" value="failed" />
                <el-option label="已驳回" value="rejected" />
              </el-select>
            </el-form-item>
            <el-form-item>
              <el-button type="success" @click="doExport">导出 Excel</el-button>
            </el-form-item>
          </el-form>
        </el-card>
      </el-col>
    </el-row>

    <el-card shadow="never" class="mt-16">
      <template #header>
        <div class="card-header">
          <span>整库备份与还原</span>
          <el-tag size="small" type="danger">仅管理员 · 仅 SQLite</el-tag>
        </div>
      </template>
      <el-alert
        type="info"
        :closable="false"
        show-icon
        style="margin-bottom: 12px"
        title="导出为全库快照(JSON)，包含用户、系统设置、自动化设备/任务、网络设备、DHCP服务器、命令模板、三类业务工单与系统日志。还原时将清空现有数据并整体覆盖，且自动在服务器留存一份还原前备份。"
      />
      <div class="db-actions">
        <el-button type="success" :icon="Download" :loading="exportingDb" @click="exportDatabase">
          导出数据库备份
        </el-button>
        <el-divider direction="vertical" style="height: 32px" />
        <el-upload
          :auto-upload="false"
          :limit="1"
          accept=".json"
          :on-change="handleDbFileChange"
          :on-remove="handleDbRemove"
        >
          <el-button>选择备份文件(.json)</el-button>
        </el-upload>
        <el-button
          type="danger"
          :icon="Upload"
          :loading="importingDb"
          :disabled="!dbFile"
          @click="confirmRestore"
        >
          还原数据库
        </el-button>
        <span v-if="dbFileName" class="muted">{{ dbFileName }}</span>
      </div>
      <div v-if="restoreResult" style="margin-top: 12px">
        <el-alert
          :title="`还原完成, 共还原 ${restoreResult.restored_rows} 行; 还原前备份: ${restoreResult.backup_before_restore}`"
          type="success"
          :closable="false"
        />
      </div>
    </el-card>
  </div>
</template>

<style scoped>
.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.db-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}

.import-errors {
  margin-top: 10px;
  max-height: 220px;
  overflow: auto;
}

.error-row {
  padding: 5px 6px;
  border-bottom: 1px solid #f0f0f0;
  font-size: 13px;
  color: #f56c6c;
}
</style>
