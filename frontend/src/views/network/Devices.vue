<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type UploadFile } from 'element-plus'
import { Plus, Refresh, RefreshLeft, Search, Upload } from '@element-plus/icons-vue'
import {
  createDhcpServer,
  createNetworkDevice,
  deleteDhcpServer,
  deleteNetworkDevice,
  exportNetworkData,
  getDhcpBusinessTypes,
  getDhcpCampuses,
  getDhcpServers,
  getErrorMessage,
  getNetworkDeviceBusinessTypes,
  getNetworkDevices,
  getNetworkLocations,
  getNetworkWifiNames,
  importNetworkData,
  updateDhcpServer,
  updateNetworkDevice
} from '../../api'
import MaskedPasswordInput from '../../components/MaskedPasswordInput.vue'
import type { DhcpServer, NetworkDevice, NetworkImportResult } from '../../types'
import { useTabQuery } from '../../utils/tabQuery'
import { useRealtime } from '../../utils/realtime'
import SearchInput from '../../components/SearchInput.vue'

interface DeviceForm {
  id: number | null
  name: string
  management_ip: string
  protocol: string
  ssh_port: number
  login_user: string
  login_password: string
  enable_password: string
  device_type: string
  brand_model: string
  location_tags: string[]
  // 可选 WiFi 名称（支持多个）：保存后汇总出现在工单申请 WiFi 名称下拉菜单
  wifi_names: string[]
  description: string
}

// 业务设备下发协议；选择协议时自动带出默认端口
const PROTOCOLS = [
  { value: 'ssh', label: 'SSH', port: 22 },
  { value: 'telnet', label: 'Telnet', port: 23 }
]

interface DhcpForm {
  id: number | null
  name: string
  ip: string
  login_user: string
  login_password: string
  model: string
  biz_type: string
  campus: string
  subnets: string[]
  description: string
}

const activeTab = useTabQuery<'device' | 'dhcp'>(['device', 'dhcp'], 'device')

// ---- 网络设备清单 ----
const devices = ref<NetworkDevice[]>([])
// 标签页数量：清单全部记录数，不受筛选条件影响
const deviceTotal = ref(0)
const devLoading = ref(false)
const devQuery = reactive({ keyword: '', device_type: '', location: '', wifi_name: '' })
const locationTags = ref<string[]>([])
const wifiNames = ref<string[]>([])
const deviceBizTypes = ref<string[]>([])
const devFormVisible = ref(false)
const devForm = reactive<DeviceForm>(emptyDeviceForm())
const saving = ref(false)
// 编辑时若原设备已配置密码，密码框仅显示星号掩码且不允许查看明文
const devHasLoginPassword = ref(false)
const devHasEnablePassword = ref(false)

// ---- DHCP 服务器清单 ----
const dhcpServers = ref<DhcpServer[]>([])
// 标签页数量：清单全部记录数，不受筛选条件影响
const dhcpTotal = ref(0)
const dhcpLoading = ref(false)
const dhcpQuery = reactive({ keyword: '', campus: '' })
const campuses = ref<string[]>([])
const dhcpBizTypes = ref<string[]>([])
const dhcpFormVisible = ref(false)
const dhcpForm = reactive<DhcpForm>(emptyDhcpForm())
const dhcpHasLoginPassword = ref(false)

// ---- 导入 ----
const importVisible = ref(false)
const importKind = ref<'devices' | 'dhcp-servers'>('devices')
const importFile = ref<File | null>(null)
const importFileName = ref('')
const importing = ref(false)
const importResult = ref<NetworkImportResult | null>(null)

function emptyDeviceForm(): DeviceForm {
  return {
    id: null,
    name: '',
    management_ip: '',
    protocol: 'ssh',
    ssh_port: 22,
    login_user: '',
    login_password: '',
    enable_password: '',
    device_type: '',
    brand_model: '',
    location_tags: [],
    wifi_names: [],
    description: ''
  }
}

function emptyDhcpForm(): DhcpForm {
  return {
    id: null,
    name: '',
    ip: '',
    login_user: '',
    login_password: '',
    model: '',
    biz_type: '',
    campus: '',
    subnets: [],
    description: ''
  }
}

