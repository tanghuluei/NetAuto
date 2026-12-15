import { defineStore } from 'pinia'

interface PageHeaderState {
  /** 使用覆盖说明的路由路径 */
  path: string
  /** 运行时覆盖的页面说明，为空时回退到路由 meta.description */
  description: string
}

/**
 * 页面头部说明的运行时覆盖状态。
 * 路由 meta.description 作为默认说明，页面可用它展示实时统计（如设备数量）。
 */
export const usePageHeaderStore = defineStore('pageHeader', {
  state: (): PageHeaderState => ({
    path: '',
    description: ''
  }),
  actions: {
    set(path: string, description: string) {
      this.path = path
      this.description = description
    },
    reset() {
      this.path = ''
      this.description = ''
    }
  }
})
