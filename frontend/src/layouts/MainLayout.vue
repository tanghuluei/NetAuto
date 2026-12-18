<script setup lang="ts">
import { computed, ref, watch, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ArrowDown,
  Connection,
  DataLine,
  Document,
  DocumentChecked,
  Download,
  Monitor,
  Odometer,
  Refresh,
  Setting,
  SwitchButton,
  Tickets,
  Timer,
  Tools,
  UploadFilled,
  UserFilled
} from '@element-plus/icons-vue'
import AccountSettings from '../components/AccountSettings.vue'
import { useAuthStore } from '../stores/auth'
import { usePageHeaderStore } from '../stores/pageHeader'
import type { Role } from '../types'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const pageHeader = usePageHeaderStore()

// 三种角色：管理员=全部菜单 / 审批用户=仅工单审批 / 普通用户=仅工单申请
interface MenuItem {
  path: string
  title: string
  icon: Component
  /** 可见角色；不设置表示所有角色都可见 */
  roles?: Role[]
}

interface MenuGroup {
  title: string
  icon: Component
  /** 整个分组限制给指定角色，分组内还可以继续细分 */
  roles?: Role[]
  items: MenuItem[]
}

function canAccess(roles?: Role[]) {
  if (!roles) return true
  const role = auth.user?.role
  return !!role && roles.includes(role)
}

const dashboardItem: MenuItem = { path: '/', title: '仪表盘', icon: Odometer }

// 页面可通过 pageHeader 覆盖路由 meta 中的说明，用于展示实时统计
const pageDescription = computed(() => {
  if (pageHeader.path === route.path && pageHeader.description) {
    return pageHeader.description
  }
  return typeof route.meta.description === 'string' ? route.meta.description : ''
})

const menuGroups: MenuGroup[] = [
  {
    title: '业务工单',
    icon: Connection,
    items: [
      { path: '/network/apply', title: '工单申请', icon: Tickets, roles: ['admin', 'viewer'] },
      { path: '/network/approval', title: '工单审批', icon: UserFilled, roles: ['admin', 'approver'] },
      { path: '/network/devices', title: '设备清单', icon: Monitor, roles: ['admin'] },
      { path: '/network/templates', title: '命令模板', icon: Document, roles: ['admin'] }
    ]
  },
  {
    title: '网络自动化',
    icon: Monitor,
    roles: ['admin'],
    items: [
      { path: '/automation/devices', title: '设备管理', icon: Monitor },
      { path: '/automation/templates', title: '配置生成', icon: Document },
      { path: '/automation/batch-deploy', title: '批量下发', icon: Download },
      { path: '/automation/transfers', title: '文件传输', icon: UploadFilled },
      { path: '/automation/collectors', title: '信息采集', icon: DataLine },
      { path: '/automation/config-check', title: '配置检查', icon: DocumentChecked },
      { path: '/automation/scheduled-tasks', title: '定时任务', icon: Timer }
    ]
  },
  {
    title: '用户管理',
    icon: UserFilled,
    roles: ['admin'],
    items: [
      { path: '/users/local', title: '本地用户', icon: UserFilled },
      { path: '/users/sync', title: '同步用户', icon: Refresh }
    ]
  },
  {
    title: '系统管理',
    icon: Setting,
    roles: ['admin'],
    items: [
      { path: '/system/settings', title: '系统设置', icon: Tools },
      { path: '/system/logs', title: '系统日志', icon: Tickets }
    ]
  }
]

const visibleGroups = computed(() =>
  menuGroups
    .filter((group) => canAccess(group.roles))
    .map((group) => ({
      title: group.title,
      icon: group.icon,
      items: group.items.filter((item) => canAccess(item.roles))
    }))
    .filter((group) => group.items.length > 0)
)

const openedGroups = computed(() =>
  visibleGroups.value
    .filter((group) =>
      group.items.some(
        (item) => route.path === item.path || route.path.startsWith(item.path + '/')
      )
    )
    .map((group) => group.title)
)

const accountVisible = ref(false)
const forceChangePassword = computed(
  () => !!auth.user?.must_change_password
)

watch(
  forceChangePassword,
  (force) => {
    if (force) accountVisible.value = true
  },
  { immediate: true }
)

const displayName = computed(
  () => auth.user?.full_name || auth.user?.username || '未登录用户'
)

const roleLabel = computed(() => {
  const map: Record<string, string> = {
    admin: '管理员',
    approver: '审批用户',
    viewer: '普通用户'
  }
  return auth.user?.role ? map[auth.user.role] || auth.user.role : ''
})

