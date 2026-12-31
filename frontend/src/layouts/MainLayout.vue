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
import { syncServerLayoutDefaults } from '../utils/uiLayoutDefaults'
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
// 平板及以下宽度侧边菜单默认隐藏，通过页头按钮以浮层方式展开
const mobileMenuOpen = ref(false)
// 移动菜单按钮与侧栏根节点引用：打开时把焦点移入侧栏，按 Esc 关闭后归还焦点
const mobileButtonRef = ref<{ $el?: HTMLElement } | null>(null)
const asideRef = ref<{ $el?: HTMLElement } | null>(null)
// 菜单实例：路由切换时主动展开当前页面所在分组，避免通过路由链接跳转后激活项被折叠隐藏
const menuRef = ref<{ open: (index: string) => void; close: (index: string) => void } | null>(null)
// AD 域同步用户密码由域控管理，不允许触发平台强制改密
const forceChangePassword = computed(
  () => !!auth.user?.must_change_password && auth.user?.source !== 'ldap'
)
// 待改密期间后端会拒绝业务接口，先不渲染业务页面；改密完成并同步默认布局后再挂载
const contentReady = ref(!forceChangePassword.value)

watch(
  forceChangePassword,
  (force) => {
    if (force) {
      accountVisible.value = true
      contentReady.value = false
      return
    }
    if (contentReady.value) return
    // 改密完成后先同步服务端默认布局，再渲染业务页面并恢复实时连接
    void syncServerLayoutDefaults().finally(() => {
      contentReady.value = true
      if (auth.token) connectRealtime()
    })
  },
  { immediate: true }
)

watch(
  () => route.path,
  () => {
    mobileMenuOpen.value = false
  }
)

function focusMobileButton() {
  mobileButtonRef.value?.$el?.focus?.()
}

/** 关闭移动端浮层菜单，可选择把焦点归还给顶部触发按钮 */
function closeMobileMenu(restoreFocus = false) {
  if (!mobileMenuOpen.value) return
  mobileMenuOpen.value = false
  if (restoreFocus) focusMobileButton()
}

// 浮层菜单打开时监听全局 Esc 关闭并归还焦点，保证键盘用户可退出菜单
function handleGlobalKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !mobileMenuOpen.value) return
  event.preventDefault()
  closeMobileMenu(true)
}

watch(mobileMenuOpen, (open) => {
  if (!open) return
  // 等侧栏过渡开始后把焦点移入侧栏容器，方便键盘直接操作菜单
  void nextTick(() => asideRef.value?.$el?.focus?.())
})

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
  window.addEventListener('keydown', handleGlobalKeydown)
  if (contentReady.value) connectRealtime()
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  disconnectRealtime()
})
watch(
  () => auth.token,
  (token) => {
    // 待改密解除前不建立 SSE；由 forceChangePassword 监听在改密完成后统一恢复连接
    if (token && contentReady.value) connectRealtime()
    else disconnectRealtime()
  }
)
</script>

<template>
  <el-container class="layout">
    <el-aside
      id="main-side-menu"
      ref="asideRef"
      width="200px"
      class="aside"
      :class="{ 'mobile-open': mobileMenuOpen }"
      tabindex="-1"
    >
      <!-- 品牌区：深色侧栏 + 渐变图标，与内容区浅色工作台形成对比 -->
      <div class="brand">
        <div class="brand-mark">
          <el-icon :size="20"><Connection /></el-icon>
        </div>
        <div class="brand-text">
          <span class="brand-name">NetAuto</span>
          <span class="brand-sub">网络自动化平台</span>
        </div>
      </div>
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
      aria-hidden="true"
      @click="closeMobileMenu(true)"
    ></div>

    <el-container class="right-container">
      <el-header height="52px" class="header">
        <div class="header-left">
          <el-button
            ref="mobileButtonRef"
            class="mobile-menu-btn"
            :icon="Menu"
            circle
            size="small"
            aria-label="打开导航菜单"
            aria-controls="main-side-menu"
            :aria-expanded="mobileMenuOpen"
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
              <span class="user-avatar">
                <el-icon :size="15"><UserFilled /></el-icon>
              </span>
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
        <router-view v-if="contentReady" />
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
  /* 深色侧栏主题变量：与内容区浅色单卡工作台形成对比 */
  --sidebar-bg: #1f2d3d;
  --sidebar-sub-bg: #182330;
  --sidebar-hover-bg: #263445;
  --sidebar-active-bg: #22364a;
  --sidebar-active-text: #5aa9ff;
  --sidebar-text: #bfcbd9;
  --sidebar-text-strong: #e6edf5;
  --sidebar-sub-text: #7c8a9a;
  --sidebar-border: #2a3b4f;
}

