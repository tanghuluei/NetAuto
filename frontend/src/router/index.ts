import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '../stores/auth'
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
        path: 'automation/templates',
        name: 'templates',
        component: () => import('../views/Templates.vue'),
        meta: { title: '配置生成', roles: ['admin'], description: '维护配置模板内容，渲染后生成配置，供批量下发直接使用' }
      },
      {
        path: 'automation/batch-deploy',
        name: 'batch-deploy',
        component: () => import('../views/BatchDeploy.vue'),
        meta: { title: '批量下发', roles: ['admin'], description: '读取配置生成中已保存的配置，直接批量下发到设备' }
      },
      {
        path: 'automation/transfers',
        name: 'transfers',
        component: () => import('../views/Transfers.vue'),
        meta: { title: '文件传输', roles: ['admin'], description: '通过 FTP / SCP / SFTP / TFTP 向设备上传或下载文件' }
      },
      {
        path: 'automation/collectors',
        name: 'collectors',
        component: () => import('../views/Collectors.vue'),
        meta: { title: '信息采集', roles: ['admin'], description: '选择采集模板与设备后直接执行，结果可导出 Excel / CSV' }
      },
      {
        path: 'automation/schedules',
        name: 'automations',
        component: () => import('../views/Automations.vue'),
        meta: { title: '自动任务', roles: ['admin'], description: '定时备份、巡检和保存设备配置' }
      },
      {
        path: 'automation/config-check',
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
        path: 'system/logs',
        name: 'system-logs',
        component: () => import('../views/SystemLogs.vue'),
        meta: { title: '系统日志', roles: ['admin'], description: '记录平台内的关键操作行为，并查看业务下发日志' }
      },
      // 旧地址保留跳转，避免历史链接或书签失效；查询参数一并保留（如信息采集的 tab）
      { path: 'devices', redirect: (to) => ({ path: '/automation/devices', query: to.query }) },
      { path: 'templates', redirect: (to) => ({ path: '/automation/templates', query: to.query }) },
      { path: 'batch-deploy', redirect: (to) => ({ path: '/automation/batch-deploy', query: to.query }) },
      { path: 'transfers', redirect: (to) => ({ path: '/automation/transfers', query: to.query }) },
      { path: 'collectors', redirect: (to) => ({ path: '/automation/collectors', query: to.query }) },
      { path: 'automations', redirect: (to) => ({ path: '/automation/schedules', query: to.query }) },
      { path: 'users', redirect: (to) => ({ path: '/system/users', query: to.query }) },
      { path: 'settings', redirect: (to) => ({ path: '/system/settings', query: to.query }) },
      { path: 'system-logs', redirect: (to) => ({ path: '/system/logs', query: to.query }) },
      { path: 'automation', redirect: '/automation/devices' },
      { path: 'system', redirect: '/system/users' },
      {
        path: 'system/users',
        name: 'users',
        component: () => import('../views/Users.vue'),
        meta: { title: '用户管理', roles: ['admin'], description: '管理平台账号、角色与启用状态' }
      },
      {
        path: 'system/settings',
        name: 'settings',
        component: () => import('../views/Settings.vue'),
        meta: { title: '系统设置', roles: ['admin'], description: '设备超时、日志轮转与备份保留策略；修改后无需重启服务' }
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
