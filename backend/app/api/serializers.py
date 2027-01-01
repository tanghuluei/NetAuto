from datetime import datetime, timezone
from typing import Any


def iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        # SQLite 不保存时区，统一按 UTC 解释，前端再转本地时间
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def user_dict(user) -> dict[str, Any]:
    source = getattr(user, "source", "local") or "local"
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "source": source,
        "ldap_dn": getattr(user, "ldap_dn", "") or "",
        # AD 域同步用户密码由域控管理，永远不触发平台首次登录强制改密
        "must_change_password": bool(getattr(user, "must_change_password", False))
        and source != "ldap",
        "created_at": iso(user.created_at),
    }


def device_dict(device) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "host": device.host,
        "port": device.port,
        "vendor": device.vendor,
        "region": device.region or "",
        "device_type": device.device_type or "",
        "protocol": device.protocol,
        "source": getattr(device, "source", "manual") or "manual",
        "username": device.username or "",
        "has_password": bool(device.password_enc),
        "has_enable_password": bool(device.enable_password_enc),
        "model": device.model,
        "description": device.description,
        "created_at": iso(device.created_at),
        "updated_at": iso(device.updated_at),
    }


def version_dict(version, with_body: bool = True) -> dict[str, Any]:
    data = {
        "id": version.id,
        "template_id": version.template_id,
        "version": version.version,
        "variables_schema": version.variables_schema or {},
        "changelog": version.changelog,
        "created_by": version.created_by,
        "created_at": iso(version.created_at),
    }
    if with_body:
        data["body"] = version.body
    return data


def template_dict(template, with_versions: bool = False) -> dict[str, Any]:
    from app.services.template_service import extract_variable_info

    versions = template.versions or []
    latest = versions[0] if versions else None
    variable_info = extract_variable_info(latest.body if latest else "")
    data = {
        "id": template.id,
        "name": template.name,
        "body": latest.body if latest else "",
        "variables": variable_info["variables"],
        "list_variables": variable_info["list_variables"],
        "version_count": len(versions),
        "latest_version": version_dict(latest, with_body=False) if latest else None,
        "latest_version_id": latest.id if latest else None,
        "created_at": iso(template.created_at),
        "updated_at": iso(template.updated_at),
    }
    if with_versions:
        data["versions"] = [version_dict(v) for v in versions]
    return data


def batch_deploy_dict(
    task, with_targets: bool = False, with_logs: bool = False
) -> dict[str, Any]:
    data = {
        "id": task.id,
        "name": task.name,
        # 批量下发保存的配置快照，详情下发给前端供编辑时使用
        "raw_config": task.raw_config or "",
        "total": task.total,
        "succeeded": task.succeeded,
        "failed": task.failed,
        "skipped": task.skipped,
        "max_concurrency": task.max_concurrency,
        "stop_on_error": task.stop_on_error,
        "backup_before_deploy": bool(getattr(task, "backup_before_deploy", True)),
        "status": task.status,
        "created_by": task.created_by,
        "created_at": iso(task.created_at),
        "started_at": iso(task.started_at),
        "finished_at": iso(task.finished_at),
        "heartbeat_at": iso(task.heartbeat_at),
        "message": task.message,
    }
    if with_targets:
        # 默认不内联执行日志：日志可能达数百 KB/目标，统一按需走目标日志接口读取
        data["targets"] = [
            batch_deploy_target_dict(t, with_log=with_logs)
            for t in sorted(task.targets, key=lambda x: x.id)
        ]
    return data


def batch_deploy_target_dict(target, with_log: bool = False) -> dict[str, Any]:
    log_path = getattr(target, "log_path", "") or ""
    log = ""
    if with_log:
        if log_path:
            from app.core.log_setup import read_log

            log = read_log(log_path, 200_000)
        else:
            log = target.log or ""
    return {
        "id": target.id,
        "device_id": target.device_id,
        "device_name": target.device_name,
        "device_ip": getattr(target, "device_ip", ""),
        "status": target.status,
        "message": target.message,
        "log": log,
        "log_path": log_path,
        "backup_id": target.backup_id,
        "started_at": iso(target.started_at),
        "finished_at": iso(target.finished_at),
        "heartbeat_at": iso(target.heartbeat_at),
    }


def network_deploy_target_dict(target, with_log: bool = False) -> dict[str, Any]:
    """业务工单下发目标快照与执行结果字典。"""
    data = {
        "id": target.id,
        "task_id": target.task_id,
        "target_type": target.target_type,
        "target_id": target.target_id,
        "target_name": target.target_name,
        "target_ip": target.target_ip,
        "target_port": target.target_port,
        "protocol": target.protocol,
        "brand_model": target.brand_model,
        "endpoint_key": target.endpoint_key,
        "status": target.status,
        "command": target.command or "",
        "message": target.message or "",
        "result_details": target.result_details or [],
        "log_path": target.log_path or "",
        "attempt_count": int(target.attempt_count or 0),
        "started_at": iso(target.started_at),
        "finished_at": iso(target.finished_at),
        "heartbeat_at": iso(target.heartbeat_at),
    }
    if with_log and target.log_path:
        from app.core.log_setup import read_log

        data["log"] = read_log(target.log_path, 200_000)
    return data


