"""业务工单相关状态的中文展示标签。

数据库与接口内部仍使用英文状态码做条件判断与筛选，所有面向用户的文案、
导出表格、审计日志与业务日志统一通过本模块转换为中文，避免出现英文状态。
"""

from __future__ import annotations

# 工单基础状态
REQUEST_STATUS_LABELS = {
    "pending": "待审批",
    "approved": "待下发",
    "deploying": "下发中",
    "deployed": "已生效",
    "failed": "下发失败",
    "rejected": "已驳回",
}

# 独立撤销状态（空字符串表示未进入撤销流程）
UNDO_STATUS_LABELS = {
    "": "",
    "undoing": "撤销中",
    "undone": "已撤销",
    "undo_failed": "撤销失败",
}

# 后台任务 / 目标执行结果状态
TASK_STATUS_LABELS = {
    "pending": "等待执行",
    "queued": "排队中",
    "running": "执行中",
    "success": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "cancelled": "已取消",
    "skipped": "已跳过",
}


def request_status_label(status: str, undo_status: str = "") -> str:
    """返回工单展示状态：独立撤销状态优先于基础状态。"""
    undo = (undo_status or "").strip()
    if undo in ("undoing", "undone", "undo_failed"):
        return UNDO_STATUS_LABELS[undo]
    return REQUEST_STATUS_LABELS.get((status or "").strip(), status or "-")


def request_display_status(item) -> str:
    """返回工单模型对象的展示状态（中文）。"""
    return request_status_label(
        getattr(item, "status", "") or "",
        getattr(item, "undo_status", "") or "",
    )


def task_status_label(status: str) -> str:
    """返回后台下发/撤销任务或目标结果的展示状态（中文）。"""
    return TASK_STATUS_LABELS.get((status or "").strip(), status or "-")
