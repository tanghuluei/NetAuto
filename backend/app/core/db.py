import json
from collections.abc import Generator
from datetime import datetime, timezone

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings

settings = get_settings()

# SQLite 的文件目录必须提前存在
settings.data_path

_is_sqlite = settings.database_url.startswith("sqlite")
_connect_args = {"check_same_thread": False, "timeout": 30} if _is_sqlite else {}

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args=_connect_args,
    future=True,
)


if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragma(dbapi_connection, _connection_record):  # pragma: no cover
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(
    bind=engine, autoflush=False, expire_on_commit=False, class_=Session
)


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
        # SQLite 对参与外键的列可能拒绝 DROP；后续重建表时会处理
        pass


def _drop_table(connection, table: str, cascade: bool = False) -> None:
    if table not in _table_names(connection):
        return
    suffix = " CASCADE" if cascade else ""
    connection.execute(text(f"DROP TABLE IF EXISTS {table}{suffix}"))


def _unique_name(connection, base: str) -> str:
    name = base
    index = 2
    while connection.execute(
        text("SELECT 1 FROM collectors WHERE name = :name"), {"name": name}
    ).first():
        name = f"{base} ({index})"
        index += 1
    return name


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
        for target_table in ("task_targets", "batch_deploy_targets"):
            if target_table in tables:
                _add_column(
                    connection,
                    target_table,
                    "log_path",
                    "log_path VARCHAR(512) NOT NULL DEFAULT ''",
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
        if "collection_tasks" in tables:
            _add_column(
                connection,
                "collection_tasks",
                "max_concurrency",
                "max_concurrency INTEGER NOT NULL DEFAULT 20",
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
        if "config_templates" in tables:
            # 配置生成页保存的最新渲染结果
            _add_column(
                connection,
                "config_templates",
                "generated_config",
                "generated_config TEXT NOT NULL DEFAULT ''",
            )
            _add_column(
                connection,
                "config_templates",
                "generated_at",
                "generated_at TIMESTAMP",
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
    _drop_column(connection, "config_templates", "description")
    _drop_column(connection, "config_templates", "tags")


def _migrate_collectors(connection) -> None:
    """采集模板改为「一个模板按厂商维护多套命令」，旧单厂商字段下线。"""
    if "collectors" not in _table_names(connection):
        return
    for column in ("commands", "vendor", "command", "textfsm_template"):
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


def _migrate_system_settings(connection) -> None:
    """设置项随模块重命名：下发任务 -> 批量下发。"""
    if "system_settings" not in _table_names(connection):
        return
    try:
        connection.execute(
            text(
                "UPDATE system_settings SET key = 'poll.batch_deploy_interval' "
                "WHERE key = 'poll.deployment_interval'"
            )
        )
    except Exception:
        pass


def _migrate_schedules(connection) -> None:
    if "schedules" not in _table_names(connection):
        return
    _add_column(
        connection,
        "schedules",
        "collector_ids",
        "collector_ids JSON NOT NULL DEFAULT '[]'",
    )
    columns = _table_columns(connection, "schedules")
    if "collector_id" in columns:
        if connection.dialect.name == "sqlite":
            array_expr = "json_array(collector_id)"
        else:
            array_expr = "json_build_array(collector_id)"
        connection.execute(
            text(
                f"UPDATE schedules SET collector_ids = {array_expr} "
                "WHERE collector_id IS NOT NULL "
                "AND (collector_ids IS NULL OR collector_ids = '[]' OR collector_ids = '')"
            )
        )
        _drop_column(connection, "schedules", "collector_id")
    _drop_column(connection, "schedules", "group_id")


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
                serial VARCHAR(128) NOT NULL DEFAULT '',
                status VARCHAR(16) NOT NULL DEFAULT 'unknown',
                last_seen_at DATETIME,
                last_message TEXT NOT NULL DEFAULT '',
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
            "password_enc, enable_password_enc, model, serial, status, "
            "last_seen_at, last_message, description, created_at, updated_at) "
            "SELECT id, name, host, port, vendor, protocol, COALESCE(username, ''), "
            "COALESCE(password_enc, ''), COALESCE(enable_password_enc, ''), "
            "COALESCE(model, ''), COALESCE(serial, ''), COALESCE(status, 'unknown'), "
            "last_seen_at, COALESCE(last_message, ''), COALESCE(description, ''), created_at, updated_at "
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
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_devices_status ON devices (status)")
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_devices_vendor_status ON devices (vendor, status)"
        )
    )


def _rebuild_sqlite_schedules(connection) -> None:
    columns = _table_columns(connection, "schedules")
    if "collector_id" not in columns and "group_id" not in columns:
        return
    connection.execute(
        text(
            """
            CREATE TABLE schedules_new (
                id INTEGER NOT NULL PRIMARY KEY,
                name VARCHAR(128) NOT NULL,
                kind VARCHAR(32) NOT NULL DEFAULT 'backup',
                collector_ids JSON NOT NULL DEFAULT '[]',
                cron VARCHAR(64) NOT NULL DEFAULT '0 2 * * *',
                enabled BOOLEAN NOT NULL DEFAULT 1,
                last_run_at DATETIME,
                next_run_at DATETIME,
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL
            )
            """
        )
    )
    connection.execute(
        text(
            "INSERT INTO schedules_new (id, name, kind, collector_ids, cron, enabled, "
            "last_run_at, next_run_at, created_at, updated_at) "
            "SELECT id, name, kind, COALESCE(collector_ids, '[]'), cron, "
            "COALESCE(enabled, 1), last_run_at, next_run_at, created_at, updated_at "
            "FROM schedules"
        )
    )
    connection.execute(text("DROP TABLE schedules"))
    connection.execute(text("ALTER TABLE schedules_new RENAME TO schedules"))


def _migrate_legacy_schema() -> None:
    """把旧版凭据/分组/采集器/自动任务数据结构迁移到新模型。"""
    dialect = engine.dialect.name
    is_sqlite = dialect == "sqlite"
    with engine.connect() as connection:
        if is_sqlite:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        try:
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
            _migrate_system_settings(connection)
            _migrate_schedules(connection)
            if is_sqlite:
                _rebuild_sqlite_devices(connection)
                _rebuild_sqlite_schedules(connection)
            else:
                _drop_column(connection, "devices", "credential_id")
                _drop_column(connection, "devices", "group_id")
            # 站点、标签字段已下线，清理遗留列
            _drop_column(connection, "devices", "site")
            _drop_column(connection, "devices", "tags")
            _drop_table(connection, "credentials", cascade=not is_sqlite)
            _drop_table(connection, "device_groups", cascade=not is_sqlite)
            connection.commit()
        finally:
            if is_sqlite:
                connection.exec_driver_sql("PRAGMA foreign_keys=ON")


def init_db() -> None:
    from app import models  # noqa: F401  确保模型已注册

    Base.metadata.create_all(bind=engine)
    _ensure_columns()
    _migrate_legacy_schema()
