"""Windows sign-in auto-start registration via HKCU Run key (no admin required)."""

from __future__ import annotations

import sys
import winreg
from pathlib import Path

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_VALUE_NAME = "SleepWorker"


def resolve_pythonw_executable(executable: str | None = None) -> str:
    """Prefer windowless pythonw.exe next to the active Python executable."""
    exe = Path(executable or sys.executable)
    if exe.name.lower() == "python.exe":
        sibling = exe.with_name("pythonw.exe")
        if sibling.exists():
            return str(sibling)
    return str(exe)


def build_startup_command(
    base_dir: Path,
    executable: str | None = None,
    frozen: bool | None = None,
) -> str:
    """Build the command string registered under HKCU Run."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if is_frozen:
        exe_path = Path(executable or sys.executable).resolve()
        return f'"{exe_path}"'
    py_exe = resolve_pythonw_executable(executable)
    launcher = (base_dir / "SleepWorker.pyw").resolve()
    return f'"{py_exe}" "{launcher}"'


def is_windows_startup_enabled(
    key_path: str = RUN_KEY_PATH,
    value_name: str = APP_VALUE_NAME,
) -> bool:
    """Return True if SleepWorker startup entry exists in HKCU Run."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return bool(str(val).strip())
    except FileNotFoundError:
        return False
    except OSError:
        return False


def sync_windows_startup(
    enabled: bool,
    base_dir: Path,
    key_path: str = RUN_KEY_PATH,
    value_name: str = APP_VALUE_NAME,
    executable: str | None = None,
) -> bool:
    """Enable or disable automatic launch on Windows sign-in."""
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER,
            key_path,
            0,
            winreg.KEY_SET_VALUE | winreg.KEY_READ,
        ) as key:
            if enabled:
                cmd = build_startup_command(base_dir, executable=executable)
                winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, value_name)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False
