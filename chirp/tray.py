"""Windows 无黑框系统托盘管理器（托管后台机器人进程、极简中文菜单、一键开机自启）。"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import PROJECT_ROOT, BotConfig, load_config

logger = logging.getLogger(__name__)

STARTUP_VBS_NAME = "Chirp.vbs"
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def get_startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return PROJECT_ROOT / "data" / STARTUP_VBS_NAME
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_VBS_NAME


def is_autostart_enabled() -> bool:
    return get_startup_vbs_path().is_file()


def is_frozen_exe() -> bool:
    return bool(getattr(sys, "frozen", False))


def set_autostart(enabled: bool) -> bool:
    """通过当前用户 Windows 启动文件夹开关开机自启（兼容源码与 .exe 便携版，无需管理员权限）。"""
    target = get_startup_vbs_path()
    if enabled:
        target.parent.mkdir(parents=True, exist_ok=True)
        if is_frozen_exe():
            exe_path = Path(sys.executable).resolve()
            vbs_code = (
                'Set WshShell = CreateObject("WScript.Shell")\r\n'
                f'WshShell.CurrentDirectory = "{exe_path.parent}"\r\n'
                f'WshShell.Run """{exe_path}""", 0, False\r\n'
            )
        else:
            tray_vbs = (PROJECT_ROOT / "scripts" / "start_tray.vbs").resolve()
            vbs_code = (
                'Set WshShell = CreateObject("WScript.Shell")\r\n'
                f'WshShell.Run "wscript.exe ""{tray_vbs}""", 0, False\r\n'
            )
        target.write_bytes(vbs_code.encode("utf-8"))
        return True
    if target.is_file():
        target.unlink()
    return False


def _create_chick_icon():
    """使用 Pillow 绘制极简小鸡圆形托盘图标（无需外部图片资源）。"""
    from PIL import Image, ImageDraw  # type: ignore

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # 温暖明黄色圆形身体
    draw.ellipse((4, 6, 60, 62), fill=(255, 208, 48, 255), outline=(230, 165, 10, 255), width=2)
    # 头顶小呆毛
    draw.polygon([(29, 7), (33, 1), (36, 7)], fill=(255, 185, 25, 255))
    # 两只圆眼睛
    draw.ellipse((20, 25, 27, 32), fill=(35, 35, 35, 255))
    draw.ellipse((37, 25, 44, 32), fill=(35, 35, 35, 255))
    # 眼睛高光
    draw.ellipse((21, 26, 23, 28), fill=(255, 255, 255, 255))
    draw.ellipse((38, 26, 40, 28), fill=(255, 255, 255, 255))
    # 橙色小尖嘴
    draw.polygon([(27, 36), (37, 36), (32, 43)], fill=(245, 118, 24, 255))
    # 浅粉腮红
    draw.ellipse((13, 34, 20, 39), fill=(255, 145, 145, 180))
    draw.ellipse((44, 34, 51, 39), fill=(255, 145, 145, 180))
    return img


def _acquire_single_instance_mutex() -> int | None:
    if sys.platform != "win32":
        return 1
    try:
        kernel32 = ctypes.windll.kernel32
        mutex = kernel32.CreateMutexW(None, False, "Global\\ChirpTraySingleton")
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return None
        return int(mutex)
    except Exception:
        return 1


