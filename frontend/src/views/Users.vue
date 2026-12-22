<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import { Plus, Refresh, Search } from '@element-plus/icons-vue'
import {
  createLocalUser,
  deleteLocalUser,
  getErrorMessage,
  getLocalUsers,
  updateLocalUser
} from '../api'
import { formatTime, type Role, type User } from '../types'
import { useAuthStore } from '../stores/auth'
import { PAGE_SIZE_OPTIONS, readPageSize, savePageSize } from '../utils/pageSize'
import MaskedPasswordInput from '../components/MaskedPasswordInput.vue'
import { validatePasswordPolicy } from '../utils/password'
import { useRealtime } from '../utils/realtime'

type TagType = 'primary' | 'success' | 'info' | 'warning' | 'danger'

const auth = useAuthStore()

const loading = ref(false)
const users = ref<User[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(readPageSize('users', 30, PAGE_SIZE_OPTIONS))
const keyword = ref('')

const dialogVisible = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const saving = ref(false)
const formRef = ref<FormInstance>()
const form = reactive({
  id: null as number | null,
  username: '',
  password: '',
  full_name: '',
  role: 'viewer' as Role,
  is_active: true,
  // 首次登录改密开关：新增默认开启，编辑时回显用户当前待改密状态
  must_change_password: true
})

const rules: FormRules = {
  username: [{ required: true, message: '请输入用户名', trigger: [] }],
  role: [{ required: true, message: '请选择角色', trigger: [] }]
}

// 三种角色与管理菜单一一对应：管理员全部菜单、审批用户仅工单审批、普通用户仅工单申请
const roleOptions: Array<{ value: Role; label: string; type: TagType }> = [
  { value: 'admin', label: '管理员', type: 'danger' },
  { value: 'approver', label: '审批用户', type: 'warning' },
  { value: 'viewer', label: '普通用户', type: 'info' }
]

function roleLabel(role: string) {
  return roleOptions.find((item) => item.value === role)?.label || role || '-'
}

function roleType(role: string): TagType {
  return roleOptions.find((item) => item.value === role)?.type || 'info'
}

async function loadUsers(showLoading = true) {
  if (showLoading) loading.value = true
  try {
    const result = await getLocalUsers({
      page: page.value,
      page_size: pageSize.value,
      q: keyword.value || undefined
    })
    users.value = result.items
    total.value = result.total
  } catch (error) {
    if (showLoading) {
      users.value = []
      total.value = 0
      ElMessage.error(getErrorMessage(error))
    }
  } finally {
    if (showLoading) loading.value = false
  }
}

function search() {
  page.value = 1
  loadUsers()
}

function resetFilters() {
  keyword.value = ''
  page.value = 1
  loadUsers()
}

function handlePageChange(value: number) {
  page.value = value
  loadUsers()
}

function handleSizeChange(value: number) {
  pageSize.value = value
  savePageSize('users', value)
  page.value = 1
  loadUsers()
}

function openCreate() {
  dialogMode.value = 'create'
  Object.assign(form, {
    id: null,
    username: '',
    password: '',
    full_name: '',
    role: 'viewer' as Role,
    is_active: true,
    must_change_password: true
  })
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

function openEdit(row: User) {
  dialogMode.value = 'edit'
  Object.assign(form, {
    id: row.id,
    username: row.username,
    password: '',
    full_name: row.full_name || '',
    role: row.role,
    is_active: row.is_active,
    must_change_password: !!row.must_change_password
  })
  dialogVisible.value = true
  formRef.value?.clearValidate()
}

async function submitForm() {
  if (!formRef.value || saving.value) return
  try {
    await formRef.value.validate()
  } catch {
    return
  }

  if (!form.id && !form.password) {
    ElMessage.warning('新增用户时必须填写密码')
    return
  }
  if (form.password) {
    const passwordError = validatePasswordPolicy(form.password)
    if (passwordError) {
      ElMessage.warning(passwordError)
      return
    }
  }

  saving.value = true
  const payload: Record<string, any> = {
    username: form.username.trim(),
    full_name: form.full_name.trim(),
    role: form.role,
    is_active: form.is_active,
    must_change_password: form.must_change_password
  }
  if (form.password) payload.password = form.password

  try {
    if (form.id) {
      await updateLocalUser(form.id, payload)
      ElMessage.success('用户更新成功')
    } else {
      await createLocalUser(payload)
      ElMessage.success('用户创建成功')
    }
    dialogVisible.value = false
    loadUsers()
  } catch (error) {
    ElMessage.error(getErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function handleDelete(row: User) {
  if (row.id === auth.user?.id) {
    ElMessage.warning('不能删除当前登录用户')
    return
  }

  try {
    await ElMessageBox.confirm(
      `确定删除用户「${row.username}」吗？删除后不可恢复。`,
      '删除确认',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' }
    )
    await deleteLocalUser(row.id)
    ElMessage.success('删除成功')
    if (users.value.length === 1 && page.value > 1) page.value -= 1
    loadUsers()
  } catch (error: any) {
    if (error !== 'cancel' && error !== 'close') {
      ElMessage.error(getErrorMessage(error))
    }
  }
}

// 平台用户变化（含 AD 同步写入）时由 SSE 推送静默刷新列表
useRealtime('users', () => loadUsers(false), { debounceMs: 500 })

onMounted(() => {
  loadUsers()
})
</script>

<template>
  <div class="page page-fill workbench-page">
    <!-- 单卡一体化面板：工具栏 / 表格 / 底栏 -->
    <div class="wb-panel">
      <!-- 工具栏：左侧筛选条件、右侧操作按钮 -->
      <div class="wb-toolbar">
        <div class="wb-filters">
          <el-input
            v-model="keyword"
            class="wb-filter-search"
            placeholder="搜索用户名 / 姓名"
            clearable
            :prefix-icon="Search"
            @keyup.enter="search"
            @clear="search"
          />
          <el-button type="primary" :icon="Search" @click="search">查询</el-button>
          <el-button :icon="Refresh" @click="resetFilters">重置</el-button>
        </div>
        <div class="wb-actions">
          <el-button :icon="Refresh" @click="loadUsers">刷新</el-button>
          <el-button type="primary" :icon="Plus" @click="openCreate">新增用户</el-button>
        </div>
      </div>

      <!-- 数据区：单卡内直线型表格，去掉外框与斑马纹 -->
      <div class="wb-table-wrap">
        <el-table
          v-loading="loading"
          :data="users"
          height="100%"
        >
          <el-table-column prop="username" label="用户名" min-width="140">
            <template #default="{ row }">
              <span>{{ row.username }}</span>
              <el-tag v-if="row.id === auth.user?.id" size="small" type="success" effect="plain" class="self-tag">
                当前
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="full_name" label="姓名" min-width="130">
            <template #default="{ row }">{{ row.full_name || '-' }}</template>
          </el-table-column>
          <el-table-column label="角色" width="110">
            <template #default="{ row }">
              <el-tag :type="roleType(row.role)" size="small">{{ roleLabel(row.role) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="150">
            <template #default="{ row }">
              <el-tag v-if="row.is_active" type="success" size="small">启用</el-tag>
              <el-tag v-else type="info" size="small">停用</el-tag>
              <el-tag
                v-if="row.must_change_password"
                type="warning"
                size="small"
                effect="plain"
                class="ml-6"
              >
                待改密
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="创建时间" min-width="165">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="操作" width="150">
            <template #default="{ row }">
              <!-- 行操作按钮紧凑排列，避免相邻按钮间距叠加 -->
              <div class="row-actions">
                <el-button link type="primary" @click="openEdit(row)">编辑</el-button>
                <el-button link type="danger" @click="handleDelete(row)">删除</el-button>
              </div>
            </template>
          </el-table-column>
          <template #empty>
            <el-empty description="暂无用户" :image-size="72" />
          </template>
        </el-table>
      </div>

      <!-- 底部：左侧统计信息、右侧分页保持原配置与绑定 -->
      <div class="wb-footer">
        <span class="wb-footer-info">共 {{ total }} 个用户</span>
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

    <el-dialog
      v-model="dialogVisible"
      :title="dialogMode === 'create' ? '新增用户' : '编辑用户'"
      width="640px"
      top="6vh"
      destroy-on-close
      :close-on-click-modal="false"
    >
      <el-form
        ref="formRef"
        :model="form"
        :rules="rules"
        label-width="100px"
        @focusin="formRef?.clearValidate()"
      >
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="用户名" prop="username">
              <el-input v-model="form.username" placeholder="登录用户名" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="密码">
              <MaskedPasswordInput
                v-model="form.password"
                :placeholder="dialogMode === 'edit' ? '留空表示不修改' : '请输入初始密码'"
              />
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="姓名">
              <el-input v-model="form.full_name" placeholder="真实姓名" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="首次登录改密">
              <el-switch v-model="form.must_change_password" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="角色" prop="role">
              <el-select v-model="form.role" style="width: 100%">
                <el-option
                  v-for="item in roleOptions"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="启用">
              <el-switch v-model="form.is_active" />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="submitForm">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* 行操作按钮紧凑排列，统一使用 gap 控制间距，避免相邻按钮 margin 叠加撑宽操作列 */
.row-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  white-space: nowrap;
}

.row-actions .el-button {
  height: auto;
  margin-left: 0 !important;
  padding: 0;
  font-size: 13px;
}

.self-tag,
.ml-6 {
  margin-left: 6px;
}
</style>
