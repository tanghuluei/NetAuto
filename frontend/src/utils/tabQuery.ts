import { ref, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'

/**
 * 让菜单页的标签页与 URL 查询参数 tab 保持同步。
 *
 * - 首次进入按 ?tab= 初始化，非法值回退到默认标签；
 * - 切换标签时替换当前地址，保留其他查询参数；
 * - 浏览器前进/后退或从仪表盘跳转时，反向更新当前标签。
 */
export function useTabQuery<T extends string>(
  tabs: readonly T[],
  fallback: T,
  aliases: Record<string, T> = {}
): Ref<T> {
  const route = useRoute()
  const router = useRouter()

  function resolve(value: unknown): T {
    if (typeof value === 'string') {
      const normalized = aliases[value] || value
      if ((tabs as readonly string[]).includes(normalized)) {
        return normalized as T
      }
    }
    return fallback
  }

  const activeTab = ref(resolve(route.query.tab)) as Ref<T>

  watch(activeTab, (tab) => {
    if (resolve(route.query.tab) === tab) return
    router.replace({ path: route.path, query: { ...route.query, tab } })
  })

  watch(
    () => route.query.tab,
    (value) => {
      const tab = resolve(value)
      if (tab !== activeTab.value) activeTab.value = tab
    }
  )

  return activeTab
}
