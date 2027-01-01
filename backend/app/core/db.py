import json
import logging
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings
from app.core.realtime import install_db_realtime_hooks

logger = logging.getLogger(__name__)

settings = get_settings()

# SQLite 的文件目录必须提前存在
settings.data_path

_is_sqlite = settings.database_url.startswith("sqlite")
# SQLite 写锁等待上限（秒）：多线程写入下吸收瞬时锁竞争，同时避免异常情况阻塞过久；
# 连接参数 timeout 与 PRAGMA busy_timeout 共用同一值，防止两处配置不一致
SQLITE_BUSY_TIMEOUT_SECONDS = 15
_connect_args = (
    {"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_SECONDS}
    if _is_sqlite
    else {}
)

# 连接池参数：多个后台线程（RADIUS/传输/发现/批量任务）与 API 并发使用独立 Session，
# 显式配置池容量与等待时间，避免依赖默认 pool_size=5 / max_overflow=10 导致提前耗尽。
DB_POOL_SIZE = 20
DB_MAX_OVERFLOW = 40
DB_POOL_TIMEOUT_SECONDS = 30
DB_POOL_RECYCLE_SECONDS = 1800

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=DB_POOL_SIZE,
    max_overflow=DB_MAX_OVERFLOW,
    pool_timeout=DB_POOL_TIMEOUT_SECONDS,
    pool_recycle=DB_POOL_RECYCLE_SECONDS,
    connect_args=_connect_args,
    future=True,
)


if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_connection, _connection_record):  # pragma: no cover
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(
    bind=engine, autoflush=False, expire_on_commit=False, class_=Session
)
# 安装事务提交后的实时失效事件钩子：所有使用 Session 的 API / Worker / 独立服务自动生效
install_db_realtime_hooks()


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _table_columns(connection, table: str) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns(table)}


def _table_names(connection) -> set[str]:
    return set(inspect(connection).get_table_names())


def _add_column(connection, table: str, column: str, definition: str) -> None:
    if column not in _table_columns(connection, table):
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {definition}"))


def _drop_column(connection, table: str, column: str) -> None:
    if column not in _table_columns(connection, table):
        return
    try:
        connection.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
    except Exception:
        # SQLite 对参与外键的列可能拒绝 DROP；后续重建表时会处理，但需记录而非静默
        logger.warning("删除旧列失败，稍后由重建表迁移兜底: %s.%s", table, column)


def _drop_table(connection, table: str, cascade: bool = False) -> None:
    if table not in _table_names(connection):
        return
    suffix = " CASCADE" if cascade else ""
    connection.execute(text(f"DROP TABLE IF EXISTS {table}{suffix}"))


