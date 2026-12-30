<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Connection, Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  batchDeleteNetworkRequests,
  createNetworkRequest,
  deleteNetworkRequest,
  getDhcpBusinessTypes,
  getDhcpCampuses,
  getErrorMessage,
  getNetworkRequests,
  exportNetworkData,
  resolveNetworkScope,
  updateNetworkRequest
} from '../../api'
import DeployDialog from '../../components/network/DeployDialog.vue'
import DeployLogDialog from '../../components/network/DeployLogDialog.vue'
import { useAppSettingsStore } from '../../stores/appSettings'
import { useAuthStore } from '../../stores/auth'
import { formatTime, type NetworkRequest } from '../../types'
import {
  MAC_FORMAT_PLACEHOLDER,
  networkRowStatusLabel,
  networkRowStatusType
} from '../../utils/network'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../../utils/pageSize'
import { useRealtime } from '../../utils/realtime'

interface IpForm {
  ip_address: string
  mac_address: string
  user_name: string
  biz_type: string
  campus: string
  reason: string
}

interface ScopeInfo {
  scope_id: string
  server_name: string
  server_ip: string
  matched?: boolean
}

// embedded 为 true 时把页头交给工单申请页，渲染在标签页上方
const props = withDefaults(defineProps<{ embedded?: boolean }>(), {
  embedded: false
})
// 工单数量变化后通知工单申请页刷新标签页数字
const emit = defineEmits<{ changed: [] }>()

const auth = useAuthStore()
const appSettings = useAppSettingsStore()

const loading = ref(false)
const saving = ref(false)
const list = ref<NetworkRequest[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('network-ip-binding', 30, PAGE_SIZE_OPTIONS))
const filters = reactive({ status: '', keyword: '', campus: '' })
const bizTypes = ref<string[]>([])
const campuses = ref<string[]>([])
const selection = ref<NetworkRequest[]>([])
const exporting = ref(false)

const dialogVisible = ref(false)
const editingId = ref<number | null>(null)
const form = reactive<IpForm>(emptyForm())
const scopeInfo = ref<ScopeInfo | null>(null)
const scopeError = ref('')
const deployVisible = ref(false)
const deployRef = ref<InstanceType<typeof DeployDialog>>()
const undoVisible = ref(false)
const undoRef = ref<InstanceType<typeof DeployDialog>>()
const logVisible = ref(false)
const logRef = ref<InstanceType<typeof DeployLogDialog>>()

function emptyForm(): IpForm {
  return { ip_address: '', mac_address: '', user_name: '', biz_type: '', campus: '', reason: '' }
}

