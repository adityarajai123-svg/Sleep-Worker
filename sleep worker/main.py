"""Entry point for Sleep Worker."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from sleep_worker.app import SleepWorkerApp


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sleep Worker — run desktop apps while laptop lid is closed.")
    parser.add_argument("--cmd", default="", help="Desktop app path or command to remember and run")
    parser.add_argument("--pid", type=int, default=None, help="Existing process PID to monitor")
    parser.add_argument("--threshold", type=int, default=None, help="Battery shutdown threshold %% in sleep mode")
    parser.add_argument("--dry-run", action="store_true", default=None, help="Simulate sleep/shutdown actions safely")
    parser.add_argument("--arm", action="store_true", default=None, help="Auto-arm immediately on startup")
    parser.add_argument("--smoke-exit-ms", type=int, default=None, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    is_frozen = getattr(sys, "frozen", False)
    base_dir = Path(sys.executable).resolve().parent if is_frozen else Path(__file__).resolve().parent
    app = SleepWorkerApp(
        base_dir=base_dir,
        initial_command=args.cmd,
        initial_pid=args.pid,
        initial_threshold=args.threshold,
        initial_dry_run=args.dry_run,
        auto_arm=False if args.smoke_exit_ms else args.arm,
        sync_startup=not bool(args.smoke_exit_ms),
    )
    if args.smoke_exit_ms:
        app.root.after(max(100, int(args.smoke_exit_ms)), app._on_window_close)
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