def _ensure_columns() -> None:
    """轻量兼容旧库：create_all 不会给已有表补列。"""
    with engine.begin() as connection:
        tables = _table_names(connection)
        if "users" in tables:
            _add_column(
                connection,
                "users",
                "must_change_password",
                "must_change_password BOOLEAN NOT NULL DEFAULT FALSE",
            )
            _add_column(
                connection,
                "users",
                "token_version",
                "token_version INTEGER NOT NULL DEFAULT 0",
            )
            # 用户来源与 AD 域同步账号 DN；旧库默认全部为本地账号
            _add_column(
                connection,
                "users",
                "source",
                "source VARCHAR(16) NOT NULL DEFAULT 'local'",
            )
            _add_column(
                connection,
                "users",
                "ldap_dn",
                "ldap_dn VARCHAR(512) NOT NULL DEFAULT ''",
            )
            connection.execute(
                text("CREATE INDEX IF NOT EXISTS ix_users_source ON users (source)")
            )
        for target_table in ("task_targets", "batch_deploy_targets"):
            if target_table in tables:
                _add_column(
                    connection,
                    target_table,
                    "log_path",
                    "log_path VARCHAR(512) NOT NULL DEFAULT ''",
                )
        if "batch_deploy_targets" in tables:
            # 目标设备快照增加设备 IP，旧记录从设备表回填
            _add_column(
                connection,
                "batch_deploy_targets",
                "device_ip",
                "device_ip VARCHAR(128) NOT NULL DEFAULT ''",
            )
            connection.execute(
                text(
                    "UPDATE batch_deploy_targets SET device_ip = COALESCE("
                    "(SELECT host FROM devices WHERE devices.id = batch_deploy_targets.device_id), '')"
                    " WHERE (device_ip IS NULL OR device_ip = '') AND device_id IS NOT NULL"
                )
            )
        if "config_check_results" in tables:
            # 配置检查结果增加设备 IP 快照，旧记录从设备表回填
            _add_column(
                connection,
                "config_check_results",
                "device_ip",
                "device_ip VARCHAR(128) NOT NULL DEFAULT ''",
            )
            connection.execute(
                text(
                    "UPDATE config_check_results SET device_ip = COALESCE("
                    "(SELECT host FROM devices WHERE devices.id = config_check_results.device_id), '')"
                    " WHERE (device_ip IS NULL OR device_ip = '') AND device_id IS NOT NULL"
                )
            )
        if "collector_runs" in tables:
            _add_column(
                connection,
                "collector_runs",
                "log_path",
                "log_path VARCHAR(512) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "collector_runs",
                "collection_task_id",
                "collection_task_id INTEGER",
            )
        if "collector_variants" in tables:
            # TextFSM 表头字段中文映射
            _add_column(
                connection,
                "collector_variants",
                "textfsm_header_cn",
                "textfsm_header_cn JSON NOT NULL DEFAULT '{}'",
            )
        if "collection_tasks" in tables:
            _add_column(
                connection,
                "collection_tasks",
                "max_concurrency",
                "max_concurrency INTEGER NOT NULL DEFAULT 20",
            )
        if "batch_deploy_tasks" in tables:
            # 批量下发「下发前自动备份」改为按任务在弹窗中选择，旧任务默认开启
            _add_column(
                connection,
                "batch_deploy_tasks",
                "backup_before_deploy",
                "backup_before_deploy BOOLEAN NOT NULL DEFAULT TRUE",
            )
        if "config_check_runs" in tables:
            # 配置检查记录保存目标设备 ID，编辑回显与重新执行使用
            _add_column(
                connection,
                "config_check_runs",
                "device_ids",
                "device_ids JSON NOT NULL DEFAULT '[]'",
            )
            # 配置检查并发数（1~32），旧记录默认 20
            _add_column(
                connection,
                "config_check_runs",
                "max_concurrency",
                "max_concurrency INTEGER NOT NULL DEFAULT 20",
            )
        if "devices" in tables:
            # 设备管理新增设备区域 / 设备类型，旧设备默认空串，后续编辑时补选
            _add_column(
                connection,
                "devices",
                "region",
                "region VARCHAR(32) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "devices",
                "device_type",
                "device_type VARCHAR(32) NOT NULL DEFAULT ''",
            )
            # 设备来源标记：旧设备按描述识别自动发现加入的记录
            _add_column(
                connection,
                "devices",
                "source",
                "source VARCHAR(16) NOT NULL DEFAULT 'manual'",
            )
            connection.execute(
                text(
                    "UPDATE devices SET source = 'discovery' "
                    "WHERE source = 'manual' AND description LIKE '自动发现%'"
                )
            )
        if "network_devices" in tables:
            # 业务网络设备支持 SSH / Telnet 与特权密码
            _add_column(
                connection,
                "network_devices",
                "protocol",
                "protocol VARCHAR(16) NOT NULL DEFAULT 'ssh'",
            )
            _add_column(
                connection,
                "network_devices",
                "enable_password_enc",
                "enable_password_enc TEXT NOT NULL DEFAULT ''",
            )
            # 可选 WiFi 名称列表：填写后汇总作为工单申请 WiFi 名称下拉选项（旧单值列由迁移转换）
            _add_column(
                connection,
                "network_devices",
                "wifi_names",
                "wifi_names JSON",
            )
        undo_datetime_type = (
            "DATETIME" if _is_sqlite else "TIMESTAMP WITH TIME ZONE"
        )
        for request_table in ("mac_whitelist", "ip_binding", "international_requests"):
            if request_table in tables:
                # 工单最近一次下发/撤销任务的结果或失败原因
                _add_column(
                    connection,
                    request_table,
                    "deploy_message",
                    "deploy_message TEXT NOT NULL DEFAULT ''",
                )
                # 独立撤销状态：旧工单默认未撤销，撤销成功后工单才允许删除
                _add_column(
                    connection,
                    request_table,
                    "undo_status",
                    "undo_status VARCHAR(20) NOT NULL DEFAULT ''",
                )
                _add_column(
                    connection,
                    request_table,
                    "undo_task_id",
                    "undo_task_id INTEGER",
                )
                _add_column(
                    connection,
                    request_table,
                    "undone_at",
                    f"undone_at {undo_datetime_type}",
                )
        if "config_check_rules" in tables:
            # 配置检查规则统一为 unified 类型；旧库缺列时先默认 unified，旧值由下方迁移改写
            _add_column(
                connection,
                "config_check_rules",
                "check_type",
                "check_type VARCHAR(16) NOT NULL DEFAULT 'unified'",
            )
            _add_column(
                connection,
                "config_check_rules",
                "block_start_content",
                "block_start_content TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "config_check_rules",
                "block_start_mode",
                "block_start_mode VARCHAR(12) NOT NULL DEFAULT 'regex'",
            )
            _add_column(
                connection,
                "config_check_rules",
                "block_end_content",
                "block_end_content TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "config_check_rules",
                "block_end_mode",
                "block_end_mode VARCHAR(12) NOT NULL DEFAULT 'regex'",
            )
        if "config_check_steps" in tables:
            # 步骤内检查项支持自定义 and/or 表达式，旧数据默认空串（回退按 relation 组合）
            _add_column(
                connection,
                "config_check_steps",
                "expression",
                "expression TEXT NOT NULL DEFAULT ''",
            )
            # 配置块检查支持多分支判断：步骤可归属到某个分支，旧数据为空
            _add_column(
                connection,
                "config_check_steps",
                "branch_id",
                "branch_id INTEGER",
            )
        if "scheduled_tasks" in tables:
            # 传输文件清理任务可配置保留天数，默认 3 天
            _add_column(
                connection,
                "scheduled_tasks",
                "retention_days",
                "retention_days INTEGER NOT NULL DEFAULT 3",
            )
            # 设备自动发现任务配置
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_targets",
                "discover_targets TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_protocol",
                "discover_protocol VARCHAR(16) NOT NULL DEFAULT 'ssh'",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_port",
                "discover_port INTEGER NOT NULL DEFAULT 22",
            )
            # SNMP + CLI 混合协议回退到 SSH / Telnet 时使用的端口
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_ssh_port",
                "discover_ssh_port INTEGER NOT NULL DEFAULT 22",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_telnet_port",
                "discover_telnet_port INTEGER NOT NULL DEFAULT 23",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_username",
                "discover_username VARCHAR(128) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_password_enc",
                "discover_password_enc TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_enable_password_enc",
                "discover_enable_password_enc TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_community_enc",
                "discover_community_enc TEXT NOT NULL DEFAULT ''",
            )
            # 定时任务统一并发数（1~32）：旧库从自动发现并发字段迁移并收敛，随后下线旧列
            scheduled_columns = _table_columns(connection, "scheduled_tasks")
            had_max_concurrency = "max_concurrency" in scheduled_columns
            _add_column(
                connection,
                "scheduled_tasks",
                "max_concurrency",
                "max_concurrency INTEGER NOT NULL DEFAULT 20",
            )
            if not had_max_concurrency and "discover_concurrency" in scheduled_columns:
                connection.execute(
                    text(
                        "UPDATE scheduled_tasks SET max_concurrency = "
                        "CASE WHEN discover_concurrency < 1 THEN 1 "
                        "WHEN discover_concurrency > 32 THEN 32 "
                        "ELSE discover_concurrency END "
                        "WHERE kind = 'discover'"
                    )
                )
                _drop_column(connection, "scheduled_tasks", "discover_concurrency")
            # 自动发现设备自动加入设备管理的登录配置
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_login_protocol",
                "discover_login_protocol VARCHAR(16) NOT NULL DEFAULT 'ssh'",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_login_port",
                "discover_login_port INTEGER NOT NULL DEFAULT 22",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_login_username",
                "discover_login_username VARCHAR(128) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_login_password_enc",
                "discover_login_password_enc TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "scheduled_tasks",
                "discover_login_enable_password_enc",
                "discover_login_enable_password_enc TEXT NOT NULL DEFAULT ''",
            )
        if "transfer_jobs" in tables:
            # 文件传输支持作业级账号密码，旧作业为空时回退设备凭据
            _add_column(
                connection,
                "transfer_jobs",
                "username",
                "username VARCHAR(128) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "transfer_jobs",
                "password_enc",
                "password_enc TEXT NOT NULL DEFAULT ''",
            )
        # RADIUS 增强配置与运行指标增量列：旧库无损补列，保留原有路由 / 外部服务器 / 运行状态数据
        radius_datetime_type = "DATETIME" if _is_sqlite else "TIMESTAMP WITH TIME ZONE"
        if "radius_routing_configs" in tables:
            _add_column(
                connection,
                "radius_routing_configs",
                "proxy_total_timeout_seconds",
                "proxy_total_timeout_seconds INTEGER NOT NULL DEFAULT 6",
            )
            _add_column(
                connection,
                "radius_routing_configs",
                "proxy_source_ip",
                "proxy_source_ip VARCHAR(64) NOT NULL DEFAULT ''",
            )
        if "radius_external_servers" in tables:
            _add_column(
                connection,
                "radius_external_servers",
                "probe_method",
                "probe_method VARCHAR(16) NOT NULL DEFAULT ''",
            )
        if "radius_runtime_states" in tables:
            _add_column(
                connection,
                "radius_runtime_states",
                "bind_host",
                "bind_host VARCHAR(64) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "radius_runtime_states",
                "listen_config_hash",
                "listen_config_hash VARCHAR(64) NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "radius_runtime_states",
                "config_reloaded_at",
                f"config_reloaded_at {radius_datetime_type}",
            )
            _add_column(
                connection,
                "radius_runtime_states",
                "last_reload_error",
                "last_reload_error TEXT NOT NULL DEFAULT ''",
            )
            for metric_column in (
                "auth_challenges",
                "auth_errors",
                "acct_accepts",
                "acct_errors",
                "dedup_hits",
                "dropped_rate_limit",
                "dropped_overload",
            ):
                _add_column(
                    connection,
                    "radius_runtime_states",
                    metric_column,
                    f"{metric_column} INTEGER NOT NULL DEFAULT 0",
                )
        # 后台任务心跳列：执行期间定期刷新，僵尸任务回收按最近心跳判断是否仍在运行；
        # 旧库启动时自动补列，兼容 SQLite 与 PostgreSQL 的时间类型
        heartbeat_type = "DATETIME" if _is_sqlite else "TIMESTAMP WITH TIME ZONE"
        for heartbeat_table in (
            "batch_deploy_targets",
            "batch_deploy_tasks",
            "collection_tasks",
            "collector_runs",
            "config_check_results",
            "config_check_runs",
            "ldap_sync_runs",
            "network_deploy_targets",
            "network_deploy_tasks",
            "notification_logs",
            "radius_audit_logs",
            "report_records",
            "scheduled_task_runs",
            "transfer_jobs",
            "transfer_targets",
        ):
            if heartbeat_table in tables:
                _add_column(
                    connection,
                    heartbeat_table,
                    "heartbeat_at",
                    f"heartbeat_at {heartbeat_type}",
                )
        # 登录刷新会话表：旧版本地 SQLite / PostgreSQL 数据库需补建
        _ensure_refresh_tokens_table(connection)
        # 分支说明字段已下线：旧库先清理该列，再执行旧配置块规则的分支迁移，避免新插入语句缺列
        if "config_check_branches" in tables:
            _drop_column(connection, "config_check_branches", "remark")
        _migrate_config_check_branches(connection)
        _migrate_config_check_unified(connection)


