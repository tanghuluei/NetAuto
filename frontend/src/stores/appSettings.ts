import { defineStore } from 'pinia'
import { getPublicSettings } from '../api'
import type { NetworkModule, NetworkPublicSettings } from '../types'

interface AppSettingsState {
  batchDeployPollInterval: number
  collectionPollInterval: number
  dashboardPollInterval: number
  passwordMinLength: number
  forceChangeOnFirstLogin: boolean
  taskDefaultMaxConcurrency: number
  taskDefaultStopOnError: boolean
  dangerCheckEnabled: boolean
  /** 业务工单审批/下发确认开关与当前用户审批权限 */
  network: NetworkPublicSettings
  loaded: boolean
}

function defaultNetworkSettings(): NetworkPublicSettings {
  return {
    mac_whitelist_require_approval: false,
    ip_binding_require_approval: false,
    international_require_approval: true,
    mac_whitelist_deploy_confirm: true,
    ip_binding_deploy_confirm: true,
    international_deploy_confirm: true,
    import_export_enabled: true,
    can_approve: {
      mac_whitelist: false,
      ip_binding: false,
      international: false
    }
  }
}

export const useAppSettingsStore = defineStore('appSettings', {
  state: (): AppSettingsState => ({
    batchDeployPollInterval: 5,
    collectionPollInterval: 5,
    dashboardPollInterval: 30,
    passwordMinLength: 6,
    forceChangeOnFirstLogin: true,
    taskDefaultMaxConcurrency: 20,
    taskDefaultStopOnError: true,
    dangerCheckEnabled: true,
    network: defaultNetworkSettings(),
    loaded: false
  }),
  getters: {
    /** 任一模块有审批权限（菜单与路由守卫使用） */
    canApproveAny: (state) => Object.values(state.network.can_approve).some(Boolean)
  },
  actions: {
    async load(force = false) {
      if (this.loaded && !force) return
      try {
        const settings = await getPublicSettings()
        this.batchDeployPollInterval = Math.max(
          1,
          settings.batch_deploy_poll_interval || 5
        )
        this.collectionPollInterval = Math.max(1, settings.collection_poll_interval || 5)
        this.dashboardPollInterval = Math.max(5, settings.dashboard_poll_interval || 30)
        this.passwordMinLength = Math.max(6, settings.password_min_length || 6)
        this.forceChangeOnFirstLogin = !!settings.force_change_on_first_login
        this.taskDefaultMaxConcurrency = Math.max(
          1,
          settings.task_default_max_concurrency || 20
        )
        this.taskDefaultStopOnError = settings.task_default_stop_on_error !== false
        this.dangerCheckEnabled = settings.danger_check_enabled !== false
        if (settings.network) {
          this.network = settings.network
        }
      } catch {
        // 公共设置获取失败时使用内置默认值，不阻塞页面
      } finally {
        this.loaded = true
      }
    },
    networkApproval(module: NetworkModule): boolean {
      if (module === 'mac_whitelist') return this.network.mac_whitelist_require_approval
      if (module === 'ip_binding') return this.network.ip_binding_require_approval
      return this.network.international_require_approval
    },
    networkDeployConfirm(module: NetworkModule): boolean {
      if (module === 'mac_whitelist') return this.network.mac_whitelist_deploy_confirm
      if (module === 'ip_binding') return this.network.ip_binding_deploy_confirm
      return this.network.international_deploy_confirm
    },
    canApprove(module: NetworkModule): boolean {
      return !!this.network.can_approve[module]
    }
  }
})