.aside {
  display: flex;
  flex-direction: column;
  background: var(--sidebar-bg);
  overflow-x: hidden;
}

.aside:focus {
  outline: none;
}

/* 品牌区：渐变图标 + 两行品牌文字，高度与顶栏协调 */
.brand {
  flex-shrink: 0;
  height: 60px;
  padding: 0 16px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
}

.brand-mark {
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 9px;
  color: #fff;
  background: linear-gradient(135deg, #2563eb, #60a5fa);
  box-shadow: 0 4px 10px rgba(37, 99, 235, 0.22);
}

.brand-text {
  display: flex;
  flex-direction: column;
  line-height: 1.2;
  min-width: 0;
}

.brand-name {
  font-size: 16px;
  font-weight: 700;
  letter-spacing: 0.3px;
  color: #ffffff;
}

.brand-sub {
  margin-top: 2px;
  font-size: 10.5px;
  letter-spacing: 0.5px;
  color: var(--sidebar-sub-text);
  white-space: nowrap;
}

.mobile-menu-btn {
  display: none;
  flex-shrink: 0;
}

.mobile-mask {
  display: none;
}

/* 菜单：圆角深色项、紧凑行高，激活项使用深蓝底 + 左侧高亮条 */
.side-menu {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  border-right: none;
  padding: 8px 10px;
  --el-menu-item-height: 40px;
  --el-menu-sub-item-height: 38px;
  --el-menu-base-level-padding: 12px;
  --el-menu-level-padding: 10px;
  --el-menu-icon-width: 20px;
  --el-menu-item-font-size: 13.5px;
  --el-menu-bg-color: var(--sidebar-bg);
  --el-menu-hover-bg-color: var(--sidebar-hover-bg);
}

.side-menu :deep(.el-menu-item),
.side-menu :deep(.el-sub-menu__title) {
  margin: 2px 0;
  border-radius: 8px;
  transition: background-color 0.18s ease, color 0.18s ease;
}

.side-menu :deep(.el-sub-menu .el-menu) {
  background: var(--sidebar-sub-bg);
}

.side-menu :deep(.el-sub-menu .el-menu-item) {
  background: var(--sidebar-sub-bg);
  font-size: 13px;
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

.side-menu :deep(.el-sub-menu__icon-arrow) {
  right: 10px;
  font-size: 12px;
  color: var(--sidebar-sub-text);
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
  top: 9px;
  bottom: 9px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: #409eff;
}

.right-container {
  min-width: 0;
}

/* 顶栏：52px 紧凑高度，白色底 + 细分隔线 */
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: var(--na-surface, #ffffff);
  border-bottom: 1px solid var(--na-border, #e4e9f2);
  padding: 0 20px;
}

.header-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.page-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--na-text-primary, #1f2937);
  white-space: nowrap;
}

.page-desc {
  padding-left: 10px;
  border-left: 1px solid var(--na-border, #e4e9f2);
  font-size: 12.5px;
  color: var(--na-text-secondary, #7a869a);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.user-trigger {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 10px 4px 6px;
  border-radius: 20px;
  cursor: pointer;
  outline: none;
  color: var(--na-text-primary, #1f2937);
  transition: background-color 0.18s ease;
}

.user-trigger:hover {
  background: #f4f7fd;
}

.user-avatar {
  width: 28px;
  height: 28px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}

.username {
  font-size: 13.5px;
  font-weight: 500;
}

/* 内容区：左右留白略大、上下留白收紧 */
.main {
  display: flex;
  flex-direction: column;
  padding: 8px var(--na-page-padding-x, 16px) 12px;
  overflow: hidden;
  background: var(--na-bg-page, #f4f6fb);
}

/* 平板及以下宽度自动收起侧边菜单为浮层，释放右侧内容宽度 */
@media (max-width: 1024px) {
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
    outline: none;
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
    padding: 0 12px;
  }

  .header-left {
    gap: 8px;
  }

  .page-desc {
    display: none;
  }

  .main {
    padding: 8px 8px 10px;
  }
}
</style>
