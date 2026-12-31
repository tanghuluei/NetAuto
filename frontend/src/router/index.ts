import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { ElMessage } from 'element-plus'
import { setAuthExpiredNavigator, useAuthStore } from '../stores/auth'
import { getToken } from '../utils/tokenStorage'
import { syncServerLayoutDefaults } from '../utils/uiLayoutDefaults'
import type { Role } from '../types'

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('../views/Login.vue'),
    meta: { title: '登录' }
  },
  {
    path: '/',
    component: () => import('../layouts/MainLayout.vue'),
    children: [
      {
        path: '',
        name: 'dashboard',
        component: () => import('../views/Dashboard.vue'),
        meta: { title: '仪表盘', roles: ['admin'], description: '网络设备与自动化任务概览' }
      },
      {
        path: 'automation/devices',
        name: 'devices',
        component: () => import('../views/Devices.vue'),
        meta: { title: '设备管理', roles: ['admin'], description: '维护网络设备资产与连接信息' }
      },
      {
        path: 'config/templates',
        name: 'templates',
        component: () => import('../views/Templates.vue'),
        meta: { title: '配置生成', roles: ['admin'], description: '维护配置模板内容，渲染生成配置后可复制使用' }
      },
      {
        path: 'config/batch-deploy',
        name: 'batch-deploy',
        component: () => import('../views/BatchDeploy.vue'),
        meta: { title: '批量下发', roles: ['admin'], description: '填写配置内容后批量下发到设备，设备命令报错即停' }
      },
      {
        path: 'config/transfers',
        name: 'transfers',
        component: () => import('../views/Transfers.vue'),
        meta: { title: '文件传输', roles: ['admin'], description: '通过 FTP / SCP / SFTP / TFTP 向设备上传或下载文件' }
      },
      {
        path: 'config/collectors',
        name: 'collectors',
        component: () => import('../views/Collectors.vue'),
        meta: { title: '信息采集', roles: ['admin'], description: '选择采集模板与设备后直接执行，结果可导出 Excel' }
      },
      {
        path: 'config/config-check',
        name: 'config-check',
        component: () => import('../views/ConfigCheck.vue'),
        meta: { title: '配置检查', roles: ['admin'], description: '按自定义规则分步骤检查设备配置，步骤之间串联、步骤内支持且/或' }
      },
      {
        path: 'network/devices',
        name: 'network-devices',
        component: () => import('../views/network/Devices.vue'),
        meta: { title: '设备清单', roles: ['admin'], description: '维护业务设备与 DHCP 服务器台账，供工单下发匹配目标资源' }
      },
      {
        path: 'network/templates',
        name: 'network-templates',
        component: () => import('../views/network/CommandTemplates.vue'),
        meta: { title: '命令模板', roles: ['admin'], description: '维护 MAC白名单 / IP-MAC绑定 / 国际网权限的下发与撤销命令模板' }
      },
      {
        path: 'network/apply',
        name: 'network-apply',
        component: () => import('../views/network/Apply.vue'),
        meta: { title: '工单申请', roles: ['admin', 'viewer'], description: '提交 MAC白名单 / IP-MAC绑定 / 国际网权限申请，并查看本人申请记录' }
      },
      {
        path: 'network/approval',
        name: 'network-approval',
        component: () => import('../views/network/Approval.vue'),
        meta: { title: '工单审批', roles: ['admin', 'approver'], description: '审批 MAC白名单 / IP-MAC绑定 / 国际网权限工单' }
      },
      {
        path: 'system/scheduled-tasks',
        name: 'scheduled-tasks',
        component: () => import('../views/ScheduledTasks.vue'),
        meta: { title: '定时任务', roles: ['admin'], description: '定时备份、巡检和保存设备配置' }
      },
      {
        path: 'system/logs',
        name: 'system-logs',
        component: () => import('../views/SystemLogs.vue'),
        meta: { title: '系统日志', roles: ['admin'], description: '记录平台内的关键操作行为，并查看业务日志与运行日志' }
      },
      {
        path: 'users/local',
        name: 'local-users',
        component: () => import('../views/Users.vue'),
        meta: { title: '本地用户', roles: ['admin'], description: '管理本地平台账号、角色与启用状态' }
      },
      {
        path: 'users/sync',
        name: 'sync-users',
        component: () => import('../views/SyncUsers.vue'),
        meta: {
          title: '同步用户',
          roles: ['admin'],
          description: '配置 AD 域（LDAP）同步并维护域同步账号'
        }
      },
      {
        path: 'server-manage/radius',
        name: 'radius-server',
        component: () => import('../views/ServerManageRadius.vue'),
        meta: { title: 'RADIUS 服务器', roles: ['admin'], description: '管理 RADIUS 服务器、认证分权策略与认证 / 计费审计' }
      },
      {
        path: 'server-manage/file-server',
        name: 'file-server',
        component: () => import('../views/FileServer.vue'),
        meta: { title: '文件服务器', roles: ['admin'], description: '配置 FTP / TFTP 文件服务器并查看独立进程运行状态与共享根目录' }
      },
      {
        path: 'notifications',
        name: 'notifications',
        component: () => import('../views/Notifications.vue'),
        meta: { title: '外部通知', roles: ['admin'], description: '配置邮件、Webhook、企业微信、钉钉、飞书通知渠道并查看发送记录' }
      },
      {
        path: 'reports',
        name: 'reports',
        component: () => import('../views/Reports.vue'),
        meta: { title: '报表中心', roles: ['admin'], description: '生成配置、合规、审计、巡检报表并导出 Excel' }
      },
      {
        path: 'system/settings',
        name: 'settings',
        component: () => import('../views/Settings.vue'),
        meta: { title: '系统设置', roles: ['admin'], description: '超时设置、日志和备份配置；修改后无需重启服务' }
      },
      // 隐藏的管理员布局保存地址：不加入菜单，访问一次自动把当前浏览器布局存为全局默认值
      {
        path: 'ui-save',
        name: 'layout-defaults-save',
        component: () => import('../views/LayoutDefaultsSave.vue'),
        meta: { title: '保存默认布局', roles: ['admin'], description: '将当前浏览器中的表格列宽与分页大小保存为全局默认值' }
      }
    ]
  },
  {
    // 旧路径与不存在的地址直接进入 404 页面，不再重定向到首页
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('../views/NotFound.vue'),
    meta: { title: '404 页面不存在' }
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

// 正在执行的路由守卫数量：>0 表示导航尚未确认，登录重定向由守卫统一返回，避免双重导航互相取消或丢失 redirect
let guardInProgress = 0

/** 生成登录页重定向位置：保留原目标地址，登录后可返回（根路径 / 登录页自身不保留） */
function buildLoginLocation(redirectPath: string) {
  return {
    path: '/login',
    query: redirectPath && redirectPath !== '/' && redirectPath !== '/login'
      ? { redirect: redirectPath }
      : undefined,
    replace: true
  }
}

// 刷新失败 / 闲置超时 / 其他标签页退出时，由 authSession 通知 store 并统一跳回登录页（保留当前地址便于登录后返回）
setAuthExpiredNavigator(() => {
  // 启动或页面切换期间导航尚在守卫中：由守卫根据目标路由处理重定向，避免 router.replace 与守卫返回值竞争
  if (guardInProgress > 0) return
  const current = router.currentRoute.value
  // 首次导航尚未确认（START_LOCATION 无 matched）或当前已在登录页时不重复跳转
  if (!current.matched.length || current.name === 'login') return
  const redirect = current.fullPath
  void router.replace(buildLoginLocation(redirect))
})

router.beforeEach(async (to) => {
  guardInProgress += 1
  try {
    const auth = useAuthStore()
    // 按路由名称判断登录页：兼容尾斜杠写法，保证未登录时除登录页外任意路径都先进入登录流程
    const isLoginRoute = to.name === 'login'
    // 应用启动或首次导航时恢复本地 Access Token 的跨标签页同步与活跃保活（不在此处发起未等待的刷新）
    auth.restoreSession()

    // 本地没有 Access Token（浏览器重开 / 仅保留 Cookie）时，尝试用 HttpOnly Refresh Cookie 静默恢复登录态
    if (!auth.token && !isLoginRoute) {
      await auth.restoreSessionFromCookie()
    }

    // 认证校验：已有令牌但缺少用户信息时先向后端确认账号状态与角色
    if (auth.token && !auth.user) {
      try {
        await auth.fetchMe()
      } catch {
        // fetchMe 内部已尝试 401 自动刷新；仍失败则清理登录态并继续跳转登录页
        auth.clearLocalSession()
      }
    }

    // 第一优先级：未登录访问除登录页外的任意路径，统一重定向到登录页并保留原地址
    if (!isLoginRoute && !auth.token) {
      return buildLoginLocation(to.fullPath)
    }

    // 已登录（且用户信息已确认）访问登录页时回到对应角色首页
    if (isLoginRoute) {
      return auth.token ? { path: auth.homePath, replace: true } : true
    }

    // 已登录访问不存在的路径时回到当前角色首页，避免登录后停留在失效地址的 404 页面
    if (to.name === 'not-found') {
      ElMessage.error('页面不存在或访问路径已失效')
      return { path: auth.homePath, replace: true }
    }

    // 第二优先级：登录确认后，再按角色判断目标页面是否允许访问
    const allowedRoles = to.meta.roles as Role[] | undefined
    const role = auth.user?.role
    if (allowedRoles && (!role || !allowedRoles.includes(role))) {
      const homePath = auth.homePath
      // 角色无效（例如历史数据未迁移）且已经无法找到可访问首页时，退出登录避免死循环
      if (to.path === homePath) {
        ElMessage.error('当前账号角色无效，请联系管理员')
        await auth.logout()
        return { path: '/login', replace: true }
      }
      ElMessage.error('当前账号无权访问该页面')
      return { path: homePath, replace: true }
    }

    // 待改密账号后端仅放行本人信息与改密接口，跳过默认布局同步避免必然 403 的请求；
    // 业务页面在 MainLayout 中等待改密完成后才渲染并同步默认布局
    const mustChangePassword =
      !!auth.user?.must_change_password && auth.user?.source !== 'ldap'
    if (!mustChangePassword) {
      // 通过认证与越权校验后才同步全局默认布局，避免无权页面触发额外加载逻辑
      await syncServerLayoutDefaults()
    }
    // 布局同步期间会话可能因刷新失败被清理，此时仍要兜底回登录页
    if (!auth.token) {
      return buildLoginLocation(to.fullPath)
    }
    return true
  } finally {
    guardInProgress -= 1
  }
})

// 异步路由组件加载完成后、导航确认前再次校验登录态：防止守卫返回后令牌在组件加载期间失效仍进入受保护页面
router.beforeResolve((to) => {
  guardInProgress += 1
  try {
    const auth = useAuthStore()
    if (to.name !== 'login' && !auth.token) {
      return buildLoginLocation(to.fullPath)
    }
    return true
  } finally {
    guardInProgress -= 1
  }
})

router.afterEach((to, _from, failure) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : ''
  document.title = title ? `${title} - NetAuto` : 'NetAuto'
  // 被取消 / 重定向的失败导航不处理，交给新的导航守卫；成功确认后若登录态已被清空则兜底回登录页
  if (!failure && to.name !== 'login' && !getToken()) {
    void router.replace(buildLoginLocation(to.fullPath))
  }
})

export default router
