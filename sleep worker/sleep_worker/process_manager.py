"""Detached Windows process launcher, PID monitor, and task killer."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

from .models import ProcessInfo

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
WM_GETTEXT = 0x000D
SMTO_ABORTIFHUNG = 0x0002

DETACHED_PROCESS = 0x00000008
CREATE_NEW_CONSOLE = 0x00000010
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _hidden_subprocess_kwargs() -> dict:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {
        "startupinfo": si,
        "creationflags": CREATE_NO_WINDOW,
    }


def is_pid_running(pid: Optional[int]) -> bool:
    """Return True if a Windows process with `pid` is currently alive."""
    if not pid or pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def find_pids_by_target(target_path: str, exclude_pid: Optional[int] = None) -> list[int]:
    """Return running PIDs whose executable name matches `target_path`."""
    cleaned = target_path.strip().strip('"')
    if not cleaned:
        return []
    exe_name = Path(cleaned).name.lower()
    if not exe_name:
        return []

    procs = list_running_processes(exclude_pid=exclude_pid)
    return [p.pid for p in procs if p.name.lower() == exe_name]


def stop_app_by_name(target_path: str) -> bool:
    """Terminate all running processes matching an executable name (used on <=20% sleep shutdown)."""
    cleaned = target_path.strip().strip('"')
    exe_name = Path(cleaned).name
    if not exe_name or not exe_name.lower().endswith(".exe"):
        return False
    res = subprocess.run(
        ["taskkill", "/IM", exe_name, "/T", "/F"],
        capture_output=True,
        text=True,
        timeout=10,
        **_hidden_subprocess_kwargs(),
    )
    return res.returncode == 0


def launch_desktop_target(
    target_or_cmd: str,
    working_dir: str = "",
    show_console: bool = True,
    log_dir: Optional[Path] = None,
) -> tuple[int, Optional[Path]]:
    """Launch an `.exe`, script, or command completely detached from Sleep Worker."""
    raw = target_or_cmd.strip()
    stripped = raw.strip('"')
    if os.path.isfile(stripped):
        ext = Path(stripped).suffix.lower()
        cwd = working_dir.strip() or str(Path(stripped).parent)
        if ext == ".exe":
            flags = CREATE_NEW_PROCESS_GROUP
            try:
                proc = subprocess.Popen(
                    [stripped],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    creationflags=flags | CREATE_BREAKAWAY_FROM_JOB,
                    close_fds=True,
                )
            except OSError:
                proc = subprocess.Popen(
                    [stripped],
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True,
                )
            return proc.pid, None
        if ext == ".py":
            raw = f'python "{stripped}"'
            working_dir = cwd
        elif ext == ".ps1":
            raw = f'powershell -ExecutionPolicy Bypass -File "{stripped}"'
            working_dir = cwd
        else:
            raw = f'"{stripped}"'
            working_dir = cwd

    return launch_detached_task(
        command=raw,
        working_dir=working_dir,
        show_console=show_console,
        log_dir=log_dir,
    )


def launch_detached_task(
    command: str,
    working_dir: str = "",
    show_console: bool = True,
    log_dir: Optional[Path] = None,
) -> tuple[int, Optional[Path]]:
    """
    Launch `command` so it completely survives Sleep Worker exiting.

    Returns (pid, log_path_or_none).
    """
    cmd = command.strip()
    if not cmd:
        raise ValueError("Task command cannot be empty.")

    cwd = working_dir.strip() or os.getcwd()
    if not os.path.isdir(cwd):
        cwd = os.getcwd()

    # Use cmd.exe /s /c "..." so inner quotes and paths with spaces work verbatim without list2cmdline escaping.
    full_cmd = f'cmd.exe /s /c "{cmd}"'

    if show_console:
        base_flags = CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP
        log_path = None
        stdout_target = None
        stderr_target = None
    else:
        base_flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        target_dir = log_dir or Path(cwd)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        log_path = target_dir / f"task_{stamp}.log"
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        stdout_target = log_file
        stderr_target = subprocess.STDOUT

    try:
        try:
            proc = subprocess.Popen(
                full_cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=stderr_target,
                creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
                close_fds=True,
            )
        except OSError:
            proc = subprocess.Popen(
                full_cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=stderr_target,
                creationflags=base_flags,
                close_fds=True,
            )
        return proc.pid, log_path
    finally:
        # Parent closes its duplicate log file handle; child retains its own inherited handle.
        if not show_console and stdout_target is not None:
            try:
                stdout_target.close()
            except Exception:
                pass


def stop_task_tree(pid: Optional[int]) -> bool:
    """Force-terminate `pid` and all child processes (used on <=20% battery shutdown)."""
    if not pid or pid <= 0:
        return True
    if not is_pid_running(pid):
        return True
    res = subprocess.run(
        ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
        capture_output=True,
        text=True,
        timeout=10,
        **_hidden_subprocess_kwargs(),
    )
    return res.returncode == 0 or not is_pid_running(pid)


def _visible_window_titles_by_pid() -> dict[int, str]:
    """Safely collect visible top-level window titles without hanging on unresponsive apps."""
    user32 = ctypes.windll.user32
    titles: dict[int, str] = {}

    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        ctypes.c_size_t,
        ctypes.c_void_p,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]

    buf = ctypes.create_unicode_buffer(256)

    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value <= 4 or pid.value in titles:
            return True
        result = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd,
            WM_GETTEXT,
            256,
            ctypes.addressof(buf),
            SMTO_ABORTIFHUNG,
            25,
            ctypes.byref(result),
        )
        if ok and buf.value.strip():
            titles[pid.value] = buf.value.strip()
        return True

    cb = WNDENUMPROC(callback)
    user32.EnumWindows(cb, 0)
    return titles


def list_running_processes(exclude_pid: Optional[int] = None) -> list[ProcessInfo]:
    """Return active Windows processes quickly via CreateToolhelp32Snapshot."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    titles = _visible_window_titles_by_pid()
    processes: list[ProcessInfo] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                pid = int(entry.th32ProcessID)
                if pid > 4 and pid != exclude_pid:
                    name = entry.szExeFile.strip()
                    processes.append(
                        ProcessInfo(
                            pid=pid,
                            name=name,
                            window_title=titles.get(pid, ""),
                        )
                    )
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    processes.sort(key=lambda p: (p.window_title == "", p.name.lower(), p.pid))
    return processes
