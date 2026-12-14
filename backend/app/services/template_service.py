from typing import Any

from jinja2 import StrictUndefined, meta, nodes
from jinja2.sandbox import SandboxedEnvironment

env = SandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
)

# Jinja 内置/常用全局名，不作为用户需要填写的变量展示
_BUILTIN_NAMES = {
    "range",
    "dict",
    "lipsum",
    "cycler",
    "joiner",
    "namespace",
    "true",
    "false",
    "none",
    "True",
    "False",
    "None",
}


class TemplateRenderError(Exception):
    pass


def _root_names(node) -> set[str]:
    """获取 for 循环可迭代对象里的根变量名，例如 vlans / data.items()。"""
    if isinstance(node, nodes.Name):
        return {node.name}
    if isinstance(node, nodes.Getattr):
        return _root_names(node.node)
    if isinstance(node, nodes.Getitem):
        return _root_names(node.node)
    if isinstance(node, nodes.Call):
        return _root_names(node.func)
    if isinstance(node, nodes.Filter):
        return _root_names(node.node)
    if isinstance(node, nodes.Test):
        return _root_names(node.node)
    if isinstance(node, nodes.Concat):
        result: set[str] = set()
        for item in node.nodes:
            result |= _root_names(item)
        return result
    return set()


def extract_variable_info(body: str) -> dict[str, list[str]]:
    """从 Jinja2 模板中提取需要用户填写的变量。

    - variables: 所有未声明的变量名
    - list_variables: 被 for 循环当作列表/可迭代对象使用的变量名
    """
    try:
        ast = env.parse(body or "")
    except Exception:
        return {"variables": [], "list_variables": []}

    names = {
        name
        for name in meta.find_undeclared_variables(ast)
        if name not in _BUILTIN_NAMES
    }

    list_names: set[str] = set()
    for loop in ast.find_all(nodes.For):
        list_names |= _root_names(loop.iter)

    # 按变量在模板中首次出现的位置排序，而不是字母顺序
    ordered: list[str] = []
    seen: set[str] = set()
    for node in ast.find_all(nodes.Name):
        if getattr(node, "ctx", "") != "load":
            continue
        if node.name not in names or node.name in seen:
            continue
        seen.add(node.name)
        ordered.append(node.name)
    # 极端情况下（例如仅出现在导入路径中）补上遗漏的变量
    for name in sorted(names - seen):
        ordered.append(name)

    variables = ordered
    return {
        "variables": variables,
        "list_variables": [name for name in variables if name in list_names],
    }


def render_template(
    body: str, variables: dict[str, Any] | None = None, schema: dict | None = None
) -> str:
    # 变量 Schema 已废弃：保留参数仅为兼容旧调用，渲染时不再做 schema 校验。
    variables = variables or {}
    try:
        template = env.from_string(body or "")
        return template.render(**variables)
    except Exception as exc:
        raise TemplateRenderError(f"模板渲染失败: {exc}") from exc


def parse_schema_text(text: str | None) -> dict:
    """兼容旧版本接口：前端可能直接传 JSON 字符串，统一转成 dict。"""
    if not text:
        return {}
    if isinstance(text, dict):
        return text
    import json

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TemplateRenderError(f"变量 Schema 不是合法 JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise TemplateRenderError("变量 Schema 必须是 JSON 对象")
    return parsed
