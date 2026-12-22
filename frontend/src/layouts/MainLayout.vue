<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch, type Component } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  ArrowDown,
  Bell,
  Connection,
  DataAnalysis,
  DataLine,
  Document,
  DocumentChecked,
  Download,
  Files,
  Lock,
  Menu,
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
import { connectRealtime, disconnectRealtime } from '../utils/realtime'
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

// 独立一级菜单：外部通知 / 报表中心，不折叠到二级分组中
const standaloneItems: MenuItem[] = [
  { path: '/notifications', title: '外部通知', icon: Bell, roles: ['admin'] },
  { path: '/reports', title: '报表中心', icon: DataAnalysis, roles: ['admin'] }
]

const visibleStandaloneItems = computed(() =>
  standaloneItems.filter((item) => canAccess(item.roles))
)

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
    title: '设备管理',
    icon: Monitor,
    roles: ['admin'],
    items: [
      { path: '/automation/devices', title: '设备管理', icon: Monitor }
    ]
  },
  {
    title: '配置管理',
    icon: Tools,
    roles: ['admin'],
    items: [
      { path: '/config/templates', title: '配置生成', icon: Document },
      { path: '/config/batch-deploy', title: '批量下发', icon: Download },
      { path: '/config/transfers', title: '文件传输', icon: UploadFilled },
      { path: '/config/collectors', title: '信息采集', icon: DataLine },
      { path: '/config/config-check', title: '配置检查', icon: DocumentChecked }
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
    title: '服务器管理',
    icon: Lock,
    roles: ['admin'],
    items: [
      { path: '/server-manage/radius', title: 'RADIUS 服务器', icon: Lock },
      { path: '/server-manage/file-server', title: '文件服务器', icon: Files }
    ]
  },
  {
    title: '系统管理',
    icon: Setting,
    roles: ['admin'],
    items: [
      { path: '/system/settings', title: '系统设置', icon: Tools },
      { path: '/system/scheduled-tasks', title: '定时任务', icon: Timer },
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
// 小屏幕下侧边菜单默认隐藏，通过页头按钮以浮层方式展开
const mobileMenuOpen = ref(false)
// 菜单实例：路由切换时主动展开当前页面所在分组，避免通过路由链接跳转后激活项被折叠隐藏
const menuRef = ref<{ open: (index: string) => void; close: (index: string) => void } | null>(null)
// AD 域同步用户密码由域控管理，不允许触发平台强制改密
const forceChangePassword = computed(
  () => !!auth.user?.must_change_password && auth.user?.source !== 'ldap'
)

watch(
  forceChangePassword,
  (force) => {
    if (force) accountVisible.value = true
  },
  { immediate: true }
)

watch(
  () => route.path,
  () => {
    mobileMenuOpen.value = false
  }
)

// el-menu 的 default-openeds 只在初始化生效，路由切换后需手动打开当前分组
watch(
  () => route.path,
  async () => {
    await nextTick()
    const activeGroup = openedGroups.value[0]
    if (activeGroup) {
      menuRef.value?.open(activeGroup)
      return
    }
    visibleGroups.value.forEach((group) => menuRef.value?.close(group.title))
  }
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

async function handleCommand(command: string) {
  if (command === 'account') {
    accountVisible.value = true
  }
  if (command === 'logout') {
    // 先撤销服务端 Refresh 会话并清理 HttpOnly Cookie，再回登录页
    await auth.logout()
    router.replace('/login')
  }
}

// 实时推送连接跟随主布局生命周期：登录后建立全局 SSE，退出 / 布局卸载时关闭
onMounted(() => {
  connectRealtime()
})
onBeforeUnmount(() => {
  disconnectRealtime()
})
watch(
  () => auth.token,
  (token) => {
    if (token) connectRealtime()
    else disconnectRealtime()
  }
)
</script>

<template>
  <el-container class="layout">
    <el-aside width="164px" class="aside" :class="{ 'mobile-open': mobileMenuOpen }">
      <div class="logo">
        <el-icon :size="26"><Connection /></el-icon>
        <span>NetAuto</span>
      </div>
      <div class="logo-sub">网络自动化平台</div>
      <el-menu
        ref="menuRef"
        :default-active="route.path"
        :default-openeds="openedGroups"
        unique-opened
        router
        background-color="#1f2d3d"
        text-color="#bfcbd9"
        active-text-color="#409eff"
        class="side-menu"
        @select="mobileMenuOpen = false"
      >
        <!-- 仪表盘仅管理员可见，审批用户/普通用户登录后进入各自唯一菜单 -->
        <el-menu-item v-if="auth.isAdmin" :index="dashboardItem.path">
          <el-icon><component :is="dashboardItem.icon" /></el-icon>
          <span>{{ dashboardItem.title }}</span>
        </el-menu-item>
        <el-menu-item
          v-for="item in visibleStandaloneItems"
          :key="item.path"
          :index="item.path"
        >
          <el-icon><component :is="item.icon" /></el-icon>
          <span>{{ item.title }}</span>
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
    <div
      v-if="mobileMenuOpen"
      class="mobile-mask"
      @click="mobileMenuOpen = false"
    ></div>

    <el-container class="right-container">
      <el-header height="60px" class="header">
        <div class="header-left">
          <el-button
            class="mobile-menu-btn"
            :icon="Menu"
            circle
            size="small"
            @click="mobileMenuOpen = !mobileMenuOpen"
          />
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
  /* 侧边栏深色主题变量：集中管理颜色，避免样式多处散落硬编码 */
  --sidebar-bg: #1f2d3d;
  --sidebar-sub-bg: #182330;
  --sidebar-hover-bg: #263445;
  --sidebar-active-bg: #22364a;
  --sidebar-active-text: #5aa9ff;
  --sidebar-text: #bfcbd9;
  --sidebar-text-strong: #e6edf5;
  --sidebar-sub-text: #7c8a9a;
}

.aside {
  background: var(--sidebar-bg);
  overflow-x: hidden;
}

.logo {
  height: 56px;
  padding: 0 14px;
  display: flex;
  align-items: center;
  gap: 8px;
  color: #fff;
  font-size: 19px;
  font-weight: 700;
  letter-spacing: 1px;
}

.logo-sub {
  padding: 0 14px 10px;
  color: var(--sidebar-sub-text);
  font-size: 12px;
  letter-spacing: 2px;
}

.mobile-menu-btn {
  display: none;
  flex-shrink: 0;
}

.mobile-mask {
  display: none;
}

/* 菜单整体更紧凑，同时通过背景、激活竖条和展开态突出层级 */
.side-menu {
  border-right: none;
  padding: 6px 0;
  --el-menu-item-height: 46px;
  --el-menu-sub-item-height: 44px;
  --el-menu-base-level-padding: 14px;
  --el-menu-level-padding: 14px;
  --el-menu-icon-width: 22px;
  --el-menu-item-font-size: 14px;
  --el-menu-bg-color: var(--sidebar-bg);
  --el-menu-hover-bg-color: var(--sidebar-hover-bg);
}

.side-menu :deep(.el-menu-item),
.side-menu :deep(.el-sub-menu__title) {
  transition: background-color 0.2s ease, color 0.2s ease;
}

.side-menu :deep(.el-sub-menu .el-menu) {
  background: var(--sidebar-sub-bg);
}

.side-menu :deep(.el-sub-menu .el-menu-item) {
  background: var(--sidebar-sub-bg);
}

.side-menu :deep(.el-menu-item:hover),
.side-menu :deep(.el-sub-menu__title:hover) {
  background: var(--sidebar-hover-bg);
  color: var(--sidebar-text-strong);
}

.side-menu :deep(.el-sub-menu.is-opened > .el-sub-menu__title) {
  background: var(--sidebar-hover-bg);
  color: var(--sidebar-text-strong);
  font-weight: 600;
}

/* 收窄后给右侧展开箭头留出更小间距，避免长标题被挤压 */
.side-menu :deep(.el-sub-menu__icon-arrow) {
  right: 10px;
  font-size: 12px;
}

.side-menu :deep(.el-menu-item.is-active) {
  position: relative;
  background: var(--sidebar-active-bg);
  color: var(--sidebar-active-text);
  font-weight: 500;
}

/* 当前激活菜单左侧高亮竖条，快速定位所在页面 */
.side-menu :deep(.el-menu-item.is-active)::before {
  content: '';
  position: absolute;
  left: 0;
  top: 8px;
  bottom: 8px;
  width: 3px;
  border-radius: 0 2px 2px 0;
  background: var(--el-color-primary);
}

.right-container {
  min-width: 0;
}

.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--el-bg-color);
  border-bottom: 1px solid var(--el-border-color-light);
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
  color: var(--el-text-color-primary);
  white-space: nowrap;
}

.page-desc {
  font-size: 13px;
  color: var(--el-text-color-secondary);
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
  color: var(--el-text-color-primary);
}

.username {
  font-size: 14px;
}

.main {
  display: flex;
  flex-direction: column;
  padding: 8px 10px 10px;
  overflow: hidden;
  background: var(--el-bg-color-page);
}

/* 浏览器窗口很小时自动隐藏侧边菜单，释放右侧内容宽度 */
@media (max-width: 768px) {
  .aside {
    position: fixed;
    top: 0;
    left: 0;
    bottom: 0;
    z-index: 2001;
    transform: translateX(-100%);
    transition: transform 0.2s ease;
  }

  .aside.mobile-open {
    transform: translateX(0);
    box-shadow: 2px 0 12px rgba(0, 0, 0, 0.25);
  }

  .mobile-mask {
    position: fixed;
    inset: 0;
    z-index: 2000;
    display: block;
    background: rgba(0, 0, 0, 0.35);
  }

  .mobile-menu-btn {
    display: inline-flex;
  }

  .header {
    padding: 0 10px;
  }

  .header-left {
    gap: 8px;
  }

  .main {
    padding: 8px 6px;
  }
}
</style>
