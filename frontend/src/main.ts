import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import 'element-plus/dist/index.css'
import './styles.css'
import App from './App.vue'
import router from './router'
import PersistentTable from './components/PersistentTable.vue'
import { setupLabelTextWrapper } from './directives/labelTextWrapper'

const app = createApp(App)

for (const [key, component] of Object.entries(ElementPlusIconsVue)) {
  app.component(key, component as any)
}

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

// 标签文本包裹：修复 label 空白区域误触发，保持对齐美观
setupLabelTextWrapper()

app.mount('#app')
