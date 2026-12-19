from sqlalchemy.orm import Session

from app.drivers import DriverError, create_driver
from app.drivers.base import detect_command_error
from app.models import Device
from app.services.settings_service import get_runtime_settings


def open_driver(device: Device):
    if not device.username or not device.password_enc:
        raise DriverError("设备未配置登录账号或密码")
    return create_driver(device, get_runtime_settings())


def exec_commands(db: Session, device: Device, commands: list[str]) -> dict:
    driver = open_driver(device)
    outputs: list[dict] = []
    failed_command = ""
    error_detail = ""
    try:
        driver.connect()
        for command in commands:
            command = command.strip()
            if not command:
                continue
            try:
                output = driver.send_command(command)
            except DriverError as exc:
                # 命令超时等交互异常同样停止后续命令，保留之前已执行命令的回显
                outputs.append({"command": command, "output": f"命令执行失败: {exc}"})
                failed_command = command
                error_detail = str(exc)
                break
            outputs.append({"command": command, "output": output})
            detail = detect_command_error(output)
            if detail:
                # 命令报错即终止，不再继续下发后续命令
                failed_command = command
                error_detail = detail
                break
        result: dict = {"ok": not failed_command, "outputs": outputs}
        if failed_command:
            result["failed_command"] = failed_command
            result["error"] = error_detail
        return result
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
