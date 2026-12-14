from sqlalchemy.orm import Session

from app.drivers import DriverError, create_driver, get_vendor_meta
from app.models import Device
from app.models.base import utcnow
from app.services.settings_service import get_runtime_settings


def open_driver(device: Device):
    if not device.username or not device.password_enc:
        raise DriverError("设备未配置登录账号或密码")
    return create_driver(device, get_runtime_settings())


def mark_online(db: Session, device: Device, message: str = "") -> None:
    device.status = "online"
    device.last_seen_at = utcnow()
    device.last_message = (message or "")[:4000]
    db.commit()


def mark_offline(db: Session, device: Device, message: str) -> None:
    device.status = "offline"
    device.last_message = message[:4000]
    db.commit()


def test_device(db: Session, device: Device) -> dict:
    driver = None
    try:
        driver = open_driver(device)
        driver.connect()
        meta = get_vendor_meta(device.vendor)
        output = driver.send_command(meta["show_version"])
        mark_online(db, device, "连接测试成功")
        return {"ok": True, "message": "连接成功", "output": output}
    except Exception as exc:
        mark_offline(db, device, str(exc))
        return {"ok": False, "message": str(exc), "output": ""}
    finally:
        if driver is not None:
            driver.disconnect()


def exec_commands(
    db: Session, device: Device, commands: list[str], save: bool = False
) -> dict:
    driver = open_driver(device)
    outputs: list[dict] = []
    try:
        driver.connect()
        for command in commands:
            command = command.strip()
            if not command:
                continue
            output = driver.send_command(command)
            outputs.append({"command": command, "output": output})
        saved = ""
        if save:
            saved = driver.save_config()
        mark_online(db, device, "命令执行成功")
        return {"ok": True, "outputs": outputs, "save_output": saved}
    except Exception as exc:
        mark_offline(db, device, str(exc))
        raise DriverError(str(exc)) from exc
    finally:
        driver.disconnect()


def fetch_config(db: Session, device: Device) -> str:
    driver = open_driver(device)
    try:
        driver.connect()
        content = driver.get_config()
        mark_online(db, device, "获取配置成功")
        return content
    except Exception as exc:
        mark_offline(db, device, str(exc))
        raise DriverError(str(exc)) from exc
    finally:
        driver.disconnect()