def _ensure_refresh_tokens_table(connection) -> None:
    """旧版升级时 create_all 已会自动建表；此处兜底补建 refresh_tokens，
    兼容只执行增量列迁移而未完整执行 create_all 的旧库。"""
    if "refresh_tokens" in _table_names(connection):
        return
    if _is_sqlite:
        connection.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    token_hash VARCHAR(64) NOT NULL UNIQUE,
                    family_id VARCHAR(32) NOT NULL,
                    token_version INTEGER NOT NULL DEFAULT 0,
                    expires_at DATETIME NOT NULL,
                    revoked_at DATETIME,
                    replaced_by_id INTEGER,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
                )
                """
            )
        )
    else:
        connection.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
                    token_hash VARCHAR(64) NOT NULL UNIQUE,
                    family_id VARCHAR(32) NOT NULL,
                    token_version INTEGER NOT NULL DEFAULT 0,
                    expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    revoked_at TIMESTAMP WITH TIME ZONE,
                    replaced_by_id INTEGER,
                    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE NOT NULL
                )
                """
            )
        )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_user_id "
            "ON refresh_tokens (user_id)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_family_id "
            "ON refresh_tokens (family_id)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_expires_at "
            "ON refresh_tokens (expires_at)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_refresh_tokens_revoked_at "
            "ON refresh_tokens (revoked_at)"
        )
    )


def _migrate_config_check_unified(connection) -> None:
    """把旧版「整份配置 / 配置块」规则统一迁移为 unified 类型。

    旧规则本身已分别保存为规则级步骤或配置块分支，合并后两者可同时配置与执行；
    旧版配置块规则需要先由 _migrate_config_check_branches 完成分支迁移再改类型。
    """
    tables = _table_names(connection)
    if "config_check_rules" not in tables:
        return
    connection.execute(
        text(
            "UPDATE config_check_rules SET check_type = 'unified' "
            "WHERE check_type IS NULL OR check_type != 'unified'"
        )
    )


def _migrate_config_check_branches(connection) -> None:
    """兼容旧版配置块检查：把规则下未归属分支的步骤迁移为单个默认分支。

    旧版块检查直接对每个块执行规则步骤；迁移后生成一个判断条件为 .* 的分支
    （命中任意块），并把旧步骤挂到该分支下，执行结果与旧版保持一致。
    """
    tables = _table_names(connection)
    if "config_check_branches" not in tables:
        return
    if "config_check_rules" not in tables or "config_check_steps" not in tables:
        return
    rule_ids = [
        row[0]
        for row in connection.execute(
            text("SELECT id FROM config_check_rules WHERE check_type = 'block'")
        ).fetchall()
    ]
    for rule_id in rule_ids:
        has_branch = connection.execute(
            text("SELECT 1 FROM config_check_branches WHERE rule_id = :rule_id LIMIT 1"),
            {"rule_id": rule_id},
        ).first()
        if has_branch is not None:
            continue
        has_legacy_steps = connection.execute(
            text(
                "SELECT 1 FROM config_check_steps "
                "WHERE rule_id = :rule_id AND branch_id IS NULL LIMIT 1"
            ),
            {"rule_id": rule_id},
        ).first()
        if has_legacy_steps is None:
            continue
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
        connection.execute(
            text(
                "INSERT INTO config_check_branches "
                "(rule_id, sort_order, condition_content, condition_mode, "
                "created_at, updated_at) "
                "VALUES (:rule_id, 0, '.*', 'regex', :created_at, :updated_at)"
            ),
            {
                "rule_id": rule_id,
                "created_at": now,
                "updated_at": now,
            },
        )
        branch_id = connection.execute(
            text(
                "SELECT id FROM config_check_branches "
                "WHERE rule_id = :rule_id ORDER BY id DESC LIMIT 1"
            ),
            {"rule_id": rule_id},
        ).scalar()
        connection.execute(
            text(
                "UPDATE config_check_steps SET branch_id = :branch_id "
                "WHERE rule_id = :rule_id AND branch_id IS NULL"
            ),
            {"branch_id": branch_id, "rule_id": rule_id},
        )


def _migrate_device_credentials(connection) -> None:
    tables = _table_names(connection)
    if "devices" not in tables:
        return
    _add_column(
        connection,
        "devices",
        "username",
        "username VARCHAR(128) NOT NULL DEFAULT ''",
    )
    _add_column(
        connection,
        "devices",
        "password_enc",
        "password_enc TEXT NOT NULL DEFAULT ''",
    )
    _add_column(
        connection,
        "devices",
        "enable_password_enc",
        "enable_password_enc TEXT NOT NULL DEFAULT ''",
    )
    columns = _table_columns(connection, "devices")
    if "credentials" in tables and "credential_id" in columns:
        connection.execute(
            text(
                "UPDATE devices SET username = COALESCE(NULLIF(username, ''), "
                "(SELECT username FROM credentials WHERE credentials.id = devices.credential_id), '') "
                "WHERE credential_id IS NOT NULL"
            )
        )
        connection.execute(
            text(
                "UPDATE devices SET password_enc = COALESCE(NULLIF(password_enc, ''), "
                "(SELECT password_enc FROM credentials WHERE credentials.id = devices.credential_id), '') "
                "WHERE credential_id IS NOT NULL"
            )
        )
        connection.execute(
            text(
                "UPDATE devices SET enable_password_enc = COALESCE(NULLIF(enable_password_enc, ''), "
                "(SELECT enable_password_enc FROM credentials WHERE credentials.id = devices.credential_id), '') "
                "WHERE credential_id IS NOT NULL"
            )
        )


def _migrate_templates(connection) -> None:
    if "config_templates" not in _table_names(connection):
        return
    # 配置生成不再保存「已生成配置」，也不再维护厂商信息，旧列下线
    for column in ("description", "tags", "vendor", "generated_config", "generated_at"):
        _drop_column(connection, "config_templates", column)


def _migrate_collectors(connection) -> None:
    """采集模板改为「一个模板按厂商维护多套命令」，旧单厂商字段与描述字段下线。"""
    if "collectors" not in _table_names(connection):
        return
    for column in ("description", "commands", "vendor", "command", "textfsm_template"):
        _drop_column(connection, "collectors", column)


def _migrate_batch_deploy(connection, is_sqlite: bool) -> None:
    """配置下发 -> 批量下发：迁移旧表数据、下线演练模式字段。"""
    tables = _table_names(connection)

    def _copy(old_table: str, new_table: str) -> None:
        if old_table not in tables or new_table not in tables:
            return
        old_cols = _table_columns(connection, old_table)
        new_cols = _table_columns(connection, new_table)
        shared = sorted((old_cols & new_cols) - {"id"})
        if not shared:
            return
        cols = ", ".join(["id", *shared])
        if is_sqlite:
            sql = (
                f"INSERT OR IGNORE INTO {new_table} ({cols}) "
                f"SELECT {cols} FROM {old_table}"
            )
        else:
            sql = (
                f"INSERT INTO {new_table} ({cols}) "
                f"SELECT {cols} FROM {old_table} ON CONFLICT DO NOTHING"
            )
        try:
            connection.execute(text(sql))
        except Exception:
            pass

    _copy("task_targets", "batch_deploy_targets")
    _copy("deployment_tasks", "batch_deploy_tasks")
    _drop_table(connection, "task_targets")
    _drop_table(connection, "deployment_tasks")
    _drop_column(connection, "batch_deploy_tasks", "dry_run")
    # 批量下发已去掉配置差异对比与详情下发配置展示，下线 diff / rendered_config 字段
    _drop_column(connection, "batch_deploy_targets", "diff")
    _drop_column(connection, "batch_deploy_targets", "rendered_config")


