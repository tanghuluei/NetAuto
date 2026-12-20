import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '../stores/auth'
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
      // 旧地址保留跳转，避免历史链接或书签失效；统一落到工单申请的对应标签页
      {
        path: 'network/mac-whitelist',
        redirect: () => ({ path: '/network/apply', query: { tab: 'mac_whitelist' } })
      },
      {
        path: 'network/ip-binding',
        redirect: () => ({ path: '/network/apply', query: { tab: 'ip_binding' } })
      },
      {
        path: 'network/international',
        redirect: () => ({ path: '/network/apply', query: { tab: 'international' } })
      },
      // 导入导出菜单已移除：工单导出迁到工单申请各标签，台账导入导出保留在设备清单
      { path: 'network/import-export', redirect: '/network/apply' },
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
        meta: { title: '系统日志', roles: ['admin'], description: '记录平台内的关键操作行为，并查看业务日志' }
      },
      // 旧地址保留跳转，避免历史链接或书签失效；查询参数一并保留（如信息采集的 tab）
      { path: 'devices', redirect: (to) => ({ path: '/automation/devices', query: to.query }) },
      { path: 'templates', redirect: (to) => ({ path: '/config/templates', query: to.query }) },
      { path: 'batch-deploy', redirect: (to) => ({ path: '/config/batch-deploy', query: to.query }) },
      { path: 'transfers', redirect: (to) => ({ path: '/config/transfers', query: to.query }) },
      { path: 'collectors', redirect: (to) => ({ path: '/config/collectors', query: to.query }) },
      { path: 'automations', redirect: (to) => ({ path: '/system/scheduled-tasks', query: to.query }) },
      { path: 'scheduled-tasks', redirect: (to) => ({ path: '/system/scheduled-tasks', query: to.query }) },
      // 旧定时任务地址保留跳转，避免历史链接或书签失效
      { path: 'automation/scheduled-tasks', redirect: (to) => ({ path: '/system/scheduled-tasks', query: to.query }) },
      { path: 'automation/schedules', redirect: (to) => ({ path: '/system/scheduled-tasks', query: to.query }) },
      // 用户管理已抽为一级菜单：本地用户 / AD 域同步用户；旧地址保留跳转
      { path: 'users', redirect: (to) => ({ path: '/users/local', query: to.query }) },
      { path: 'settings', redirect: (to) => ({ path: '/system/settings', query: to.query }) },
      { path: 'system-logs', redirect: (to) => ({ path: '/system/logs', query: to.query }) },
      { path: 'automation', redirect: '/automation/devices' },
      { path: 'system', redirect: '/system/settings' },
      { path: 'system/users', redirect: (to) => ({ path: '/users/local', query: to.query }) },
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
        path: 'aaa',
        name: 'aaa-auth',
        component: () => import('../views/AaaAuth.vue'),
        meta: { title: '3A 认证', roles: ['admin'], description: '管理 RADIUS 服务器、认证分权策略与认证 / 计费审计' }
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
        meta: { title: '系统设置', roles: ['admin'], description: '设备超时、日志轮转、备份保留与 FTP/TFTP 服务配置；修改后无需重启服务' }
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
    path: '/:pathMatch(.*)*',
    redirect: '/'
  }
]

const router = createRouter({
  history: createWebHistory(),
  routes
})

router.beforeEach(async (to) => {
  const auth = useAuthStore()

  if (auth.token && !auth.user) {
    try {
      await auth.fetchMe()
    } catch {
      auth.logout()
    }
  }

  if (to.path !== '/login' && !auth.token) {
    return {
      path: '/login',
      query: to.fullPath === '/' ? undefined : { redirect: to.fullPath }
    }
  }

  if (to.path === '/login' && auth.token) {
    return { path: auth.homePath }
  }

  // 已登录用户每次切换页面 / 刷新前同步全局默认布局；版本号更新时先强制覆盖本地记录再进入页面
  if (auth.token) {
    await syncServerLayoutDefaults()
  }

  // 三种角色只能访问各自菜单对应的页面，越权访问统一回到当前角色首页
  const allowedRoles = to.meta.roles as Role[] | undefined
  const role = auth.user?.role
  if (allowedRoles && (!role || !allowedRoles.includes(role))) {
    const homePath = auth.homePath
    // 角色无效（例如历史数据未迁移）且已经无法找到可访问首页时，退出登录避免死循环
    if (to.path === homePath) {
      ElMessage.error('当前账号角色无效，请联系管理员')
      auth.logout()
      return { path: '/login' }
    }
    ElMessage.error('当前账号无权访问该页面')
    return { path: homePath }
  }
})

router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : ''
  document.title = title ? `${title} - NetAuto` : 'NetAuto'
})

export default router
