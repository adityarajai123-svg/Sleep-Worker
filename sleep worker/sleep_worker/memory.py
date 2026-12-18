"""Persistent app memory and fast Windows desktop app discovery."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WM_GETTEXT = 0x000D
SMTO_ABORTIFHUNG = 0x0002

ALL_APPS_SENTINEL = "__ALL_RUNNING_APPS__"
ALL_APPS_LABEL = "Any running apps (Keep laptop working)"


@dataclass
class DesktopAppEntry:
    """Represents a selectable desktop application or script."""

    name: str
    target: str  # Executable path, command, or ALL_APPS_SENTINEL
    source: str = "saved"  # "open", "installed", "saved", "all"

    @property
    def exe_name(self) -> str:
        if not self.target or self.target == ALL_APPS_SENTINEL:
            return ""
        cleaned = self.target.strip().strip('"')
        return Path(cleaned).name.lower()


@dataclass
class AppMemory:
    """Remembered user selection and simple preferences persisted across runs."""

    selected_name: str = ALL_APPS_LABEL
    selected_target: str = ALL_APPS_SENTINEL
    recent_apps: list[dict[str, str]] = field(default_factory=list)
    auto_arm: bool = True
    auto_start_windows: bool = True
    battery_threshold: int = 20
    require_on_battery: bool = True
    lock_on_sleep: bool = False
    sleep_when_task_finishes: bool = True
    dry_run: bool = False
    mini_mode: bool = False


class MemoryStore:
    """Loads and saves `data/memory.json` and `data/app_cache.json`."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.memory_file = data_dir / "memory.json"
        self.cache_file = data_dir / "app_cache.json"

    def load(self) -> AppMemory:
        if not self.memory_file.exists():
            return AppMemory()
        try:
            raw = json.loads(self.memory_file.read_text(encoding="utf-8"))
            return AppMemory(
                selected_name=str(raw.get("selected_name", ALL_APPS_LABEL)),
                selected_target=str(raw.get("selected_target", ALL_APPS_SENTINEL)),
                recent_apps=list(raw.get("recent_apps", []))[:10],
                auto_arm=bool(raw.get("auto_arm", True)),
                auto_start_windows=bool(raw.get("auto_start_windows", True)),
                battery_threshold=min(95, max(5, int(raw.get("battery_threshold", 20)))),
                require_on_battery=bool(raw.get("require_on_battery", True)),
                lock_on_sleep=bool(raw.get("lock_on_sleep", False)),
                sleep_when_task_finishes=bool(raw.get("sleep_when_task_finishes", True)),
                dry_run=bool(raw.get("dry_run", False)),
                mini_mode=bool(raw.get("mini_mode", False)),
            )
        except Exception:
            return AppMemory()

    def save(self, memory: AppMemory) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.memory_file.write_text(json.dumps(asdict(memory), indent=2), encoding="utf-8")

    def remember_app(self, memory: AppMemory, entry: DesktopAppEntry) -> AppMemory:
        memory.selected_name = entry.name
        memory.selected_target = entry.target
        if entry.target and entry.target != ALL_APPS_SENTINEL:
            filtered = [
                item for item in memory.recent_apps
                if item.get("target", "").lower() != entry.target.lower()
            ]
            filtered.insert(0, {"name": entry.name, "target": entry.target})
            memory.recent_apps = filtered[:8]
        self.save(memory)
        return memory

    def load_cached_installed_apps(self) -> list[DesktopAppEntry]:
        if not self.cache_file.exists():
            return []
        try:
            raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
            return [
                DesktopAppEntry(name=str(x["name"]), target=str(x["target"]), source="installed")
                for x in raw
                if x.get("name") and x.get("target")
            ]
        except Exception:
            return []

    def save_cached_installed_apps(self, entries: list[DesktopAppEntry]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = [{"name": e.name, "target": e.target} for e in entries]
        self.cache_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _get_process_image_path(pid: int) -> Optional[str]:
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def discover_open_desktop_apps(exclude_pid: Optional[int] = None) -> list[DesktopAppEntry]:
    """Fast (<15ms) discovery of currently open visible desktop applications."""
    user32 = ctypes.windll.user32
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
    seen_targets: set[str] = set()
    entries: list[DesktopAppEntry] = []

    skip_exes = {"applicationframehost.exe", "textinputhost.exe", "shellexperiencehost.exe", "searchhost.exe"}

    def callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        pid_var = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_var))
        pid = int(pid_var.value)
        if pid <= 4 or pid == exclude_pid:
            return True

        res = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd,
            WM_GETTEXT,
            256,
            ctypes.addressof(buf),
            SMTO_ABORTIFHUNG,
            20,
            ctypes.byref(res),
        )
        title = buf.value.strip() if ok else ""
        if not title:
            return True

        img = _get_process_image_path(pid)
        if not img:
            return True
        exe_lower = Path(img).name.lower()
        if exe_lower in skip_exes:
            return True
        key = img.lower()
        if key in seen_targets:
            return True
        seen_targets.add(key)

        friendly = Path(img).stem.replace("_", " ").strip()
        if len(friendly) <= 3:
            friendly = Path(img).stem
        entries.append(DesktopAppEntry(name=friendly, target=img, source="open"))
        return True

    cb = WNDENUMPROC(callback)
    user32.EnumWindows(cb, 0)
    entries.sort(key=lambda e: e.name.lower())
    return entries


def discover_installed_desktop_apps() -> list[DesktopAppEntry]:
    """Scan Start Menu and Desktop shortcuts (.lnk) for installed desktop apps."""
    try:
        import pythoncom  # type: ignore
        import win32com.client  # type: ignore
    except ImportError:
        return []

    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("PROGRAMDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path.home() / "Desktop",
    ]
    ignore_words = ("uninstall", "readme", "help", "manual", "website", "release notes", "command prompt")

    entries: list[DesktopAppEntry] = []
    seen_targets: set[str] = set()
    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("WScript.Shell")
        for root in roots:
            if not root.exists():
                continue
            for lnk in root.rglob("*.lnk"):
                stem_lower = lnk.stem.lower()
                if any(w in stem_lower for w in ignore_words):
                    continue
                try:
                    target = shell.CreateShortCut(str(lnk)).Targetpath
                except Exception:
                    continue
                if not target:
                    continue
                if not target.lower().endswith((".exe", ".bat", ".cmd")):
                    continue
                if not os.path.exists(target):
                    continue
                key = target.lower()
                if key in seen_targets:
                    continue
                seen_targets.add(key)
                entries.append(DesktopAppEntry(name=lnk.stem, target=target, source="installed"))
    finally:
        pythoncom.CoUninitialize()

    entries.sort(key=lambda e: e.name.lower())
    return entries


def resolve_shortcut_target(path_str: str) -> tuple[str, str]:
    """Resolve a `.lnk` file (or regular `.exe`/script) into `(friendly_name, target_path)`."""
    p = Path(path_str.strip().strip('"'))
    if p.suffix.lower() == ".lnk":
        try:
            import pythoncom  # type: ignore
            import win32com.client  # type: ignore

            pythoncom.CoInitialize()
            try:
                shell = win32com.client.Dispatch("WScript.Shell")
                target = shell.CreateShortCut(str(p)).Targetpath
                if target:
                    return p.stem, target
            finally:
                pythoncom.CoUninitialize()
        except Exception:
            pass
    return p.stem or str(p), str(p)
