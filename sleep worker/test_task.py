"""60-second harmless test task for verifying Sleep Worker."""

from __future__ import annotations

import datetime
import time
from pathlib import Path

DURATION_SECONDS = 60


def main() -> int:
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    heartbeat_file = log_dir / "test_task_heartbeat.txt"

    start_ts = datetime.datetime.now().strftime("%H:%M:%S")
    header = f"=== Test Task started at {start_ts} (duration: {DURATION_SECONDS}s) ==="
    print(header, flush=True)
    with heartbeat_file.open("a", encoding="utf-8") as f:
        f.write(header + "\n")

    for sec in range(1, DURATION_SECONDS + 1):
        now_ts = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{now_ts}] Working... {sec}/{DURATION_SECONDS}s"
        print(line, flush=True)
        with heartbeat_file.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        time.sleep(1)

    end_ts = datetime.datetime.now().strftime("%H:%M:%S")
    footer = f"=== Test Task finished cleanly at {end_ts} ==="
    print(footer, flush=True)
    with heartbeat_file.open("a", encoding="utf-8") as f:
        f.write(footer + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