class BotProcessSupervisor:
    """托管无黑框运行的 `chirp run` 子进程，支持 7×24 Watchdog 自动自愈拉起、干净重启与停止。"""

    def __init__(self, config: BotConfig, on_alert=None) -> None:
        self.config = config
        self.log_path = self.config.data_dir / "bot.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._intentional_stop = False
        self._stop_watchdog = threading.Event()
        self._crash_timestamps: list[float] = []
        self._on_alert = on_alert
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="chirp-tray-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _python_executable(self) -> str:
        venv_py = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        if venv_py.is_file():
            return str(venv_py)
        return sys.executable

    def _build_worker_cmd(self, sub_args: list[str]) -> list[str]:
        if is_frozen_exe():
            return [str(Path(sys.executable).resolve()), *sub_args]
        return [self._python_executable(), "-m", "chirp", *sub_args]

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        with self._lock:
            self._intentional_stop = False
            if self._proc is not None and self._proc.poll() is None:
                return
            env = os.environ.copy()
            env["PYTHONUTF8"] = "1"
            cmd = self._build_worker_cmd(["run", "--log-file", str(self.log_path)])
            kwargs: dict = {
                "cwd": str(PROJECT_ROOT),
                "env": env,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = _CREATE_NO_WINDOW
            self._proc = subprocess.Popen(cmd, **kwargs)

    def stop(self) -> None:
        with self._lock:
            self._intentional_stop = True
            proc = self._proc
            self._proc = None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def shutdown(self) -> None:
        self._stop_watchdog.set()
        self.stop()

    def _watchdog_loop(self) -> None:
        """每 10 秒巡检子进程，若意外退出则在 5 秒后自动拉起（5 分钟内连续异常超过 5 次触发熔断）。"""
        while not self._stop_watchdog.wait(10.0):
            with self._lock:
                should_revive = (
                    not self._intentional_stop
                    and self._proc is not None
                    and self._proc.poll() is not None
                )
            if not should_revive:
                continue

            now = time.monotonic()
            self._crash_timestamps = [t for t in self._crash_timestamps if now - t < 300.0]
            self._crash_timestamps.append(now)
            if len(self._crash_timestamps) > 5:
                with self._lock:
                    self._intentional_stop = True
                if callable(self._on_alert):
                    self._on_alert("小鸡 5 分钟内连续异常重启超过 5 次，已暂停自动拉起，请右键打开日志排查。")
                continue

            if self._stop_watchdog.wait(5.0):
                break
            self.start()

    def restart(self) -> None:
        self._crash_timestamps.clear()
        self.stop()
        time.sleep(0.5)
        self.start()

    def trigger_manual_report(self) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        cmd = self._build_worker_cmd(["report"])
        kwargs: dict = {
            "cwd": str(PROJECT_ROOT),
            "env": env,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        subprocess.Popen(cmd, **kwargs)


def run_tray(config: BotConfig | None = None) -> int:
    """启动系统托盘应用（无黑框后台常驻）。"""
    try:
        import pystray  # type: ignore
    except ImportError:
        print("缺少托盘依赖 pystray / Pillow，请先运行 `pip install -e .` 安装依赖。")
        return 1

    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        return 0

    cfg = config or load_config()
    icon_holder: list = []

    def _notify_alert(msg: str) -> None:
        if icon_holder:
            try:
                icon_holder[0].notify(msg, "小鸡 · CHIRP 守护提示")
            except Exception:
                pass

    supervisor = BotProcessSupervisor(cfg, on_alert=_notify_alert)
    supervisor.start()

    def _open_file(path: Path) -> None:
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except Exception:
            pass

    def _status_text(_item) -> str:
        return "状态：小鸡运行中（后台无黑框）" if supervisor.is_running else "状态：已停止（点下方重启）"

    def _on_report(icon, _item) -> None:
        supervisor.trigger_manual_report()
        try:
            icon.notify("已触发 TriBody 成果汇报推送", "小鸡 · CHIRP")
        except Exception:
            pass

    def _on_open_log(_icon, _item) -> None:
        _open_file(supervisor.log_path)

    def _on_open_env(_icon, _item) -> None:
        env_file = PROJECT_ROOT / ".env"
        if not env_file.exists():
            example = PROJECT_ROOT / ".env.example"
            if example.exists():
                env_file.write_bytes(example.read_bytes())
        _open_file(env_file)

    def _on_toggle_autostart(icon, _item) -> None:
        new_state = not is_autostart_enabled()
        set_autostart(new_state)
        try:
            msg = "已开启开机自动静默启动" if new_state else "已取消开机自启"
            icon.notify(msg, "小鸡 · CHIRP")
        except Exception:
            pass

    def _on_restart(icon, _item) -> None:
        threading.Thread(target=supervisor.restart, daemon=True).start()
        try:
            icon.notify("正在重新加载配置并重启小鸡…", "小鸡 · CHIRP")
        except Exception:
            pass

    def _on_quit(icon, _item) -> None:
        supervisor.shutdown()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem(_status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("立即推送成果日报", _on_report),
        pystray.MenuItem("打开运行日志", _on_open_log),
        pystray.MenuItem("打开配置文件 (.env)", _on_open_env),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("开机自动启动", _on_toggle_autostart, checked=lambda _item: is_autostart_enabled()),
        pystray.MenuItem("重启机器人", _on_restart),
        pystray.MenuItem("退出小鸡", _on_quit),
    )

    icon = pystray.Icon(
        name="Chirp",
        icon=_create_chick_icon(),
        title="小鸡 · CHIRP v2.0.0（右键管理）",
        menu=menu,
    )
    icon_holder.append(icon)

    def _setup(tray_icon) -> None:
        tray_icon.visible = True
        try:
            tray_icon.notify("小鸡 · CHIRP 已在后台启动（7×24 守护中），右键托盘图标可管理", "小鸡 · CHIRP")
        except Exception:
            pass

    try:
        icon.run(setup=_setup)
    finally:
        supervisor.shutdown()
    return 0
