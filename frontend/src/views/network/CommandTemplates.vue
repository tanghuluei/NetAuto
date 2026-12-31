<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createCommandTemplate,
  deleteCommandTemplate,
  getCommandTemplates,
  getDhcpServers,
  getErrorMessage,
  getNetworkDevices,
  updateCommandTemplate
} from '../../api'
import type { CommandTemplateItem, NetworkModule } from '../../types'
import { useRealtime } from '../../utils/realtime'

interface TemplateForm {
  name: string
  device_type: string
  business_type: NetworkModule | ''
  template_content: string
  model: string
  mac_format: string
  description: string
}

const loading = ref(false)
const saving = ref(false)
const templates = ref<CommandTemplateItem[]>([])
const filterBizType = ref<NetworkModule | ''>('')
const filterKeyword = ref('')
const dialogVisible = ref(false)
const editingId = ref<number | null>(null)
const networkModels = ref<string[]>([])
const dhcpModels = ref<string[]>([])

const BIZ_LABELS: Record<NetworkModule, string> = {
  mac_whitelist: 'MAC白名单',
  ip_binding: 'IP-MAC绑定',
  international: '国际网权限'
}

const NETWORK_MAC_FORMATS = ['xxxx.xxxx.xxxx', 'xxxx-xxxx-xxxx']

// 与后端 template_dsl.MODULE_VARIABLES 保持一致的 DSL 变量清单（用于编辑提示与前端预校验）
const TEMPLATE_VARIABLES: Record<NetworkModule, string[]> = {
  mac_whitelist: ['MAC', 'IP', '申请人', '事由', 'WIFI'],
  ip_binding: ['SERVER', 'SCOPE_ID', 'IP', 'MAC', '申请人', '事由'],
  international: ['MAC', '申请人', '事由', 'WIFI']
}
const CLI_FREE_TEXT_VARIABLES = ['申请人', '事由', 'WIFI']
const LEGACY_PLACEHOLDER_NAMES = ['MAC', 'IP', 'SERVER', 'SCOPE_ID', '申请人', '事由', 'WIFI']

// 检测旧版单花括号占位符（避免使用正则后行断言以兼容旧浏览器）
function hasLegacyPlaceholder(content: string): boolean {
  const regex = new RegExp(`\\{(?:${LEGACY_PLACEHOLDER_NAMES.join('|')})\\}`, 'g')
  let match: RegExpExecArray | null
  while ((match = regex.exec(content)) !== null) {
    const before = match.index > 0 ? content[match.index - 1] : ''
    const after = content[match.index + match[0].length] || ''
    if (before !== '{' && after !== '}') return true
  }
  return false
}

const form = reactive<TemplateForm>(emptyForm())

// IP-MAC绑定匹配 DHCP 服务器型号；MAC白名单/国际网匹配网络设备品牌型号
const modelOptions = computed(() =>
  form.business_type === 'ip_binding' ? dhcpModels.value : networkModels.value
)

// IP-MAC绑定固定 12 位无分隔格式；网络设备只支持思科/华为两种格式
const macFormatOptions = computed(() =>
  form.business_type === 'ip_binding'
    ? [{ label: 'xxxxxxxxxxxx（如 AABBCCDDEEFF）', value: 'xxxxxxxxxxxx' }]
    : [
        { label: 'xxxx.xxxx.xxxx（如 AABB.CCDD.EEFF）', value: 'xxxx.xxxx.xxxx' },
        { label: 'xxxx-xxxx-xxxx（如 AABB-CCDD-EEFF）', value: 'xxxx-xxxx-xxxx' }
      ]
)

// 当前申请类型的 DSL 变量与模板内容输入提示
const templateVariableTokens = computed(() =>
  form.business_type
    ? TEMPLATE_VARIABLES[form.business_type].map((name) => `{{${name}}}`)
    : []
)

const templatePlaceholder = computed(() => {
  if (!form.business_type) return '请先选择申请类型，再按双花括号语法编写模板'
  const variableText = TEMPLATE_VARIABLES[form.business_type]
    .map((name) => `{{${name}}}`)
    .join(' / ')
  let example = 'dot1x mac-auth whitelist add mac {{MAC}} ssid {{WIFI}} vlan 100\nremark {{申请人}}-{{事由}}'
  if (form.business_type === 'international') {
    example = 'ip access-list extended INTL_{{申请人}}\npermit ip host {{MAC}} any\nremark "国际网-{{WIFI}}-{{事由}}"'
  } else if (form.business_type === 'ip_binding') {
    example =
      'Add-DhcpServerv4Reservation -ComputerName {{SERVER}} -ScopeId {{SCOPE_ID}} -IPAddress {{IP}} -ClientId {{MAC}} -Name "{{申请人}}" -Description "{{申请人}}-{{事由}}"'
  }
  return `使用双花括号占位符，例如:\n${example}\n可用变量：${variableText}`
})

