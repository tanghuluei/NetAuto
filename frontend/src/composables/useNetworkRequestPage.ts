/**
 * 网络业务工单页公共逻辑
 *
 * MAC 白名单、IP-MAC 绑定、国际网权限三张工单页共享：
 * - 列表加载 / 分页 / 筛选查询 / 导出 / 重置
 * - 新增/编辑提交后的统一提示、关闭弹窗与刷新
 * - 单条/批量删除的确认与二次校验
 * - 下发 / 撤销 / 日志弹窗引用与打开方法
 * - SSE 实时刷新与重新加载元数据
 *
 * 页面只保留各自的表单结构、校验规则与元数据加载函数，避免重复逻辑继续分叉。
 */
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  batchDeleteNetworkRequests,
  createNetworkRequest,
  deleteNetworkRequest,
  exportNetworkData,
  getErrorMessage,
  getNetworkRequests,
  updateNetworkRequest,
  type NetworkExportKind
} from '../api'
import DeployDialog from '../components/network/DeployDialog.vue'
import DeployLogDialog from '../components/network/DeployLogDialog.vue'
import { useAppSettingsStore } from '../stores/appSettings'
import type { NetworkModule, NetworkRequest } from '../types'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import { useRealtime } from '../utils/realtime'

/** 工单页筛选条件最小结构，页面可额外扩展自己的筛选字段 */
export interface NetworkRequestFilters {
  status: string
  keyword: string
}

export interface UseNetworkRequestPageOptions<T extends NetworkRequestFilters> {
  /** 业务模块标识，用于请求与弹窗 */
  module: NetworkModule
  /** 导出类型（后端导出路由使用短横线命名） */
  exportType: NetworkExportKind
  /** 分页大小本地存储 key */
  pageSizeKey: string
  /** 筛选条件响应式对象，需包含 status / keyword */
  filters: T
  /** 工单变更后通知父页面刷新标签计数 */
  onChanged: () => void
  /** 加载页面专属下拉元数据 */
  loadMeta?: () => void | Promise<void>
  /** 附加查询参数（如 IP-MAC 绑定页的 campus） */
  buildQuery?: () => Record<string, string | undefined>
  /** 重置除 status / keyword 外的页面专属筛选项 */
  resetExtraFilters?: () => void
  /** SSE 推送到达时是否同步刷新元数据 */
  refreshMetaOnRealtime?: boolean
}

/**
 * 初始化网络业务工单页的公共状态与操作。
 * 页面通过解构获取模板与脚本所需的 refs / 方法，保持原有模板绑定名称不变。
 */
export function useNetworkRequestPage<T extends NetworkRequestFilters>(
  options: UseNetworkRequestPageOptions<T>
) {
  const appSettings = useAppSettingsStore()

  const loading = ref(false)
  const saving = ref(false)
  const list = ref<NetworkRequest[]>([])
  const total = ref(0)
  const page = ref(1)
  const pageSize = ref(readPageSize(options.pageSizeKey, 30, PAGE_SIZE_OPTIONS))
  const selection = ref<NetworkRequest[]>([])
  const exporting = ref(false)

  const dialogVisible = ref(false)
  const editingId = ref<number | null>(null)
  const deployVisible = ref(false)
  const deployRef = ref<InstanceType<typeof DeployDialog>>()
  const undoVisible = ref(false)
  const undoRef = ref<InstanceType<typeof DeployDialog>>()
  const logVisible = ref(false)
  const logRef = ref<InstanceType<typeof DeployLogDialog>>()

  const currentQuery = () => ({
    page: page.value,
    page_size: pageSize.value,
    status: options.filters.status || undefined,
    keyword: options.filters.keyword.trim() || undefined,
    ...(options.buildQuery?.() || {})
  })

  /** 加载工单列表；SSE 触发的静默刷新不显示加载遮罩 */
  async function loadList(showLoading = true) {
    if (showLoading) loading.value = true
    try {
      const result = await getNetworkRequests(options.module, currentQuery())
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

  function search() {
    page.value = 1
    loadList()
  }

  /** 导出当前筛选条件下的工单 */
  async function exportList() {
    if (exporting.value) return
    exporting.value = true
    try {
      await exportNetworkData(options.exportType, {
        status: options.filters.status || undefined,
        keyword: options.filters.keyword.trim() || undefined
      })
      ElMessage.success('导出已开始')
    } catch (error) {
      ElMessage.error(getErrorMessage(error))
    } finally {
      exporting.value = false
    }
  }

  function resetFilters() {
    options.filters.status = ''
    options.filters.keyword = ''
    options.resetExtraFilters?.()
    search()
  }

  function handlePageChange(value: number) {
    page.value = value
    loadList()
  }

  function handleSizeChange(value: number) {
    pageSize.value = value
    savePageSize(options.pageSizeKey, value)
    page.value = 1
    loadList()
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
    options.onChanged()
  }

  function openLog(row: NetworkRequest) {
    logRef.value?.open(row.deploy_log || [])
  }

  /**
   * 提交新增/编辑请求，统一处理成功提示、失败提示与弹窗关闭。
   * @param payload 提交给后端的工单数据
   * @param afterSuccess 提交成功后、刷新列表前的页面专属清理（如清空 Scope 预览）
   */
  async function submitRequest(payload: Record<string, unknown>, afterSuccess?: () => void) {
    saving.value = true
    try {
      if (editingId.value) {
        const result = await updateNetworkRequest(options.module, editingId.value, payload)
        ElMessage.success(result?.message || '修改成功, 已重新提交审批')
      } else {
        const result = await createNetworkRequest(options.module, payload)
        if (result?.auto_deployed) {
          ElMessage.success(result.message || '已自动下发')
        } else if (result?.auto_deployed === false) {
          ElMessage.warning(result.message || '已提交, 但自动下发失败')
        } else {
          ElMessage.success(
            result?.message ||
              (appSettings.networkApproval(options.module)
                ? '已提交, 等待审批'
                : '已提交, 进入待下发')
          )
        }
      }
      dialogVisible.value = false
      editingId.value = null
      afterSuccess?.()
      await loadList()
      options.onChanged()
    } catch (error) {
      ElMessage.error(getErrorMessage(error))
    } finally {
      saving.value = false
    }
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
      const result = await deleteNetworkRequest(options.module, row.id)
      ElMessage.success(result.message || '已删除')
      await loadList()
      options.onChanged()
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
        options.module,
        selection.value.map((row) => row.id)
      )
      ElMessage.success(result.message || `已删除 ${result.deleted} 条`)
      await loadList()
      options.onChanged()
    } catch (error) {
      ElMessage.error(getErrorMessage(error))
    }
  }

  // 网络工单状态 / 下发进度变化时由 SSE 推送静默刷新列表并通知父页面更新计数
  useRealtime(
    'network',
    () => {
      loadList(false)
      if (options.refreshMetaOnRealtime) {
        options.loadMeta?.()
      }
      options.onChanged()
    },
    { debounceMs: 600 }
  )

  onMounted(() => {
    loadList()
    options.loadMeta?.()
    appSettings.load()
  })

  return {
    loading,
    saving,
    list,
    total,
    page,
    pageSize,
    selection,
    exporting,
    dialogVisible,
    editingId,
    deployVisible,
    deployRef,
    undoVisible,
    undoRef,
    logVisible,
    logRef,
    loadList,
    search,
    exportList,
    resetFilters,
    handlePageChange,
    handleSizeChange,
    openDeploy,
    openUndo,
    handleTaskFinished,
    openLog,
    removeRow,
    batchDelete,
    submitRequest
  }
}
