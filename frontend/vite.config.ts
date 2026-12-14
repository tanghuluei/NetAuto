import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const port = Number(env.VITE_PORT || 5173)
  const apiProxy = env.VITE_API_PROXY || 'http://localhost:8000'

  return {
    plugins: [vue()],
    server: {
      port,
      proxy: {
        '/api': {
          target: apiProxy,
          changeOrigin: true
        }
      }
    }
  }
})