// 粗略扫描 PowerShell 单引号字符串区间（处理 '' 转义），与后端校验规则保持一致
function findSingleQuotedRanges(content: string): Array<[number, number]> {
  const ranges: Array<[number, number]> = []
  let index = 0
  while (index < content.length) {
    const char = content[index]
    if (char === '#') {
      const newline = content.indexOf('\n', index)
      if (newline === -1) break
      index = newline + 1
      continue
    }
    if (char === "'") {
      const start = index
      index += 1
      while (index < content.length) {
        if (content[index] === "'") {
          if (content[index + 1] === "'") {
            index += 2
            continue
          }
          index += 1
          ranges.push([start, index])
          break
        }
        index += 1
      }
      if (ranges.length === 0 || ranges[ranges.length - 1][0] !== start) {
        ranges.push([start, content.length])
      }
      continue
    }
    if (char === '"') {
      index += 1
      while (index < content.length) {
        if (content[index] === '`' && index + 1 < content.length) {
          index += 2
          continue
        }
        if (content[index] === '"') {
          index += 1
          if (content[index] === '"') {
            index += 1
            continue
          }
          break
        }
        index += 1
      }
      continue
    }
    index += 1
  }
  return ranges
}

// 前端预校验模板 DSL（最终以后端保存接口校验为准）
function validateTemplateDsl(content: string, bizType: NetworkModule | ''): string {
  if (!content.trim()) return '模板内容不能为空'
  if (!bizType) return '请选择申请类型'
  if (hasLegacyPlaceholder(content)) {
    return '检测到旧版单花括号占位符，请改为 DSL 双花括号语法，如 {{MAC}}'
  }
  const allowed = TEMPLATE_VARIABLES[bizType]
  const tokens: Array<{ name: string; start: number }> = []
  let index = 0
  while (index < content.length) {
    if (content.startsWith('{{', index)) {
      const close = content.indexOf('}}', index + 2)
      if (close === -1) return '存在未闭合的 {{ 占位符，请使用 {{变量名}} 形式'
      const rawName = content.slice(index + 2, close)
      const name = rawName.trim()
      if (!name || /[{}]/.test(rawName) || /[\r\n]/.test(rawName)) {
        return '占位符格式错误，请使用 {{变量名}} 形式'
      }
      if (!allowed.includes(name)) {
        return `当前申请类型不支持变量 {{${name}}}，可用变量：${allowed
          .map((item) => `{{${item}}}`)
          .join(' / ')}`
      }
      tokens.push({ name, start: index })
      index = close + 2
      continue
    }
    index += 1
  }
  if (bizType === 'ip_binding') {
    const singleRanges = findSingleQuotedRanges(content)
    for (const token of tokens) {
      if (singleRanges.some(([start, end]) => start <= token.start && token.start < end)) {
        return `PowerShell 模板占位符 {{${token.name}}} 不能放在单引号字符串内，请改用双引号或不加引号`
      }
    }
  } else {
    for (const token of tokens) {
      if (!CLI_FREE_TEXT_VARIABLES.includes(token.name)) continue
      const lineStart =
        Math.max(content.lastIndexOf('\n', token.start - 1), content.lastIndexOf('\r', token.start - 1)) + 1
      if (!content.slice(lineStart, token.start).trim()) {
        const line = content.slice(0, token.start).split(/\r\n|\r|\n/).length
        return `模板第 ${line} 行自由文本占位符 {{${token.name}}} 前必须有命令关键字（不能位于行首）`
      }
    }
  }
  return ''
}

function emptyForm(): TemplateForm {
  return {
    name: '',
    device_type: '',
    business_type: '',
    template_content: '',
    model: '',
    mac_format: 'xxxx.xxxx.xxxx',
    description: ''
  }
}

function applyBizTypeMacFormat(bizType: NetworkModule | '') {
  if (bizType === 'ip_binding') {
    form.mac_format = 'xxxxxxxxxxxx'
  } else if (!NETWORK_MAC_FORMATS.includes(form.mac_format)) {
    form.mac_format = 'xxxx.xxxx.xxxx'
  }
}

watch(
  () => form.business_type,
  (value) => applyBizTypeMacFormat(value)
)