def network_deploy_task_dict(
    task, with_targets: bool = False, with_logs: bool = False
) -> dict[str, Any]:
    """业务工单下发/撤销任务字典；with_targets=True 时附带目标明细与展开结果。"""
    data = {
        "id": task.id,
        "module": task.module,
        "request_id": task.request_id,
        "action": task.action,
        "status": task.status,
        "idempotency_key": task.idempotency_key,
        "parent_task_id": task.parent_task_id,
        "attempt": task.attempt,
        "total": task.total,
        "succeeded": task.succeeded,
        "failed": task.failed,
        "skipped": task.skipped,
        "created_by": task.created_by,
        "message": task.message or "",
        "started_at": iso(task.started_at),
        "finished_at": iso(task.finished_at),
        "heartbeat_at": iso(task.heartbeat_at),
        "created_at": iso(task.created_at),
    }
    if with_targets:
        targets = sorted(task.targets or [], key=lambda item: item.id)
        # 默认不内联目标日志，避免多设备任务详情响应膨胀；需要时显式传 with_logs=True
        data["targets"] = [
            network_deploy_target_dict(target, with_log=with_logs) for target in targets
        ]
        from app.services.network.deploy_task_service import flatten_target_results

        data["results"] = flatten_target_results(targets)
    return data


def backup_dict(backup, with_content: bool = False) -> dict[str, Any]:
    data = {
        "id": backup.id,
        "device_id": backup.device_id,
        "device_name": backup.device_name,
        "source": backup.source,
        "sha256": backup.sha256,
        "size": backup.size,
        "is_changed": backup.is_changed,
        "created_by": backup.created_by,
        "created_at": iso(backup.created_at),
    }
    if with_content:
        data["content"] = backup.content
    return data


def collection_task_dict(
    task, runs=None, with_runs: bool = False, stats=None
) -> dict[str, Any]:
    data = {
        "id": task.id,
        "name": task.name,
        "status": task.status,
        "collector_ids": task.collector_ids or [],
        "device_ids": task.device_ids or [],
        "max_concurrency": int(getattr(task, "max_concurrency", 20) or 20),
        "created_by": task.created_by,
        "created_at": iso(task.created_at),
        "started_at": iso(task.started_at),
        "finished_at": iso(task.finished_at),
        "heartbeat_at": iso(task.heartbeat_at),
        "total": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped": 0,
        "running": 0,
    }
    if stats:
        for key in ("total", "succeeded", "failed", "skipped", "running"):
            data[key] = int(stats.get(key, 0))
    if with_runs:
        data["runs"] = [run_dict(r, with_result=True) for r in (runs or [])]
    return data


def collector_variant_dict(variant) -> dict[str, Any]:
    return {
        "id": variant.id,
        "vendor": variant.vendor or "",
        "command": variant.command or "",
        "textfsm_template": variant.textfsm_template or "",
        "textfsm_header_cn": variant.textfsm_header_cn or {},
    }


def collector_dict(collector) -> dict[str, Any]:
    variants = sorted(
        getattr(collector, "variants", []) or [], key=lambda v: (v.vendor or "", v.id)
    )
    return {
        "id": collector.id,
        "name": collector.name,
        "variants": [collector_variant_dict(v) for v in variants],
        "vendors": [v.vendor for v in variants if v.vendor],
        "created_at": iso(collector.created_at),
    }


def run_dict(run, with_result: bool = False) -> dict[str, Any]:
    data = {
        "id": run.id,
        "collector_id": run.collector_id,
        "collector_name": run.collector_name,
        "device_id": run.device_id,
        "device_name": run.device_name,
        "status": run.status,
        "error": run.error,
        "log_path": getattr(run, "log_path", "") or "",
        "created_by": run.created_by,
        "created_at": iso(run.created_at),
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
        "heartbeat_at": iso(run.heartbeat_at),
    }
    if with_result:
        data["result"] = run.result or {}
        log_path = getattr(run, "log_path", "") or ""
        if log_path:
            from app.core.log_setup import read_log

            data["log"] = read_log(log_path, 200_000)
        else:
            data["log"] = run.raw or ""
    return data


