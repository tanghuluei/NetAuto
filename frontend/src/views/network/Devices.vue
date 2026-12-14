<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Plus, Refresh, Search, Upload } from '@element-plus/icons-vue'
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
  importNetworkData,
  updateDhcpServer,
  updateNetworkDevice
} from '../../api'
import type { DhcpServer, NetworkDevice, NetworkImportResult } from '../../types'

interface DeviceForm {
  id: number | null
  name: string
  management_ip: string
  ssh_port: number
  login_user: string
  login_password: string
  device_type: string
  brand_model: string
  location_tags: string[]
  description: string
}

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

const activeTab = ref('device')

// ---- 网络设备清单 ----
const devices = ref<NetworkDevice[]>([])
const devLoading = ref(false)
const devQuery = reactive({ keyword: '', device_type: '', location: '' })
const locationTags = ref<string[]>([])
const deviceBizTypes = ref<string[]>([])
const devFormVisible = ref(false)
const devForm = reactive<DeviceForm>(emptyDeviceForm())
const saving = ref(false)

// ---- DHCP 服务器清单 ----
const dhcpServers = ref<DhcpServer[]>([])
const dhcpLoading = ref(false)
const dhcpQuery = reactive({ keyword: '', campus: '' })
const campuses = ref<string[]>([])
const dhcpBizTypes = ref<string[]>([])
const dhcpFormVisible = ref(false)
const dhcpForm = reactive<DhcpForm>(emptyDhcpForm())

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
    ssh_port: 22,
    login_user: '',
    login_password: '',
    device_type: '',
    brand_model: '',
    location_tags: [],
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

async function loadDevices() {
  devLoading.value = true
  try {
    devices.value = await getNetworkDevices({ ...devQuery })
  } catch (error) {
    devices.value = []
    ElMessage.error(getErrorMessage(error))
  } finally {
    devLoading.value = false
  }
}

async function loadDhcpServers() {
  dhcpLoading.value = true
  try {
    dhcpServers.value = await getDhcpServers({ ...dhcpQuery })
  } catch (error) {
    dhcpServers.value = []
    ElMessage.error(getErrorMessage(error))
  } finally {
    dhcpLoading.value = false
  }
}