async function loadList(showLoading = true) {
  // SSE 推送触发的静默刷新不显示加载遮罩
  if (showLoading) loading.value = true
  try {
    const result = await getNetworkRequests('ip_binding', {
      page: page.value,
      page_size: pageSize.value,
      status: filters.status || undefined,
      keyword: filters.keyword.trim() || undefined,
      campus: filters.campus || undefined
    })
    list.value = result.items
    total.value = result.total
  } catch (error) {
    if (showLoading) {
      list.value = []
      total.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

async function loadMeta() {
  try {
    const [types, campusList] = await Promise.all([getDhcpBusinessTypes(), getDhcpCampuses()])
    bizTypes.value = types
    campuses.value = campusList
  } catch {
    // 下拉选项来源于DHCP服务器清单，加载失败时允许手动输入
  }
}

function search() {
  page.value = 1
  loadList()
}

async function exportList() {
  if (exporting.value) return
  exporting.value = true
  try {
    await exportNetworkData('ip-binding', {
      status: filters.status || undefined,
      keyword: filters.keyword.trim() || undefined
    })
    ElMessage.success('导出已开始')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    exporting.value = false
  }
}

function resetFilters() {
  filters.status = ''
  filters.keyword = ''
  filters.campus = ''
  search()
}

function handlePageChange(value: number) {
  page.value = value
  loadList()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('network-ip-binding', value)
  page.value = 1
  loadList()
}

/** IP/园区/业务类型变化时实时解析Scope，仅用于表单提示，最终以提交接口解析结果为准 */
async function resolveScope() {
  scopeInfo.value = null
  scopeError.value = ''
  if (!form.ip_address.trim() || !form.campus.trim()) return
  try {
    const result = await resolveNetworkScope({
      ip_address: form.ip_address.trim(),
      campus: form.campus.trim(),
      biz_type: form.biz_type.trim() || undefined
    })
    scopeInfo.value = result
  } catch (error) {
    scopeError.value = getErrorMessage(error)
  }
}

function openDialog() {
  editingId.value = null
  Object.assign(form, emptyForm())
  scopeInfo.value = null
  scopeError.value = ''
  dialogVisible.value = true
  appSettings.load()
}

function openEdit(row: NetworkRequest) {
  editingId.value = row.id
  Object.assign(form, {
    ip_address: row.ip_address || '',
    mac_address: row.mac_address || '',
    user_name: row.user_name || '',
    biz_type: row.biz_type || '',
    campus: row.campus || '',
    reason: row.reason || ''
  })
  scopeInfo.value = {
    matched: true,
    server_name: row.dhcp_server_name || '',
    server_ip: '',
    scope_id: row.scope_id || ''
  }
  scopeError.value = ''
  dialogVisible.value = true
}

async function submit() {
  if (
    !form.ip_address.trim() ||
    !form.mac_address.trim() ||
    !form.user_name.trim() ||
    !form.biz_type.trim() ||
    !form.campus.trim()
  ) {
    ElMessage.warning('请填写必填项（IP地址、MAC地址、使用人、业务类型、所属园区）')
    return
  }
  saving.value = true
  try {
    const payload = { ...form }
    if (editingId.value) {
      const result = await updateNetworkRequest('ip_binding', editingId.value, payload)
      ElMessage.success(result?.message || '修改成功, 已重新提交审批')
    } else {
      const result = await createNetworkRequest('ip_binding', payload)
      if (result?.auto_deployed) {
        ElMessage.success(result.message || '已自动下发')
      } else if (result?.auto_deployed === false) {
        ElMessage.warning(result.message || '已提交, 但自动下发失败')
      } else {
        ElMessage.success(
          result?.message ||
            (appSettings.networkApproval('ip_binding')
              ? '已提交, 等待审批'
              : '已提交, 进入待下发')
        )
      }
    }
    dialogVisible.value = false
    editingId.value = null
    scopeInfo.value = null
    scopeError.value = ''
    await loadList()
    emit('changed')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

function openDeploy(id: number) {
  deployRef.value?.open(id)
}

/** 打开独立撤销确认弹窗（预览撤销命令后再提交后台撤销任务） */
function openUndo(id: number) {
  undoRef.value?.open(id)
}

function handleTaskFinished() {
  loadList()
  emit('changed')
}

function openLog(row: NetworkRequest) {
  logRef.value?.open(row.deploy_log || [])
}

async function removeRow(row: NetworkRequest) {
  try {
    await ElMessageBox.confirm(
      '确认删除该工单？删除操作将记录系统日志且不可恢复。',
      '删除确认',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    const result = await deleteNetworkRequest('ip_binding', row.id)
    ElMessage.success(result.message || '已删除')
    await loadList()
    emit('changed')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

async function batchDelete() {
  if (!selection.value.length) return
  if (selection.value.some((row) => row.needs_undo)) {
    ElMessage.warning('选中工单中包含尚未完成撤销的工单，请先逐条完成撤销')
    return
  }
  if (
    selection.value.some(
      (row) => row.status === 'deploying' || row.undo_status === 'undoing'
    )
  ) {
    ElMessage.warning('选中工单中包含正在下发或撤销中的工单，请等待执行完成后再删除')
    return
  }
  try {
    await ElMessageBox.confirm(
      `确认删除选中的 ${selection.value.length} 条工单？删除操作将记录日志且不可恢复。`,
      '批量删除',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    const result = await batchDeleteNetworkRequests(
      'ip_binding',
      selection.value.map((row) => row.id)
    )
    ElMessage.success(result.message || `已删除 ${result.deleted} 条`)
    await loadList()
    emit('changed')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

// 网络工单状态 / 下发进度变化时由 SSE 推送静默刷新列表并通知父页面更新计数
useRealtime(
  'network',
  () => {
    loadList(false)
    emit('changed')
  },
  { debounceMs: 600 }
)

onMounted(() => {
  loadList()
  loadMeta()
  appSettings.load()
})

</script>

<template>
  <div class="page page-fill workbench-page">
    <!-- defer：目标节点由工单申请页在同一次渲染中创建，需等本轮渲染完成（节点已插入文档）后再挂载，
         否则首次打开页面时 querySelector 找不到 #apply-page-header，页头会整块丢失 -->
    <Teleport to="#apply-page-header" :disabled="!props.embedded" defer>
      <!-- 页头工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-select v-model="filters.status" placeholder="状态" clearable @change="search">
            <el-option label="待审批" value="pending" />
            <el-option label="待下发" value="approved" />
            <el-option label="下发中" value="deploying" />
            <el-option label="已生效" value="deployed" />
            <el-option label="已撤销" value="undone" />
            <el-option label="撤销失败" value="undo_failed" />
            <el-option label="下发失败" value="failed" />
            <el-option label="已驳回" value="rejected" />
          </el-select>
          <el-select v-model="filters.campus" placeholder="所属园区" clearable @change="search">
            <el-option v-for="item in campuses" :key="item" :label="item" :value="item" />
          </el-select>
          <el-input
            v-model="filters.keyword"
            class="wb-filter-search"
            placeholder="搜索IP/MAC/使用人"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button
            v-if="auth.isAdmin"
            type="danger"
            :disabled="!selection.length || selection.some((row) => row.status === 'deploying' || row.undo_status === 'undoing')"
            @click="batchDelete"
          >
            批量删除({{ selection.length }})
          </el-button>
          <el-button :icon="Refresh" @click="loadList">刷新</el-button>
          <!-- 导出为辅助操作，统一使用默认按钮样式 -->
          <el-button
            v-if="auth.isAdmin"
            :loading="exporting"
            @click="exportList"
          >
            导出
          </el-button>
          <el-button type="primary" :icon="Plus" @click="openDialog">新增申请</el-button>
        </div>
      </div>
    </Teleport>

    <!-- 单卡一体化主体：表格区与底部分页 -->
    <div class="wb-panel">
      <div class="wb-table-wrap">
        <el-table
          :data="list"
          v-loading="loading"
          height="100%"
          @selection-change="(rows: NetworkRequest[]) => (selection = rows)"
        >
          <!-- 列宽压缩到 1440 视口全可见；操作列固定右侧且宽度按实际按钮收紧 -->
          <el-table-column v-if="auth.isAdmin" type="selection" width="32" />
          <el-table-column prop="id" label="ID" width="36" />
          <el-table-column prop="ip_address" label="IP地址" width="102" show-overflow-tooltip />
          <el-table-column prop="mac_address" label="MAC地址" width="128" show-overflow-tooltip />
          <el-table-column prop="user_name" label="使用人" min-width="56" show-overflow-tooltip />
          <el-table-column prop="biz_type" label="业务类型" width="78">
            <template #default="{ row }">
              <el-tag v-if="row.biz_type" size="small" type="info" class="tag-gap">
                {{ row.biz_type }}
              </el-tag>
              <span v-else>-</span>
            </template>
          </el-table-column>
          <el-table-column prop="campus" label="所属园区" width="68" show-overflow-tooltip />
          <el-table-column prop="scope_id" label="Scope ID" width="68">
            <template #default="{ row }">
              <el-tag v-if="row.scope_id" size="small" type="success">{{ row.scope_id }}</el-tag>
              <span v-else>-</span>
            </template>
          </el-table-column>
          <el-table-column label="DHCP服务器" width="88" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.dhcp_server_name || (row.dhcp_server_id ? `#${row.dhcp_server_id}` : '-') }}
            </template>
          </el-table-column>
          <el-table-column prop="reason" label="事由" min-width="50" show-overflow-tooltip />
          <el-table-column prop="status" label="状态" width="80">
            <template #default="{ row }">
              <el-tag :type="networkRowStatusType(row)" size="small">
                {{ networkRowStatusLabel(row) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="执行结果" min-width="70" show-overflow-tooltip>
            <template #default="{ row }">{{ row.deploy_message || '-' }}</template>
          </el-table-column>
          <el-table-column label="审批意见" width="70" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.approval_comment || row.approver_name || '-' }}
            </template>
          </el-table-column>
          <el-table-column label="提交时间" width="138" show-overflow-tooltip>
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <!-- 操作列固定在右侧，宽表横向滚动时仍可直接操作 -->
          <el-table-column label="操作" width="136" fixed="right">
            <template #default="{ row }">
              <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加撑宽操作列 -->
              <div class="row-actions">
              <el-button
                v-if="row.status === 'rejected' && (auth.isAdmin || row.applicant_id === auth.user?.id)"
                type="warning"
                link
                size="small"
                @click="openEdit(row)"
              >
                编辑
              </el-button>
              <el-button
                v-if="auth.isAdmin && !row.undo_status && (row.status === 'failed' || (appSettings.networkDeployConfirm('ip_binding') && row.status === 'approved'))"
                type="primary"
                link
                size="small"
                @click="openDeploy(row.id)"
              >
                下发
              </el-button>
              <el-button
                v-if="auth.isAdmin && (row.undo_status === 'undone' || row.needs_undo)"
                :type="row.undo_status === 'undone' ? 'info' : 'warning'"
                link
                size="small"
                :disabled="row.status === 'deploying' || row.undo_status === 'undoing' || row.undo_status === 'undone'"
                @click="openUndo(row.id)"
              >
                {{
                  row.undo_status === 'undone'
                    ? '已撤销'
                    : row.undo_status === 'undoing'
                      ? '撤销中'
                      : row.undo_status === 'undo_failed'
                        ? '重试撤销'
                        : '撤销'
                }}
              </el-button>
              <el-button
                v-if="row.deploy_log?.length"
                type="info"
                link
                size="small"
                @click="openLog(row)"
              >
                日志
              </el-button>
              <el-button
                v-if="auth.isAdmin"
                type="danger"
                link
                size="small"
                :disabled="row.status === 'deploying' || row.undo_status === 'undoing' || row.needs_undo || row.can_delete === false"
                :title="row.needs_undo ? '请先执行撤销并等待成功后再删除' : ''"
                @click="removeRow(row)"
              >
                删除
              </el-button>
              </div>
            </template>
          </el-table-column>
          <!-- 空状态统一使用 el-empty -->
          <template #empty>
            <el-empty description="暂无数据" :image-size="72" />
          </template>
        </el-table>
      </div>
      <!-- 底部：左侧统计、右侧分页 -->
      <div class="wb-footer">
        <span class="wb-footer-info">共 {{ total }} 条</span>
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="PAGE_SIZE_OPTIONS"
          :total="total"
          layout="total, sizes, prev, pager, next, jumper"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
      </div>
    </div>

    <DeployDialog
      ref="deployRef"
      v-model="deployVisible"
      module="ip_binding"
      @success="handleTaskFinished"
    />
    <DeployDialog
      ref="undoRef"
      v-model="undoVisible"
      module="ip_binding"
      action="undo"
      @success="handleTaskFinished"
    />
    <DeployLogDialog ref="logRef" v-model="logVisible" />

    <el-dialog
      v-model="dialogVisible"
      class="request-dialog"
      width="640px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <template #header>
        <div class="request-dialog-header">
          <div class="request-dialog-icon">
            <el-icon><Connection /></el-icon>
          </div>
          <div>
            <div class="request-dialog-title">
              {{ editingId ? '编辑被驳回的 IP-MAC 绑定申请' : '新增 IP-MAC 绑定申请' }}
            </div>
            <div class="request-dialog-subtitle">
              {{
                editingId
                  ? '修改申请信息后将重新提交审批'
                  : '填写 IP、MAC 与所属园区'
              }}
            </div>
          </div>
        </div>
      </template>
      <el-alert
        v-if="appSettings.networkApproval('ip_binding')"
        class="request-approval-tip"
        title="提交后需管理员审批通过，才会生成并下发设备命令"
        type="info"
        show-icon
        :closable="false"
      />
      <el-form :model="form" label-width="92px">
        <el-form-item label="IP地址" required>
          <el-input
            v-model="form.ip_address"
            clearable
            placeholder="请输入需要绑定的 IP 地址，如 192.168.1.100"
            @blur="resolveScope"
          />
        </el-form-item>
        <el-form-item label="MAC地址" required>
          <el-input
            v-model="form.mac_address"
            class="mac-format-input"
            clearable
            :placeholder="MAC_FORMAT_PLACEHOLDER"
            :title="MAC_FORMAT_PLACEHOLDER"
          />
        </el-form-item>
        <el-form-item label="使用人" required>
          <el-input v-model="form.user_name" clearable placeholder="请输入使用人姓名" />
        </el-form-item>
        <el-form-item label="业务类型" required>
          <el-select
            v-model="form.biz_type"
            filterable
            clearable
            allow-create
            default-first-option
            style="width: 100%"
            placeholder="请选择或输入业务类型，如 OA、MES"
            @change="resolveScope"
          >
            <el-option v-for="item in bizTypes" :key="item" :label="item" :value="item" />
          </el-select>
        </el-form-item>
        <el-form-item label="所属园区" required>
          <el-select
            v-model="form.campus"
            filterable
            clearable
            style="width: 100%"
            placeholder="请选择所属园区"
            @change="resolveScope"
          >
            <el-option v-for="item in campuses" :key="item" :label="item" :value="item" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="scopeInfo" label="Scope信息">
          <div class="request-scope-card">
            <div class="request-scope-head">
              <el-icon><Connection /></el-icon>
              <span>已匹配 Scope ID：{{ scopeInfo.scope_id }}</span>
            </div>
            <div class="request-scope-sub">
              {{ scopeInfo.server_name
              }}<template v-if="scopeInfo.server_ip">（{{ scopeInfo.server_ip }}）</template>
            </div>
          </div>
        </el-form-item>
        <el-form-item v-if="scopeError" label="匹配提示">
          <div class="request-scope-error">{{ scopeError }}</div>
        </el-form-item>
        <el-form-item label="事由">
          <el-input
            v-model="form.reason"
            type="textarea"
            :rows="3"
            maxlength="512"
            show-word-limit
            placeholder="请简要说明申请原因（选填，不支持换行与控制字符）"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <div class="request-dialog-footer">
          <el-button @click="dialogVisible = false">取消</el-button>
          <el-button type="primary" :loading="saving" @click="submit">
            {{ editingId ? '保存并重新提交' : '提交申请' }}
          </el-button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.tag-gap {
  margin-right: 4px;
  margin-bottom: 2px;
}

/* 表格外层横向滚动：1440 视口列宽全可见，更窄屏幕由外层横向滚动兜底；单元格左右间距收紧到 8px 避免文字挤压 */
.wb-table-wrap {
  overflow: auto;
}

.wb-table-wrap :deep(.el-table .cell) {
  padding: 0 8px;
}

/* 行操作按钮紧凑排列，统一使用 gap 控制间距；gap 收紧到 4px 以容纳最多 4 个同时可见的行操作 */
.row-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}

.row-actions .el-button {
  height: auto;
  margin-left: 0 !important;
  padding: 0;
  font-size: 13px;
}
</style>