def transfer_job_dict(job, with_targets: bool = False) -> dict[str, Any]:
    data = {
        "id": job.id,
        "name": job.name,
        "protocol": job.protocol,
        "direction": job.direction,
        "remote_path": job.remote_path,
        "local_dir": job.local_dir,
        "port": getattr(job, "port", None),
        "concurrency": job.concurrency,
        "username": getattr(job, "username", "") or "",
        "has_password": bool(getattr(job, "password_enc", "")),
        "status": job.status,
        "total_files": job.total_files,
        "total_bytes": job.total_bytes,
        "transferred_bytes": job.transferred_bytes,
        "created_by": job.created_by,
        "created_at": iso(job.created_at),
        "started_at": iso(job.started_at),
        "finished_at": iso(job.finished_at),
        "heartbeat_at": iso(job.heartbeat_at),
        "message": job.message,
    }
    if with_targets:
        data["targets"] = [
            transfer_target_dict(t) for t in sorted(job.targets, key=lambda x: x.id)
        ]
    return data


def transfer_target_dict(target) -> dict[str, Any]:
    return {
        "id": target.id,
        "device_id": target.device_id,
        "device_name": target.device_name,
        "device_host": target.device_host,
        "file_name": target.file_name,
        "local_path": target.local_path,
        "remote_path": target.remote_path,
        "file_size": target.file_size,
        "transferred": target.transferred,
        "speed": target.speed,
        "status": target.status,
        "message": target.message,
        "started_at": iso(target.started_at),
        "finished_at": iso(target.finished_at),
        "heartbeat_at": iso(target.heartbeat_at),
    }


def discover_policy_dict(policy) -> dict[str, Any]:
    """自动发现策略序列化：字段与前端策略编辑表单保持一致。"""
    return {
        "id": policy.id,
        "name": policy.name or "",
        "enabled": bool(policy.enabled),
        "sort_order": int(policy.sort_order or 0),
        "match_all": bool(policy.match_all),
        "match_mode": policy.match_mode or "any",
        "ip_operator": policy.ip_operator or "",
        "ip_value": policy.ip_value or "",
        "name_operator": policy.name_operator or "",
        "name_value": policy.name_value or "",
        "vendor_operator": policy.vendor_operator or "",
        "vendor_value": policy.vendor_value or "",
        "model_operator": policy.model_operator or "",
        "model_value": policy.model_value or "",
        "region": policy.region or "",
        "device_type": policy.device_type or "",
    }


def scheduled_task_dict(scheduled_task) -> dict[str, Any]:
    targets = scheduled_task.targets or []
    return {
        "id": scheduled_task.id,
        "name": scheduled_task.name,
        "kind": scheduled_task.kind,
        "collector_ids": scheduled_task.collector_ids or [],
        "device_ids": [item.device_id for item in targets if item.device_id],
        "device_names": [item.device_name for item in targets if item.device_name],
        "cron": scheduled_task.cron,
        "enabled": scheduled_task.enabled,
        "retention_days": scheduled_task.retention_days or 3,
        # 自动发现配置：密码仅返回是否已配置，不回显明文/密文
        "discover_targets": scheduled_task.discover_targets or "",
        "discover_protocol": scheduled_task.discover_protocol or "ssh",
        "discover_port": scheduled_task.discover_port or 22,
        # snmp+cli 回退到 SSH / Telnet 时使用的端口
        "discover_ssh_port": getattr(scheduled_task, "discover_ssh_port", None) or 22,
        "discover_telnet_port": getattr(scheduled_task, "discover_telnet_port", None)
        or 23,
        "discover_username": scheduled_task.discover_username or "",
        "has_discover_password": bool(scheduled_task.discover_password_enc),
        "has_discover_enable_password": bool(scheduled_task.discover_enable_password_enc),
        "has_discover_community": bool(scheduled_task.discover_community_enc),
        "max_concurrency": int(getattr(scheduled_task, "max_concurrency", 20) or 20),
        # 自动发现分类策略：按顺序返回，命中后决定设备区域 / 类型
        "discover_policies": [
            discover_policy_dict(policy)
            for policy in (getattr(scheduled_task, "discover_policies", None) or [])
        ],
        # 自动发现设备加入设备管理的登录配置（密码仅返回是否已配置）；
        # discover_login_protocol / discover_login_port 仅纯 SNMP 任务使用，snmp+cli 下不再读取（命中统一按实际通道与 discover_ssh_port / discover_telnet_port 加入）
        "discover_login_protocol": scheduled_task.discover_login_protocol or "ssh",
        "discover_login_port": scheduled_task.discover_login_port or 22,
        "discover_login_username": scheduled_task.discover_login_username or "",
        "has_discover_login_password": bool(
            scheduled_task.discover_login_password_enc
        ),
        "has_discover_login_enable_password": bool(
            scheduled_task.discover_login_enable_password_enc
        ),
        "last_run_at": iso(scheduled_task.last_run_at),
        "next_run_at": iso(scheduled_task.next_run_at),
    }