def _migrate_setting_prefix(
    connection, old_prefix: str, new_prefix: str, group_name: str
) -> None:
    """把指定前缀的系统设置键迁移到新前缀并同步分组名。

    新键已存在时保留新值并删除旧键，避免主键冲突；同时校正新前缀配置的分组名，
    兼容新键已存在但 group_name 仍为旧分组名的历史数据。
    """
    rows = connection.execute(
        text("SELECT key FROM system_settings ORDER BY key")
    ).fetchall()
    for (old_key,) in rows:
        if not old_key or not old_key.startswith(old_prefix):
            continue
        new_key = new_prefix + old_key[len(old_prefix) :]
        has_new_key = connection.execute(
            text("SELECT 1 FROM system_settings WHERE key = :key"),
            {"key": new_key},
        ).first()
        if has_new_key:
            connection.execute(
                text("DELETE FROM system_settings WHERE key = :key"),
                {"key": old_key},
            )
        else:
            connection.execute(
                text(
                    "UPDATE system_settings SET key = :new_key, "
                    "group_name = :group_name WHERE key = :old_key"
                ),
                {"new_key": new_key, "old_key": old_key, "group_name": group_name},
            )
    for (key,) in rows:
        if not key or not key.startswith(new_prefix):
            continue
        connection.execute(
            text(
                "UPDATE system_settings SET group_name = :group_name "
                "WHERE key = :key AND (group_name IS NULL OR group_name != :group_name)"
            ),
            {"key": key, "group_name": group_name},
        )


def _migrate_system_settings(connection) -> None:
    """设置项历史迁移：模块 / 分组更名、清理已下线配置；日志改为固定按天轮转后删除旧轮转配置，迁移保留日志天数与登录保持时长键并同步分组名。"""
    if "system_settings" not in _table_names(connection):
        return
    # 使用保存点隔离设置迁移，失败时只回滚本段并记录错误，不影响其余迁移且不再静默吞错
    savepoint = connection.begin_nested()
    try:
        connection.execute(
            text(
                "UPDATE system_settings SET key = 'poll.batch_deploy_interval' "
                "WHERE key = 'poll.deployment_interval'"
            )
        )
        # 旧 SSH 兼容开关已内置；任务执行分组已下线（并发 / 失败即停 / 自动备份改为任务弹窗参数），清理旧配置
        connection.execute(
            text(
                "DELETE FROM system_settings "
                "WHERE key IN ("
                "'device.ssh_legacy_algorithms', "
                "'device.config_timeout', "
                "'task.default_max_concurrency', "
                "'task.default_stop_on_error', "
                "'task.backup_before_deploy'"
                ")"
            )
        )
        # 密码策略与高危命令检查已内置，首次登录改密改为逐用户开关，清理旧安全设置
        connection.execute(
            text(
                "DELETE FROM system_settings WHERE key IN ("
                "'security.password_min_length', "
                "'security.force_change_on_first_login', "
                "'security.danger_check_enabled'"
                ")"
            )
        )
        # AD 域配置不再采集邮箱属性，清理旧配置键
        connection.execute(
            text("DELETE FROM system_settings WHERE key = 'ldap.email_attribute'")
        )
        # 页面定时自动刷新已下线（仪表盘与各列表页均改为手动刷新），清理旧轮询配置
        connection.execute(
            text("DELETE FROM system_settings WHERE key LIKE 'poll.%'")
        )
        # AD 域自动同步不再保存下次/上次运行状态，清理历史状态键
        connection.execute(
            text(
                "DELETE FROM system_settings WHERE key IN ("
                "'ldap.sync_next_run_at', "
                "'ldap.sync_last_run_at', "
                "'ldap.sync_last_status', "
                "'ldap.sync_last_message'"
                ")"
            )
        )
        # SSH/Telnet 连接超时拆分配置，旧的通用连接超时迁移为 SSH 超时，Telnet 使用默认值
        has_ssh_timeout = connection.execute(
            text(
                "SELECT 1 FROM system_settings "
                "WHERE key = 'device.ssh_connect_timeout'"
            )
        ).first()
        if has_ssh_timeout:
            connection.execute(
                text(
                    "DELETE FROM system_settings "
                    "WHERE key = 'device.connect_timeout'"
                )
            )
        else:
            connection.execute(
                text(
                    "UPDATE system_settings SET key = 'device.ssh_connect_timeout' "
                    "WHERE key = 'device.connect_timeout'"
                )
            )
        # 「服务器配置」更名为「服务器管理」：文件服务器配置键统一迁入「服务器管理 → 文件服务器」
        # 先迁移较新的 server_config.file_server.*，再迁移最早的 file_server.*，保证同名键冲突时优先保留新键值；
        # 新键已存在时删除旧键避免主键冲突，group_name 统一改为 server_manage_file_server
        _migrate_setting_prefix(
            connection,
            "server_config.file_server.",
            "server_manage.file_server.",
            "server_manage_file_server",
        )
        _migrate_setting_prefix(
            connection,
            "file_server.",
            "server_manage.file_server.",
            "server_manage_file_server",
        )
        # 日志改为固定每天 00:00 按天轮转：删除轮转方式 / 周期 / 大小上限旧配置，
        # 旧「保留历史日志文件数」键迁移为「保留日志天数」（键 log.retention_days，范围 90~720 天）
        connection.execute(
            text(
                "DELETE FROM system_settings WHERE key IN ("
                "'log.rotation', "
                "'log.when', "
                "'log.max_bytes'"
                ")"
            )
        )
        old_retention_row = connection.execute(
            text("SELECT value FROM system_settings WHERE key = 'log.backup_count'")
        ).first()
        if old_retention_row is not None:
            raw_value = old_retention_row[0]
            if isinstance(raw_value, (bytes, bytearray)):
                raw_value = raw_value.decode("utf-8", errors="ignore")
            try:
                parsed_value = (
                    json.loads(raw_value) if isinstance(raw_value, str) else raw_value
                )
                retention_days = int(parsed_value)
            except (TypeError, ValueError):
                retention_days = 0
            has_new_retention = connection.execute(
                text(
                    "SELECT 1 FROM system_settings "
                    "WHERE key = 'log.retention_days'"
                )
            ).first()
            if has_new_retention:
                connection.execute(
                    text(
                        "DELETE FROM system_settings "
                        "WHERE key = 'log.backup_count'"
                    )
                )
            elif 90 <= retention_days <= 720:
                connection.execute(
                    text(
                        "UPDATE system_settings SET key = 'log.retention_days', "
                        "group_name = 'log_backup' WHERE key = 'log.backup_count'"
                    )
                )
            else:
                # 旧值超出新范围（如 0 表示不清理）时删除，回退新默认 90 天
                connection.execute(
                    text(
                        "DELETE FROM system_settings "
                        "WHERE key = 'log.backup_count'"
                    )
                )
        # 「登录保持时长」从已删除的「安全」分组迁入「超时设置」分组（键同步改为 timeout 前缀）
        has_new_login_idle = connection.execute(
            text(
                "SELECT 1 FROM system_settings "
                "WHERE key = 'timeout.login_idle_hours'"
            )
        ).first()
        if has_new_login_idle:
            connection.execute(
                text(
                    "DELETE FROM system_settings "
                    "WHERE key = 'security.login_idle_hours'"
                )
            )
        else:
            connection.execute(
                text(
                    "UPDATE system_settings SET key = 'timeout.login_idle_hours', "
                    "group_name = 'timeout' "
                    "WHERE key = 'security.login_idle_hours'"
                )
            )
        # 分组更名：设备连接 / 安全 → 超时设置（timeout），备份保留 / 日志轮转 → 日志和备份（log_backup）
        connection.execute(
            text(
                "UPDATE system_settings SET group_name = 'timeout' "
                "WHERE group_name IN ('device', 'security') "
                "OR key = 'timeout.login_idle_hours' "
                "OR key LIKE 'device.%'"
            )
        )
        connection.execute(
            text(
                "UPDATE system_settings SET group_name = 'log_backup' "
                "WHERE group_name IN ('backup', 'log') "
                "OR key = 'log.retention_days' "
                "OR key LIKE 'backup.%'"
            )
        )
        savepoint.commit()
    except Exception:
        savepoint.rollback()
        logger.exception("迁移 system_settings 旧配置失败，已跳过该迁移段")


