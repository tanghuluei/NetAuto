<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { DocumentCopy, Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createTemplate,
  deleteTemplate,
  generateTemplate,
  getErrorMessage,
  getTemplate,
  getTemplates,
  getVendors,
  renderTemplate,
  updateTemplate
} from '../api'
import {
  formatTime,
  type TemplateDetail,
  type TemplateItem,
  type Vendor
} from '../types'
import { readPageSize, savePageSize } from '../utils/pageSize'

const loading = ref(false)
const templates = ref<TemplateItem[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('templates', 20))
const filters = reactive({ q: '', vendor: '' })
const vendors = ref<Vendor[]>([])

const createVisible = ref(false)
const createSaving = ref(false)
const createFormRef = ref<FormInstance>()
const createForm = reactive({
  name: '',
  vendor: '',
  body: ''
})

const createRules: FormRules = {
  name: [{ required: true, message: '请输入模板名称', trigger: 'blur' }],
  vendor: [{ required: true, message: '请选择厂商', trigger: 'change' }],
  body: [{ required: true, message: '请输入模板内容', trigger: 'blur' }]
}

const editVisible = ref(false)
const editSaving = ref(false)
const editFormRef = ref<FormInstance>()
const editForm = reactive({
  id: null as number | null,
  name: '',
  vendor: '',
  body: ''
})

const editRules: FormRules = {
  name: [{ required: true, message: '请输入模板名称', trigger: 'blur' }],
  vendor: [{ required: true, message: '请选择厂商', trigger: 'change' }]
}

const renderVisible = ref(false)
const renderLoading = ref(false)
const renderLoadingId = ref<number | null>(null)
const renderTemplateId = ref<number | null>(null)
const renderTemplateName = ref('')
const renderDetail = ref<TemplateDetail | null>(null)
const renderForm = reactive({
  version_id: undefined as number | undefined,
  values: {} as Record<string, string>
})
const renderVariableNames = computed(() => renderDetail.value?.variables || [])
const renderListVariables = computed(
  () => new Set(renderDetail.value?.list_variables || [])
)
const rendering = ref(false)
const generating = ref(false)
const rendered = ref('')

// 变量输入默认每行 4 个；窄屏时由 CSS 自动折行
const variableColumns = computed(() => 4)

const variableGridStyle = computed(() => ({
  gridTemplateColumns: `repeat(${variableColumns.value}, minmax(0, 1fr))`
}))

async function loadTemplates() {
  loading.value = true
  try {
    const params: Record<string, any> = {
      page: page.value,
      page_size: pageSize.value
    }
    if (filters.q.trim()) params.q = filters.q.trim()
    if (filters.vendor) params.vendor = filters.vendor

    const result = await getTemplates(params)
    templates.value = result.items
    total.value = result.total
  } catch (error) {
    templates.value = []
    total.value = 0
    ElMessage.error(getErrorMessage(error))
  } finally {
    loading.value = false
  }
}

async function loadVendors() {
  try {
    vendors.value = await getVendors()
  } catch (error) {
    ElMessage.error(`厂商列表加载失败：${getErrorMessage(error)}`)
  }
}

function search() {
  page.value = 1
  loadTemplates()
}

function resetFilters() {
  filters.q = ''
  filters.vendor = ''
  page.value = 1
  loadTemplates()
}

function handlePageChange(value: number) {
  page.value = value
  loadTemplates()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('templates', value)
  page.value = 1
  loadTemplates()
}

function openCreate() {
  Object.assign(createForm, {
    name: '',
    vendor: '',
    body: ''
  })
  createVisible.value = true
  createFormRef.value?.clearValidate()
}

async function submitCreate() {
  if (!createFormRef.value || createSaving.value) return
  try {
    await createFormRef.value.validate()
  } catch {
    return
  }

  createSaving.value = true
  try {
    await createTemplate({
      name: createForm.name.trim(),
      vendor: createForm.vendor,
      body: createForm.body
    })
    ElMessage.success('模板创建成功')
    createVisible.value = false
    page.value = 1
    loadTemplates()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    createSaving.value = false
  }
}

async function openEdit(row: TemplateItem) {
  let body = row.body || ''
  try {
    const detail = await getTemplate(row.id)
    body = detail.body || ''
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
    return
  }
  Object.assign(editForm, {
    id: row.id,
    name: row.name,
    vendor: row.vendor,
    body
  })
  editVisible.value = true
  editFormRef.value?.clearValidate()
}

async function submitEdit() {
  if (!editFormRef.value || !editForm.id || editSaving.value) return
  try {
    await editFormRef.value.validate()
  } catch {
    return
  }

  editSaving.value = true
  try {
    await updateTemplate(editForm.id, {
      name: editForm.name.trim(),
      vendor: editForm.vendor,
      body: editForm.body
    })
    ElMessage.success('模板更新成功')
    editVisible.value = false
    loadTemplates()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    editSaving.value = false
  }
}

