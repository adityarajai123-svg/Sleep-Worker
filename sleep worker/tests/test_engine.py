"""Unit tests for SleepWorkerEngine state machine and battery rules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from sleep_worker.engine import SleepWorkerEngine
from sleep_worker.models import PowerStatus, SleepTriggerSource, TaskSpec, WorkerConfig, WorkerState


@dataclass
class FakePowerAdapter:
    power_status: PowerStatus = field(
        default_factory=lambda: PowerStatus(
            ac_online=False,
            battery_percent=80,
            has_battery=True,
            is_charging=False,
        )
    )
    keep_awake_count: int = 0
    release_awake_count: int = 0
    lid_overridden_count: int = 0
    lid_restored_count: int = 0
    display_off_count: int = 0
    locked_count: int = 0
    suspended_count: int = 0
    shutdown_calls: list[tuple[int, str]] = field(default_factory=list)

    def get_power_status(self) -> PowerStatus:
        return self.power_status

    def acquire_keep_awake(self) -> None:
        self.keep_awake_count += 1

    def release_keep_awake(self) -> None:
        self.release_awake_count += 1

    def override_lid_action_do_nothing(self) -> None:
        self.lid_overridden_count += 1

    def restore_lid_action(self) -> bool:
        self.lid_restored_count += 1
        return True

    def turn_off_display(self) -> None:
        self.display_off_count += 1

    def lock_workstation(self) -> None:
        self.locked_count += 1

    def suspend_system_now(self) -> None:
        self.suspended_count += 1

    def trigger_shutdown(self, delay_seconds: int, reason: str) -> None:
        self.shutdown_calls.append((delay_seconds, reason))


@dataclass
class FakeProcessAdapter:
    next_pid: int = 5000
    running_pids: set[int] = field(default_factory=set)
    stopped_pids: list[int] = field(default_factory=list)
    existing_target_pids: dict[str, list[int]] = field(default_factory=dict)
    stopped_targets: list[str] = field(default_factory=list)
    launched_commands: list[str] = field(default_factory=list)

    def launch_task(self, command: str, working_dir: str, show_console: bool) -> tuple[int, Optional[str]]:
        pid = self.next_pid
        self.next_pid += 1
        self.running_pids.add(pid)
        self.launched_commands.append(command)
        return pid, None

    def is_running(self, pid: int) -> bool:
        return pid in self.running_pids

    def stop_task(self, pid: int) -> bool:
        self.stopped_pids.append(pid)
        self.running_pids.discard(pid)
        return True

    def find_pids_by_target(self, target_path: str) -> list[int]:
        return [p for p in self.existing_target_pids.get(target_path, []) if p in self.running_pids]

    def stop_by_target(self, target_path: str) -> bool:
        self.stopped_targets.append(target_path)
        for p in self.existing_target_pids.get(target_path, []):
            self.running_pids.discard(p)
        return True


def make_engine(dry_run: bool = False):
    power = FakePowerAdapter()
    proc = FakeProcessAdapter()
    exits: list[str] = []
    logs: list[str] = []
    now = [100.0]
    cfg = WorkerConfig(
        battery_threshold=20,
        require_on_battery=True,
        consecutive_low_battery_checks=2,
        manual_sleep_grace_seconds=5.0,
        dry_run=dry_run,
    )
    engine = SleepWorkerEngine(
        power=power,
        process=proc,
        config=cfg,
        clock=lambda: now[0],
        on_log=logs.append,
        on_self_exit=exits.append,
    )
    return engine, power, proc, exits, logs, now


def test_open_laptop_kills_self_not_task() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    engine.arm(TaskSpec(mode="command", command="python long_job.py"))
    pid = engine.task_pid
    assert pid is not None
    assert engine.state == WorkerState.ARMED
    assert proc.is_running(pid)

    # User closes lid -> enters SLEEPING without SC_MONITORPOWER (prevents Modern Standby freeze)
    engine.on_lid_state_changed(True)
    assert engine.state == WorkerState.SLEEPING
    assert power.display_off_count == 0
    assert exits == []
    assert proc.is_running(pid)

    # User opens laptop -> Sleep Worker kills itself, NOT the task!
    engine.on_lid_state_changed(False)
    assert engine.state == WorkerState.EXITED
    assert exits == ["lid_opened"]
    assert power.lid_restored_count == 1
    assert power.release_awake_count == 1
    assert proc.is_running(pid)
    assert proc.stopped_pids == []


def test_no_shutdown_at_20_percent_when_working_or_not_sleeping() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    # 1. IDLE state with 10% battery -> never shuts down
    power.power_status = PowerStatus(ac_online=False, battery_percent=10, has_battery=True, is_charging=False)
    for _ in range(5):
        engine.tick_poll()
    assert engine.state == WorkerState.IDLE
    assert power.shutdown_calls == []
    assert exits == []

    # 2. ARMED state (lid open, user still working) with 15% battery -> never shuts down
    engine.arm(TaskSpec(mode="command", command="python work.py"))
    pid = engine.task_pid
    assert pid is not None
    power.power_status = PowerStatus(ac_online=False, battery_percent=15, has_battery=True, is_charging=False)
    for _ in range(5):
        engine.tick_poll()
    assert engine.state == WorkerState.ARMED
    assert power.shutdown_calls == []
    assert proc.is_running(pid)
    assert exits == []


def test_low_battery_during_sleep_stops_task_self_and_shuts_down() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    engine.arm(TaskSpec(mode="command", command="python train.py"))
    pid = engine.task_pid
    assert pid is not None

    engine.on_lid_state_changed(True)
    assert engine.state == WorkerState.SLEEPING

    # Drop to 20% on battery -> 2 consecutive checks trigger stop + shutdown
    power.power_status = PowerStatus(ac_online=False, battery_percent=20, has_battery=True, is_charging=False)
    engine.tick_poll()
    assert engine.state == WorkerState.SLEEPING
    assert power.shutdown_calls == []

    engine.tick_poll()
    assert engine.state == WorkerState.EXITED
    assert proc.stopped_pids == [pid]
    assert not proc.is_running(pid)
    assert power.lid_restored_count == 1
    assert power.release_awake_count == 1
    assert len(power.shutdown_calls) == 1
    assert exits == ["low_battery_shutdown"]


def test_plugged_in_at_15_percent_during_sleep_does_not_shutdown() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    engine.arm(TaskSpec(mode="command", command="python download.py"))
    pid = engine.task_pid
    assert pid is not None
    engine.on_lid_state_changed(True)

    power.power_status = PowerStatus(ac_online=True, battery_percent=15, has_battery=True, is_charging=True)
    for _ in range(5):
        engine.tick_poll()

    assert engine.state == WorkerState.SLEEPING
    assert power.shutdown_calls == []
    assert proc.is_running(pid)
    assert exits == []


def test_manual_sleep_ignores_early_display_jitter_then_exits_on_wake() -> None:
    engine, power, proc, exits, _, now = make_engine()
    engine.arm(TaskSpec(mode="command", command="python job.py"))
    pid = engine.task_pid
    assert pid is not None

    engine.enter_sleep_mode(SleepTriggerSource.MANUAL_BUTTON)
    assert engine.state == WorkerState.SLEEPING

    # Within grace period (5s): display event ignored
    now[0] += 2.0
    engine.on_display_state_changed(1)
    assert engine.state == WorkerState.SLEEPING

    # After grace period: display turning back on exits app & preserves task
    now[0] += 5.0
    engine.on_display_state_changed(1)
    assert engine.state == WorkerState.EXITED
    assert exits == ["display_woke_manual_sleep"]
    assert proc.is_running(pid)


def test_dry_run_never_calls_real_shutdown_or_lid_override() -> None:
    engine, power, proc, exits, logs, _ = make_engine(dry_run=True)
    engine.arm(TaskSpec(mode="command", command="python test.py"))
    pid = engine.task_pid
    assert pid is not None
    assert power.lid_overridden_count == 0

    engine.on_lid_state_changed(True)
    assert power.display_off_count == 0
    power.power_status = PowerStatus(ac_online=False, battery_percent=18, has_battery=True, is_charging=False)
    engine.tick_poll()
    engine.tick_poll()

    assert power.shutdown_calls == []
    assert proc.stopped_pids == [pid]
    assert exits == ["low_battery_shutdown"]
    assert any("[DRY RUN]" in line for line in logs)


def test_app_mode_launches_on_lid_close_and_keeps_alive_on_open() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    app_path = r"C:\Apps\MyApp.exe"
    engine.arm(TaskSpec(mode="app", command=app_path, app_name="MyApp"))
    # Armed while lid open: does NOT launch a duplicate yet
    assert proc.launched_commands == []
    assert engine.state == WorkerState.ARMED

    # Close lid -> auto-launches app
    engine.on_lid_state_changed(True)
    assert engine.state == WorkerState.SLEEPING
    assert proc.launched_commands == [app_path]
    pid = engine.task_pid
    assert pid is not None and proc.is_running(pid)

    # Open lid -> Sleep Worker exits itself, keeps app running!
    engine.on_lid_state_changed(False)
    assert engine.state == WorkerState.EXITED
    assert proc.is_running(pid)
    assert exits == ["lid_opened"]


def test_app_mode_attaches_if_already_running_and_stops_on_low_battery() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    app_path = r"C:\Apps\Browser.exe"
    proc.running_pids.add(8888)
    proc.existing_target_pids[app_path] = [8888]

    engine.arm(TaskSpec(mode="app", command=app_path, app_name="Browser"))
    assert engine.task_pid == 8888
    assert proc.launched_commands == []  # did not launch a second copy

    engine.on_lid_state_changed(True)
    power.power_status = PowerStatus(ac_online=False, battery_percent=19, has_battery=True, is_charging=False)
    engine.tick_poll()
    engine.tick_poll()

    assert engine.state == WorkerState.EXITED
    assert 8888 in proc.stopped_pids
    assert app_path in proc.stopped_targets
    assert not proc.is_running(8888)
    assert len(power.shutdown_calls) == 1
    assert exits == ["low_battery_shutdown"]


def test_task_completes_during_sleep_triggers_full_sleep_and_exits() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    engine.arm(TaskSpec(mode="command", command="python short_job.py"))
    pid = engine.task_pid
    assert pid is not None

    engine.on_lid_state_changed(True)
    assert engine.state == WorkerState.SLEEPING

    # Task finishes cleanly on its own while lid is closed
    proc.running_pids.discard(pid)
    engine.tick_poll()

    assert engine.state == WorkerState.EXITED
    assert power.lid_restored_count == 1
    assert power.release_awake_count == 1
    assert power.suspended_count == 1
    assert exits == ["task_finished_sleep"]


def test_task_completes_while_open_does_not_sleep_laptop() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    engine.arm(TaskSpec(mode="command", command="python short_job.py"))
    pid = engine.task_pid
    assert pid is not None
    assert engine.state == WorkerState.ARMED

    proc.running_pids.discard(pid)
    engine.tick_poll()

    assert engine.state == WorkerState.ARMED
    assert power.suspended_count == 0
    assert exits == []


def test_multiprocess_app_stays_alive_until_all_processes_exit() -> None:
    engine, power, proc, exits, _, _ = make_engine()
    app_path = r"C:\Apps\Comet.exe"
    proc.running_pids.update({9001, 9002})
    proc.existing_target_pids[app_path] = [9001, 9002]

    engine.arm(TaskSpec(mode="app", command=app_path, app_name="comet"))
    assert engine.task_pid == 9001

    engine.on_lid_state_changed(True)
    assert engine.state == WorkerState.SLEEPING

    # Subprocess 9001 closes while 9002 is still running -> must NOT sleep yet
    proc.running_pids.discard(9001)
    engine.tick_poll()
    assert engine.state == WorkerState.SLEEPING
    assert engine.task_pid == 9002
    assert engine.task_alive is True
    assert power.suspended_count == 0

    # Now all processes of Comet exit -> puts laptop into full sleep
    proc.running_pids.discard(9002)
    engine.tick_poll()
    assert engine.state == WorkerState.EXITED
    assert power.suspended_count == 1
    assert exits == ["task_finished_sleep"]