def _migrate_radius_modules(connection, is_sqlite: bool) -> None:
    """兼容旧版外部 RADIUS 服务器管理：升级为平台内嵌 RADIUS 服务端数据模型。

    - radius_servers（外发客户端配置）下线，审计日志改记 NAS 客户端与来源名称；
    - radius_policies 下线平台角色 / 范围字段，新增交换机权限等级、VLAN、超时与自定义属性；
    - 旧审计日志保留，server_name 迁移为 nas_name。
    """
    tables = _table_names(connection)
    if "radius_policies" in tables:
        columns = _table_columns(connection, "radius_policies")
        new_columns = {
            "privilege",
            "vlan_id",
            "filter_id",
            "session_timeout",
            "idle_timeout",
            "custom_attrs",
        }
        if "role" in columns or "scope" in columns or not new_columns.issubset(columns):
            if is_sqlite:
                connection.execute(
                    text(
                        """
                        CREATE TABLE radius_policies_new (
                            id INTEGER NOT NULL,
                            name VARCHAR(128) NOT NULL,
                            priority INTEGER NOT NULL,
                            match_type VARCHAR(16) NOT NULL,
                            match_value VARCHAR(255) NOT NULL,
                            action VARCHAR(16) NOT NULL,
                            privilege INTEGER NOT NULL DEFAULT 1,
                            vlan_id INTEGER NOT NULL DEFAULT 0,
                            filter_id VARCHAR(255) NOT NULL DEFAULT '',
                            session_timeout INTEGER NOT NULL DEFAULT 0,
                            idle_timeout INTEGER NOT NULL DEFAULT 0,
                            custom_attrs JSON NOT NULL DEFAULT '[]',
                            enabled BOOLEAN NOT NULL,
                            remark TEXT NOT NULL,
                            created_at DATETIME NOT NULL,
                            updated_at DATETIME NOT NULL,
                            PRIMARY KEY (id)
                        )
                        """
                    )
                )

                def _expr(column: str, fallback: str) -> str:
                    return f"COALESCE({column}, {fallback})" if column in columns else fallback

                connection.execute(
                    text(
                        "INSERT INTO radius_policies_new (id, name, priority, match_type, "
                        "match_value, action, privilege, vlan_id, filter_id, session_timeout, "
                        "idle_timeout, custom_attrs, enabled, remark, created_at, updated_at) "
                        "SELECT id, name, priority, match_type, match_value, action, "
                        f"{_expr('privilege', '1')}, {_expr('vlan_id', '0')}, "
                        f"{_expr('filter_id', "''")}, {_expr('session_timeout', '0')}, "
                        f"{_expr('idle_timeout', '0')}, {_expr('custom_attrs', "'[]'")}, "
                        "enabled, remark, created_at, updated_at FROM radius_policies"
                    )
                )
                connection.execute(text("DROP TABLE radius_policies"))
                connection.execute(
                    text("ALTER TABLE radius_policies_new RENAME TO radius_policies")
                )
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS ix_radius_policies_name "
                        "ON radius_policies (name)"
                    )
                )
            else:
                for column, ddl in (
                    ("privilege", "privilege INTEGER NOT NULL DEFAULT 1"),
                    ("vlan_id", "vlan_id INTEGER NOT NULL DEFAULT 0"),
                    ("filter_id", "filter_id VARCHAR(255) NOT NULL DEFAULT ''"),
                    ("session_timeout", "session_timeout INTEGER NOT NULL DEFAULT 0"),
                    ("idle_timeout", "idle_timeout INTEGER NOT NULL DEFAULT 0"),
                    ("custom_attrs", "custom_attrs JSON NOT NULL DEFAULT '[]'"),
                ):
                    _add_column(connection, "radius_policies", column, ddl)
                for legacy in ("role", "scope"):
                    _drop_column(connection, "radius_policies", legacy)

    if "radius_audit_logs" in tables:
        columns = _table_columns(connection, "radius_audit_logs")
        if (
            "server_id" in columns
            or "server_name" in columns
            or "nas_client_id" not in columns
            or "nas_name" not in columns
        ):
            if is_sqlite:
                connection.execute(
                    text(
                        """
                        CREATE TABLE radius_audit_logs_new (
                            id INTEGER NOT NULL,
                            nas_client_id INTEGER,
                            nas_name VARCHAR(128) NOT NULL DEFAULT '',
                            username VARCHAR(128) NOT NULL,
                            event_type VARCHAR(24) NOT NULL,
                            status VARCHAR(16) NOT NULL,
                            reply_code INTEGER,
                            reply_message TEXT NOT NULL,
                            nas_ip VARCHAR(64) NOT NULL,
                            nas_identifier VARCHAR(128) NOT NULL,
                            calling_station_id VARCHAR(128) NOT NULL,
                            called_station_id VARCHAR(128) NOT NULL,
                            session_id VARCHAR(128) NOT NULL,
                            detail JSON NOT NULL,
                            created_by VARCHAR(64) NOT NULL,
                            created_at DATETIME NOT NULL,
                            updated_at DATETIME NOT NULL,
                            heartbeat_at DATETIME,
                            PRIMARY KEY (id)
                        )
                        """
                    )
                )
                if "nas_name" in columns and "server_name" in columns:
                    nas_name_expr = (
                        "CASE WHEN COALESCE(nas_name, '') <> '' THEN nas_name "
                        "ELSE COALESCE(server_name, '') END"
                    )
                elif "nas_name" in columns:
                    nas_name_expr = "COALESCE(nas_name, '')"
                elif "server_name" in columns:
                    nas_name_expr = "COALESCE(server_name, '')"
                else:
                    nas_name_expr = "''"
                nas_client_expr = (
                    "nas_client_id" if "nas_client_id" in columns else "NULL"
                )
                heartbeat_expr = (
                    "heartbeat_at" if "heartbeat_at" in columns else "NULL"
                )
                connection.execute(
                    text(
                        "INSERT INTO radius_audit_logs_new (id, nas_client_id, nas_name, username, "
                        "event_type, status, reply_code, reply_message, nas_ip, nas_identifier, "
                        "calling_station_id, called_station_id, session_id, detail, created_by, "
                        "created_at, updated_at, heartbeat_at) "
                        "SELECT id, "
                        f"{nas_client_expr}, {nas_name_expr}, username, event_type, status, "
                        "reply_code, reply_message, nas_ip, nas_identifier, calling_station_id, "
                        "called_station_id, session_id, detail, created_by, created_at, updated_at, "
                        f"{heartbeat_expr} "
                        "FROM radius_audit_logs"
                    )
                )
                connection.execute(text("DROP TABLE radius_audit_logs"))
                connection.execute(
                    text("ALTER TABLE radius_audit_logs_new RENAME TO radius_audit_logs")
                )
                for index_sql in (
                    "CREATE INDEX IF NOT EXISTS ix_radius_audit_logs_nas_client_id "
                    "ON radius_audit_logs (nas_client_id)",
                    "CREATE INDEX IF NOT EXISTS ix_radius_audit_logs_username "
                    "ON radius_audit_logs (username)",
                    "CREATE INDEX IF NOT EXISTS ix_radius_audit_logs_event_type "
                    "ON radius_audit_logs (event_type)",
                    "CREATE INDEX IF NOT EXISTS ix_radius_audit_logs_status "
                    "ON radius_audit_logs (status)",
                    "CREATE INDEX IF NOT EXISTS ix_radius_audit_event_created "
                    "ON radius_audit_logs (event_type, created_at)",
                ):
                    connection.execute(text(index_sql))
            else:
                _add_column(
                    connection, "radius_audit_logs", "nas_client_id", "nas_client_id INTEGER"
                )
                _add_column(
                    connection,
                    "radius_audit_logs",
                    "nas_name",
                    "nas_name VARCHAR(128) NOT NULL DEFAULT ''",
                )
                if "server_name" in columns:
                    connection.execute(
                        text(
                            "UPDATE radius_audit_logs SET nas_name = server_name "
                            "WHERE COALESCE(nas_name, '') = ''"
                        )
                    )
                    _drop_column(connection, "radius_audit_logs", "server_name")
                if "server_id" in columns:
                    for foreign_key in inspect(connection).get_foreign_keys(
                        "radius_audit_logs"
                    ):
                        if list(foreign_key.get("constrained_columns") or []) == [
                            "server_id"
                        ]:
                            name = foreign_key.get("name")
                            if name:
                                quoted = connection.dialect.identifier_preparer.quote(name)
                                connection.execute(
                                    text(
                                        f"ALTER TABLE radius_audit_logs "
                                        f"DROP CONSTRAINT {quoted}"
                                    )
                                )
                    _drop_column(connection, "radius_audit_logs", "server_id")
                connection.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_radius_audit_logs_nas_client_id "
                        "ON radius_audit_logs (nas_client_id)"
                    )
                )
    # 旧外部 RADIUS 服务器表已由 NAS 客户端与全局默认密钥替代
    if "radius_servers" in tables:
        _drop_table(connection, "radius_servers", cascade=not is_sqlite)
    # 「服务端配置」更名为「内置 RADIUS」：旧表 radius_server_configs -> radius_builtin_configs；
    # create_all 先建出新表时把旧配置行复制过去再删除旧表，避免配置丢失。
    tables = _table_names(connection)
    if "radius_server_configs" in tables:
        if "radius_builtin_configs" not in tables:
            connection.execute(
                text("ALTER TABLE radius_server_configs RENAME TO radius_builtin_configs")
            )
        else:
            old_columns = _table_columns(connection, "radius_server_configs")
            new_columns = _table_columns(connection, "radius_builtin_configs")
            columns = [
                column
                for column in (
                    "id",
                    "enabled",
                    "bind_host",
                    "auth_port",
                    "acct_port",
                    "default_secret_enc",
                    "default_vendor",
                    "allow_local",
                    "allow_ldap",
                    "auth_order",
                    "updated_by",
                    "created_at",
                    "updated_at",
                )
                if column in old_columns and column in new_columns
            ]
            if columns:
                column_sql = ", ".join(columns)
                connection.execute(
                    text(
                        f"INSERT INTO radius_builtin_configs ({column_sql}) "
                        f"SELECT {column_sql} FROM radius_server_configs "
                        "WHERE id NOT IN (SELECT id FROM radius_builtin_configs)"
                    )
                )
            _drop_table(connection, "radius_server_configs")


