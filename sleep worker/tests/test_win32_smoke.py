"""Real Windows Win32 API and powercfg parser smoke tests."""

from __future__ import annotations

from sleep_worker.win32_power import (
    LidAndPowerWatcher,
    get_system_power_status,
    parse_active_scheme_guid,
    parse_powercfg_lid_action,
)


def test_get_system_power_status_real_windows() -> None:
    status = get_system_power_status()
    assert isinstance(status.has_battery, bool)
    if status.has_battery:
        assert status.battery_percent is not None
        assert 0 <= status.battery_percent <= 100


def test_parse_powercfg_outputs() -> None:
    sample_scheme = "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)"
    assert parse_active_scheme_guid(sample_scheme) == "381b4222-f694-41f0-9685-ff5bb260df2e"

    sample_qh = """
    Power Setting GUID: 5ca83367-6e45-459f-a27b-476b1d01c936  (Lid close action)
      Current AC Power Setting Index: 0x00000001
      Current DC Power Setting Index: 0x00000002
    """
    assert parse_powercfg_lid_action(sample_qh) == (1, 2)


def test_lid_and_power_watcher_starts_and_stops_cleanly() -> None:
    watcher = LidAndPowerWatcher()
    assert watcher.start(timeout=3.0), f"Watcher failed: {watcher.start_error}"
    watcher.stop()


def test_list_running_processes_fast() -> None:
    import os
    import time
    from sleep_worker.process_manager import list_running_processes

    t0 = time.monotonic()
    procs = list_running_processes(exclude_pid=os.getpid())
    elapsed = time.monotonic() - t0
    assert len(procs) > 0
    assert all(p.pid != os.getpid() for p in procs)
    assert elapsed < 3.0
