import { onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'

export interface AutoRefreshOptions {
  /** 刷新间隔（毫秒），默认 5000 */
  interval?: number
  /** 额外启用条件，例如仅当前标签页激活时刷新 */
  enabled?: () => boolean
  /** 浏览器标签页从后台切回前台时是否立即刷新一次，默认 true */
  refreshOnVisible?: boolean
}

/**
 * 页面级自动刷新（目前仅仪表盘使用，其他页面均由用户手动点击刷新）：
 * - 仅当用户仍停留在当前页面路由时执行，离开页面后不请求；
 * - 浏览器标签页处于后台（隐藏 / 最小化 / 切到其他标签）时跳过，避免无效请求消耗服务器资源；
 * - 浏览器标签页切回前台时立即补刷一次（需仍停留在仪表盘页面），便于看到最新数据；
 * - 同一时间只允许一个自动刷新请求在执行，避免接口较慢时请求堆积。
 */
export function useAutoRefresh(
  task: () => void | Promise<void>,
  options: AutoRefreshOptions = {}
) {
  const route = useRoute()
  const routePath = route.path
  const interval = Math.max(1000, options.interval ?? 5000)
  let timer: number | undefined
  let running = false

  function canRun() {
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') {
      return false
    }
    if (route.path !== routePath) return false
    if (options.enabled && !options.enabled()) return false
    return true
  }

  async function refresh() {
    if (running || !canRun()) return
    running = true
    try {
      await task()
    } finally {
      running = false
    }
  }

  function handleVisibilityChange() {
    if (document.visibilityState === 'visible' && options.refreshOnVisible !== false) {
      refresh()
    }
  }

  onMounted(() => {
    timer = window.setInterval(refresh, interval)
    document.addEventListener('visibilitychange', handleVisibilityChange)
  })

  onUnmounted(() => {
    if (timer !== undefined) window.clearInterval(timer)
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  })
}
