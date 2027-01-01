import { getLayoutDefaults } from '../api'
import type { UiLayoutDefaults, UiLayoutDefaultsPayload } from '../types'
import { PAGE_SIZE_OPTIONS, PAGE_SIZE_STORAGE_PREFIX } from './pageSize'
import { TABLE_COLUMN_WIDTH_PREFIX } from './tableColumnWidth'

/** 当前浏览器已应用过的全局默认布局版本号 */
const LAYOUT_DEFAULTS_VERSION_KEY = 'netauto.layout_defaults_version'

function keysWithPrefix(prefix: string): string[] {
  const keys: string[] = []
  try {
    for (let index = 0; index < window.localStorage.length; index += 1) {
      const key = window.localStorage.key(index)
      if (key && key.startsWith(prefix)) keys.push(key)
    }
  } catch {
    /* 浏览器禁用本地存储时返回空 */
  }
  return keys
}

/** 收集当前浏览器里所有分页大小与表格列宽，供隐藏页面保存为全局默认值 */
export function collectCurrentLayout(): UiLayoutDefaultsPayload {
  const page_sizes: Record<string, number> = {}
  const table_widths: Record<string, Record<string, number>> = {}
  try {
    for (const storageKey of keysWithPrefix(PAGE_SIZE_STORAGE_PREFIX)) {
      const value = Number(window.localStorage.getItem(storageKey))
      const rounded = Math.round(value)
      // 仅收集全站统一分页选项内的值，旧预设值不进入全局默认布局
      if (Number.isFinite(value) && PAGE_SIZE_OPTIONS.includes(rounded)) {
        page_sizes[storageKey.slice(PAGE_SIZE_STORAGE_PREFIX.length)] = rounded
      }
    }
    for (const storageKey of keysWithPrefix(TABLE_COLUMN_WIDTH_PREFIX)) {
      const raw = window.localStorage.getItem(storageKey)
      if (!raw) continue
      const parsed = JSON.parse(raw)
      if (!parsed || typeof parsed !== 'object') continue
      const columns: Record<string, number> = {}
      for (const [columnKey, rawWidth] of Object.entries(parsed)) {
        const width = Number(rawWidth)
        if (columnKey && Number.isFinite(width) && width > 0) {
          columns[columnKey] = Math.round(width)
        }
      }
      if (Object.keys(columns).length > 0) {
        table_widths[storageKey.slice(TABLE_COLUMN_WIDTH_PREFIX.length)] = columns
      }
    }
  } catch {
    /* 单个键解析失败时跳过 */
  }
  return { page_sizes, table_widths }
}

/**
 * 应用服务端默认布局。
 * 版本号变化时先清空当前浏览器全部列宽 / 分页记录，再写入新默认值，实现强制覆盖；
 * 版本号相同则保留用户之后自行拖拽 / 选择的分页记录。
 */
export function applyLayoutDefaults(defaults: UiLayoutDefaults | null | undefined): boolean {
  if (!defaults) return false
  const version = Number(defaults.version || 0)
  if (!Number.isFinite(version) || version <= 0) return false
  let localVersion = 0
  try {
    localVersion = Number(window.localStorage.getItem(LAYOUT_DEFAULTS_VERSION_KEY) || 0)
  } catch {
    return false
  }
  if (localVersion === version) return false
  try {
    for (const key of keysWithPrefix(PAGE_SIZE_STORAGE_PREFIX)) {
      window.localStorage.removeItem(key)
    }
    for (const key of keysWithPrefix(TABLE_COLUMN_WIDTH_PREFIX)) {
      window.localStorage.removeItem(key)
    }
    for (const [key, rawValue] of Object.entries(defaults.page_sizes || {})) {
      const value = Number(rawValue)
      const rounded = Math.round(value)
      // 历史默认布局中的非统一选项（如 10/20/30）忽略写入，页面读取时自动回退默认 50
      if (key && Number.isFinite(value) && PAGE_SIZE_OPTIONS.includes(rounded)) {
        window.localStorage.setItem(PAGE_SIZE_STORAGE_PREFIX + key, String(rounded))
      }
    }
    for (const [tableKey, rawColumns] of Object.entries(defaults.table_widths || {})) {
      if (!tableKey || !rawColumns || typeof rawColumns !== 'object') continue
      const columns: Record<string, number> = {}
      for (const [columnKey, rawWidth] of Object.entries(rawColumns)) {
        const width = Number(rawWidth)
        if (columnKey && Number.isFinite(width) && width > 0) {
          columns[columnKey] = Math.round(width)
        }
      }
      if (Object.keys(columns).length > 0) {
        window.localStorage.setItem(
          TABLE_COLUMN_WIDTH_PREFIX + tableKey,
          JSON.stringify(columns)
        )
      }
    }
    window.localStorage.setItem(LAYOUT_DEFAULTS_VERSION_KEY, String(version))
    return true
  } catch {
    /* 写入失败时不更新版本号，下次进入页面可重试 */
    return false
  }
}

// 布局默认值短时间内不会变化：路由每次切换都请求接口会增加无谓延迟，
// 因此缓存最近一次结果并在短暂 TTL 内复用；并发导航共用同一个在途请求。
const LAYOUT_DEFAULTS_CACHE_TTL_MS = 60_000
let cachedLayoutDefaults: UiLayoutDefaults | null = null
let cachedAt = 0
let inflightLayoutDefaults: Promise<UiLayoutDefaults> | null = null

/** 保存默认布局或退出登录后清空缓存，确保下次导航立即拉取最新版本。 */
export function invalidateLayoutDefaultsCache(): void {
  cachedLayoutDefaults = null
  cachedAt = 0
  inflightLayoutDefaults = null
}

/** 路由切换 / 页面刷新时拉取服务端默认布局，版本更新则强制覆盖本地记录 */
export async function syncServerLayoutDefaults(force = false): Promise<void> {
  try {
    const now = Date.now()
    if (!force && cachedLayoutDefaults && now - cachedAt < LAYOUT_DEFAULTS_CACHE_TTL_MS) {
      applyLayoutDefaults(cachedLayoutDefaults)
      return
    }
    if (!inflightLayoutDefaults) {
      inflightLayoutDefaults = getLayoutDefaults().finally(() => {
        inflightLayoutDefaults = null
      })
    }
    const defaults = await inflightLayoutDefaults
    cachedLayoutDefaults = defaults
    cachedAt = Date.now()
    applyLayoutDefaults(defaults)
  } catch {
    /* 接口异常时不影响正常页面与已有本地记录 */
  }
}
