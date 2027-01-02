<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { RefreshLeft } from '@element-plus/icons-vue'
import {
  getDeviceIds,
  getDevices,
  getErrorMessage,
  getVendors
} from '../api'
import type { Device, Vendor } from '../types'
import { useListPagination } from '../composables/useListPagination'
import FilterSelect from './FilterSelect.vue'
import PaginationBar from './PaginationBar.vue'
import SearchInput from './SearchInput.vue'

const props = withDefaults(
  defineProps<{
    modelValue: number[]
    placeholder?: string
  }>(),
  {
    modelValue: () => [],
    placeholder: '请选择目标设备'
  }
)

const emit = defineEmits<{
  (event: 'update:modelValue', value: number[]): void
}>()

const dialogVisible = ref(false)
const loading = ref(false)
const devices = ref<Device[]>([])
const total = ref(0)
const filters = reactive({
  q: '',
  vendor: ''
})
const vendors = ref<Vendor[]>([])
// 筛选下拉选项：后端返回 { code, label }，转换为 FilterSelect 统一结构用于自适应宽度估算
const vendorOptions = computed(() =>
  vendors.value.map((item) => ({ label: item.label, value: item.code }))
)

const tempIds = ref<number[]>([])

const selectedIds = computed(() => props.modelValue || [])
const selectedCount = computed(() => selectedIds.value.length)

async function loadMeta() {
  try {
    vendors.value = await getVendors()
  } catch {
    // 厂商筛选加载失败不影响设备选择
  }
}

async function loadDevices() {
  loading.value = true
  try {
    const params: Record<string, any> = {
      page: page.value,
      page_size: pageSize.value
    }
    if (filters.q.trim()) params.q = filters.q.trim()
    if (filters.vendor) params.vendor = filters.vendor
    const result = await getDevices(params)
    devices.value = result.items
    total.value = result.total
  } catch (error) {
    devices.value = []
    total.value = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

// 设备选择弹窗分页统一交给公共分页逻辑处理
const { page, pageSize, reloadFirstPage: search, handlePageChange, handleSizeChange } =
  useListPagination({
    storageKey: 'device-picker',
    load: loadDevices
  })

function resetFilters() {
  filters.q = ''
  filters.vendor = ''
  search()
}

function isTempSelected(id: number) {
  return tempIds.value.includes(id)
}

function toggle(row: Device) {
  const set = new Set(tempIds.value)
  if (set.has(row.id)) {
    set.delete(row.id)
  } else {
    set.add(row.id)
  }
  tempIds.value = Array.from(set)
}

function selectCurrentPage() {
  const set = new Set(tempIds.value)
  devices.value.forEach((row) => {
    set.add(row.id)
  })
  tempIds.value = Array.from(set)
}

async function selectAllFiltered() {
  try {
    const params: Record<string, any> = {}
    if (filters.q.trim()) params.q = filters.q.trim()
    if (filters.vendor) params.vendor = filters.vendor
    const ids = await getDeviceIds(params)
    const set = new Set([...tempIds.value, ...ids])
    tempIds.value = Array.from(set)
    ElMessage.success(`已选择 ${tempIds.value.length} 台设备`)
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function clearSelection() {
  tempIds.value = []
}

async function openDialog() {
  tempIds.value = [...selectedIds.value]
  dialogVisible.value = true
  await loadDevices()
}

async function confirmSelection() {
  emit('update:modelValue', [...tempIds.value])
  dialogVisible.value = false
}


onMounted(() => {
  loadMeta()
})
</script>

<template>
  <div class="device-picker">
    <el-button @click="openDialog">
      {{ selectedCount ? `已选择 ${selectedCount} 台，点击调整` : placeholder }}
    </el-button>

    <el-dialog
      v-model="dialogVisible"
      title="选择目标设备"
      width="1000px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
      class="pagination-dialog"
    >
      <div class="picker-toolbar">
        <SearchInput
          v-model="filters.q"
          placeholder="搜索名称 / 地址 / 站点"
          @search="search"
        />
        <FilterSelect
          v-model="filters.vendor"
          :options="vendorOptions"
          placeholder="厂商"
          clearable
          filterable
          @change="search"
        />
        <el-button type="primary" @click="search">查询</el-button>
        <el-button :icon="RefreshLeft" @click="resetFilters">重置</el-button>
      </div>

      <div class="picker-actions">
        <el-button size="small" @click="selectCurrentPage">全选当前页</el-button>
        <el-button size="small" @click="selectAllFiltered">全选筛选结果</el-button>
        <el-button size="small" @click="clearSelection">清空已选</el-button>
        <span class="picker-count">已选 {{ tempIds.length }} 台</span>
      </div>

      <div class="pagination-table-wrap">
        <el-table
          v-loading="loading"
          :data="devices"
          border
          size="small"
          height="100%"
          empty-text="没有匹配的设备"
        >
          <el-table-column width="55" align="center">
            <template #default="{ row }">
              <el-checkbox
                :model-value="isTempSelected(row.id)"
                @change="toggle(row)"
              />
            </template>
          </el-table-column>
          <el-table-column prop="name" label="设备名称" min-width="150" show-overflow-tooltip />
          <el-table-column label="管理地址" min-width="140">
            <template #default="{ row }">
              <span class="mono">{{ row.host }}:{{ row.port }}</span>
            </template>
          </el-table-column>
          <el-table-column prop="vendor" label="厂商" width="100" />
        </el-table>
      </div>

      <!-- 弹窗内统一使用公共分页组件（固定在底部一行，dialog 容器样式） -->
      <PaginationBar
        v-model:page="page"
        v-model:page-size="pageSize"
        :total="total"
        variant="dialog"
        @page-change="handlePageChange"
        @size-change="handleSizeChange"
      />

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" @click="confirmSelection">
          确定选择（{{ tempIds.length }} 台）
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.device-picker {
  width: 100%;
}

/* 搜索框占据剩余宽度，厂商下拉由 FilterSelect 按选项文案自适应宽度，避免截断 */
.picker-toolbar {
  display: grid;
  grid-template-columns: minmax(180px, 1fr) auto auto auto;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

/* FilterSelect 的根元素是 el-select，弹窗筛选区按自适应变量设置宽度，确保与列表页筛选下拉一致 */
.picker-toolbar :deep(.el-select) {
  width: var(--na-select-width, 150px);
  max-width: 100%;
}

.picker-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.picker-count {
  margin-left: auto;
  color: var(--el-text-color-regular);
  font-size: 13px;
}

.mono {
  font-family: Consolas, Monaco, monospace;
}
</style>
