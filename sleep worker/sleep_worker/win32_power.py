"""Native Windows power management, lid state listener, and shutdown helpers."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from .models import LidActionBackup, PowerStatus

# --- Execution state flags ---
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040

# --- Power Request types (Windows 7+) ---
POWER_REQUEST_DISPLAY_REQUIRED = 0
POWER_REQUEST_SYSTEM_REQUIRED = 1
POWER_REQUEST_AWAYMODE_REQUIRED = 2
POWER_REQUEST_EXECUTION_REQUIRED = 3

# --- Window / Power Broadcast constants ---
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_POWERBROADCAST = 0x0218
WM_SYSCOMMAND = 0x0112
WM_WTSSESSION_CHANGE = 0x02B1

SC_MONITORPOWER = 0xF170
MONITOR_OFF = 2

PBT_APMSUSPEND = 0x0004
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_POWERSETTINGCHANGE = 0x8013

WTS_SESSION_LOCK = 0x7
WTS_SESSION_UNLOCK = 0x8
NOTIFY_FOR_THIS_SESSION = 0

DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
HWND_BROADCAST = 0xFFFF

SUBGROUP_BUTTONS = "SUB_BUTTONS"
SETTING_LIDACTION = "LIDACTION"
SUBGROUP_VIDEO = "SUB_VIDEO"
SETTING_VIDEOCONLOCK = "VIDEOCONLOCK"

# 64-bit safe Win32 scalar aliases
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HCURSOR = wintypes.HANDLE
HICON = wintypes.HANDLE
HBRUSH = wintypes.HANDLE
HMENU = wintypes.HANDLE
HINSTANCE = wintypes.HANDLE
HWND = wintypes.HWND
ATOM = wintypes.WORD


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> "GUID":
        cleaned = text.strip().strip("{}")
        parts = cleaned.split("-")
        d1 = int(parts[0], 16)
        d2 = int(parts[1], 16)
        d3 = int(parts[2], 16)
        d4_hex = parts[3] + parts[4]
        d4 = (ctypes.c_ubyte * 8)(*[int(d4_hex[i : i + 2], 16) for i in range(0, 16, 2)])
        return cls(d1, d2, d3, d4)

    def to_string(self) -> str:
        d4 = "".join(f"{b:02x}" for b in self.Data4)
        return (
            f"{self.Data1:08x}-{self.Data2:04x}-{self.Data3:04x}-"
            f"{d4[:4]}-{d4[4:]}"
        ).lower()


GUID_LIDSWITCH_STATE_CHANGE_STR = "ba3e0f4d-b817-4094-a2d1-d56379e6a0f3"
GUID_CONSOLE_DISPLAY_STATE_STR = "6fe69556-704a-47a0-8f24-c28d936fda47"
GUID_ACDC_POWER_SOURCE_STR = "5d3e9a59-e9d5-4b00-a6bd-ff34ff516548"


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_byte),
        ("BatteryFlag", ctypes.c_byte),
        ("BatteryLifePercent", ctypes.c_byte),
        ("SystemStatusFlag", ctypes.c_byte),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


class REASON_CONTEXT(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("Flags", wintypes.DWORD),
        ("SimpleReasonString", wintypes.LPWSTR),
    ]


class POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", GUID),
        ("DataLength", wintypes.DWORD),
        ("Data", ctypes.c_ubyte * 4),
    ]


WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, wintypes.UINT, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", HINSTANCE),
        ("hIcon", HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", HICON),
    ]


def _hidden_subprocess_kwargs() -> dict:
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {
        "startupinfo": si,
        "creationflags": subprocess.CREATE_NO_WINDOW,
    }


def get_system_power_status() -> PowerStatus:
    """Query Windows battery percentage and AC line status."""
    status = SYSTEM_POWER_STATUS()
    ok = ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    if not ok:
        return PowerStatus(
            ac_online=None,
            battery_percent=None,
            has_battery=False,
            is_charging=False,
        )

    ac_raw = status.ACLineStatus & 0xFF
    flag_raw = status.BatteryFlag & 0xFF
    pct_raw = status.BatteryLifePercent & 0xFF

    ac_online: Optional[bool]
    if ac_raw == 1:
        ac_online = True
    elif ac_raw == 0:
        ac_online = False
    else:
        ac_online = None

    has_battery = (flag_raw & 128) == 0 and flag_raw != 255
    is_charging = (flag_raw & 8) != 0
    battery_percent = None if pct_raw == 255 else min(100, max(0, int(pct_raw)))
    if not has_battery:
        battery_percent = None

    return PowerStatus(
        ac_online=ac_online,
        battery_percent=battery_percent,
        has_battery=has_battery,
        is_charging=is_charging,
    )


def parse_powercfg_lid_action(output: str) -> tuple[Optional[int], Optional[int]]:
    """Parse Current AC and DC index values from `powercfg /qh ... LIDACTION` output."""
    ac_match = re.search(
        r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)",
        output,
    )
    dc_match = re.search(
        r"Current DC Power Setting Index:\s*0x([0-9a-fA-F]+)",
        output,
    )
    ac_val = int(ac_match.group(1), 16) if ac_match else None
    dc_val = int(dc_match.group(1), 16) if dc_match else None
    return ac_val, dc_val


def parse_active_scheme_guid(output: str) -> Optional[str]:
    """Parse the active power scheme GUID from `powercfg /getactivescheme`."""
    match = re.search(
        r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
        output,
    )
    return match.group(1).lower() if match else None


class PowerPolicyController:
    """Controls Windows keep-awake requests, lid close policy override, display, and shutdown."""

    def __init__(self, backup_file: Path) -> None:
        self.backup_file = backup_file
        self._power_request_handle: Optional[wintypes.HANDLE] = None
        self._awake_active = False
        self._lid_overridden = False

    def acquire_keep_awake(self) -> None:
        """Keep CPU and Modern Standby out of S0 sleep so background tasks keep executing."""
        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        self._awake_active = True

        if self._power_request_handle is None:
            try:
                reason = REASON_CONTEXT(
                    Version=0,
                    Flags=0x00000001,  # POWER_REQUEST_CONTEXT_SIMPLE_STRING
                    SimpleReasonString="Sleep Worker keeping background task running",
                )
                kernel32.PowerCreateRequest.restype = wintypes.HANDLE
                kernel32.PowerCreateRequest.argtypes = [ctypes.POINTER(REASON_CONTEXT)]
                handle = kernel32.PowerCreateRequest(ctypes.byref(reason))
                if handle and handle != wintypes.HANDLE(-1).value:
                    kernel32.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
                    kernel32.PowerSetRequest(handle, POWER_REQUEST_DISPLAY_REQUIRED)
                    kernel32.PowerSetRequest(handle, POWER_REQUEST_SYSTEM_REQUIRED)
                    kernel32.PowerSetRequest(handle, POWER_REQUEST_EXECUTION_REQUIRED)
                    self._power_request_handle = handle
            except Exception:
                # SetThreadExecutionState remains active as baseline fallback
                pass

    def release_keep_awake(self) -> None:
        """Release keep-awake execution state and PowerRequest."""
        kernel32 = ctypes.windll.kernel32
        if self._power_request_handle is not None:
            try:
                kernel32.PowerClearRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
                kernel32.PowerClearRequest(self._power_request_handle, POWER_REQUEST_EXECUTION_REQUIRED)
                kernel32.PowerClearRequest(self._power_request_handle, POWER_REQUEST_SYSTEM_REQUIRED)
                kernel32.PowerClearRequest(self._power_request_handle, POWER_REQUEST_DISPLAY_REQUIRED)
                kernel32.CloseHandle(self._power_request_handle)
            except Exception:
                pass
            self._power_request_handle = None

        if self._awake_active:
            kernel32.SetThreadExecutionState(ES_CONTINUOUS)
            self._awake_active = False

    def _run_powercfg(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["powercfg", *args],
            capture_output=True,
            text=True,
            timeout=10,
            **_hidden_subprocess_kwargs(),
        )

    def read_current_lid_action(self) -> LidActionBackup:
        """Read current active power scheme, AC/DC lid close action, and lock-display timeout."""
        scheme_res = self._run_powercfg("/getactivescheme")
        scheme_guid = parse_active_scheme_guid(scheme_res.stdout) or "SCHEME_CURRENT"

        qh_res = self._run_powercfg("/qh", scheme_guid, SUBGROUP_BUTTONS, SETTING_LIDACTION)
        ac_val, dc_val = parse_powercfg_lid_action(qh_res.stdout)

        vc_res = self._run_powercfg("/qh", scheme_guid, SUBGROUP_VIDEO, SETTING_VIDEOCONLOCK)
        vc_ac, vc_dc = parse_powercfg_lid_action(vc_res.stdout)

        return LidActionBackup(
            scheme_guid=scheme_guid,
            ac_index=1 if ac_val is None else ac_val,
            dc_index=1 if dc_val is None else dc_val,
            videoconlock_ac=vc_ac,
            videoconlock_dc=vc_dc,
            saved_at_epoch=time.time(),
        )

    def override_lid_action_do_nothing(self) -> LidActionBackup:
        """Backup existing LIDACTION & VIDEOCONLOCK and set both to prevent Modern Standby freeze."""
        if self.backup_file.exists():
            backup = self._load_backup()
            if backup is None:
                backup = self.read_current_lid_action()
                self._save_backup(backup)
        else:
            backup = self.read_current_lid_action()
            self._save_backup(backup)

        self._run_powercfg("/setacvalueindex", backup.scheme_guid, SUBGROUP_BUTTONS, SETTING_LIDACTION, "0")
        self._run_powercfg("/setdcvalueindex", backup.scheme_guid, SUBGROUP_BUTTONS, SETTING_LIDACTION, "0")
        self._run_powercfg("/setacvalueindex", backup.scheme_guid, SUBGROUP_VIDEO, SETTING_VIDEOCONLOCK, "0")
        self._run_powercfg("/setdcvalueindex", backup.scheme_guid, SUBGROUP_VIDEO, SETTING_VIDEOCONLOCK, "0")
        self._run_powercfg("/setactive", backup.scheme_guid)
        self._lid_overridden = True
        return backup

    def restore_lid_action(self) -> bool:
        """Restore backed-up LIDACTION & VIDEOCONLOCK values and remove backup file."""
        backup = self._load_backup()
        if backup is None:
            self._lid_overridden = False
            return False

        r1 = self._run_powercfg(
            "/setacvalueindex",
            backup.scheme_guid,
            SUBGROUP_BUTTONS,
            SETTING_LIDACTION,
            str(backup.ac_index),
        )
        r2 = self._run_powercfg(
            "/setdcvalueindex",
            backup.scheme_guid,
            SUBGROUP_BUTTONS,
            SETTING_LIDACTION,
            str(backup.dc_index),
        )
        if backup.videoconlock_ac is not None:
            self._run_powercfg(
                "/setacvalueindex",
                backup.scheme_guid,
                SUBGROUP_VIDEO,
                SETTING_VIDEOCONLOCK,
                str(backup.videoconlock_ac),
            )
        if backup.videoconlock_dc is not None:
            self._run_powercfg(
                "/setdcvalueindex",
                backup.scheme_guid,
                SUBGROUP_VIDEO,
                SETTING_VIDEOCONLOCK,
                str(backup.videoconlock_dc),
            )
        r3 = self._run_powercfg("/setactive", backup.scheme_guid)
        self._lid_overridden = False
        if r1.returncode == 0 and r2.returncode == 0 and r3.returncode == 0:
            try:
                self.backup_file.unlink(missing_ok=True)
            except OSError:
                pass
            return True
        return False

    def has_pending_backup(self) -> bool:
        return self.backup_file.exists()

    def _save_backup(self, backup: LidActionBackup) -> None:
        self.backup_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "scheme_guid": backup.scheme_guid,
            "ac_index": backup.ac_index,
            "dc_index": backup.dc_index,
            "videoconlock_ac": backup.videoconlock_ac,
            "videoconlock_dc": backup.videoconlock_dc,
            "saved_at_epoch": backup.saved_at_epoch,
        }
        self.backup_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _load_backup(self) -> Optional[LidActionBackup]:
        if not self.backup_file.exists():
            return None
        try:
            data = json.loads(self.backup_file.read_text(encoding="utf-8"))
            return LidActionBackup(
                scheme_guid=str(data["scheme_guid"]),
                ac_index=int(data["ac_index"]),
                dc_index=int(data["dc_index"]),
                videoconlock_ac=data.get("videoconlock_ac"),
                videoconlock_dc=data.get("videoconlock_dc"),
                saved_at_epoch=float(data.get("saved_at_epoch", 0.0)),
            )
        except Exception:
            return None

    def turn_off_display(self) -> None:
        """Turn off laptop monitor without sleeping the OS."""
        user32 = ctypes.windll.user32
        user32.PostMessageW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.PostMessageW(HWND(HWND_BROADCAST), WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF)

    def lock_workstation(self) -> None:
        """Lock the Windows session."""
        ctypes.windll.user32.LockWorkStation()

    def suspend_system_now(self) -> None:
        """Put Windows into real sleep (used when task finishes during sleep mode)."""
        powrprof = ctypes.windll.powrprof
        powrprof.SetSuspendState.argtypes = [wintypes.BOOL, wintypes.BOOL, wintypes.BOOL]
        powrprof.SetSuspendState.restype = wintypes.BOOL
        powrprof.SetSuspendState(False, False, False)

    def trigger_shutdown(self, delay_seconds: int, reason: str) -> None:
        """Initiate Windows shutdown."""
        subprocess.Popen(
            [
                "shutdown",
                "/s",
                "/t",
                str(max(0, int(delay_seconds))),
                "/c",
                reason,
            ],
            **_hidden_subprocess_kwargs(),
        )


class LidAndPowerWatcher:
    """Hidden Win32 message-pump window listening for lid switch, display, session, and power events."""

    def __init__(
        self,
        on_lid_change: Optional[Callable[[bool], None]] = None,
        on_display_change: Optional[Callable[[int], None]] = None,
        on_system_suspend: Optional[Callable[[], None]] = None,
        on_system_resume: Optional[Callable[[], None]] = None,
        on_session_unlock: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_lid_change = on_lid_change
        self._on_display_change = on_display_change
        self._on_system_suspend = on_system_suspend
        self._on_system_resume = on_system_resume
        self._on_session_unlock = on_session_unlock

        self._thread: Optional[threading.Thread] = None
        self._ready_event = threading.Event()
        self._hwnd: Optional[int] = None
        self._wndproc_ref = None
        self._notify_handles: list = []
        self._initial_lid_received = False
        self._initial_display_received = False
        self.current_lid_closed: Optional[bool] = None
        self.start_error: Optional[str] = None

    def start(self, timeout: float = 3.0) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        self._ready_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="Win32PowerWatcher", daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=timeout)
        return self._hwnd is not None

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                ctypes.windll.user32.PostMessageW(HWND(hwnd), WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._hwnd = None

    def _run_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        wtsapi32 = ctypes.windll.wtsapi32

        user32.DefWindowProcW.argtypes = [HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterPowerSettingNotification.argtypes = [HWND, ctypes.POINTER(GUID), wintypes.DWORD]
        user32.RegisterPowerSettingNotification.restype = wintypes.HANDLE
        user32.UnregisterPowerSettingNotification.argtypes = [wintypes.HANDLE]
        user32.UnregisterPowerSettingNotification.restype = wintypes.BOOL

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = HINSTANCE
        hinstance = kernel32.GetModuleHandleW(None)

        class_name = f"SleepWorkerPowerWatcher_{id(self)}"

        def wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_POWERBROADCAST:
                if wparam == PBT_POWERSETTINGCHANGE and lparam:
                    setting = ctypes.cast(lparam, ctypes.POINTER(POWERBROADCAST_SETTING)).contents
                    guid_str = setting.PowerSetting.to_string()
                    val = int.from_bytes(bytes(setting.Data[:4]), "little")
                    if guid_str == GUID_LIDSWITCH_STATE_CHANGE_STR:
                        is_closed = val == 0
                        self.current_lid_closed = is_closed
                        # Windows sends initial lid state right at registration; skip treating initial event as transition
                        if not self._initial_lid_received:
                            self._initial_lid_received = True
                        elif self._on_lid_change:
                            self._on_lid_change(is_closed)
                    elif guid_str == GUID_CONSOLE_DISPLAY_STATE_STR:
                        if not self._initial_display_received:
                            self._initial_display_received = True
                        elif self._on_display_change:
                            self._on_display_change(val)
                elif wparam == PBT_APMSUSPEND:
                    if self._on_system_suspend:
                        self._on_system_suspend()
                elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                    if self._on_system_resume:
                        self._on_system_resume()
                return 1
            elif msg == WM_WTSSESSION_CHANGE:
                if wparam == WTS_SESSION_UNLOCK and self._on_session_unlock:
                    self._on_session_unlock()
                return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(HWND(hwnd))
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(HWND(hwnd), msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(wnd_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ATOM
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self.start_error = f"RegisterClassExW failed: {ctypes.GetLastError()}"
            self._ready_event.set()
            return

        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            HWND,
            HMENU,
            HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = HWND

        # Top-level hidden window (NOT HWND_MESSAGE, which misses WM_POWERBROADCAST)
        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "SleepWorkerPowerListener",
            0,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        if not hwnd:
            self.start_error = f"CreateWindowExW failed: {ctypes.GetLastError()}"
            self._ready_event.set()
            return

        self._hwnd = hwnd
        lid_guid = GUID.from_string(GUID_LIDSWITCH_STATE_CHANGE_STR)
        disp_guid = GUID.from_string(GUID_CONSOLE_DISPLAY_STATE_STR)

        h1 = user32.RegisterPowerSettingNotification(HWND(hwnd), ctypes.byref(lid_guid), DEVICE_NOTIFY_WINDOW_HANDLE)
        h2 = user32.RegisterPowerSettingNotification(HWND(hwnd), ctypes.byref(disp_guid), DEVICE_NOTIFY_WINDOW_HANDLE)
        for h in (h1, h2):
            if h:
                self._notify_handles.append(h)

        try:
            wtsapi32.WTSRegisterSessionNotification(HWND(hwnd), NOTIFY_FOR_THIS_SESSION)
        except Exception:
            pass

        self._ready_event.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        for h in self._notify_handles:
            try:
                user32.UnregisterPowerSettingNotification(h)
            except Exception:
                pass
        self._notify_handles.clear()
        try:
            wtsapi32.WTSUnregisterSessionNotification(HWND(hwnd))
        except Exception:
            pass
        try:
            user32.UnregisterClassW(class_name, hinstance)
        except Exception:
            pass
