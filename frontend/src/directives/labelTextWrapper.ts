/**
 * 标签文本包裹指令
 *
 * 解决 Element Plus el-form-item 的 label 宽度由 label-width 固定，
 * 导致标签文本右侧大片 padding 区域可点击并触发关联输入框聚焦的问题。
 *
 * 方案：
 * 1. CSS .el-form-item__label { pointer-events: none } 禁用整体点击代理
 * 2. 本指令将标签内的直接文本节点包裹在 <span class="label-text"> 中
 * 3. CSS .el-form-item__label .label-text { pointer-events: auto } 恢复文本点击聚焦
 *
 * 这样既保持标签列对齐美观，又消除了空白区域误触发。
 */

export function setupLabelTextWrapper() {
  // 使用 MutationObserver 监听 DOM 变化，处理动态渲染的表单
  const observer = new MutationObserver(() => {
    wrapLabelTexts()
  })

  // 初始包裹
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      wrapLabelTexts()
      observer.observe(document.body, { childList: true, subtree: true })
    })
  } else {
    wrapLabelTexts()
    observer.observe(document.body, { childList: true, subtree: true })
  }

  function wrapLabelTexts() {
    const labels = document.querySelectorAll('.el-form-item__label')
    labels.forEach((label) => {
      // 已处理过的跳过（已有 .label-text 子元素）
      if (label.querySelector('.label-text')) return

      // 只处理直接包含文本节点的 label（非 slot label）
      const textNodes: Text[] = []
      label.childNodes.forEach((node) => {
        // 仅收集非空文本节点；按 Node.TEXT_NODE 过滤后收窄类型，避免 TS 将 ChildNode 误判为 Text
        if (node.nodeType === Node.TEXT_NODE && node.textContent?.trim()) {
          textNodes.push(node as Text)
        }
      })

      if (textNodes.length === 0) return

      // 将所有连续文本节点合并包裹
      textNodes.forEach((textNode) => {
        const span = document.createElement('span')
        span.className = 'label-text'
        span.textContent = textNode.textContent
        label.replaceChild(span, textNode)
      })
    })
  }

  // 返回清理函数（开发环境 HMR 可能需要）
  return () => observer.disconnect()
}