async function loadDevices(showLoading = true) {
  if (showLoading) devLoading.value = true
  try {
    devices.value = await getNetworkDevices({ ...devQuery })
  } catch (error) {
    if (showLoading) {
      devices.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) devLoading.value = false
  }
}

function resetDeviceFilters() {
  devQuery.keyword = ''
  devQuery.device_type = ''
  devQuery.location = ''
  devQuery.wifi_name = ''
  loadDevices()
}

function resetDhcpFilters() {
  dhcpQuery.keyword = ''
  dhcpQuery.campus = ''
  loadDhcpServers()
}

function refreshActive(showLoading = true) {
  if (activeTab.value === 'device') return loadDevices(showLoading)
  return loadDhcpServers(showLoading)
}

async function loadDhcpServers(showLoading = true) {
  if (showLoading) dhcpLoading.value = true
  try {
    dhcpServers.value = await getDhcpServers({ ...dhcpQuery })
  } catch (error) {
    if (showLoading) {
      dhcpServers.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) dhcpLoading.value = false
  }
}

// 单独统计两类清单的总数，保证筛选时标签页数字仍为清单总量
async function loadCounts() {
  try {
    const [deviceList, dhcpList] = await Promise.all([
      getNetworkDevices(),
      getDhcpServers()
    ])
    deviceTotal.value = deviceList.length
    dhcpTotal.value = dhcpList.length
  } catch {
    // 统计失败时保留上一次的数量，不影响清单加载
  }
}

