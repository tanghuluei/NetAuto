from sqlalchemy.orm import Session

from app.drivers import DriverError, create_driver
from app.models import Device
from app.services.settings_service import get_runtime_settings


def open_driver(device: Device):
    if not device.username or not device.password_enc:
        raise DriverError("设备未配置登录账号或密码")
    return create_driver(device, get_runtime_settings())


def exec_commands(db: Session, device: Device, commands: list[str]) -> dict:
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
        return {"ok": True, "outputs": outputs}
    except Exception as exc:
        raise DriverError(str(exc)) from exc
    finally:
        driver.disconnect()


def fetch_config(db: Session, device: Device) -> str:
    driver = open_driver(device)
    try:
        driver.connect()
        content = driver.get_config()
        return content
    except Exception as exc:
        raise DriverError(str(exc)) from exc
    finally:
        driver.disconnect()