async function openRender(row: TemplateItem) {
  renderLoading.value = true
  renderLoadingId.value = row.id
  rendered.value = ''
  try {
    const detail = await getTemplate(row.id)
    renderTemplateId.value = detail.id
    renderTemplateName.value = detail.name
    renderDetail.value = detail
    renderForm.version_id = detail.latest_version_id ?? detail.versions?.[0]?.id
    renderForm.values = {}
    for (const name of detail.variables || []) {
      renderForm.values[name] = ''
    }
    rendered.value = detail.body || ''
    renderVisible.value = true
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    renderLoading.value = false
    renderLoadingId.value = null
  }
}

function buildVariables(): Record<string, any> {
  const variables: Record<string, any> = {}
  const listVariables = renderListVariables.value
  for (const name of renderVariableNames.value) {
    const raw = (renderForm.values[name] || '').trim()
    if (listVariables.has(name)) {
      variables[name] = raw
        ? raw.split(',').map((item) => item.trim()).filter(Boolean)
        : []
    } else {
      variables[name] = raw
    }
  }
  return variables
}

async function submitRender() {
  if (!renderTemplateId.value || !renderForm.version_id) {
    ElMessage.warning('模板内容为空，无法渲染')
    return
  }

  rendering.value = true
  try {
    const result = await renderTemplate(renderTemplateId.value, {
      version_id: renderForm.version_id,
      variables: buildVariables()
    })
    rendered.value = result.rendered || ''
    ElMessage.success('渲染完成')
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    rendering.value = false
  }
}

async function generateConfig() {
  if (!renderTemplateId.value || !renderForm.version_id) {
    ElMessage.warning('模板内容为空，无法生成配置')
    return
  }

  generating.value = true
  try {
    const detail = await generateTemplate(renderTemplateId.value, {
      version_id: renderForm.version_id,
      variables: buildVariables()
    })
    renderDetail.value = detail
    rendered.value = detail.generated_config || ''
    ElMessage.success('配置已生成并保存，批量下发可直接使用')
    loadTemplates()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    generating.value = false
  }
}

async function copyRendered() {
  if (!rendered.value) {
    ElMessage.warning('暂无可复制的渲染结果')
    return
  }
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(rendered.value)
    } else {
      const textarea = document.createElement('textarea')
      textarea.value = rendered.value
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      document.execCommand('copy')
      document.body.removeChild(textarea)
    }
    ElMessage.success('已复制渲染结果')
  } catch {
    ElMessage.error('复制失败，请手动选择文本复制')
  }
}