def _drop_legacy_scheduled_tasks(connection, is_sqlite: bool) -> None:
    """定时任务表已由 schedules 更名为 scheduled_tasks，旧表数据直接清空。"""
    _drop_table(connection, "schedule_runs")
    _drop_table(connection, "schedule_targets")
    _drop_table(connection, "schedules", cascade=not is_sqlite)


def _rebuild_sqlite_devices(connection) -> None:
    columns = _table_columns(connection, "devices")
    if "credential_id" not in columns and "group_id" not in columns:
        return
    connection.execute(
        text(
            """
            CREATE TABLE devices_new (
                id INTEGER NOT NULL PRIMARY KEY,
                name VARCHAR(128) NOT NULL,
                host VARCHAR(128) NOT NULL,
                port INTEGER NOT NULL,
                vendor VARCHAR(32) NOT NULL,
                protocol VARCHAR(16) NOT NULL,
                username VARCHAR(128) NOT NULL DEFAULT '',
                password_enc TEXT NOT NULL DEFAULT '',
                enable_password_enc TEXT NOT NULL DEFAULT '',
                model VARCHAR(128) NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )
    )
    connection.execute(
        text(
            "INSERT INTO devices_new (id, name, host, port, vendor, protocol, username, "
            "password_enc, enable_password_enc, model, "
            "description, created_at, updated_at) "
            "SELECT id, name, host, port, vendor, protocol, COALESCE(username, ''), "
            "COALESCE(password_enc, ''), COALESCE(enable_password_enc, ''), "
            "COALESCE(model, ''), "
            "COALESCE(description, ''), created_at, updated_at "
            "FROM devices"
        )
    )
    connection.execute(text("DROP TABLE devices"))
    connection.execute(text("ALTER TABLE devices_new RENAME TO devices"))
    connection.execute(
        text("CREATE UNIQUE INDEX IF NOT EXISTS ix_devices_name ON devices (name)")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_devices_host ON devices (host)")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_devices_vendor ON devices (vendor)")
    )


def _foreign_key_actions(connection, table: str) -> dict[tuple[str, str], str]:
    """返回表外键的 (本地列, 引用表) -> ON DELETE 动作映射。"""
    if connection.dialect.name == "sqlite":
        rows = connection.exec_driver_sql(
            f"PRAGMA foreign_key_list({table})"
        ).fetchall()
        return {
            (row[3], row[2]): (row[6] or "").upper()
            for row in rows
        }
    actions: dict[tuple[str, str], str] = {}
    for foreign_key in inspect(connection).get_foreign_keys(table):
        ondelete = str(
            (foreign_key.get("options") or {}).get("ondelete") or ""
        ).upper()
        for column in foreign_key.get("constrained_columns") or []:
            actions[(column, foreign_key.get("referred_table"))] = ondelete
    return actions


def _replace_foreign_key(
    connection,
    table: str,
    columns: list[str],
    referred_table: str,
    ondelete: str,
) -> None:
    """非 SQLite 数据库：替换已有外键约束（无旧约束时直接新增）。"""
    for foreign_key in inspect(connection).get_foreign_keys(table):
        if (
            foreign_key.get("referred_table") == referred_table
            and list(foreign_key.get("constrained_columns") or []) == columns
        ):
            name = foreign_key.get("name")
            if name:
                quoted = connection.dialect.identifier_preparer.quote(name)
                connection.execute(
                    text(f"ALTER TABLE {table} DROP CONSTRAINT {quoted}")
                )
    constraint = f"fk_{table}_{'_'.join(columns)}"
    column_sql = ", ".join(columns)
    connection.execute(
        text(
            f"ALTER TABLE {table} ADD CONSTRAINT {constraint} "
            f"FOREIGN KEY ({column_sql}) REFERENCES {referred_table} (id) "
            f"ON DELETE {ondelete}"
        )
    )


def _cleanup_orphan_config_check_steps(connection) -> None:
    """补前清理已不存在分支的孤立步骤及其检查项，避免新增外键失败。"""
    orphan = (
        "branch_id IS NOT NULL AND NOT EXISTS ("
        "SELECT 1 FROM config_check_branches b "
        "WHERE b.id = config_check_steps.branch_id)"
    )
    connection.execute(
        text(
            "DELETE FROM config_check_items WHERE step_id IN ("
            f"SELECT id FROM config_check_steps WHERE {orphan})"
        )
    )
    connection.execute(text(f"DELETE FROM config_check_steps WHERE {orphan}"))


def _rebuild_sqlite_collector_runs(connection) -> None:
    """SQLite 不支持修改外键：重建 collector_runs，使模板删除时仅置空引用。"""
    connection.execute(
        text(
            """
            CREATE TABLE collector_runs_new (
                id INTEGER NOT NULL,
                collection_task_id INTEGER,
                collector_id INTEGER,
                collector_name VARCHAR(128) NOT NULL,
                device_id INTEGER,
                device_name VARCHAR(128) NOT NULL,
                status VARCHAR(16) NOT NULL,
                raw TEXT NOT NULL,
                result JSON NOT NULL,
                log_path VARCHAR(512) NOT NULL,
                error TEXT NOT NULL,
                started_at DATETIME,
                finished_at DATETIME,
                heartbeat_at DATETIME,
                created_by VARCHAR(64) NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                FOREIGN KEY(collection_task_id) REFERENCES collection_tasks (id) ON DELETE SET NULL,
                FOREIGN KEY(collector_id) REFERENCES collectors (id) ON DELETE SET NULL,
                FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL
            )
            """
        )
    )
    old_columns = _table_columns(connection, "collector_runs")
    heartbeat_expr = "heartbeat_at" if "heartbeat_at" in old_columns else "NULL"
    columns = (
        "id, collection_task_id, collector_id, collector_name, device_id, "
        "device_name, status, raw, result, log_path, error, started_at, "
        "finished_at, created_by, created_at, updated_at"
    )
    connection.execute(
        text(
            f"INSERT INTO collector_runs_new ({columns}, heartbeat_at) "
            f"SELECT {columns}, {heartbeat_expr} FROM collector_runs"
        )
    )
    connection.execute(text("DROP TABLE collector_runs"))
    connection.execute(
        text("ALTER TABLE collector_runs_new RENAME TO collector_runs")
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_collector_runs_collector_id "
            "ON collector_runs (collector_id)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_collector_runs_status "
            "ON collector_runs (status)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_collector_runs_collection_task_id "
            "ON collector_runs (collection_task_id)"
        )
    )


def _rebuild_sqlite_config_check_steps(connection) -> None:
    """SQLite 重建 config_check_steps：补齐级联外键，并移除已下线的步骤说明列。"""
    connection.execute(
        text(
            """
            CREATE TABLE config_check_steps_new (
                id INTEGER NOT NULL,
                rule_id INTEGER NOT NULL,
                branch_id INTEGER,
                step_no INTEGER NOT NULL,
                relation VARCHAR(8) NOT NULL,
                expression TEXT NOT NULL,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                PRIMARY KEY (id),
                CONSTRAINT uq_config_check_step_rule_no UNIQUE (rule_id, step_no),
                FOREIGN KEY(rule_id) REFERENCES config_check_rules (id) ON DELETE CASCADE,
                FOREIGN KEY(branch_id) REFERENCES config_check_branches (id) ON DELETE CASCADE
            )
            """
        )
    )
    # 显式列出保留列，旧表若仍带已下线的 remark 列也不会写入新表
    columns = (
        "id, rule_id, branch_id, step_no, relation, expression, "
        "created_at, updated_at"
    )
    connection.execute(
        text(
            f"INSERT INTO config_check_steps_new ({columns}) "
            f"SELECT {columns} FROM config_check_steps"
        )
    )
    connection.execute(text("DROP TABLE config_check_steps"))
    connection.execute(
        text(
            "ALTER TABLE config_check_steps_new RENAME TO config_check_steps"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_config_check_steps_rule_id "
            "ON config_check_steps (rule_id)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_config_check_steps_branch_id "
            "ON config_check_steps (branch_id)"
        )
    )


def _ensure_foreign_keys(connection, is_sqlite: bool) -> None:
    """补齐旧库外键：模板删除保留历史采集结果、配置检查步骤随分支级联。"""
    tables = _table_names(connection)
    if "collector_runs" in tables and "collectors" in tables:
        actions = _foreign_key_actions(connection, "collector_runs")
        if actions.get(("collector_id", "collectors")) != "SET NULL":
            if is_sqlite:
                _rebuild_sqlite_collector_runs(connection)
            else:
                connection.execute(
                    text(
                        "ALTER TABLE collector_runs "
                        "ALTER COLUMN collector_id DROP NOT NULL"
                    )
                )
                _replace_foreign_key(
                    connection,
                    "collector_runs",
                    ["collector_id"],
                    "collectors",
                    "SET NULL",
                )
    if "config_check_steps" in tables and "config_check_branches" in tables:
        actions = _foreign_key_actions(connection, "config_check_steps")
        if actions.get(("branch_id", "config_check_branches")) != "CASCADE":
            _cleanup_orphan_config_check_steps(connection)
            if is_sqlite:
                _rebuild_sqlite_config_check_steps(connection)
            else:
                connection.execute(
                    text(
                        "ALTER TABLE config_check_steps "
                        "ALTER COLUMN branch_id DROP NOT NULL"
                    )
                )
                _replace_foreign_key(
                    connection,
                    "config_check_steps",
                    ["branch_id"],
                    "config_check_branches",
                    "CASCADE",
                )


def _cleanup_legacy_discovery(connection) -> None:
    """一次性清理旧版设备自动发现数据（仅在旧库存在 discovered_devices 表时执行）。

    旧版自动发现结果保存在 discovered_devices，待人工手动批量加入设备管理；
    现改为扫描成功后直接写入设备管理，因此升级时删除旧结果表以及旧版
    kind='discover' 定时任务及其运行记录。清理完成后旧表不再存在，后续启动
    不会再次触发，避免误删升级后新建的自动发现任务。
    """
    if "discovered_devices" not in _table_names(connection):
        return
    task_ids = [
        row[0]
        for row in connection.execute(
            text("SELECT id FROM scheduled_tasks WHERE kind = 'discover'")
        ).fetchall()
    ]
    if task_ids:
        placeholders = ", ".join(f":id{index}" for index in range(len(task_ids)))
        params = {f"id{index}": task_id for index, task_id in enumerate(task_ids)}
        connection.execute(
            text(
                f"DELETE FROM scheduled_task_runs "
                f"WHERE kind = 'discover' OR scheduled_task_id IN ({placeholders})"
            ),
            params,
        )
        connection.execute(
            text(
                f"DELETE FROM scheduled_task_targets "
                f"WHERE scheduled_task_id IN ({placeholders})"
            ),
            params,
        )
        connection.execute(
            text(f"DELETE FROM scheduled_tasks WHERE id IN ({placeholders})"), params
        )
    else:
        connection.execute(
            text("DELETE FROM scheduled_task_runs WHERE kind = 'discover'")
        )
    connection.execute(text("DROP TABLE IF EXISTS discovered_devices"))


def _migrate_discover_policies(connection) -> None:
    """把旧版自动发现任务的固定区域 / 类型迁移为一条匹配全部的历史策略，并清理旧列。

    仅在旧库仍存在 discover_region / discover_device_type 时执行；同一任务已有策略时
    不覆盖，避免升级后重复生成。迁移后旧列删除，后续启动不再重复处理。
    """
    tables = _table_names(connection)
    if "scheduled_tasks" not in tables:
        return
    columns = _table_columns(connection, "scheduled_tasks")
    has_region = "discover_region" in columns
    has_type = "discover_device_type" in columns
    if not has_region and not has_type:
        return
    if "scheduled_task_discover_policies" not in tables:
        # 策略表尚未创建时保留旧列，待表结构就绪后的启动再迁移
        return
    region_expr = "t.discover_region" if has_region else "''"
    type_expr = "t.discover_device_type" if has_type else "''"
    rows = connection.execute(
        text(
            f"SELECT t.id, COALESCE({region_expr}, ''), COALESCE({type_expr}, '') "
            "FROM scheduled_tasks t "
            "WHERE t.kind = 'discover' "
            f"AND TRIM(COALESCE({region_expr}, '')) <> '' "
            f"AND TRIM(COALESCE({type_expr}, '')) <> '' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM scheduled_task_discover_policies p "
            "WHERE p.scheduled_task_id = t.id"
            ")"
        )
    ).fetchall()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    for task_id, region, device_type in rows:
        connection.execute(
            text(
                "INSERT INTO scheduled_task_discover_policies "
                "(scheduled_task_id, name, enabled, sort_order, match_all, match_mode, "
                "ip_operator, ip_value, name_operator, name_value, "
                "vendor_operator, vendor_value, model_operator, model_value, "
                "region, device_type, created_at, updated_at) "
                "VALUES (:task_id, :name, :enabled, 0, :match_all, 'any', "
                "'', '', '', '', '', '', '', '', :region, :device_type, "
                ":created_at, :updated_at)"
            ),
            {
                "task_id": task_id,
                "name": "历史默认策略",
                "enabled": True,
                "match_all": True,
                "region": str(region).strip(),
                "device_type": str(device_type).strip(),
                "created_at": now,
                "updated_at": now,
            },
        )
    # 先完成数据迁移再删旧列，兼容 SQLite 与 PostgreSQL
    _drop_column(connection, "scheduled_tasks", "discover_region")
    _drop_column(connection, "scheduled_tasks", "discover_device_type")


def _migrate_device_wifi_names(connection) -> None:
    """把网络设备旧单值 WiFi 名称列 wifi_name 迁移为多值 JSON 列表 wifi_names。

    仅当旧列存在时执行：非空旧值转为单元素数组，空值回填空数组；完成后删除旧列。
    已存在的新列数据不覆盖，兼容 SQLite 与 PostgreSQL。
    """
    tables = _table_names(connection)
    if "network_devices" not in tables:
        return
    columns = _table_columns(connection, "network_devices")
    if "wifi_names" not in columns:
        return
    if "wifi_name" not in columns:
        return
    rows = connection.execute(
        text(
            "SELECT id, COALESCE(wifi_name, '') FROM network_devices "
            "WHERE TRIM(COALESCE(wifi_name, '')) <> ''"
        )
    ).fetchall()
    for device_id, old_name in rows:
        name = str(old_name).strip()
        if not name:
            continue
        # 仅当新列为空时回填，保留已有列表数据
        current = connection.execute(
            text("SELECT wifi_names FROM network_devices WHERE id = :id"),
            {"id": device_id},
        ).first()
        raw_current = current[0] if current else None
        if isinstance(raw_current, str):
            try:
                parsed = json.loads(raw_current)
            except (TypeError, ValueError):
                parsed = None
            if parsed:
                continue
        elif raw_current:
            continue
        connection.execute(
            text("UPDATE network_devices SET wifi_names = :names WHERE id = :id"),
            {"names": json.dumps([name], ensure_ascii=False), "id": device_id},
        )
    # 旧数据空值统一回填空数组，避免读取到 NULL
    connection.execute(
        text(
            "UPDATE network_devices SET wifi_names = :empty "
            "WHERE wifi_names IS NULL OR CAST(wifi_names AS TEXT) = ''"
        ),
        {"empty": json.dumps([])},
    )
    _drop_column(connection, "network_devices", "wifi_name")


def _migrate_command_template_dsl(connection) -> None:
    """将业务工单命令模板旧版单花括号 {VAR} 占位符迁移为 DSL 双花括号 {{VAR}}。

    只转换已知模板变量名，PowerShell 脚本块花括号保持不变；重复执行幂等。
    """
    if "command_templates" not in _table_names(connection):
        return
    from app.services.network.template_dsl import migrate_legacy_placeholders

    rows = connection.execute(
        text("SELECT id, template_content, description FROM command_templates")
    ).fetchall()
    migrated = 0
    for row in rows:
        template_id = row[0]
        old_content = row[1] or ""
        old_description = row[2] or ""
        new_content = migrate_legacy_placeholders(old_content)
        new_description = migrate_legacy_placeholders(old_description)
        if new_content == old_content and new_description == old_description:
            continue
        connection.execute(
            text(
                "UPDATE command_templates SET template_content = :content, "
                "description = :description WHERE id = :id"
            ),
            {
                "content": new_content,
                "description": new_description,
                "id": template_id,
            },
        )
        migrated += 1
    if migrated:
        logger.warning(
            "已将 %s 个业务工单命令模板迁移为 DSL 双花括号占位符语法", migrated
        )


def _migrate_legacy_schema() -> None:
    """把旧版凭据/分组/采集器/定时任务数据结构迁移到新模型。"""
    dialect = engine.dialect.name
    is_sqlite = dialect == "sqlite"
    with engine.connect() as connection:
        if is_sqlite:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
            _migrate_radius_modules(connection, is_sqlite)
            _migrate_device_credentials(connection)
            _migrate_templates(connection)
            _migrate_collectors(connection)
            _migrate_batch_deploy(connection, is_sqlite)
            # 执行策略（并行/串行）已下线：统一按「最大并发」执行，清理旧库字段
            tables = _table_names(connection)
            if "batch_deploy_tasks" in tables:
                _drop_column(connection, "batch_deploy_tasks", "strategy")
            if "collection_tasks" in tables:
                _drop_column(connection, "collection_tasks", "strategy")
            if "config_check_rules" in tables:
                # 检查规则不再保存说明字段，清理旧库列
                _drop_column(connection, "config_check_rules", "description")
            if "config_check_branches" in tables:
                # 配置块分支不再保存分支说明，清理旧库列
                _drop_column(connection, "config_check_branches", "remark")
            if "config_check_steps" in tables:
                # 整份配置步骤不再保存步骤说明，清理旧库列；SQLite 无法直接删列时重建表兜底
                _drop_column(connection, "config_check_steps", "remark")
                if is_sqlite and "remark" in _table_columns(
                    connection, "config_check_steps"
                ):
                    _rebuild_sqlite_config_check_steps(connection)
            # 用户邮箱字段已下线（本地用户与 AD 同步用户均不再保存邮箱），清理旧库列
            _drop_column(connection, "users", "email")
            _migrate_system_settings(connection)
            _drop_legacy_scheduled_tasks(connection, is_sqlite)
            if is_sqlite:
                _rebuild_sqlite_devices(connection)
            else:
                _drop_column(connection, "devices", "credential_id")
                _drop_column(connection, "devices", "group_id")
            # 站点、标签、最近在线、状态字段已下线，清理遗留列与索引
            _drop_column(connection, "devices", "site")
            _drop_column(connection, "devices", "tags")
            _drop_column(connection, "devices", "last_seen_at")
            connection.execute(text("DROP INDEX IF EXISTS ix_devices_status"))
            connection.execute(text("DROP INDEX IF EXISTS ix_devices_vendor_status"))
            _drop_column(connection, "devices", "status")
            _drop_column(connection, "devices", "last_message")
            # 设备管理 / 自动发现不再维护序列号字段，清理旧库列
            _drop_column(connection, "devices", "serial")
            _cleanup_legacy_discovery(connection)
            # 自动发现固定区域 / 类型迁移为历史默认策略（兜底），随后删除旧列
            _migrate_discover_policies(connection)
            # 设备 WiFi 名称由单值列迁移为多值列表列，随后删除旧列
            _migrate_device_wifi_names(connection)
            # 业务工单命令模板占位符迁移为 DSL 双花括号语法
            _migrate_command_template_dsl(connection)
            _ensure_foreign_keys(connection, is_sqlite)
            _drop_table(connection, "credentials", cascade=not is_sqlite)
            _drop_table(connection, "device_groups", cascade=not is_sqlite)
            connection.commit()
        finally:
            if is_sqlite:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")


_INIT_LOCK_FILE_NAME = "netauto.init.lock"
_init_done = False


@contextmanager
def _init_db_process_lock():
    """跨进程初始化互斥锁：API 多 worker、RADIUS、文件服务器可能同时启动并执行 DDL/迁移。"""
    lock_path = Path(settings.data_path) / _INIT_LOCK_FILE_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            # Windows 使用文件首字节字节范围锁；阻塞等待其他进程完成初始化
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            deadline = time.monotonic() + 120
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待数据库初始化文件锁超时")
                    time.sleep(0.2)
            try:
                yield
            finally:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    logger.warning("释放数据库初始化文件锁失败", exc_info=True)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    logger.warning("释放数据库初始化文件锁失败", exc_info=True)
    finally:
        handle.close()


def init_db() -> None:
    """初始化数据库结构与旧库迁移。

    - 同一进程内只执行一次（_init_done）；
    - 跨进程通过数据目录文件锁互斥，避免多 worker / 独立服务并发执行 DDL 与重建表；
    - SQLite 锁冲突时有限重试，避免启动瞬间并发访问导致 database is locked 直接失败。
    """
    global _init_done
    if _init_done:
        return
    from app import models  # noqa: F401  确保模型已注册

    last_error: Exception | None = None
    with _init_db_process_lock():
        # 拿到跨进程锁后再次检查，避免同进程并发调用重复初始化
        if _init_done:
            return
        for attempt in range(1, 6):
            try:
                Base.metadata.create_all(bind=engine)
                _ensure_columns()
                _migrate_legacy_schema()
                # 旧库重建部分表（如 collector_runs / radius_audit_logs）时可能未包含新增列，再补一次保证结构完整
                _ensure_columns()
                _init_done = True
                last_error = None
                break
            except OperationalError as exc:
                last_error = exc
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                logger.warning(
                    "数据库初始化遇到锁冲突，第 %s/5 次重试: %s", attempt, exc
                )
                time.sleep(0.5 * attempt)
        if last_error is not None:
            raise last_error