def scheduled_task_run_dict(run) -> dict[str, Any]:
    return {
        "id": run.id,
        "scheduled_task_id": run.scheduled_task_id,
        "scheduled_task_name": run.scheduled_task_name,
        "kind": run.kind,
        "trigger": run.trigger,
        "status": run.status,
        "total": run.total,
        "succeeded": run.succeeded,
        "failed": run.failed,
        "message": run.message,
        "created_by": run.created_by,
        "created_at": iso(run.created_at),
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
        "heartbeat_at": iso(run.heartbeat_at),
    }


def config_check_item_dict(item) -> dict[str, Any]:
    return {
        "id": item.id,
        "content": item.content or "",
        "mode": item.mode or "regex",
    }


def config_check_step_dict(step) -> dict[str, Any]:
    items = [config_check_item_dict(item) for item in step.items or []]
    relation = step.relation or "and"
    expression = (getattr(step, "expression", "") or "").strip()
    if not expression:
        # 旧规则未保存表达式时，按原 relation 推导默认表达式方便前端回显
        sep = " or " if relation == "or" else " and "
        expression = sep.join(str(index) for index in range(1, len(items) + 1))
    return {
        "id": step.id,
        "step_no": step.step_no,
        "relation": relation,
        "expression": expression,
        "items": items,
    }


def config_check_branch_dict(branch) -> dict[str, Any]:
    from app.services.config_check_service import combine_branch_checks

    # 分支直接暴露检查项与组合表达式；旧数据中分支下的多个步骤会合并为一个表达式
    step_dicts = [config_check_step_dict(step) for step in branch.steps or []]
    checks = combine_branch_checks(step_dicts)
    return {
        "id": branch.id,
        "sort_order": branch.sort_order,
        "condition_content": branch.condition_content or "",
        "condition_mode": branch.condition_mode or "regex",
        "expression": checks["expression"],
        "items": checks["items"],
    }


def config_check_rule_dict(rule) -> dict[str, Any]:
    # 统一规则类型：整份配置步骤与配置块分支可同时配置
    check_type = "unified"
    # 仅返回规则级步骤（整份配置检查）；配置块分支检查项统一由 branches 返回
    steps = [
        config_check_step_dict(step)
        for step in rule.steps or []
        if getattr(step, "branch_id", None) is None
    ]
    branches = [
        config_check_branch_dict(branch)
        for branch in sorted(
            rule.branches or [],
            key=lambda item: (
                item.sort_order if item.sort_order is not None else 0,
                item.id or 0,
            ),
        )
    ]
    branch_item_count = sum(len(branch["items"]) for branch in branches)
    step_item_count = sum(len(step["items"]) for step in steps)
    return {
        "id": rule.id,
        "name": rule.name,
        "created_by": rule.created_by or "",
        "created_at": iso(rule.created_at),
        "updated_at": iso(rule.updated_at),
        "check_type": check_type,
        "block_start_content": rule.block_start_content or "",
        "block_start_mode": rule.block_start_mode or "regex",
        "block_end_content": rule.block_end_content or "",
        "block_end_mode": rule.block_end_mode or "regex",
        "steps": steps,
        "branches": branches,
        "branch_count": len(branches),
        # 配置块检查不再有步骤层级，step_count 仅统计整份配置检查的步骤
        "step_count": len(steps),
        "item_count": step_item_count + branch_item_count,
    }


def config_check_result_dict(result) -> dict[str, Any]:
    return {
        "id": result.id,
        "run_id": result.run_id,
        "device_id": result.device_id,
        "device_name": result.device_name,
        "device_ip": getattr(result, "device_ip", "") or "",
        "status": result.status,
        "message": result.message or "",
        "detail": result.detail or {},
        "started_at": iso(result.started_at),
        "finished_at": iso(result.finished_at),
        "heartbeat_at": iso(result.heartbeat_at),
    }


def config_check_run_dict(run, with_results: bool = False) -> dict[str, Any]:
    data = {
        "id": run.id,
        "rule_id": run.rule_id,
        "rule_name": run.rule_name,
        "device_ids": getattr(run, "device_ids", None) or [],
        "source": run.source,
        "max_concurrency": int(getattr(run, "max_concurrency", 20) or 20),
        "status": run.status,
        "total": run.total,
        "passed": run.passed,
        "failed": run.failed,
        "message": run.message or "",
        "created_by": run.created_by or "",
        "created_at": iso(run.created_at),
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
        "heartbeat_at": iso(run.heartbeat_at),
    }
    if with_results:
        data["results"] = [
            config_check_result_dict(result) for result in run.results or []
        ]
    return data