async function handleDelete(row: TemplateItem) {
  try {
    await ElMessageBox.confirm(
      `确定删除模板「${row.name}」吗？删除后不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteTemplate(row.id)
    ElMessage.success('删除成功')
    if (templates.value.length === 1 && page.value > 1) page.value -= 1
    loadTemplates()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

onMounted(() => {
  loadVendors()
  loadTemplates()
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <div class="header-filters">
        <el-input
          v-model="filters.q"
          placeholder="搜索模板名称"
          clearable
          :prefix-icon="Search"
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
        <el-button type="primary" :icon="Search" @click="search">查询</el-button>
        <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
      </div>
      <div class="header-actions">
        <el-button :icon="Refresh" @click="loadTemplates()">刷新</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreate">新建模板</el-button>
      </div>
    </div>

    <el-card shadow="never">
      <el-table
        v-loading="loading"
        :data="templates"
        border
        stripe
        empty-text="暂无模板"
      >
        <el-table-column prop="name" label="模板名称" min-width="180" show-overflow-tooltip />
        <el-table-column prop="vendor" label="厂商" width="110" />
        <el-table-column label="变量" min-width="220">
          <template #default="{ row }">
            <template v-if="row.variables?.length">
              <el-tag
                v-for="name in row.variables"
                :key="name"
                size="small"
                class="tag-item"
                effect="plain"
              >
                {{ name }}
              </el-tag>
            </template>
            <span v-else class="muted">无需变量</span>
          </template>
        </el-table-column>
        <el-table-column label="配置状态" width="120">
          <template #default="{ row }">
            <el-tag
              :type="row.has_generated_config ? 'success' : 'info'"
              size="small"
              effect="plain"
            >
              {{ row.has_generated_config ? '已生成' : '未生成' }}
            </el-tag>
            <div v-if="row.has_generated_config && row.generated_at" class="generated-time">
              {{ formatTime(row.generated_at) }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="更新时间" min-width="165">
          <template #default="{ row }">{{ formatTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="220" fixed="right">
          <template #default="{ row }">
            <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
            <el-button
              link
              type="primary"
              :loading="renderLoadingId === row.id"
              @click="openRender(row)"
            >
              渲染预览
            </el-button>
            <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="pagination">
        <el-pagination
          v-model:current-page="page"
          v-model:page-size="pageSize"
          :page-sizes="[10, 20, 50]"
          :total="total"
          layout="total, sizes, prev, pager, next"
          @current-change="handlePageChange"
          @size-change="handleSizeChange"
        />
      </div>
    </el-card>

    <el-dialog
      v-model="createVisible"
      title="新建模板"
      width="900px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="createFormRef"
        :model="createForm"
        :rules="createRules"
        label-width="96px"
      >
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="模板名称" prop="name">
              <el-input v-model="createForm.name" placeholder="例如：接入交换机基线配置" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="厂商" prop="vendor">
              <el-select v-model="createForm.vendor" placeholder="请选择厂商" style="width: 100%">
                <el-option
                  v-for="item in vendors"
                  :key="item.code"
                  :label="item.label"
                  :value="item.code"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="模板内容" prop="body">
              <el-input
                v-model="createForm.body"
                type="textarea"
                :rows="10"
                placeholder="支持 Jinja2 语法，例如 hostname {{ hostname }}"
              />
              <div class="form-tip">模板中的 Jinja2 变量会自动识别，渲染时只需填写变量值。</div>
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="createSaving" @click="submitCreate">创建</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="editVisible"
      title="编辑模板"
      width="800px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form ref="editFormRef" :model="editForm" :rules="editRules" label-width="96px">
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="模板名称" prop="name">
              <el-input v-model="editForm.name" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="厂商" prop="vendor">
              <el-select v-model="editForm.vendor" style="width: 100%">
                <el-option
                  v-for="item in vendors"
                  :key="item.code"
                  :label="item.label"
                  :value="item.code"
                />
              </el-select>
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="模板内容">
          <el-input
            v-model="editForm.body"
            type="textarea"
            :rows="10"
            placeholder="支持 Jinja2 语法，保存后直接覆盖当前模板内容"
          />
        </el-form-item>
      </el-form>

      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editSaving" @click="submitEdit">保存</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="renderVisible"
      :title="`渲染预览 - ${renderTemplateName}`"
      width="860px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <div v-loading="renderLoading">
        <div class="section-title">变量值</div>
        <div
          v-if="renderVariableNames.length"
          class="variable-grid"
          :style="variableGridStyle"
        >
          <div v-for="name in renderVariableNames" :key="name" class="variable-item">
            <div class="variable-label" :title="name">{{ name }}</div>
            <el-input
              v-model="renderForm.values[name]"
              :placeholder="
                renderListVariables.has(name)
                  ? '多个值用英文逗号分隔，例如 10,20,30'
                  : '请输入变量值'
              "
            />
            <div v-if="renderListVariables.has(name)" class="form-tip">
              该变量在模板中按列表使用，多个值用英文逗号分隔。
            </div>
          </div>
        </div>
        <el-empty
          v-else
          description="该模板没有需要填写的变量"
          :image-size="60"
        />
        <div class="render-actions">
          <el-button type="primary" :loading="rendering" @click="submitRender">渲染</el-button>
          <el-button type="success" :loading="generating" @click="generateConfig">
            生成配置
          </el-button>
          <span class="render-tip">生成后，批量下发可直接读取该结果</span>
        </div>
      </div>

      <div class="output-header">
        <span class="output-title">渲染结果</span>
        <el-button
          size="small"
          :icon="DocumentCopy"
          :disabled="!rendered"
          @click="copyRendered"
        >
          复制
        </el-button>
      </div>
      <pre class="pre-block">{{ rendered || '暂无渲染结果' }}</pre>
    </el-dialog>
  </div>
</template>

<style scoped>
.tag-item {
  margin-right: 4px;
}

.section-title {
  margin: 0 0 8px;
  font-weight: 600;
  color: #303133;
}

.variable-grid {
  display: grid;
  gap: 10px 12px;
}

.variable-item {
  min-width: 0;
}

.variable-label {
  margin-bottom: 4px;
  font-size: 13px;
  color: #606266;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.render-actions {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 10px;
}

.render-tip {
  font-size: 12px;
  color: #909399;
}

.generated-time {
  margin-top: 2px;
  font-size: 11px;
  color: #909399;
}

.output-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin: 8px 0 6px;
}

.output-title {
  font-weight: 600;
}

.form-tip {
  width: 100%;
  margin-top: 4px;
  font-size: 12px;
  color: #909399;
  line-height: 1.5;
}
</style>