async function loadMeta() {
  try {
    const [locations, deviceTypes, dhcpCampuses, dhcpTypes] = await Promise.all([
      getNetworkLocations(),
      getNetworkDeviceBusinessTypes(),
      getDhcpCampuses(),
      getDhcpBusinessTypes()
    ])
    locationTags.value = locations
    deviceBizTypes.value = deviceTypes
    campuses.value = dhcpCampuses
    dhcpBizTypes.value = dhcpTypes
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function openDeviceForm(row?: NetworkDevice) {
  Object.assign(
    devForm,
    emptyDeviceForm(),
    row
      ? {
          ...row,
          login_password: '',
          location_tags: [...(row.location_tags || [])]
        }
      : {}
  )
  devFormVisible.value = true
}

async function saveDevice() {
  if (!devForm.name.trim() || !devForm.management_ip.trim() || !devForm.login_user.trim()) {
    ElMessage.warning('请填写设备名称、管理IP与登录账号')
    return
  }
  if (!devForm.id && !devForm.login_password) {
    ElMessage.warning('新增设备时必须填写登录密码')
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
    const payload = { ...devForm }
    if (devForm.id) {
      await updateNetworkDevice(devForm.id, payload)
    } else {
      await createNetworkDevice(payload)
    }
    ElMessage.success('保存成功')
    devFormVisible.value = false
    await Promise.all([loadDevices(), loadMeta()])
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
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

function openDhcpForm(row?: DhcpServer) {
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

function handleFileChange(uploadFile: any) {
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
      ElMessage.warning(`导入完成: 成功 ${result.success_count} 条, 失败 ${result.error_count} 条`)
    } else {
      ElMessage.success(`导入完成: 成功 ${result.success_count} 条`)
    }
    await Promise.all([loadDevices(), loadDhcpServers(), loadMeta()])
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

onMounted(() => {
  loadDevices()
  loadDhcpServers()
  loadMeta()
})
</script>

<template>
  <div class="page">
    <el-tabs v-model="activeTab">
      <el-tab-pane label="网络设备清单" name="device">
        <el-card shadow="never">
          <template #header>
            <div class="card-header">
              <span>网络设备清单</span>
              <div class="header-actions">
                <el-input
                  v-model="devQuery.keyword"
                  placeholder="设备名称 / 管理IP"
                  clearable
                  :prefix-icon="Search"
                  style="width: 180px"
                  @keyup.enter="loadDevices"
                  @clear="loadDevices"
                />
                <el-select
                  v-model="devQuery.device_type"
                  placeholder="业务类型"
                  clearable
                  filterable
                  style="width: 130px"
                  @change="loadDevices"
                >
                  <el-option v-for="item in deviceBizTypes" :key="item" :label="item" :value="item" />
                </el-select>
                <el-select
                  v-model="devQuery.location"
                  placeholder="楼栋/位置"
                  clearable
                  filterable
                  style="width: 140px"
                  @change="loadDevices"
                >
                  <el-option v-for="item in locationTags" :key="item" :label="item" :value="item" />
                </el-select>
                <el-button type="primary" plain :icon="Search" @click="loadDevices">查询</el-button>
                <el-button type="primary" :icon="Plus" @click="openDeviceForm()">添加设备</el-button>
                <el-button type="warning" plain :icon="Upload" @click="openImport('devices')">导入</el-button>
                <el-button type="success" plain @click="exportList('devices')">导出</el-button>
              </div>
            </div>
          </template>
          <el-table :data="devices" v-loading="devLoading" size="small" border stripe>
            <el-table-column prop="id" label="ID" width="60" />
            <el-table-column prop="name" label="设备名称" min-width="130" show-overflow-tooltip />
            <el-table-column prop="management_ip" label="管理IP" min-width="120" show-overflow-tooltip />
            <el-table-column prop="ssh_port" label="SSH端口" width="85" align="center" />
            <el-table-column prop="login_user" label="登录账号" min-width="100" show-overflow-tooltip />
            <el-table-column label="业务类型" width="95" align="center">
              <template #default="{ row }">
                <el-tag v-if="row.device_type" size="small">{{ row.device_type }}</el-tag>
                <span v-else>-</span>
              </template>
            </el-table-column>
            <el-table-column prop="brand_model" label="品牌型号" min-width="120" show-overflow-tooltip />
            <el-table-column label="楼栋/位置" min-width="150">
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
            <el-table-column prop="description" label="备注" min-width="120" show-overflow-tooltip />
            <el-table-column label="操作" width="110" fixed="right" align="center">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="openDeviceForm(row)">编辑</el-button>
                <el-button link type="danger" size="small" @click="removeDevice(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>

      <el-tab-pane label="DHCP服务器清单" name="dhcp">
        <el-card shadow="never">
          <template #header>
            <div class="card-header">
              <span>DHCP服务器清单</span>
              <div class="header-actions">
                <el-input
                  v-model="dhcpQuery.keyword"
                  placeholder="服务器名称 / IP"
                  clearable
                  :prefix-icon="Search"
                  style="width: 180px"
                  @keyup.enter="loadDhcpServers"
                  @clear="loadDhcpServers"
                />
                <el-select
                  v-model="dhcpQuery.campus"
                  placeholder="所属园区"
                  clearable
                  style="width: 140px"
                  @change="loadDhcpServers"
                >
                  <el-option v-for="item in campuses" :key="item" :label="item" :value="item" />
                </el-select>
                <el-button type="primary" plain :icon="Search" @click="loadDhcpServers">查询</el-button>
                <el-button type="primary" :icon="Plus" @click="openDhcpForm()">添加DHCP服务器</el-button>
                <el-button type="warning" plain :icon="Upload" @click="openImport('dhcp-servers')">导入</el-button>
                <el-button type="success" plain @click="exportList('dhcp-servers')">导出</el-button>
              </div>
            </div>
          </template>
          <el-table :data="dhcpServers" v-loading="dhcpLoading" size="small" border stripe>
            <el-table-column prop="id" label="ID" width="60" />
            <el-table-column prop="name" label="名称" min-width="130" show-overflow-tooltip />
            <el-table-column prop="ip" label="IP地址" min-width="120" show-overflow-tooltip />
            <el-table-column prop="login_user" label="登录账号" min-width="100" show-overflow-tooltip />
            <el-table-column prop="model" label="设备型号" min-width="130" show-overflow-tooltip />
            <el-table-column prop="biz_type" label="业务类型" width="95" align="center" />
            <el-table-column prop="campus" label="所属园区" min-width="110" show-overflow-tooltip />
            <el-table-column label="网段掩码" min-width="200">
              <template #default="{ row }">
                <el-tag v-for="subnet in row.subnets || []" :key="subnet" size="small" class="tag-gap">
                  {{ subnet }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column prop="description" label="备注" min-width="120" show-overflow-tooltip />
            <el-table-column label="操作" width="110" fixed="right" align="center">
              <template #default="{ row }">
                <el-button link type="primary" size="small" @click="openDhcpForm(row)">编辑</el-button>
                <el-button link type="danger" size="small" @click="removeDhcpServer(row)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <el-dialog
      v-model="devFormVisible"
      :title="devForm.id ? '编辑网络设备' : '添加网络设备'"
      width="580px"
      destroy-on-close
    >
      <el-form :model="devForm" label-width="100px">
        <el-form-item label="设备名称" required>
          <el-input v-model="devForm.name" />
        </el-form-item>
        <el-form-item label="管理IP" required>
          <el-input v-model="devForm.management_ip" placeholder="如 10.0.0.10" />
        </el-form-item>
        <el-form-item label="SSH端口" required>
          <el-input-number v-model="devForm.ssh_port" :min="1" :max="65535" />
        </el-form-item>
        <el-form-item label="登录账号" required>
          <el-input v-model="devForm.login_user" />
        </el-form-item>
        <el-form-item label="登录密码" :required="!devForm.id">
          <el-input
            v-model="devForm.login_password"
            type="password"
            show-password
            :placeholder="devForm.id ? '留空表示不修改原密码' : '请输入设备登录密码'"
          />
        </el-form-item>
        <el-form-item label="业务类型" required>
          <el-select
            v-model="devForm.device_type"
            filterable
            allow-create
            default-first-option
            style="width: 100%"
            placeholder="选择或输入业务类型（OA/MES等）"
          >
            <el-option v-for="item in deviceBizTypes" :key="item" :label="item" :value="item" />
          </el-select>
          <div class="form-hint">业务下发时按 楼栋/位置 + 业务类型 匹配目标设备。</div>
        </el-form-item>
        <el-form-item label="品牌型号" required>
          <el-input v-model="devForm.brand_model" placeholder="如 锐捷RG-S5760，需与命令模板的设备型号一致" />
        </el-form-item>
        <el-form-item label="楼栋/位置" required>
          <el-select
            v-model="devForm.location_tags"
            multiple
            filterable
            allow-create
            default-first-option
            style="width: 100%"
            placeholder="选择或输入位置标签（如 A栋）"
          >
            <el-option v-for="item in locationTags" :key="item" :label="item" :value="item" />
          </el-select>
          <div class="form-hint">位置标签用于业务下发时按楼栋解析设备，请全平台统一命名。</div>
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="devForm.description" type="textarea" :rows="2" />
        </el-form-item>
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
      destroy-on-close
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
          <el-input
            v-model="dhcpForm.login_password"
            type="password"
            show-password
            :placeholder="dhcpForm.id ? '留空表示不修改原密码' : '远程执行凭据（可选）'"
          />
        </el-form-item>
        <el-form-item label="设备型号" required>
          <el-input v-model="dhcpForm.model" placeholder="如 Windows Server 2022，需与命令模板设备型号一致" />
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
          <div class="form-hint">IP-MAC绑定下发时按 所属园区 + 业务类型 匹配DHCP服务器。</div>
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
            placeholder="输入网段如 192.168.1.0/24 后回车"
          >
            <el-option v-for="item in dhcpForm.subnets" :key="item" :label="item" :value="item" />
          </el-select>
          <div class="form-hint">可多个。IP绑定提交时按网段自动匹配 DHCP 服务器与 Scope ID。</div>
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

    <el-dialog v-model="importVisible" title="导入清单" width="560px" destroy-on-close>
      <el-alert
        type="info"
        :closable="false"
        style="margin-bottom: 12px"
        :title="
          importKind === 'devices'
            ? 'Excel/CSV 列: 设备名称、管理IP、SSH端口、登录账号、登录密码、业务类型(必填)、品牌型号(必填)、位置标签(逗号分隔)、备注'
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
          :title="`成功 ${importResult.success_count} 条, 失败 ${importResult.error_count} 条`"
          :type="importResult.error_count ? 'warning' : 'success'"
          :closable="false"
        />
        <div v-if="importResult.errors.length" class="import-errors">
          <div v-for="(err, index) in importResult.errors.slice(0, 20)" :key="index" class="error-row">
            <strong>第{{ err.row }}行:</strong> {{ err.errors.join('; ') }}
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
.card-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.header-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.tag-gap {
  margin-right: 4px;
  margin-bottom: 2px;
}

.form-hint {
  color: #909399;
  font-size: 12px;
  line-height: 1.4;
  margin-top: 4px;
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
  color: #f56c6c;
}
</style>
