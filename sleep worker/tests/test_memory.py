"""Tests for persistent app memory and fast desktop app discovery."""

from __future__ import annotations

import os
import time
from pathlib import Path

from sleep_worker.memory import (
    ALL_APPS_SENTINEL,
    DesktopAppEntry,
    MemoryStore,
    discover_open_desktop_apps,
)


def test_memory_persists_selected_and_recent_apps(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    mem = store.load()
    assert mem.selected_target == ALL_APPS_SENTINEL
    assert mem.auto_arm is True
    assert mem.battery_threshold == 20

    mem = store.remember_app(mem, DesktopAppEntry(name="Blender", target=r"C:\Program Files\Blender\blender.exe"))
    mem.battery_threshold = 25
    mem.mini_mode = True
    store.save(mem)

    reloaded = store.load()
    assert reloaded.selected_name == "Blender"
    assert reloaded.selected_target == r"C:\Program Files\Blender\blender.exe"
    assert reloaded.battery_threshold == 25
    assert reloaded.mini_mode is True
    assert len(reloaded.recent_apps) == 1


def test_discover_open_desktop_apps_is_fast() -> None:
    t0 = time.monotonic()
    apps = discover_open_desktop_apps(exclude_pid=os.getpid())
    elapsed = time.monotonic() - t0
    assert isinstance(apps, list)
    assert elapsed < 2.0
