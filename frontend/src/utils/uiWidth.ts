/**
 * 前端自适应控件宽度估算工具
 *
 * 公共搜索框（SearchInput）与筛选下拉框（FilterSelect）共用同一套文本宽度估算规则，
 * 保证筛选栏内搜索框与下拉框的宽度计算口径一致、视觉紧凑。
 */

/**
 * 估算文本在 14px 系统字体下的展示宽度：
 * 中文字符 / 全角字符按 14px、ASCII 字符按 7.5px 估算，结果向上取整。
 */
export function estimateTextWidth(text: string): number {
  let width = 0
  for (const char of text) {
    width += /[\u0000-\u00ff]/.test(char) ? 7.5 : 14
  }
  return Math.ceil(width)
}

/**
 * 将估算宽度限制在 [min, max] 区间内，避免短文案留白过多或长文案撑破工具栏。
 */
export function clampWidth(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, Math.ceil(value)))
}
