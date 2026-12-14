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
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "email": user.email,
        "role": user.role,
        "is_active": user.is_active,
        "must_change_password": bool(getattr(user, "must_change_password", False)),
        "created_at": iso(user.created_at),
    }


def device_dict(device) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "host": device.host,
        "port": device.port,
        "vendor": device.vendor,
        "protocol": device.protocol,
        "username": device.username or "",
        "has_password": bool(device.password_enc),
        "has_enable_password": bool(device.enable_password_enc),
        "model": device.model,
        "serial": device.serial,
        "status": device.status,
        "last_seen_at": iso(device.last_seen_at),
        "last_message": device.last_message,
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
        "vendor": template.vendor,
        "body": latest.body if latest else "",
        "variables": variable_info["variables"],
        "list_variables": variable_info["list_variables"],
        "version_count": len(versions),
        "latest_version": version_dict(latest, with_body=False) if latest else None,
        "latest_version_id": latest.id if latest else None,
        "has_generated_config": bool((getattr(template, "generated_config", "") or "").strip()),
        "generated_at": iso(getattr(template, "generated_at", None)),
        "created_at": iso(template.created_at),
        "updated_at": iso(template.updated_at),
    }
    if with_versions:
        data["generated_config"] = getattr(template, "generated_config", "") or ""
        data["versions"] = [version_dict(v) for v in versions]
    return data


def batch_deploy_dict(task, with_targets: bool = False) -> dict[str, Any]:
    data = {
        "id": task.id,
        "name": task.name,
        "mode": task.mode,
        "template_version_id": task.template_version_id,
        "variables": task.variables or {},
        # 模板任务保存的是生成配置快照；详情下发给前端供编辑时保留，列表可沿用同一字段
        "raw_config": task.raw_config or "",
        "total": task.total,
        "succeeded": task.succeeded,
        "failed": task.failed,
        "skipped": task.skipped,
        "max_concurrency": task.max_concurrency,
        "stop_on_error": task.stop_on_error,
        "status": task.status,
        "created_by": task.created_by,
        "created_at": iso(task.created_at),
        "started_at": iso(task.started_at),
        "finished_at": iso(task.finished_at),
        "message": task.message,
    }
    if with_targets:
        data["targets"] = [
            batch_deploy_target_dict(t) for t in sorted(task.targets, key=lambda x: x.id)
        ]
    return data


def batch_deploy_target_dict(target) -> dict[str, Any]:
    log_path = getattr(target, "log_path", "") or ""
    if log_path:
        from app.core.log_setup import read_log

        log = read_log(log_path, 200_000)
    else:
        log = target.log
    return {
        "id": target.id,
        "device_id": target.device_id,
        "device_name": target.device_name,
        "status": target.status,
        "message": target.message,
        "rendered_config": target.rendered_config,
        "diff": target.diff,
        "log": log,
        "log_path": log_path,
        "backup_id": target.backup_id,
        "started_at": iso(target.started_at),
        "finished_at": iso(target.finished_at),
    }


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
    }


def collector_dict(collector) -> dict[str, Any]:
    variants = sorted(
        getattr(collector, "variants", []) or [], key=lambda v: (v.vendor or "", v.id)
    )
    return {
        "id": collector.id,
        "name": collector.name,
        "description": collector.description,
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
        "status": job.status,
        "total_files": job.total_files,
        "total_bytes": job.total_bytes,
        "transferred_bytes": job.transferred_bytes,
        "created_by": job.created_by,
        "created_at": iso(job.created_at),
        "started_at": iso(job.started_at),
        "finished_at": iso(job.finished_at),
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
    }


def schedule_dict(schedule) -> dict[str, Any]:
    targets = schedule.targets or []
    return {
        "id": schedule.id,
        "name": schedule.name,
        "kind": schedule.kind,
        "collector_ids": schedule.collector_ids or [],
        "device_ids": [item.device_id for item in targets if item.device_id],
        "device_names": [item.device_name for item in targets if item.device_name],
        "cron": schedule.cron,
        "enabled": schedule.enabled,
        "last_run_at": iso(schedule.last_run_at),
        "next_run_at": iso(schedule.next_run_at),
    }


def schedule_run_dict(run) -> dict[str, Any]:
    return {
        "id": run.id,
        "schedule_id": run.schedule_id,
        "schedule_name": run.schedule_name,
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
    }


def config_check_item_dict(item) -> dict[str, Any]:
    return {
        "id": item.id,
        "content": item.content or "",
        "mode": item.mode or "contains",
    }


def config_check_step_dict(step) -> dict[str, Any]:
    return {
        "id": step.id,
        "step_no": step.step_no,
        "relation": step.relation or "and",
        "remark": step.remark or "",
        "items": [config_check_item_dict(item) for item in step.items or []],
    }


def config_check_rule_dict(rule) -> dict[str, Any]:
    steps = [config_check_step_dict(step) for step in rule.steps or []]
    return {
        "id": rule.id,
        "name": rule.name,
        "description": rule.description or "",
        "created_by": rule.created_by or "",
        "created_at": iso(rule.created_at),
        "updated_at": iso(rule.updated_at),
        "steps": steps,
        "step_count": len(steps),
        "item_count": sum(len(step["items"]) for step in steps),
    }


def config_check_result_dict(result) -> dict[str, Any]:
    return {
        "id": result.id,
        "run_id": result.run_id,
        "device_id": result.device_id,
        "device_name": result.device_name,
        "status": result.status,
        "message": result.message or "",
        "detail": result.detail or {},
        "started_at": iso(result.started_at),
        "finished_at": iso(result.finished_at),
    }


def config_check_run_dict(run, with_results: bool = False) -> dict[str, Any]:
    data = {
        "id": run.id,
        "rule_id": run.rule_id,
        "rule_name": run.rule_name,
        "source": run.source,
        "status": run.status,
        "total": run.total,
        "passed": run.passed,
        "failed": run.failed,
        "message": run.message or "",
        "created_by": run.created_by or "",
        "created_at": iso(run.created_at),
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
    }
    if with_results:
        data["results"] = [
            config_check_result_dict(result) for result in run.results or []
        ]
    return data
