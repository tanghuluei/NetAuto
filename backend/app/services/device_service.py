from sqlalchemy.orm import Session

from app.drivers import DriverError, create_driver
from app.drivers.base import detect_command_error
from app.models import Device
from app.services.settings_service import get_runtime_settings


def open_driver(device: Device):
    if not device.username or not device.password_enc:
        raise DriverError("设备未配置登录账号或密码")
    return create_driver(device, get_runtime_settings())


def run_commands(
    driver,
    commands: list[str],
    *,
    stop_on_error: bool = True,
    on_output=None,
) -> tuple[list[dict], list[dict]]:
    """按顺序逐条发送原始命令，识别设备报错或交互超时。

    手工执行命令与批量下发共用此逻辑：命令原样下发（不自动进入配置模式），
    命中设备报错或超时时记录失败；stop_on_error 为真时立即停止后续命令。
    返回 (每条命令输出列表, 失败列表)。
    """
    outputs: list[dict] = []
    failures: list[dict] = []
    cleaned = [command.strip() for command in commands if command and command.strip()]
    total = len(cleaned)
    for index, command in enumerate(cleaned, start=1):
        failure_reason = ""
        try:
            output = driver.send_command(command)
        except DriverError as exc:
            output = f"命令执行失败: {exc}"
            failure_reason = str(exc)
        else:
            detail = detect_command_error(output)
            if detail:
                failure_reason = detail
        outputs.append({"command": command, "output": output})
        if on_output is not None:
            on_output(index, total, command, output)
        if failure_reason:
            failures.append(
                {
                    "index": index,
                    "total": total,
                    "command": command,
                    "error": failure_reason,
                    "output": output,
                }
            )
            if stop_on_error:
                break
    return outputs, failures


def exec_commands(db: Session, device: Device, commands: list[str]) -> dict:
    driver = open_driver(device)
    try:
        driver.connect()
        outputs, failures = run_commands(driver, commands, stop_on_error=True)
        result: dict = {"ok": not failures, "outputs": outputs}
        if failures:
            result["failed_command"] = failures[0]["command"]
            result["error"] = failures[0]["error"]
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
