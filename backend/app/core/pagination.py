"""后端列表接口统一分页工具。

所有服务端分页接口均按 ``offset = (page - 1) * page_size``、``limit = page_size``
计算当前页数据。集中在此处可避免各路由重复书写分页公式，后续调整分页规则时只需修改一处。
"""

from sqlalchemy.orm import Query


def paginate(query: Query, page: int, page_size: int) -> Query:
    """为已排序的查询附加统一分页偏移与条数限制。"""
    return query.offset((page - 1) * page_size).limit(page_size)
