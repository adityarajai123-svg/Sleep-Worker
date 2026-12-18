"""Tests for Windows HKCU Run startup registration helper."""

from __future__ import annotations

import winreg
from pathlib import Path

from sleep_worker.startup import (
    build_startup_command,
    is_windows_startup_enabled,
    resolve_pythonw_executable,
    sync_windows_startup,
)


def test_build_startup_command_prefers_pythonw(tmp_path: Path) -> None:
    py = tmp_path / "python.exe"
    pyw = tmp_path / "pythonw.exe"
    py.write_text("", encoding="utf-8")
    pyw.write_text("", encoding="utf-8")

    assert resolve_pythonw_executable(str(py)) == str(pyw)
    cmd = build_startup_command(tmp_path, executable=str(py), frozen=False)
    assert str(pyw) in cmd
    assert str((tmp_path / "SleepWorker.pyw").resolve()) in cmd


def test_build_startup_command_when_frozen_uses_exe_directly(tmp_path: Path) -> None:
    exe = tmp_path / "SleepWorker.exe"
    exe.write_text("", encoding="utf-8")
    cmd = build_startup_command(tmp_path, executable=str(exe), frozen=True)
    assert cmd == f'"{exe.resolve()}"'


def test_sync_windows_startup_roundtrip_isolated_key(tmp_path: Path) -> None:
    test_key = r"Software\SleepWorkerUnitTestRun"
    val_name = "SleepWorkerTest"
    try:
        assert sync_windows_startup(True, tmp_path, key_path=test_key, value_name=val_name)
        assert is_windows_startup_enabled(key_path=test_key, value_name=val_name)

        assert sync_windows_startup(False, tmp_path, key_path=test_key, value_name=val_name)
        assert not is_windows_startup_enabled(key_path=test_key, value_name=val_name)
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, test_key)
        except OSError:
            pass
