<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import {
  getDeviceIds,
  getDevices,
  getErrorMessage,
  getVendors
} from '../api'
import type { Device, Vendor } from '../types'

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
const page = ref(1)
const pageSize = ref(10)
const filters = reactive({
  q: '',
  vendor: '',
  status: ''
})
const vendors = ref<Vendor[]>([])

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
    if (filters.status) params.status = filters.status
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

function search() {
  page.value = 1
  loadDevices()
}

function resetFilters() {
  filters.q = ''
  filters.vendor = ''
  filters.status = ''
  page.value = 1
  loadDevices()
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
    if (filters.status) params.status = filters.status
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

function handlePageChange(value: number) {
  page.value = value
  loadDevices()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  page.value = 1
  loadDevices()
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
      top="5vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div class="picker-toolbar">
        <el-input
          v-model="filters.q"
          placeholder="搜索名称 / 地址 / 站点"
          clearable
          @keyup.enter="search"
          @clear="search"
        />
        <el-select v-model="filters.vendor" placeholder="厂商" clearable @change="search">
          <el-option
            v-for="item in vendors"
            :key="item.code"
            :label="item.label"
            :value="item.code"
          />
        </el-select>
        <el-select v-model="filters.status" placeholder="状态" clearable @change="search">
          <el-option label="在线" value="online" />
          <el-option label="离线" value="offline" />
          <el-option label="异常" value="error" />
          <el-option label="未知" value="unknown" />
        </el-select>
        <el-button type="primary" @click="search">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>

      <div class="picker-actions">
        <el-button size="small" @click="selectCurrentPage">全选当前页</el-button>
        <el-button size="small" @click="selectAllFiltered">全选筛选结果</el-button>
        <el-button size="small" @click="clearSelection">清空已选</el-button>
        <span class="picker-count">已选 {{ tempIds.length }} 台</span>
      </div>

      <el-table
        v-loading="loading"
        :data="devices"
        border
        size="small"
        height="420"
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
        <el-table-column prop="status" label="状态" width="90" />
      </el-table>

      <div class="picker-pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[10, 20, 50, 100]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
      </div>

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

.picker-toolbar {
  display: grid;
  grid-template-columns: minmax(180px, 2fr) repeat(2, minmax(110px, 1fr)) auto auto;
  gap: 8px;
  margin-bottom: 8px;
}

.picker-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}

.picker-count {
  margin-left: auto;
  color: #606266;
  font-size: 13px;
}

.picker-pagination {
  display: flex;
  justify-content: flex-end;
  margin-top: 8px;
}

.mono {
  font-family: Consolas, Monaco, monospace;
}
</style>