async function loadMeta() {
  try {
    const [locations, wifiOptions, deviceTypes, dhcpCampuses, dhcpTypes] = await Promise.all([
      getNetworkLocations(),
      getNetworkWifiNames(),
      getNetworkDeviceBusinessTypes(),
      getDhcpCampuses(),
      getDhcpBusinessTypes()
    ])
    locationTags.value = locations
    wifiNames.value = wifiOptions
    deviceBizTypes.value = deviceTypes
    campuses.value = dhcpCampuses
    dhcpBizTypes.value = dhcpTypes
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function openDeviceForm(row?: NetworkDevice) {
  devHasLoginPassword.value = Boolean(row?.has_password)
  devHasEnablePassword.value = Boolean(row?.has_enable_password)
  Object.assign(
    devForm,
    emptyDeviceForm(),
    row
      ? {
          id: row.id,
          name: row.name,
          management_ip: row.management_ip,
          protocol: row.protocol || 'ssh',
          ssh_port: row.ssh_port,
          login_user: row.login_user || '',
          login_password: '',
          enable_password: '',
          device_type: row.device_type || '',
          brand_model: row.brand_model || '',
          location_tags: [...(row.location_tags || [])],
          wifi_names: [...(row.wifi_names || [])],
          description: row.description || ''
        }
      : {}
  )
  devFormVisible.value = true
}

function handleProtocolChange(value: string) {
  const matched = PROTOCOLS.find((item) => item.value === value)
  if (matched) devForm.ssh_port = matched.port
}

async function saveDevice() {
  // 登录账号 / 登录密码 / 特权密码均为可选项，只校验业务必填字段
  if (!devForm.name.trim() || !devForm.management_ip.trim()) {
    ElMessage.warning('请填写设备名称与管理IP')
    return
  }
  if (!devForm.device_type.trim()) {
    ElMessage.warning('业务类型为必填项')
    return
  }
  if (!devForm.brand_model.trim()) {
    ElMessage.warning('品牌型号为必填项(需与命令模板的设备型号一致)')
    return
  }
  if (!devForm.location_tags.length) {
    ElMessage.warning('楼栋/位置标签为必填项')
    return
  }
  saving.value = true
  try {
    const payload = {
      name: devForm.name.trim(),
      management_ip: devForm.management_ip.trim(),
      protocol: devForm.protocol,
      ssh_port: Number(devForm.ssh_port),
      login_user: devForm.login_user.trim(),
      login_password: devForm.login_password,
      enable_password: devForm.enable_password,
      device_type: devForm.device_type.trim(),
      brand_model: devForm.brand_model.trim(),
      location_tags: devForm.location_tags,
      wifi_names: devForm.wifi_names.map((item) => item.trim()).filter(Boolean),
      description: devForm.description
    }
    if (devForm.id) {
      await updateNetworkDevice(devForm.id, payload)
    } else {
      await createNetworkDevice(payload)
    }
    ElMessage.success('保存成功')
    devFormVisible.value = false
    await Promise.all([loadDevices(), loadMeta()])
    loadCounts()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function removeDevice(row: NetworkDevice) {
  try {
    await ElMessageBox.confirm(
      `确认删除设备「${row.name}」? 删除后该设备将不再参与业务下发。`,
      '提示',
      { type: 'warning' }
    )
  } catch {
    return
  }
  try {
    await deleteNetworkDevice(row.id)
    ElMessage.success('删除成功')
    await Promise.all([loadDevices(), loadMeta()])
    loadCounts()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function openDhcpForm(row?: DhcpServer) {
  dhcpHasLoginPassword.value = Boolean(row?.has_password)
  Object.assign(
    dhcpForm,
    emptyDhcpForm(),
    row
      ? {
          ...row,
          login_password: '',
          subnets: [...(row.subnets || [])]
        }
      : {}
  )
  dhcpFormVisible.value = true
}

async function saveDhcpServer() {
  if (!dhcpForm.name.trim() || !dhcpForm.ip.trim()) {
    ElMessage.warning('名称与IP为必填项')
    return
  }
  if (!dhcpForm.model.trim()) {
    ElMessage.warning('设备型号为必填项(需与命令模板的设备型号一致)')
    return
  }
  if (!dhcpForm.biz_type.trim()) {
    ElMessage.warning('业务类型为必填项')
    return
  }
  if (!dhcpForm.campus.trim()) {
    ElMessage.warning('所属园区为必填项')
    return
  }
  if (!dhcpForm.subnets.length) {
    ElMessage.warning('网段掩码为必填项(如 192.168.1.0/24)')
    return
  }
  saving.value = true
  try {
    const payload = { ...dhcpForm }
    if (dhcpForm.id) {
      await updateDhcpServer(dhcpForm.id, payload)
    } else {
      await createDhcpServer(payload)
    }
    ElMessage.success('保存成功')
    dhcpFormVisible.value = false
    await Promise.all([loadDhcpServers(), loadMeta()])
    loadCounts()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function removeDhcpServer(row: DhcpServer) {
  try {
    await ElMessageBox.confirm(`确认删除DHCP服务器「${row.name}」?`, '提示', {
      type: 'warning'
    })
  } catch {
    return
  }
  try {
    await deleteDhcpServer(row.id)
    ElMessage.success('删除成功')
    await Promise.all([loadDhcpServers(), loadMeta()])
    loadCounts()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function openImport(kind: 'devices' | 'dhcp-servers') {
  importKind.value = kind
  importFile.value = null
  importFileName.value = ''
  importResult.value = null
  importVisible.value = true
}

function handleFileChange(uploadFile: UploadFile) {
  importFile.value = uploadFile?.raw || null
  importFileName.value = uploadFile?.name || ''
}

async function submitImport() {
  if (!importFile.value) {
    ElMessage.warning('请先选择文件')
    return
  }
  importing.value = true
  try {
    importResult.value = await importNetworkData(importKind.value, importFile.value)
    const result = importResult.value
    if (result.error_count) {
      ElMessage.warning(`导入完成：成功 ${result.success_count} 条，失败 ${result.error_count} 条`)
    } else {
      ElMessage.success(`导入完成: 成功 ${result.success_count} 条`)
    }
    await Promise.all([loadDevices(), loadDhcpServers(), loadMeta()])
    loadCounts()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    importing.value = false
  }
}

async function exportList(kind: 'devices' | 'dhcp-servers') {
  try {
    await exportNetworkData(kind)
    ElMessage.success('导出已开始')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

// 网络设备 / DHCP 服务器变化时由 SSE 推送静默刷新当前标签页与计数
useRealtime(
  'network',
  () => {
    refreshActive(false)
    loadCounts()
  },
  { debounceMs: 600 }
)

onMounted(() => {
  loadDevices()
  loadDhcpServers()
  loadMeta()
  loadCounts()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <!-- 单卡一体化面板：顶部全局工具栏 + 标签页清单 -->
    <div class="wb-panel">
      <!-- 标签页：网络设备清单 / DHCP服务器清单，页签在面板顶部，各页签内独立工具栏 -->
      <el-tabs v-model="activeTab" class="page-tabs">
        <el-tab-pane :label="`网络设备清单 (${deviceTotal})`" name="device">
          <!-- 页签工具栏：设备筛选与导入 / 导出 / 添加设备 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <SearchInput
                v-model="devQuery.keyword"
                class="wb-filter-search"
                placeholder="设备名称 / 管理IP"
                @search="loadDevices"
              />
              <el-select
                v-model="devQuery.device_type"
                class="wb-filter-select--wide"
                placeholder="业务类型"
                clearable
                filterable
                @change="loadDevices"
              >
                <el-option v-for="item in deviceBizTypes" :key="item" :label="item" :value="item" />
              </el-select>
              <el-select
                v-model="devQuery.location"
                class="wb-filter-select--wide"
                placeholder="楼栋/位置"
                clearable
                filterable
                @change="loadDevices"
              >
                <el-option v-for="item in locationTags" :key="item" :label="item" :value="item" />
              </el-select>
              <el-select
                v-model="devQuery.wifi_name"
                class="wb-filter-select--wide"
                placeholder="WiFi名称"
                clearable
                filterable
                @change="loadDevices"
              >
                <el-option v-for="item in wifiNames" :key="item" :label="item" :value="item" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="loadDevices">查询</el-button>
              <el-button :icon="RefreshLeft" @click="resetDeviceFilters">重置</el-button>
            </div>
            <div class="wb-actions">
              <el-button :icon="Refresh" @click="refreshActive">刷新</el-button>
              <!-- 导入 / 导出为辅助操作，统一使用默认按钮样式，仅主要操作使用 primary -->
              <el-button :icon="Upload" @click="openImport('devices')">导入</el-button>
              <el-button @click="exportList('devices')">导出</el-button>
              <el-button type="primary" :icon="Plus" @click="openDeviceForm()">添加设备</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内统一边框表格，无斑马纹 -->
          <div class="wb-table-wrap">
            <!-- 列宽压缩到 1440 视口全可见；操作列固定右侧，窄屏横向滚动时仍可直接操作 -->
            <el-table :data="devices" v-loading="devLoading" height="100%">
              <el-table-column prop="id" label="ID" width="54" />
              <el-table-column prop="name" label="设备名称" min-width="100" show-overflow-tooltip />
              <el-table-column prop="management_ip" label="管理IP" min-width="100" show-overflow-tooltip />
              <el-table-column label="协议" width="72" align="center">
                <template #default="{ row }">
                  {{ (row.protocol || 'ssh') === 'telnet' ? 'Telnet' : 'SSH' }}
                </template>
              </el-table-column>
              <el-table-column prop="ssh_port" label="端口" width="64" align="center" />
              <el-table-column prop="login_user" label="登录账号" min-width="80" show-overflow-tooltip />
              <el-table-column label="特权密码" width="84" align="center">
                <template #default="{ row }">
                  <el-tag v-if="row.has_enable_password" size="small" type="success">已配置</el-tag>
                  <span v-else class="muted">未配置</span>
                </template>
              </el-table-column>
              <el-table-column label="业务类型" width="92" align="center">
                <template #default="{ row }">
                  <el-tag v-if="row.device_type" size="small" type="info" class="tag-gap">
                    {{ row.device_type }}
                  </el-tag>
                  <span v-else>-</span>
                </template>
              </el-table-column>
              <el-table-column prop="brand_model" label="品牌型号" min-width="95" show-overflow-tooltip />
              <el-table-column label="楼栋/位置" min-width="105">
                <template #default="{ row }">
                  <el-tag
                    v-for="tag in row.location_tags || []"
                    :key="tag"
                    size="small"
                    type="info"
                    class="tag-gap"
                  >
                    {{ tag }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="WiFi名称" min-width="105">
                <template #default="{ row }">
                  <el-tag
                    v-for="wifi in row.wifi_names || []"
                    :key="wifi"
                    size="small"
                    type="info"
                    class="tag-gap"
                  >
                    {{ wifi }}
                  </el-tag>
                  <span v-if="!(row.wifi_names || []).length" class="muted">-</span>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="备注" min-width="82" show-overflow-tooltip />
              <!-- 操作列固定在右侧，宽表横向滚动时仍可直接操作 -->
            <el-table-column label="操作" width="92" align="center" fixed="right">
                <template #default="{ row }">
                  <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
                  <div class="row-actions row-actions--center">
                    <el-button link type="primary" size="small" @click="openDeviceForm(row)">编辑</el-button>
                    <el-button link type="danger" size="small" @click="removeDevice(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无数据" :image-size="72" />
              </template>
            </el-table>
          </div>
        </el-tab-pane>

        <el-tab-pane :label="`DHCP服务器清单 (${dhcpTotal})`" name="dhcp">
          <!-- 页签工具栏：DHCP 服务器筛选与导入 / 导出 / 添加服务器 -->
          <div class="wb-toolbar">
            <div class="wb-filters">
              <SearchInput
                v-model="dhcpQuery.keyword"
                class="wb-filter-search"
                placeholder="服务器名称 / IP"
                @search="loadDhcpServers"
              />
              <el-select
                v-model="dhcpQuery.campus"
                class="wb-filter-select--wide"
                placeholder="所属园区"
                clearable
                filterable
                @change="loadDhcpServers"
              >
                <el-option v-for="item in campuses" :key="item" :label="item" :value="item" />
              </el-select>
              <el-button type="primary" :icon="Search" @click="loadDhcpServers">查询</el-button>
              <el-button :icon="RefreshLeft" @click="resetDhcpFilters">重置</el-button>
            </div>
            <div class="wb-actions">
              <el-button :icon="Refresh" @click="refreshActive">刷新</el-button>
              <!-- 导入 / 导出为辅助操作，统一使用默认按钮样式，仅主要操作使用 primary -->
              <el-button :icon="Upload" @click="openImport('dhcp-servers')">导入</el-button>
              <el-button @click="exportList('dhcp-servers')">导出</el-button>
              <el-button type="primary" :icon="Plus" @click="openDhcpForm()">添加DHCP服务器</el-button>
            </div>
          </div>
          <!-- 数据区：单卡内统一边框表格，无斑马纹 -->
          <div class="wb-table-wrap">
            <el-table :data="dhcpServers" v-loading="dhcpLoading" height="100%">
              <el-table-column prop="id" label="ID" width="60" />
              <el-table-column prop="name" label="名称" min-width="130" show-overflow-tooltip />
              <el-table-column prop="ip" label="IP地址" min-width="120" show-overflow-tooltip />
              <el-table-column prop="login_user" label="登录账号" min-width="100" show-overflow-tooltip />
              <el-table-column prop="model" label="设备型号" min-width="130" show-overflow-tooltip />
              <el-table-column prop="biz_type" label="业务类型" width="95" align="center">
                <template #default="{ row }">
                  <el-tag v-if="row.biz_type" size="small" type="info" class="tag-gap">
                    {{ row.biz_type }}
                  </el-tag>
                  <span v-else>-</span>
                </template>
              </el-table-column>
              <el-table-column prop="campus" label="所属园区" min-width="110" show-overflow-tooltip />
              <el-table-column label="网段掩码" min-width="200">
                <template #default="{ row }">
                  <el-tag v-for="subnet in row.subnets || []" :key="subnet" size="small" class="tag-gap">
                    {{ subnet }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column prop="description" label="备注" min-width="120" show-overflow-tooltip />
              <!-- 操作列固定在右侧，宽表横向滚动时仍可直接操作 -->
            <el-table-column label="操作" width="110" align="center" fixed="right">
                <template #default="{ row }">
                  <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
                  <div class="row-actions row-actions--center">
                    <el-button link type="primary" size="small" @click="openDhcpForm(row)">编辑</el-button>
                    <el-button link type="danger" size="small" @click="removeDhcpServer(row)">删除</el-button>
                  </div>
                </template>
              </el-table-column>
              <template #empty>
                <el-empty description="暂无数据" :image-size="72" />
              </template>
            </el-table>
          </div>
        </el-tab-pane>
      </el-tabs>
    </div>

    <el-dialog
      v-model="devFormVisible"
      :title="devForm.id ? '编辑网络设备' : '添加网络设备'"
      width="720px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form :model="devForm" label-width="88px">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="设备名称" required>
              <el-input v-model="devForm.name" placeholder="例如：核心交换机-01" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="管理IP" required>
              <el-input v-model="devForm.management_ip" placeholder="如 10.0.0.10" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="协议">
              <el-select
                v-model="devForm.protocol"
                style="width: 100%"
                @change="handleProtocolChange"
              >
                <el-option
                  v-for="item in PROTOCOLS"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="端口">
              <el-input-number
                v-model="devForm.ssh_port"
                :min="1"
                :max="65535"
                controls-position="right"
                style="width: 100%"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="登录账号">
              <el-input v-model="devForm.login_user" placeholder="可选，远程执行凭据" autocomplete="off" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="登录密码">
              <MaskedPasswordInput
                v-model="devForm.login_password"
                autocomplete="new-password"
                :placeholder="
                  devForm.id
                    ? devHasLoginPassword
                      ? '********'
                      : '留空表示不修改原密码'
                    : '可选，远程执行凭据'
                "
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="特权密码">
              <MaskedPasswordInput
                v-model="devForm.enable_password"
                autocomplete="new-password"
                :placeholder="
                  devForm.id
                    ? devHasEnablePassword
                      ? '********'
                      : '留空表示不修改原密码'
                    : '可选，有值时先 enable 再下发'
                "
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="业务类型" required>
              <el-select
                v-model="devForm.device_type"
                filterable
                allow-create
                default-first-option
                style="width: 100%"
                placeholder="业务类型（如 OA）"
              >
                <el-option v-for="item in deviceBizTypes" :key="item" :label="item" :value="item" />
              </el-select>
              <!-- 完整匹配规则放在表单提示中，避免下拉占位文案被截断 -->
              <div class="form-tip">按 楼栋/位置 + 业务类型 匹配目标设备</div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="品牌型号" required>
              <el-input v-model="devForm.brand_model" placeholder="如 锐捷RG-S5760" />
              <div class="form-tip">需与命令模板设备型号一致</div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="楼栋/位置" required>
              <el-select
                v-model="devForm.location_tags"
                multiple
                filterable
                allow-create
                default-first-option
                style="width: 100%"
                placeholder="位置标签（如 A栋）"
              >
                <el-option v-for="item in locationTags" :key="item" :label="item" :value="item" />
              </el-select>
              <div class="form-tip">位置标签请全平台统一命名</div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="WiFi名称">
              <el-select
                v-model="devForm.wifi_names"
                multiple
                filterable
                allow-create
                default-first-option
                clearable
                style="width: 100%"
                placeholder="可选（可多选或输入）"
              >
                <el-option v-for="item in wifiNames" :key="item" :label="item" :value="item" />
              </el-select>
              <div class="form-tip">保存后同步到申请单 WiFi 下拉菜单</div>
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="备注">
              <el-input v-model="devForm.description" type="textarea" :rows="2" />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>
      <template #footer>
        <el-button @click="devFormVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveDevice">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="dhcpFormVisible"
      :title="dhcpForm.id ? '编辑DHCP服务器' : '添加DHCP服务器'"
      width="580px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form :model="dhcpForm" label-width="100px">
        <el-form-item label="名称" required>
          <el-input v-model="dhcpForm.name" />
        </el-form-item>
        <el-form-item label="IP地址" required>
          <el-input v-model="dhcpForm.ip" placeholder="DHCP服务器管理IP" />
        </el-form-item>
        <el-form-item label="登录账号">
          <el-input v-model="dhcpForm.login_user" placeholder="远程执行凭据（可选）" />
        </el-form-item>
        <el-form-item label="登录密码">
          <MaskedPasswordInput
            v-model="dhcpForm.login_password"
            :placeholder="
              dhcpForm.id
                ? dhcpHasLoginPassword
                  ? '********'
                  : '留空表示不修改原密码'
                : '远程执行凭据（可选）'
            "
          />
        </el-form-item>
        <el-form-item label="设备型号" required>
          <el-input v-model="dhcpForm.model" placeholder="如 Windows Server 2022" />
          <div class="form-tip">需与命令模板设备型号一致</div>
        </el-form-item>
        <el-form-item label="业务类型" required>
          <el-select
            v-model="dhcpForm.biz_type"
            filterable
            allow-create
            default-first-option
            style="width: 100%"
            placeholder="选择或输入业务类型"
          >
            <el-option v-for="item in dhcpBizTypes" :key="item" :label="item" :value="item" />
          </el-select>
          <div class="form-tip">按 所属园区 + 业务类型 匹配 DHCP 服务器</div>
        </el-form-item>
        <el-form-item label="所属园区" required>
          <el-input v-model="dhcpForm.campus" placeholder="如 总部园区" />
        </el-form-item>
        <el-form-item label="网段掩码" required>
          <el-select
            v-model="dhcpForm.subnets"
            multiple
            filterable
            allow-create
            default-first-option
            style="width: 100%"
            placeholder="输入网段如 192.168.1.0/24 后回车，可多选"
          >
            <el-option v-for="item in dhcpForm.subnets" :key="item" :label="item" :value="item" />
          </el-select>
          <div class="form-tip">提交时自动匹配 Scope ID</div>
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="dhcpForm.description" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="dhcpFormVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveDhcpServer">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="importVisible"
      title="导入清单"
      width="560px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        :title="
          importKind === 'devices'
            ? 'Excel/CSV 列: 设备名称、管理IP、协议(ssh/telnet，默认ssh)、端口(留空按协议默认22/23)、登录账号(可选)、登录密码(可选)、特权密码(可选)、业务类型(必填)、品牌型号(必填)、位置标签(逗号分隔)、WiFi名称(多个逗号分隔，可选)、备注'
            : 'Excel/CSV 列: 名称、IP地址、登录账号、登录密码、设备型号(必填)、业务类型(必填)、所属园区、网段掩码(逗号分隔)、备注'
        "
      />
      <el-upload
        :auto-upload="false"
        :limit="1"
        accept=".xlsx,.xls,.csv"
        :on-change="handleFileChange"
        :on-remove="() => { importFile = null; importFileName = '' }"
      >
        <el-button>选择文件</el-button>
        <template #tip>
          <div class="el-upload__tip">支持 Excel(.xlsx/.xls) 和 CSV；密码列请填写真实密码。</div>
        </template>
      </el-upload>
      <div v-if="importFileName" class="muted mt-8">已选择: {{ importFileName }}</div>
      <div v-if="importResult" style="margin-top: 12px">
        <el-alert
          :title="`成功 ${importResult.success_count} 条，失败 ${importResult.error_count} 条`"
          :type="importResult.error_count ? 'warning' : 'success'"
          :closable="false"
        />
        <div v-if="importResult.errors.length" class="import-errors">
          <div
            v-for="(err, index) in importResult.errors.slice(0, 20)"
            :key="`${err.row}-${index}`"
            class="error-row"
          >
            <strong>第{{ err.row }}行：</strong> {{ err.errors.join('；') }}
          </div>
        </div>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">关闭</el-button>
        <el-button type="primary" :loading="importing" :disabled="!importFile" @click="submitImport">
          开始导入
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>

.tag-gap {
  margin-right: 4px;
  margin-bottom: 2px;
}

/* 表单提示：补充说明不放在占位文案中，避免长文本被输入框截断 */
.form-tip {
  flex-basis: 100%;
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--el-text-color-secondary);
}

.import-errors {
  margin-top: 10px;
  max-height: 200px;
  overflow: auto;
}

.error-row {
  padding: 4px 6px;
  border-bottom: 1px solid #f0f0f0;
  font-size: 13px;
  color: var(--el-color-danger);
}
</style>
