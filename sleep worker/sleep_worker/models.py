"""Data models and state definitions for Sleep Worker."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class WorkerState(str, Enum):
    """Lifecycle states of the Sleep Worker."""

    IDLE = "IDLE"
    ARMED = "ARMED"          # Lid open / user active; waiting for sleep trigger
    SLEEPING = "SLEEPING"    # Lid closed or manual sleep active; task runs, <=20% battery armed
    SHUTTING_DOWN = "SHUTTING_DOWN"
    EXITED = "EXITED"


class SleepTriggerSource(str, Enum):
    """How the app entered SLEEPING state."""

    NONE = "NONE"
    LID_CLOSE = "LID_CLOSE"
    MANUAL_BUTTON = "MANUAL_BUTTON"


@dataclass(frozen=True)
class PowerStatus:
    """Snapshot of Windows battery and AC power state."""

    ac_online: Optional[bool]  # True = plugged in, False = on battery, None = unknown
    battery_percent: Optional[int]  # 0..100 or None if unknown/no battery
    has_battery: bool
    is_charging: bool

    @property
    def status_label(self) -> str:
        if not self.has_battery or self.battery_percent is None:
            return "No battery / unknown"
        source = "Plugged in" if self.ac_online else "On battery"
        if self.is_charging:
            source = "Charging (Plugged in)"
        return f"{self.battery_percent}% ({source})"


@dataclass
class TaskSpec:
    """Task or desktop app to launch or monitor."""

    mode: str = "app"  # "app", "command", "pid", or "none"
    command: str = ""
    working_dir: str = ""
    pid: Optional[int] = None
    app_name: str = ""
    show_console: bool = True


@dataclass
class WorkerConfig:
    """Configuration options for Sleep Worker."""

    battery_threshold: int = 20
    require_on_battery: bool = True
    lock_on_sleep: bool = False
    turn_off_display_on_sleep: bool = False
    sleep_windows_when_task_finishes: bool = True
    dry_run: bool = False
    shutdown_delay_seconds: int = 5
    consecutive_low_battery_checks: int = 2
    manual_sleep_grace_seconds: float = 5.0


@dataclass
class ProcessInfo:
    """Running Windows process entry for the process picker."""

    pid: int
    name: str
    window_title: str = ""
    memory_kb: int = 0

    def display_label(self) -> str:
        title = f" — {self.window_title}" if self.window_title and self.window_title != "N/A" else ""
        return f"[{self.pid}] {self.name}{title}"


@dataclass
class LidActionBackup:
    """Saved Windows powercfg LIDACTION and VIDEOCONLOCK values for clean restoration."""

    scheme_guid: str
    ac_index: int
    dc_index: int
    videoconlock_ac: Optional[int] = None
    videoconlock_dc: Optional[int] = None
    saved_at_epoch: float = 0.0
    extra: dict = field(default_factory=dict)
