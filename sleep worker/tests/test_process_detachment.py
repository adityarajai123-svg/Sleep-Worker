"""Real Windows process detachment and termination tests."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from sleep_worker.process_manager import is_pid_running, launch_detached_task, stop_task_tree


def test_detached_task_survives_parent_exit(tmp_path: Path) -> None:
    """
    Spawn a helper launcher process that launches a detached sleeper via launch_detached_task
    and immediately exits. Verify the sleeper PID stays alive after the parent exits!
    """
    pid_file = tmp_path / "child_pid.txt"
    repo_root = Path(__file__).resolve().parent.parent

    launcher_code = (
        "import sys, pathlib; "
        f"sys.path.insert(0, {str(repo_root)!r}); "
        "from sleep_worker.process_manager import launch_detached_task; "
        f"pid, _ = launch_detached_task({(sys.executable + ' -c \"import time; time.sleep(15)\"')!r}, "
        f"working_dir={str(tmp_path)!r}, show_console=False, log_dir=pathlib.Path({str(tmp_path)!r})); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(pid), encoding='utf-8')"
    )

    res = subprocess.run([sys.executable, "-c", launcher_code], check=True, timeout=10)
    assert res.returncode == 0

    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        # Give the detached child a moment to run independently after parent exited
        time.sleep(0.5)
        assert is_pid_running(child_pid), f"Detached task PID {child_pid} died when launcher exited!"
    finally:
        stop_task_tree(child_pid)
        time.sleep(0.3)
        assert not is_pid_running(child_pid)
