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
app.use(ElementPlus, { locale: zhCn })
// 全局覆盖 el-table，使所有表格支持拖拽列宽后持久化（存于浏览器 localStorage）
app.component('ElTable', PersistentTable)

// 标签文本包裹：修复 label 空白区域误触发，保持对齐美观
setupLabelTextWrapper()

app.mount('#app')
