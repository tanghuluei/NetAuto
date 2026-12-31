/**
 * 表单项标签点击守卫
 *
 * 背景：Element Plus 的 el-form-item 标签宽度固定，标签文本右侧大片空白区域
 * 点击时仍会触发原生 <label for> 聚焦关联输入框。
 *
 * 方案：不再使用 MutationObserver 包装标签文本节点（避免全局 DOM 改写与持续监听开销），
 * 改为在 document 捕获阶段做一次点击判断：
 * - 仅处理直接点击在 .el-form-item__label 本身上的事件（点击 label 内的自定义 slot 子元素不拦截）；
 * - 通过 Range.getClientRects 判断点击坐标是否落在标签的直接文本区域上：
 *   命中文本区域允许浏览器原生聚焦输入框（保留无障碍访问），落在空白区域则 preventDefault。
 */

function isPointInTextRects(label: HTMLElement, clientX: number, clientY: number): boolean {
  // 文本区域边缘允许 2px 容差，避免高 DPI 缩放下贴合文字边缘点击被误判
  const tolerance = 2
  const range = document.createRange()
  for (const node of Array.from(label.childNodes)) {
    if (node.nodeType !== Node.TEXT_NODE || !node.textContent?.trim()) continue
    range.selectNodeContents(node)
    for (const rect of Array.from(range.getClientRects())) {
      if (
        clientX >= rect.left - tolerance &&
        clientX <= rect.right + tolerance &&
        clientY >= rect.top - tolerance &&
        clientY <= rect.bottom + tolerance
      ) {
        return true
      }
    }
  }
  return false
}

function onDocumentClick(event: MouseEvent) {
  if (event.defaultPrevented || event.button !== 0) return
  const target = event.target
  if (!(target instanceof HTMLElement)) return
  if (!target.classList.contains('el-form-item__label')) return
  // 自定义标签 slot 的子元素点击目标不是 label 本身；直接点击 label 空白区域才拦截
  if (!isPointInTextRects(target, event.clientX, event.clientY)) {
    event.preventDefault()
  }
}

/** 安装全局标签点击守卫，返回卸载函数（供测试 / HMR 使用）。 */
export function installLabelClickGuard(): () => void {
  document.addEventListener('click', onDocumentClick, true)
  return () => document.removeEventListener('click', onDocumentClick, true)
}
