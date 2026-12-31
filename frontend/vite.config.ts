import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig, loadEnv, type Plugin } from 'vite'
import vue from '@vitejs/plugin-vue'

const frontendDir = path.dirname(fileURLToPath(import.meta.url))
const projectRoot = path.resolve(frontendDir, '..')

/** 解析日志根目录：优先 LOG_DIR（由看门狗/启动脚本导出），默认项目根目录 logs。 */
function resolveLogDir(): string {
  const configured = (process.env.LOG_DIR || '').trim()
  if (configured) return path.resolve(configured)
  return path.join(projectRoot, 'logs')
}

/**
 * 本地看门狗前端运行时状态插件。
 *
 * Vite 实际监听成功后把 node 进程 PID、实例令牌与实际端口原子写入
 * logs/.state/heartbeat/frontend.json；看门狗据此校验状态归属并探测实际监听端口，
 * 避免旧进程占用默认端口或端口自动顺延造成“假健康”。进程关闭时只清理属于本进程的文件。
 */
function runtimeStatusPlugin(configuredHost: string, configuredPort: number): Plugin {
  let statusPath = ''

  const removeStatus = () => {
    if (!statusPath) return
    try {
      const data = JSON.parse(fs.readFileSync(statusPath, 'utf8'))
      if (Number(data?.pid) !== process.pid) return
    } catch {
      return
    }
    try {
      fs.unlinkSync(statusPath)
    } catch {
      // 文件已不存在或被其他进程替换时忽略
    }
  }

  const writeStatus = (actualHost: string, actualPort: number) => {
    const dir = path.join(resolveLogDir(), '.state', 'heartbeat')
    fs.mkdirSync(dir, { recursive: true })
    statusPath = path.join(dir, 'frontend.json')
    const payload: Record<string, unknown> = {
      bind_host: actualHost || configuredHost || 'localhost',
      port: actualPort || configuredPort,
      pid: process.pid,
      updated_at: Date.now() / 1000
    }
    const token = (process.env.NETAUTO_INSTANCE_TOKEN || '').trim()
    if (token) payload.instance_token = token
    const tempPath = path.join(dir, `.frontend.json.${process.pid}.tmp`)
    try {
      fs.writeFileSync(tempPath, JSON.stringify(payload), 'utf8')
      fs.renameSync(tempPath, statusPath)
    } catch {
      try {
        if (fs.existsSync(tempPath)) fs.unlinkSync(tempPath)
      } catch {
        // 临时文件清理失败不影响 Vite 运行
      }
    }
  }

  return {
    name: 'netauto-runtime-status',
    configureServer(server) {
      const httpServer = server.httpServer
      const handleListening = () => {
        const address = httpServer?.address()
        const actualPort =
          address && typeof address === 'object' ? address.port : configuredPort
        const actualHost =
          address && typeof address === 'object' ? address.address : configuredHost
        writeStatus(actualHost, actualPort)
      }
      if (httpServer) {
        if (httpServer.listening) handleListening()
        else httpServer.once('listening', handleListening)
        httpServer.once('close', removeStatus)
      }
      process.once('exit', removeStatus)
    }
  }
}

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', '')
  const port = Number(env.VITE_PORT || 5173)
  const apiProxy = env.VITE_API_PROXY || 'http://localhost:8000'
  const host = env.VITE_HOST || 'localhost'

  return {
    plugins: [vue(), runtimeStatusPlugin(host, port)],
    server: {
      host,
      port,
      // 端口被占用时直接启动失败，由看门狗发现进程退出后清理重试，避免自动换端口导致探测失真
      strictPort: true,
      proxy: {
        '/api': {
          target: apiProxy,
          changeOrigin: true
        }
      }
    }
  }
})