async function loadTemplates(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    templates.value = await getCommandTemplates({
      business_type: filterBizType.value || undefined,
      q: filterKeyword.value || undefined
    })
  } catch (error) {
    if (showLoading) {
      templates.value = []
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

function resetFilters() {
  filterKeyword.value = ''
  filterBizType.value = ''
  loadTemplates()
}

async function loadDeviceModels() {
  try {
    const [devices, servers] = await Promise.all([getNetworkDevices(), getDhcpServers()])
    const net = new Set<string>()
    for (const item of devices) {
      if (item.brand_model) net.add(item.brand_model)
    }
    networkModels.value = [...net]
    const dhcp = new Set<string>()
    for (const item of servers) {
      if (item.model) dhcp.add(item.model)
    }
    dhcpModels.value = [...dhcp]
  } catch {
    // 型号下拉仅用于辅助选择，加载失败不阻塞模板编辑
  }
}

function openDialog(template?: CommandTemplateItem) {
  editingId.value = template?.id ?? null
  Object.assign(
    form,
    template
      ? {
          name: template.name,
          device_type: template.device_type,
          business_type: template.business_type,
          template_content: template.template_content,
          model: template.model || '',
          mac_format: template.mac_format || 'xxxx.xxxx.xxxx',
          description: template.description || ''
        }
      : emptyForm()
  )
  applyBizTypeMacFormat(form.business_type)
  dialogVisible.value = true
}

async function saveTemplate() {
  if (!form.name.trim() || !form.device_type || !form.business_type || !form.template_content.trim()) {
    ElMessage.warning('请填写模板名称、命令类型、申请类型与模板内容')
    return
  }
  if (!form.model.trim()) {
    ElMessage.warning('设备型号为必填项（需与设备清单的品牌型号/DHCP服务器型号一致）')
    return
  }
  if (!form.mac_format) {
    ElMessage.warning('MAC格式为必填项')
    return
  }
  const dslError = validateTemplateDsl(form.template_content, form.business_type)
  if (dslError) {
    ElMessage.warning(dslError)
    return
  }
  saving.value = true
  try {
    if (editingId.value) {
      await updateCommandTemplate(editingId.value, { ...form })
      ElMessage.success('模板更新成功')
    } else {
      await createCommandTemplate({ ...form })
      ElMessage.success('模板创建成功')
    }
    dialogVisible.value = false
    await Promise.all([loadTemplates(), loadDeviceModels()])
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function removeTemplate(id: number) {
  try {
    await deleteCommandTemplate(id)
    ElMessage.success('模板已删除')
    await loadTemplates()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  }
}

// 网络命令模板 / 设备型号台账变化时由 SSE 推送静默刷新列表与型号选项
useRealtime(
  'network',
  () => {
    loadTemplates(false)
    loadDeviceModels()
  },
  { debounceMs: 600 }
)

onMounted(() => {
  loadTemplates()
  loadDeviceModels()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <!-- 单卡一体化面板：工具栏 / 表格 -->
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-input
            v-model="filterKeyword"
            class="wb-filter-search"
            placeholder="搜索模板名称 / 描述 / 型号"
            clearable
            :prefix-icon="Search"
            @keyup.enter="loadTemplates"
            @clear="loadTemplates"
          />
          <el-select
            v-model="filterBizType"
            placeholder="申请类型"
            clearable
            @change="loadTemplates"
          >
            <el-option label="MAC白名单" value="mac_whitelist" />
            <el-option label="IP-MAC绑定" value="ip_binding" />
            <el-option label="国际网权限" value="international" />
          </el-select>
          <el-button type="primary" :icon="Search" @click="loadTemplates">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadTemplates">刷新</el-button>
          <el-button type="primary" :icon="Plus" @click="openDialog()">新增模板</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹 -->
      <div class="wb-table-wrap">
        <el-table :data="templates" v-loading="loading" height="100%">
          <el-table-column prop="name" label="模板名称" min-width="130" show-overflow-tooltip />
          <el-table-column prop="device_type" label="命令类型" width="85" align="center">
          <template #default="{ row }">
            <el-tag v-if="row.device_type === 'deploy'" size="small" type="success">下发</el-tag>
            <el-tag v-else-if="row.device_type === 'undo'" size="small" type="danger">撤销</el-tag>
            <span v-else>-</span>
          </template>
          </el-table-column>
          <!-- 申请类型列宽覆盖“IP-MAC绑定”等标签，避免标签被单元格省略号裁切 -->
          <el-table-column prop="business_type" label="申请类型" width="130">
          <template #default="{ row }">
            <el-tag v-if="row.business_type" size="small" type="info" class="tag-gap">
              {{ BIZ_LABELS[row.business_type as NetworkModule] || row.business_type }}
            </el-tag>
            <span v-else>-</span>
          </template>
          </el-table-column>
          <el-table-column prop="model" label="设备型号" width="140" show-overflow-tooltip>
          <template #default="{ row }">{{ row.model || '-' }}</template>
          </el-table-column>
          <el-table-column prop="mac_format" label="MAC格式" width="140" show-overflow-tooltip>
          <template #default="{ row }">{{ row.mac_format || '-' }}</template>
          </el-table-column>
          <el-table-column
          prop="template_content"
          label="模板内容"
          min-width="260"
          show-overflow-tooltip
          >
          <template #default="{ row }">
            <code class="template-content">{{ row.template_content }}</code>
          </template>
          </el-table-column>
          <el-table-column prop="description" label="备注" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.description || '-' }}</template>
          </el-table-column>
          <el-table-column label="操作" width="110" align="center">
          <template #default="{ row }">
            <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
            <div class="row-actions">
              <el-button link type="primary" size="small" @click="openDialog(row)">编辑</el-button>
              <el-popconfirm
                title="确定删除此模板?"
                width="200"
                @confirm="removeTemplate(row.id)"
              >
                <template #reference>
                  <el-button link type="danger" size="small">删除</el-button>
                </template>
              </el-popconfirm>
            </div>
          </template>
          </el-table-column>
          <template #empty>
            <el-empty description="暂无数据" :image-size="72" />
          </template>
        </el-table>
      </div>
    </div>

    <el-dialog
      v-model="dialogVisible"
      :title="editingId ? '编辑命令模板' : '新增命令模板'"
      width="760px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form :model="form" label-width="90px">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="模板名称" required>
              <el-input v-model="form.name" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="命令类型" required>
              <el-select
                v-model="form.device_type"
                placeholder="请选择命令类型"
                style="width: 100%"
              >
                <el-option label="下发（关联申请单的申请下发）" value="deploy" />
                <el-option label="撤销（关联申请单的独立撤销）" value="undo" />
              </el-select>
              <!-- 完整说明放在表单提示中，避免下拉占位文案被截断 -->
              <div class="form-tip">业务下发选择「下发」，删除已生效工单时自动下发「撤销」</div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="申请类型" required>
              <el-select v-model="form.business_type" style="width: 100%">
                <el-option label="MAC白名单" value="mac_whitelist" />
                <el-option label="IP-MAC绑定" value="ip_binding" />
                <el-option label="国际网权限" value="international" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="设备型号" required>
              <el-select
                v-model="form.model"
                filterable
                allow-create
                default-first-option
                style="width: 100%"
                placeholder="选择或输入设备型号"
              >
                <el-option v-for="item in modelOptions" :key="item" :label="item" :value="item" />
              </el-select>
              <div class="form-tip">需与设备清单一致，仅匹配申请类型对应型号的设备</div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="MAC格式" required>
              <el-select
                v-model="form.mac_format"
                placeholder="请选择 MAC 格式"
                style="width: 100%"
              >
                <el-option
                  v-for="option in macFormatOptions"
                  :key="option.value"
                  :label="option.label"
                  :value="option.value"
                />
              </el-select>
              <div class="form-tip">申请单中的 MAC 将按此格式自动转换后渲染到命令变量 <code v-pre>{{MAC}}</code></div>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="备注">
              <el-input
                v-model="form.description"
                type="textarea"
                :rows="2"
                placeholder="模板用途、注意事项等"
              />
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="模板内容" required>
              <el-input
                v-model="form.template_content"
                type="textarea"
                :rows="12"
                :placeholder="templatePlaceholder"
              />
              <div class="request-field-tip dsl-hint">
                <div>占位符必须使用双花括号语法，保存时会校验语法、变量范围与引号规则。</div>
                <div class="dsl-vars">
                  <span>当前申请类型可用变量：</span>
                  <code v-for="item in templateVariableTokens" :key="item">{{ item }}</code>
                </div>
                <div v-if="form.business_type === 'ip_binding'">
                  PowerShell 模板中占位符请放在双引号内或不加引号，禁止放在单引号字符串内；变量值通过参数安全传入，不会拼接进脚本。
                </div>
                <div v-else>
                  自由文本变量不能位于命令行首；变量值仅允许单行中英文、数字与常见安全符号，禁止换行与 CLI 元字符。
                </div>
              </div>
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveTemplate">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* 行操作按钮紧凑排列，统一使用 gap 控制间距；popconfirm 引用按钮作为同一行子项参与排列 */
.row-actions {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  white-space: nowrap;
}

.row-actions .el-button {
  height: auto;
  margin-left: 0 !important;
  padding: 0;
  font-size: 13px;
}

.row-actions :deep(.el-popconfirm) {
  display: inline-flex;
}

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

.template-content {
  font-size: 12px;
  color: var(--el-text-color-regular);
}

.dsl-hint {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.dsl-vars {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}

.dsl-vars code {
  padding: 0 4px;
  border-radius: 4px;
  background: var(--el-fill-color-light);
  color: var(--el-color-primary);
  font-size: 12px;
}
</style>
