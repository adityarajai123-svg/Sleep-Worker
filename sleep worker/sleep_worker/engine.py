"""Core thread-safe state machine for Sleep Worker."""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional, Protocol

from .models import (
    PowerStatus,
    SleepTriggerSource,
    TaskSpec,
    WorkerConfig,
    WorkerState,
)


class PowerAdapter(Protocol):
    def get_power_status(self) -> PowerStatus: ...
    def acquire_keep_awake(self) -> None: ...
    def release_keep_awake(self) -> None: ...
    def override_lid_action_do_nothing(self) -> None: ...
    def restore_lid_action(self) -> bool: ...
    def turn_off_display(self) -> None: ...
    def lock_workstation(self) -> None: ...
    def suspend_system_now(self) -> None: ...
    def trigger_shutdown(self, delay_seconds: int, reason: str) -> None: ...


class ProcessAdapter(Protocol):
    def launch_task(
        self,
        command: str,
        working_dir: str,
        show_console: bool,
    ) -> tuple[int, Optional[str]]: ...

    def is_running(self, pid: int) -> bool: ...
    def stop_task(self, pid: int) -> bool: ...
    def find_pids_by_target(self, target_path: str) -> list[int]: ...
    def stop_by_target(self, target_path: str) -> bool: ...


class SleepWorkerEngine:
    """
    Controls the lifecycle of Sleep Worker:
      - IDLE / ARMED (laptop open, user working): NEVER shuts down on <= 20% battery.
      - SLEEPING (lid closed or manual sleep active): keeps task alive, screen off,
        watches battery <= threshold (default 20%).
      - On laptop open / wake from SLEEPING: restores Windows power policy and exits
        ITSELF while leaving the running task completely untouched.
      - On battery <= 20% during SLEEPING: stops the task, restores Windows power
        policy, triggers Windows shutdown, and exits itself.
    """

    def __init__(
        self,
        power: PowerAdapter,
        process: ProcessAdapter,
        config: Optional[WorkerConfig] = None,
        clock: Callable[[], float] = time.monotonic,
        on_log: Optional[Callable[[str], None]] = None,
        on_state_change: Optional[Callable[[WorkerState], None]] = None,
        on_self_exit: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._power = power
        self._process = process
        self.config = config or WorkerConfig()
        self._clock = clock
        self._on_log = on_log
        self._on_state_change = on_state_change
        self._on_self_exit = on_self_exit

        self._lock = threading.RLock()
        self.state: WorkerState = WorkerState.IDLE
        self.sleep_source: SleepTriggerSource = SleepTriggerSource.NONE
        self.task_pid: Optional[int] = None
        self.task_log_path: Optional[str] = None
        self.task_alive: bool = False
        self.pending_app_spec: Optional[TaskSpec] = None
        self.target_exe_path: Optional[str] = None
        self.last_power: Optional[PowerStatus] = None
        self.low_battery_streak: int = 0
        self.entered_sleep_at: float = 0.0
        self.lid_closed: bool = False
        self.exit_reason: Optional[str] = None

    def _log(self, msg: str) -> None:
        if self._on_log:
            self._on_log(msg)

    def _set_state(self, new_state: WorkerState) -> None:
        if self.state != new_state:
            self.state = new_state
            if self._on_state_change:
                self._on_state_change(new_state)

    def _restore_power_only(self) -> None:
        try:
            self._power.release_keep_awake()
        except Exception as exc:
            self._log(f"Warning: failed to release keep-awake: {exc}")
        if not self.config.dry_run:
            try:
                self._power.restore_lid_action()
            except Exception as exc:
                self._log(f"Warning: failed to restore lid action: {exc}")

    def _trigger_self_exit(self, reason: str) -> None:
        self.exit_reason = reason
        self._set_state(WorkerState.EXITED)
        if self._on_self_exit:
            self._on_self_exit(reason)

    def start_or_attach_task(self, spec: TaskSpec, launch_if_missing: bool = True) -> Optional[int]:
        """Launch a command/app or attach to an existing PID."""
        with self._lock:
            if spec.mode == "pid":
                if not spec.pid or spec.pid <= 0:
                    raise ValueError("Please select a valid running PID.")
                if not self._process.is_running(spec.pid):
                    raise ValueError(f"Process PID {spec.pid} is not currently running.")
                self.task_pid = spec.pid
                self.task_log_path = None
                self.task_alive = True
                self.pending_app_spec = None
                self.target_exe_path = None
                self._log(f"Attached to existing running task PID {spec.pid}.")
                return self.task_pid

            if spec.mode == "app":
                target = spec.command.strip()
                if not target or target == "__ALL_RUNNING_APPS__":
                    self.task_pid = None
                    self.task_log_path = None
                    self.task_alive = False
                    self.pending_app_spec = None
                    self.target_exe_path = None
                    self._log("Armed for all running apps.")
                    return None

                self.target_exe_path = target
                find_fn = getattr(self._process, "find_pids_by_target", None)
                existing = find_fn(target) if find_fn else []
                if existing:
                    self.task_pid = existing[0]
                    self.task_log_path = None
                    self.task_alive = True
                    self.pending_app_spec = None
                    name = spec.app_name or target
                    self._log(f"Attached to running app '{name}' (PID {self.task_pid}).")
                    return self.task_pid

                if not launch_if_missing:
                    # Wait to launch until lid closes / sleep mode starts
                    self.task_pid = None
                    self.task_log_path = None
                    self.task_alive = False
                    self.pending_app_spec = spec
                    name = spec.app_name or target
                    self._log(f"Ready for '{name}' (will auto-launch when you close the lid).")
                    return None

                pid, log_path = self._process.launch_task(target, spec.working_dir, spec.show_console)
                self.task_pid = pid
                self.task_log_path = log_path
                self.task_alive = self._process.is_running(pid)
                self.pending_app_spec = None
                name = spec.app_name or target
                self._log(f"Launched app '{name}' (PID {pid}).")
                return pid

            if spec.mode == "none":
                self.task_pid = None
                self.task_log_path = None
                self.task_alive = False
                self.pending_app_spec = None
                self.target_exe_path = None
                self._log("Armed in keep-awake mode with no tracked task.")
                return None

            cmd = spec.command.strip()
            if not cmd:
                raise ValueError("Please enter a command or select a desktop app.")
            pid, log_path = self._process.launch_task(cmd, spec.working_dir, spec.show_console)
            self.task_pid = pid
            self.task_log_path = log_path
            self.task_alive = self._process.is_running(pid)
            self.pending_app_spec = None
            self.target_exe_path = None
            extra = f" (log: {log_path})" if log_path else " (separate terminal window)"
            self._log(f"Launched detached task PID {pid}{extra}: {cmd}")
            return pid

    def arm(self, spec: Optional[TaskSpec] = None) -> None:
        """Arm Sleep Worker: wait for lid close (or manual sleep) to enter SLEEPING mode."""
        with self._lock:
            if self.state in (WorkerState.SHUTTING_DOWN, WorkerState.EXITED):
                return

            if spec is not None and spec.mode != "keep_existing":
                self.start_or_attach_task(spec, launch_if_missing=(spec.mode != "app"))

            self._power.acquire_keep_awake()
            if not self.config.dry_run:
                self._power.override_lid_action_do_nothing()
                self._log("Lid-close action temporarily set to 'Do nothing' (original backed up).")
            else:
                self._log("[DRY RUN] Skipping system LIDACTION change; lid events still active.")

            self.low_battery_streak = 0
            self.sleep_source = SleepTriggerSource.NONE
            self._set_state(WorkerState.ARMED)
            self._log("Armed! Close your laptop lid anytime to run in Sleep Mode (or click 'Enter Sleep Mode Now').")

    def disarm(self) -> None:
        """Disarm Sleep Worker and restore power settings without killing the task."""
        with self._lock:
            if self.state in (WorkerState.IDLE, WorkerState.SHUTTING_DOWN, WorkerState.EXITED):
                return
            self._restore_power_only()
            self.sleep_source = SleepTriggerSource.NONE
            self.low_battery_streak = 0
            self._set_state(WorkerState.IDLE)
            if self.task_pid:
                self._log(f"Disarmed. Power settings restored; task PID {self.task_pid} left running.")
            else:
                self._log("Disarmed. Power settings restored.")

    def enter_sleep_mode(self, source: SleepTriggerSource = SleepTriggerSource.MANUAL_BUTTON) -> None:
        """Transition into SLEEPING state: keep task alive, turn off screen, arm <=20% battery guard."""
        with self._lock:
            if self.state in (WorkerState.SHUTTING_DOWN, WorkerState.EXITED, WorkerState.SLEEPING):
                return

            if self.state == WorkerState.IDLE:
                self._power.acquire_keep_awake()
                if not self.config.dry_run:
                    self._power.override_lid_action_do_nothing()

            if self.pending_app_spec is not None:
                self.start_or_attach_task(self.pending_app_spec, launch_if_missing=True)

            self.sleep_source = source
            self.entered_sleep_at = self._clock()
            self.low_battery_streak = 0
            self._set_state(WorkerState.SLEEPING)

            self._log(
                f"Entered Sleep Mode ({source.value}). Task keeps running; "
                f"battery shutdown guard active at <={self.config.battery_threshold}%."
            )

            if self.config.dry_run:
                if self.config.turn_off_display_on_sleep:
                    self._log("[DRY RUN] Would turn off laptop display.")
                if self.config.lock_on_sleep:
                    self._log("[DRY RUN] Would lock Windows session.")
                return

            if self.config.lock_on_sleep:
                try:
                    self._power.lock_workstation()
                except Exception as exc:
                    self._log(f"Warning: failed to lock workstation: {exc}")

            if self.config.turn_off_display_on_sleep:
                try:
                    self._power.turn_off_display()
                except Exception as exc:
                    self._log(f"Warning: failed to turn off display: {exc}")

    def on_lid_state_changed(self, is_closed: bool) -> None:
        """Handle physical laptop lid close/open notifications."""
        with self._lock:
            self.lid_closed = is_closed
            if self.state in (WorkerState.SHUTTING_DOWN, WorkerState.EXITED):
                return

            if is_closed:
                if self.state == WorkerState.ARMED:
                    self._log("Laptop lid closed -> activating Sleep Mode.")
                    self.enter_sleep_mode(SleepTriggerSource.LID_CLOSE)
            else:
                if self.state == WorkerState.SLEEPING:
                    self._wake_and_self_exit("lid_opened")

    def on_system_resume(self) -> None:
        """Handle OS resume from real suspend (fallback wake signal)."""
        with self._lock:
            if self.state == WorkerState.SLEEPING:
                self._wake_and_self_exit("system_resumed")

    def on_display_state_changed(self, display_state: int) -> None:
        """
        Handle display turning back on (`display_state == 1`).
        Only triggers wake self-exit when sleep was entered via manual button
        (while lid is NOT closed) and after the grace period.
        """
        with self._lock:
            if self.state != WorkerState.SLEEPING:
                return
            if display_state != 1:
                return
            if self.lid_closed or self.sleep_source == SleepTriggerSource.LID_CLOSE:
                return
            if (self._clock() - self.entered_sleep_at) < self.config.manual_sleep_grace_seconds:
                return
            self._wake_and_self_exit("display_woke_manual_sleep")

    def on_session_unlock(self) -> None:
        """Handle session unlock when laptop was sleeping via manual button or lid already open."""
        with self._lock:
            if self.state != WorkerState.SLEEPING:
                return
            if self.lid_closed:
                return
            if (self._clock() - self.entered_sleep_at) < self.config.manual_sleep_grace_seconds:
                return
            self._wake_and_self_exit("session_unlocked")

    def _wake_and_self_exit(self, reason: str) -> None:
        """User opened/woke the laptop: kill Sleep Worker itself, NOT the task."""
        self._restore_power_only()
        if self.task_pid:
            self._log(
                f"Laptop opened/woke ({reason}). Killing Sleep Worker itself — "
                f"leaving task PID {self.task_pid} running!"
            )
        else:
            self._log(f"Laptop opened/woke ({reason}). Exiting Sleep Worker.")
        self._trigger_self_exit(reason)

    def tick_poll(self) -> PowerStatus:
        """Periodic check for task status and <=20% battery rule (only in SLEEPING state)."""
        with self._lock:
            power = self._power.get_power_status()
            self.last_power = power

            if self.task_pid is not None:
                self.task_alive = self._process.is_running(self.task_pid)
                if not self.task_alive and self.target_exe_path:
                    find_fn = getattr(self._process, "find_pids_by_target", None)
                    others = find_fn(self.target_exe_path) if find_fn else []
                    if others:
                        self.task_pid = others[0]
                        self.task_alive = True

            if self.state != WorkerState.SLEEPING:
                # Explicitly never shut down when user is working / not in sleep mode
                self.low_battery_streak = 0
                return power

            # Optional: if task finished while sleeping and user opted in to real OS sleep
            if (
                self.config.sleep_windows_when_task_finishes
                and self.task_pid is not None
                and not self.task_alive
            ):
                self._log(f"Task PID {self.task_pid} finished during sleep -> putting Windows to sleep and exiting.")
                self._restore_power_only()
                if not self.config.dry_run:
                    self._power.suspend_system_now()
                self._trigger_self_exit("task_finished_sleep")
                return power

            # Check <= 20% battery guard strictly while in SLEEPING state
            if self._is_battery_critically_low(power):
                self.low_battery_streak += 1
                self._log(
                    f"Low battery in Sleep Mode: {power.battery_percent}% "
                    f"(check {self.low_battery_streak}/{self.config.consecutive_low_battery_checks})."
                )
                if self.low_battery_streak >= self.config.consecutive_low_battery_checks:
                    self._execute_low_battery_shutdown(power)
            else:
                self.low_battery_streak = 0

            return power

    def _is_battery_critically_low(self, power: PowerStatus) -> bool:
        if not power.has_battery or power.battery_percent is None:
            return False
        if power.battery_percent > self.config.battery_threshold:
            return False
        if self.config.require_on_battery and power.ac_online is True:
            return False
        return True

    def _execute_low_battery_shutdown(self, power: PowerStatus) -> None:
        self._set_state(WorkerState.SHUTTING_DOWN)
        pct = power.battery_percent if power.battery_percent is not None else self.config.battery_threshold
        self._log(
            f"Battery reached {pct}% (<= {self.config.battery_threshold}%) during Sleep Mode! "
            "Stopping task, restoring power settings, and shutting down laptop."
        )

        if self.task_pid is not None:
            stopped = self._process.stop_task(self.task_pid)
            self.task_alive = False
            self._log(f"Stopped task PID {self.task_pid} (success={stopped}).")
        if self.target_exe_path:
            stop_by_target = getattr(self._process, "stop_by_target", None)
            if stop_by_target:
                stop_by_target(self.target_exe_path)

        self._restore_power_only()

        reason = (
            f"Sleep Worker: Battery reached {pct}% while laptop was in sleep mode. "
            "Task stopped safely; shutting down."
        )
        if self.config.dry_run:
            self._log(f"[DRY RUN] Would run shutdown in {self.config.shutdown_delay_seconds}s: {reason}")
        else:
            self._power.trigger_shutdown(self.config.shutdown_delay_seconds, reason)

        self._trigger_self_exit("low_battery_shutdown")

    def shutdown_cleanup(self) -> None:
        """Called when the user manually closes the Sleep Worker window."""
        with self._lock:
            if self.state in (WorkerState.ARMED, WorkerState.SLEEPING):
                self._restore_power_only()
            self._set_state(WorkerState.EXITED)