function handleCommand(command: string) {
  if (command === 'account') {
    accountVisible.value = true
  }
  if (command === 'logout') {
    auth.logout()
    router.replace('/login')
  }
}
</script>

<template>
  <el-container class="layout">
    <el-aside width="220px" class="aside">
      <div class="logo">
        <el-icon :size="26"><Connection /></el-icon>
        <span>NetAuto</span>
      </div>
      <div class="logo-sub">网络自动化平台</div>
      <el-menu
        :default-active="route.path"
        :default-openeds="openedGroups"
        unique-opened
        router
        background-color="#1f2d3d"
        text-color="#bfcbd9"
        active-text-color="#409eff"
        class="side-menu"
      >
        <!-- 仪表盘仅管理员可见，审批用户/普通用户登录后进入各自唯一菜单 -->
        <el-menu-item v-if="auth.isAdmin" :index="dashboardItem.path">
          <el-icon><component :is="dashboardItem.icon" /></el-icon>
          <span>{{ dashboardItem.title }}</span>
        </el-menu-item>
        <el-sub-menu
          v-for="group in visibleGroups"
          :key="group.title"
          :index="group.title"
        >
          <template #title>
            <el-icon><component :is="group.icon" /></el-icon>
            <span>{{ group.title }}</span>
          </template>
          <el-menu-item v-for="item in group.items" :key="item.path" :index="item.path">
            <el-icon><component :is="item.icon" /></el-icon>
            <span>{{ item.title }}</span>
          </el-menu-item>
        </el-sub-menu>
      </el-menu>
    </el-aside>

    <el-container class="right-container">
      <el-header height="60px" class="header">
        <div class="header-left">
          <span class="page-name">{{ route.meta.title || 'NetAuto' }}</span>
          <span v-if="pageDescription" class="page-desc">
            {{ pageDescription }}
          </span>
        </div>
        <div class="header-right">
          <el-dropdown trigger="click" @command="handleCommand">
            <span class="user-trigger">
              <el-icon :size="18"><UserFilled /></el-icon>
              <span class="username">{{ displayName }}</span>
              <el-tag v-if="roleLabel" size="small" type="info" effect="plain">{{ roleLabel }}</el-tag>
              <el-icon><ArrowDown /></el-icon>
            </span>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="account">
                  <el-icon><Setting /></el-icon>
                  账号设置
                </el-dropdown-item>
                <el-dropdown-item command="logout">
                  <el-icon><SwitchButton /></el-icon>
                  退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </el-header>

      <el-main class="main">
        <router-view />
      </el-main>
    </el-container>

    <AccountSettings
      v-model="accountVisible"
      :force="forceChangePassword"
    />
  </el-container>
</template>

<style scoped>
.layout {
  height: 100vh;
}

.aside {
  background: #1f2d3d;
  overflow-x: hidden;
}

.logo {
  height: 60px;
  padding: 0 20px;
  display: flex;
  align-items: center;
  gap: 10px;
  color: #fff;
  font-size: 21px;
  font-weight: 700;
  letter-spacing: 1px;
}

.logo-sub {
  padding: 0 20px 14px;
  color: #7c8a9a;
  font-size: 12px;
  letter-spacing: 2px;
}

.side-menu {
  border-right: none;
}

.side-menu :deep(.el-menu-item.is-active) {
  background: #263445;
}

.side-menu :deep(.el-sub-menu__title) {
  color: #bfcbd9;
}

.side-menu :deep(.el-sub-menu .el-menu-item) {
  background: #1a2532;
}

.side-menu :deep(.el-sub-menu .el-menu-item:hover) {
  background: #263445;
}

.right-container {
  min-width: 0;
}

.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: #fff;
  border-bottom: 1px solid #e4e7ed;
  padding: 0 20px;
}

.header-left {
  display: flex;
  align-items: baseline;
  gap: 12px;
  min-width: 0;
}

.page-name {
  font-size: 16px;
  font-weight: 600;
  color: #303133;
  white-space: nowrap;
}

.page-desc {
  font-size: 13px;
  color: #909399;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.user-trigger {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  outline: none;
  color: #303133;
}

.username {
  font-size: 14px;
}

.main {
  display: flex;
  flex-direction: column;
  padding: 8px 10px 10px;
  overflow: hidden;
  background: #f5f7fa;
}
</style>
