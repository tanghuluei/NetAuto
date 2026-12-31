import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import './styles.css'
import App from './App.vue'
import router from './router'
import PersistentTable from './components/PersistentTable.vue'
import { installLabelClickGuard } from './directives/labelClickGuard'

const app = createApp(App)

// 图标均在页面 / 组件内按需具名导入，不再全量注册图标库，显著减小入口包体积
app.use(createPinia())
app.use(router)

// Element Plus 全量安装时会注册内置 ElTable，随后同名注册 PersistentTable 会触发
// 「Component "ElTable" has already been registered」警告；这里在安装期间临时跳过内置
// ElTable 的注册，其他组件照常注册，安装结束后恢复原始 component 方法再注册自定义表格。
const originalRegisterComponent = app.component.bind(app)
let skipBuiltinElTable = true
const interceptComponent = (name: string, component?: any) => {
  if (skipBuiltinElTable && name === 'ElTable') return app
  return component === undefined
    ? (originalRegisterComponent as any)(name)
    : (originalRegisterComponent as any)(name, component)
}
;(app as any).component = interceptComponent
try {
  app.use(ElementPlus, { locale: zhCn })
} finally {
  skipBuiltinElTable = false
  ;(app as any).component = originalRegisterComponent
}
// 全局覆盖 el-table，使所有表格支持拖拽列宽后持久化（存于浏览器 localStorage）
app.component('ElTable', PersistentTable)

// 表单标签点击守卫：仅点击文字区域触发聚焦，空白区域不误触发（替代原全局 DOM 监听）
installLabelClickGuard()

app.mount('#app')
