import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAppSettingsStore } from '../stores/appSettings'
import { useAuthStore } from '../stores/auth'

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
        meta: { title: '仪表盘', description: '网络设备与自动化任务概览' }
      },
      {
        path: 'devices',
        name: 'devices',
        component: () => import('../views/Devices.vue'),
        meta: { title: '设备管理', description: '维护网络设备资产与连接信息' }
      },
      {
        path: 'templates',
        name: 'templates',
        component: () => import('../views/Templates.vue'),
        meta: { title: '配置生成', description: '维护配置模板内容，渲染后生成配置，供批量下发直接使用' }
      },
      {
        path: 'batch-deploy',
        name: 'batch-deploy',
        component: () => import('../views/BatchDeploy.vue'),
        meta: { title: '批量下发', description: '读取配置生成中已保存的配置，直接批量下发到设备' }
      },
      {
        path: 'transfers',
        name: 'transfers',
        component: () => import('../views/Transfers.vue'),
        meta: { title: '文件传输', description: '通过 FTP / SCP / SFTP / TFTP 向设备上传或下载文件' }
      },
      {
        path: 'collectors',
        name: 'collectors',
        component: () => import('../views/Collectors.vue'),
        meta: { title: '信息采集', description: '选择采集模板与设备后直接执行，结果可导出 Excel / CSV' }
      },
      {
        path: 'automations',
        name: 'automations',
        component: () => import('../views/Automations.vue'),
        meta: { title: '自动任务', description: '定时备份、巡检和保存设备配置' }
      },
      {
        path: 'network/devices',
        name: 'network-devices',
        component: () => import('../views/network/Devices.vue'),
        meta: { title: '网络设备清单', admin: true, description: '维护网络设备与 DHCP 服务器台账，供业务下发匹配目标资源' }
      },
      {
        path: 'network/templates',
        name: 'network-templates',
        component: () => import('../views/network/CommandTemplates.vue'),
        meta: { title: '网络命令模板', admin: true, description: '维护 MAC白名单 / IP-MAC绑定 / 国际网权限的下发与撤销命令模板' }
      },
      {
        path: 'network/mac-whitelist',
        name: 'network-mac-whitelist',
        component: () => import('../views/network/MacWhitelist.vue'),
        meta: { title: 'MAC白名单', description: '登记并下发无线 MAC 白名单，按楼栋与业务类型匹配设备' }
      },
      {
        path: 'network/ip-binding',
        name: 'network-ip-binding',
        component: () => import('../views/network/IpBinding.vue'),
        meta: { title: 'IP-MAC绑定', description: '自动解析 DHCP Scope 并下发保留绑定' }
      },
      {
        path: 'network/international',
        name: 'network-international',
        component: () => import('../views/network/International.vue'),
        meta: { title: '国际网权限', description: '申请并下发国际网络访问权限' }
      },
      {
        path: 'network/approval',
        name: 'network-approval',
        component: () => import('../views/network/Approval.vue'),
        meta: { title: '工单审批', approver: true, description: '审批 MAC白名单 / IP-MAC绑定 / 国际网权限申请' }
      },
      {
        path: 'network/import-export',
        name: 'network-import-export',
        component: () => import('../views/network/ImportExport.vue'),
        meta: { title: '网络数据导入导出', admin: true, description: '工单数据 Excel 导入导出与全库备份还原' }
      },
      {
        path: 'system-logs',
        name: 'system-logs',
        component: () => import('../views/SystemLogs.vue'),
        meta: { title: '系统日志', description: '记录平台内的关键操作行为，并查看业务下发日志' }
      },
      {
        path: 'users',
        name: 'users',
        component: () => import('../views/Users.vue'),
        meta: { title: '用户管理', admin: true, description: '管理平台账号、角色与启用状态' }
      },
      {
        path: 'settings',
        name: 'settings',
        component: () => import('../views/Settings.vue'),
        meta: { title: '系统设置', admin: true, description: '设备超时、日志轮转与备份保留策略；修改后无需重启服务' }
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
    return { path: '/' }
  }

  if (to.meta.admin && !auth.isAdmin) {
    ElMessage.error('只有管理员可以访问该页面')
    return { path: '/' }
  }

  if (to.meta.approver && !auth.isAdmin) {
    // 审批人既可能是 approver 角色，也可能是系统设置中按用户名指定的账号
    const appSettings = useAppSettingsStore()
    await appSettings.load()
    if (!appSettings.canApproveAny) {
      ElMessage.error('当前账号没有网络管理工单的审批权限')
      return { path: '/' }
    }
  }
})

router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : ''
  document.title = title ? `${title} - NetAuto` : 'NetAuto'
})

export default router
