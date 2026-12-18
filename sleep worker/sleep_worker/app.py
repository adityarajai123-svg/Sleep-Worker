"""Compact, memory-enabled Tkinter GUI for Sleep Worker."""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from .engine import SleepWorkerEngine
from .memory import (
    ALL_APPS_LABEL,
    ALL_APPS_SENTINEL,
    AppMemory,
    DesktopAppEntry,
    MemoryStore,
    discover_installed_desktop_apps,
    discover_open_desktop_apps,
    resolve_shortcut_target,
)
from .models import SleepTriggerSource, TaskSpec, WorkerConfig, WorkerState
from .process_manager import (
    find_pids_by_target,
    is_pid_running,
    launch_desktop_target,
    stop_app_by_name,
    stop_task_tree,
)
from .startup import sync_windows_startup
from .win32_power import LidAndPowerWatcher, PowerPolicyController, get_system_power_status


class LivePowerAdapter:
    """Bridges SleepWorkerEngine to real Windows power APIs."""

    def __init__(self, controller: PowerPolicyController) -> None:
        self.controller = controller

    def get_power_status(self):
        return get_system_power_status()

    def acquire_keep_awake(self) -> None:
        self.controller.acquire_keep_awake()

    def release_keep_awake(self) -> None:
        self.controller.release_keep_awake()

    def override_lid_action_do_nothing(self) -> None:
        self.controller.override_lid_action_do_nothing()

    def restore_lid_action(self) -> bool:
        return self.controller.restore_lid_action()

    def turn_off_display(self) -> None:
        self.controller.turn_off_display()

    def lock_workstation(self) -> None:
        self.controller.lock_workstation()

    def suspend_system_now(self) -> None:
        self.controller.suspend_system_now()

    def trigger_shutdown(self, delay_seconds: int, reason: str) -> None:
        self.controller.trigger_shutdown(delay_seconds, reason)


class LiveProcessAdapter:
    """Bridges SleepWorkerEngine to Windows detached process helpers."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir

    def launch_task(self, command: str, working_dir: str, show_console: bool) -> tuple[int, Optional[str]]:
        pid, log_path = launch_desktop_target(
            target_or_cmd=command,
            working_dir=working_dir,
            show_console=show_console,
            log_dir=self.log_dir,
        )
        return pid, str(log_path) if log_path else None

    def is_running(self, pid: int) -> bool:
        return is_pid_running(pid)

    def stop_task(self, pid: int) -> bool:
        return stop_task_tree(pid)

    def find_pids_by_target(self, target_path: str) -> list[int]:
        return find_pids_by_target(target_path, exclude_pid=os.getpid())

    def stop_by_target(self, target_path: str) -> bool:
        return stop_app_by_name(target_path)


class SleepWorkerApp:
    """Compact, sleek Sleep Worker window with persistent app memory."""

    BG = "#0b1120"
    CARD = "#131d33"
    CARD_INNER = "#192540"
    INPUT_BG = "#090e1b"
    BORDER = "#263554"
    BTN_SEC = "#1f2d47"
    BTN_SEC_HOVER = "#2c3f63"
    TEXT = "#f8fafc"
    MUTED = "#94a3b8"
    ACCENT = "#38bdf8"
    GREEN = "#22c55e"
    GREEN_BG = "#0f291e"
    PURPLE = "#a855f7"
    PURPLE_BG = "#231538"
    RED = "#ef4444"
    RED_BG = "#2f1519"
    AMBER = "#f59e0b"

    NORMAL_W = 472
    MINI_W = 310

    def __init__(
        self,
        base_dir: Path,
        initial_command: str = "",
        initial_pid: Optional[int] = None,
        initial_threshold: Optional[int] = None,
        initial_dry_run: Optional[bool] = None,
        auto_arm: Optional[bool] = None,
        sync_startup: bool = True,
    ) -> None:
        self.base_dir = base_dir
        meipass = getattr(sys, "_MEIPASS", None)
        bundled_assets = Path(meipass) / "assets" if meipass else None
        self.assets_dir = (
            bundled_assets if (bundled_assets is not None and bundled_assets.exists()) else (self.base_dir / "assets")
        )
        self.data_dir = base_dir / "data"
        self.log_dir = base_dir / "logs"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

        self._setup_file_logger()
        self.memory_store = MemoryStore(self.data_dir)
        self.memory: AppMemory = self.memory_store.load()
        self._sync_startup = sync_startup
        self._runtime_dry_run = initial_dry_run

        if initial_command.strip():
            name, target = resolve_shortcut_target(initial_command)
            self.memory = self.memory_store.remember_app(
                self.memory,
                DesktopAppEntry(name=name, target=target, source="saved"),
            )

        self._explicit_pid = initial_pid
        self._should_auto_arm = self.memory.auto_arm if auto_arm is None else bool(auto_arm)
        effective_threshold = (
            min(95, max(5, int(initial_threshold)))
            if initial_threshold is not None
            else self.memory.battery_threshold
        )
        effective_dry_run = bool(initial_dry_run) if initial_dry_run is not None else self.memory.dry_run

        self._enable_dpi_awareness()
        self.root = tk.Tk()
        self.root.title("Sleep Worker")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)
        self._ui_images: list = []
        self._load_icons_and_assets()
        self._apply_dark_titlebar()

        self._ui_queue: queue.Queue = queue.Queue()
        self._closing = False
        self._settings_open = False
        self._mini_mode = bool(self.memory.mini_mode)
        self._sleep_overlay: Optional[tk.Toplevel] = None
        self._label_to_entry: dict[str, DesktopAppEntry] = {}

        self.power_controller = PowerPolicyController(self.data_dir / "lid_action_backup.json")
        self.power_adapter = LivePowerAdapter(self.power_controller)
        self.process_adapter = LiveProcessAdapter(self.log_dir)

        config = WorkerConfig(
            battery_threshold=effective_threshold,
            require_on_battery=self.memory.require_on_battery,
            lock_on_sleep=self.memory.lock_on_sleep,
            sleep_windows_when_task_finishes=self.memory.sleep_when_task_finishes,
            dry_run=effective_dry_run,
        )
        self.engine = SleepWorkerEngine(
            power=self.power_adapter,
            process=self.process_adapter,
            config=config,
            on_log=self._enqueue_log,
            on_state_change=self._enqueue_state,
            on_self_exit=self._enqueue_self_exit,
        )

        self.watcher = LidAndPowerWatcher(
            on_lid_change=self.engine.on_lid_state_changed,
            on_display_change=self.engine.on_display_state_changed,
            on_system_resume=self.engine.on_system_resume,
            on_session_unlock=self.engine.on_session_unlock,
        )

        self._build_variables()
        self._build_ui()

        if self.power_controller.has_pending_backup():
            if self.power_controller.restore_lid_action():
                self._enqueue_log("Restored previous lid-close power setting.")

        watcher_ok = self.watcher.start()
        if not watcher_ok:
            self._enqueue_log(f"Lid listener warning: {self.watcher.start_error}")

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._populate_app_choices(include_installed_cache=True)
        self._start_background_app_scan()
        self._apply_window_mode()

        if self._sync_startup:
            sync_windows_startup(self.memory.auto_start_windows, self.base_dir)

        self._poll_loop()
        self._drain_ui_queue()

        if self._should_auto_arm:
            self.root.after(150, self._arm_current_selection)

    def _enable_dpi_awareness(self) -> None:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    def _apply_dark_titlebar(self) -> None:
        try:
            self.root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            if not hwnd:
                hwnd = self.root.winfo_id()
            dark = ctypes.c_int(1)
            for attr in (20, 19):
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)
                )
        except Exception:
            pass

    def _load_ui_asset(self, filename: str, size: tuple[int, int]):
        """Load and smoothly resize an image asset from `assets/` for crisp Tk rendering."""
        asset_path = self.assets_dir / filename
        if not asset_path.exists():
            return None
        try:
            from PIL import Image, ImageTk  # type: ignore

            im = Image.open(asset_path).convert("RGBA").resize(size, Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(im, master=self.root)
            self._ui_images.append(photo)
            return photo
        except Exception:
            return None

    def _load_icons_and_assets(self) -> None:
        ico_path = self.assets_dir / "app_logo.ico"
        if ico_path.exists():
            try:
                self.root.iconbitmap(default=str(ico_path))
            except Exception:
                pass

        self._img_logo_sm = self._load_ui_asset("app_logo.png", (18, 18))
        self._img_logo_md = self._load_ui_asset("app_logo.png", (26, 26))
        self._img_logo_ico = self._load_ui_asset("app_logo.png", (32, 32))
        self._img_sleeping_card = self._load_ui_asset("state_sleeping.png", (44, 44))
        self._img_sleeping_lg = self._load_ui_asset("state_sleeping.png", (96, 96))
        self._img_battery = self._load_ui_asset("battery_guard.png", (16, 16))

        app_icon = self._img_logo_ico or self._create_app_icon()
        self._app_icon = app_icon
        if app_icon is not None:
            try:
                self.root.iconphoto(True, app_icon)
            except Exception:
                pass

    def _create_app_icon(self) -> Optional[tk.PhotoImage]:
        """Draw a tiny clean crescent-moon & accent dot icon in memory as fallback."""
        try:
            size = 24
            img = tk.PhotoImage(width=size, height=size)
            cx, cy = 11.5, 12.0
            for y in range(size):
                row_colors = []
                for x in range(size):
                    d_bg = (x - 11.5) ** 2 + (y - 11.5) ** 2
                    d_outer = (x - cx) ** 2 + (y - cy) ** 2
                    d_cut = (x - (cx + 3.8)) ** 2 + (y - (cy - 2.6)) ** 2
                    d_dot = (x - 16.5) ** 2 + (y - 7.5) ** 2
                    if d_dot <= 2.3 ** 2:
                        row_colors.append("#22c55e")
                    elif d_outer <= 6.8 ** 2 and d_cut >= 5.5 ** 2:
                        row_colors.append("#38bdf8")
                    elif d_bg <= 11.2 ** 2:
                        row_colors.append("#131d33")
                    else:
                        row_colors.append("")
                for x, col in enumerate(row_colors):
                    if col:
                        img.put(col, (x, y))
            return img
        except Exception:
            return None

    def _setup_file_logger(self) -> None:
        self._logger = logging.getLogger("sleep_worker")
        self._logger.setLevel(logging.INFO)
        if not self._logger.handlers:
            fh = logging.FileHandler(self.log_dir / "sleep_worker.log", encoding="utf-8")
            fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            self._logger.addHandler(fh)

    def _build_variables(self) -> None:
        self.var_app_choice = tk.StringVar(value=self.memory.selected_name or ALL_APPS_LABEL)
        self.var_threshold = tk.IntVar(value=self.engine.config.battery_threshold)
        self.var_require_battery = tk.BooleanVar(value=self.memory.require_on_battery)
        self.var_auto_arm = tk.BooleanVar(value=self.memory.auto_arm)
        self.var_auto_start_windows = tk.BooleanVar(value=self.memory.auto_start_windows)
        self.var_lock_on_sleep = tk.BooleanVar(value=self.memory.lock_on_sleep)
        self.var_sleep_on_finish = tk.BooleanVar(value=self.memory.sleep_when_task_finishes)
        self.var_dry_run = tk.BooleanVar(value=self.engine.config.dry_run)

    def _build_ui(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            "SW.TCombobox",
            fieldbackground=self.INPUT_BG,
            background=self.BTN_SEC,
            foreground=self.TEXT,
            arrowcolor=self.ACCENT,
            bordercolor=self.BORDER,
            lightcolor=self.BORDER,
            darkcolor=self.BORDER,
            borderwidth=1,
            padding=4,
        )
        style.map(
            "SW.TCombobox",
            fieldbackground=[("readonly", self.INPUT_BG), ("focus", self.INPUT_BG)],
            foreground=[("readonly", self.TEXT), ("focus", self.TEXT)],
            background=[("active", self.BTN_SEC_HOVER)],
        )
        self.root.option_add("*TCombobox*Listbox.background", self.INPUT_BG)
        self.root.option_add("*TCombobox*Listbox.foreground", self.TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", "#0284c7")
        self.root.option_add("*TCombobox*Listbox.selectForeground", self.TEXT)
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 9))

        # --- MINI MODE VIEW ---
        self.frm_mini = tk.Frame(self.root, bg=self.BG, padx=8, pady=7)
        mini_card = tk.Frame(
            self.frm_mini,
            bg=self.CARD,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        mini_card.pack(fill="both", expand=True)

        if self._img_logo_sm is not None:
            logo_mini = tk.Label(mini_card, image=self._img_logo_sm, bg=self.CARD, bd=0, cursor="fleur")
            logo_mini.pack(side="left", padx=(0, 6))
            self._make_draggable(logo_mini)
        self.lbl_mini_dot = tk.Label(mini_card, text="●", font=("Segoe UI", 10), fg=self.MUTED, bg=self.CARD, cursor="fleur")
        self.lbl_mini_dot.pack(side="left")
        self._make_draggable(self.lbl_mini_dot)
        self.lbl_mini_state = tk.Label(
            mini_card,
            text="Ready",
            font=("Segoe UI", 9, "bold"),
            fg=self.TEXT,
            bg=self.CARD,
            cursor="fleur",
        )
        self.lbl_mini_state.pack(side="left", padx=(5, 8))
        self._make_draggable(self.lbl_mini_state)
        self.lbl_mini_power = tk.Label(
            mini_card,
            text="--%",
            font=("Segoe UI", 8, "bold"),
            fg=self.ACCENT,
            bg=self.INPUT_BG,
            padx=6,
            pady=2,
        )
        self.lbl_mini_power.pack(side="left", padx=(0, 6))
        self._btn(
            mini_card,
            "Open",
            self._toggle_mini_mode,
            bg=self.BTN_SEC,
            hover_bg=self.BTN_SEC_HOVER,
            font=("Segoe UI", 8, "bold"),
            padx=9,
            pady=2,
        ).pack(side="right")
        self.btn_mini_toggle = self._btn(
            mini_card,
            "Pause",
            self._on_toggle_arm_clicked,
            bg=self.CARD_INNER,
            hover_bg=self.BTN_SEC_HOVER,
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
        )
        self.btn_mini_toggle.pack(side="right", padx=(0, 4))

        # --- NORMAL COMPACT VIEW ---
        self.frm_main = tk.Frame(self.root, bg=self.BG, padx=16, pady=14)

        # Header
        header = tk.Frame(self.frm_main, bg=self.BG)
        header.pack(fill="x", pady=(0, 12))

        if self._img_logo_md is not None:
            tk.Label(header, image=self._img_logo_md, bg=self.BG, bd=0).pack(side="left", padx=(0, 8))

        self.frm_status_pill = tk.Frame(
            header,
            bg=self.CARD,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            padx=9,
            pady=3,
        )
        self.frm_status_pill.pack(side="left")
        self.lbl_dot = tk.Label(self.frm_status_pill, text="●", font=("Segoe UI", 10), fg=self.MUTED, bg=self.CARD)
        self.lbl_dot.pack(side="left")
        self.lbl_state = tk.Label(
            self.frm_status_pill,
            text="Paused",
            font=("Segoe UI", 9, "bold"),
            fg=self.TEXT,
            bg=self.CARD,
        )
        self.lbl_state.pack(side="left", padx=(5, 0))

        self.btn_settings = self._btn(
            header, "⚙", self._toggle_settings, bg=self.CARD, hover_bg=self.BTN_SEC, padx=8, pady=3
        )
        self.btn_settings.pack(side="right")
        self.btn_mini = self._btn(
            header, "Mini", self._toggle_mini_mode, bg=self.CARD, hover_bg=self.BTN_SEC, font=("Segoe UI", 8, "bold"), padx=9, pady=3
        )
        self.btn_mini.pack(side="right", padx=(0, 5))

        frm_power_pill = tk.Frame(
            header,
            bg=self.CARD,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            padx=7,
            pady=2,
        )
        frm_power_pill.pack(side="right", padx=(0, 6))
        if self._img_battery is not None:
            tk.Label(frm_power_pill, image=self._img_battery, bg=self.CARD, bd=0).pack(side="left", padx=(0, 4))
        self.lbl_power = tk.Label(
            frm_power_pill,
            text="--%",
            font=("Segoe UI", 9, "bold"),
            fg=self.ACCENT,
            bg=self.CARD,
        )
        self.lbl_power.pack(side="left")

        # App Picker Card
        card = tk.Frame(
            self.frm_main,
            bg=self.CARD,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        card.pack(fill="x")

        card_cols = tk.Frame(card, bg=self.CARD)
        card_cols.pack(fill="x")

        if self._img_sleeping_card is not None:
            art_wrap = tk.Frame(card_cols, bg=self.CARD)
            art_wrap.pack(side="left", anchor="n", padx=(0, 12), pady=(2, 0))
            tk.Label(art_wrap, image=self._img_sleeping_card, bg=self.CARD, bd=0).pack()

        card_right = tk.Frame(card_cols, bg=self.CARD)
        card_right.pack(side="left", fill="x", expand=True)

        top_lbl_row = tk.Frame(card_right, bg=self.CARD)
        top_lbl_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            top_lbl_row,
            text="Desktop App",
            font=("Segoe UI", 9, "bold"),
            fg=self.TEXT,
            bg=self.CARD,
        ).pack(side="left")
        self.lbl_memory_tag = tk.Label(
            top_lbl_row,
            text="Remembered",
            font=("Segoe UI", 8, "bold"),
            fg=self.ACCENT,
            bg=self.CARD_INNER,
            padx=7,
            pady=1,
        )
        self.lbl_memory_tag.pack(side="right")

        picker_row = tk.Frame(card_right, bg=self.CARD)
        picker_row.pack(fill="x")

        self.cmb_apps = ttk.Combobox(
            picker_row,
            textvariable=self.var_app_choice,
            style="SW.TCombobox",
            font=("Segoe UI", 9),
        )
        self.cmb_apps.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.cmb_apps.bind("<<ComboboxSelected>>", lambda _e: self._on_app_selected())
        self.cmb_apps.bind("<Return>", lambda _e: self._on_app_selected())

        self._btn(
            picker_row,
            "Browse",
            self._browse_app,
            bg=self.BTN_SEC,
            hover_bg=self.BTN_SEC_HOVER,
            font=("Segoe UI", 9, "bold"),
            padx=11,
            pady=5,
        ).pack(side="left")

        self.lbl_app_hint = tk.Label(
            card_right,
            text="Close your lid anytime — app keeps working, exits on open",
            font=("Segoe UI", 8),
            fg=self.MUTED,
            bg=self.CARD,
            anchor="w",
        )
        self.lbl_app_hint.pack(fill="x", pady=(8, 0))

        # Action Row
        actions = tk.Frame(self.frm_main, bg=self.BG)
        actions.pack(fill="x", pady=(12, 8))

        self.btn_toggle_arm = self._btn(
            actions,
            "Start & Arm",
            self._on_toggle_arm_clicked,
            bg="#0284c7",
            hover_bg="#0ea5e9",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=7,
        )
        self.btn_toggle_arm.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.btn_sleep_now = self._btn(
            actions,
            "Sleep Now",
            self._on_sleep_now_clicked,
            bg="#7c3aed",
            hover_bg="#8b5cf6",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=7,
        )
        self.btn_sleep_now.pack(side="left")

        # 1-line Footer
        self.lbl_footer = tk.Label(
            self.frm_main,
            text="Battery <=20% shutdown is active ONLY while sleeping.",
            font=("Segoe UI", 8),
            fg=self.MUTED,
            bg=self.BG,
            anchor="w",
        )
        self.lbl_footer.pack(fill="x", pady=(1, 0))

        # Collapsible Settings Drawer
        self.frm_settings = tk.Frame(
            self.frm_main,
            bg=self.CARD,
            highlightbackground=self.BORDER,
            highlightthickness=1,
            padx=14,
            pady=11,
        )

        row1 = tk.Frame(self.frm_settings, bg=self.CARD)
        row1.pack(fill="x", pady=(0, 8))
        tk.Label(row1, text="Sleep battery limit", bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 8, "bold")).pack(side="left")

        stepper = tk.Frame(
            row1,
            bg=self.INPUT_BG,
            highlightbackground=self.BORDER,
            highlightthickness=1,
        )
        stepper.pack(side="left", padx=8)
        self._btn(
            stepper,
            "−",
            lambda: self._adjust_threshold(-5),
            bg=self.INPUT_BG,
            hover_bg=self.BTN_SEC,
            font=("Segoe UI", 9, "bold"),
            padx=7,
            pady=1,
        ).pack(side="left")
        self.lbl_threshold_val = tk.Label(
            stepper,
            text=f"{self.var_threshold.get()}%",
            bg=self.INPUT_BG,
            fg=self.ACCENT,
            font=("Segoe UI", 8, "bold"),
            width=4,
        )
        self.lbl_threshold_val.pack(side="left")
        self._btn(
            stepper,
            "+",
            lambda: self._adjust_threshold(5),
            bg=self.INPUT_BG,
            hover_bg=self.BTN_SEC,
            font=("Segoe UI", 9, "bold"),
            padx=7,
            pady=1,
        ).pack(side="left")

        self._btn(
            row1,
            "Open Log",
            self._open_log_file,
            bg=self.BTN_SEC,
            hover_bg=self.BTN_SEC_HOVER,
            padx=9,
            pady=2,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="right")

        self._toggle_switches: list[tuple[tk.BooleanVar, tk.Canvas]] = []
        for text, var in (
            ("Open automatically when Windows starts", self.var_auto_start_windows),
            ("Auto-arm with remembered app when opened", self.var_auto_arm),
            ("Full sleep when task finishes (while sleeping)", self.var_sleep_on_finish),
            ("Only shut down when unplugged (on battery)", self.var_require_battery),
            ("Lock Windows screen when lid closes", self.var_lock_on_sleep),
            ("Test Mode (simulate safely without real shutdown)", self.var_dry_run),
        ):
            self._add_toggle_row(self.frm_settings, text, var)

        self.frm_sim = tk.Frame(self.frm_settings, bg=self.CARD)
        self._btn(
            self.frm_sim,
            "Sim Lid Close",
            lambda: self.engine.on_lid_state_changed(True),
            bg="#1d4ed8",
            hover_bg="#2563eb",
            padx=9,
            pady=3,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left", padx=(0, 6))
        self._btn(
            self.frm_sim,
            "Sim Lid Open (Exit Self)",
            lambda: self.engine.on_lid_state_changed(False),
            bg="#15803d",
            hover_bg="#16a34a",
            padx=9,
            pady=3,
            font=("Segoe UI", 8, "bold"),
        ).pack(side="left")

        if self.var_dry_run.get():
            self.frm_sim.pack(fill="x", pady=(8, 0))

    def _make_draggable(self, widget: tk.Widget) -> None:
        def start_drag(event) -> None:
            self._drag_offset_x = event.x_root - self.root.winfo_x()
            self._drag_offset_y = event.y_root - self.root.winfo_y()

        def on_drag(event) -> None:
            x = event.x_root - getattr(self, "_drag_offset_x", 0)
            y = event.y_root - getattr(self, "_drag_offset_y", 0)
            self.root.geometry(f"+{x}+{y}")

        widget.bind("<ButtonPress-1>", start_drag)
        widget.bind("<B1-Motion>", on_drag)

    def _adjust_threshold(self, delta: int) -> None:
        val = min(95, max(5, int(self.var_threshold.get()) + delta))
        self.var_threshold.set(val)
        self.lbl_threshold_val.configure(text=f"{val}%")
        self._save_preferences()

    def _add_toggle_row(self, parent: tk.Widget, text: str, var: tk.BooleanVar) -> None:
        row = tk.Frame(parent, bg=self.CARD, cursor="hand2")
        row.pack(fill="x", pady=2)

        lbl = tk.Label(row, text=text, bg=self.CARD, fg=self.TEXT, font=("Segoe UI", 8), cursor="hand2")
        lbl.pack(side="left")

        sw = tk.Canvas(row, width=34, height=18, bg=self.CARD, highlightthickness=0, bd=0, cursor="hand2")
        sw.pack(side="right")

        def draw_switch() -> None:
            sw.delete("all")
            on = bool(var.get())
            track_col = "#0284c7" if on else "#334155"
            knob_x = 18 if on else 2
            sw.create_oval(1, 1, 17, 17, fill=track_col, outline=track_col)
            sw.create_oval(17, 1, 33, 17, fill=track_col, outline=track_col)
            sw.create_rectangle(9, 1, 25, 17, fill=track_col, outline=track_col)
            sw.create_oval(knob_x, 3, knob_x + 12, 15, fill="#f8fafc", outline="#f8fafc")

        def toggle(_e=None) -> None:
            var.set(not var.get())
            draw_switch()
            self._save_preferences()

        draw_switch()
        row.bind("<Button-1>", toggle)
        lbl.bind("<Button-1>", toggle)
        sw.bind("<Button-1>", toggle)
        self._toggle_switches.append((var, sw))

    def _btn(
        self,
        parent: tk.Widget,
        text: str,
        command,
        bg: str,
        hover_bg: Optional[str] = None,
        font=("Segoe UI", 9),
        padx: int = 10,
        pady: int = 4,
    ) -> tk.Button:
        hbg = hover_bg or self.BTN_SEC_HOVER
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=self.TEXT,
            activebackground=hbg,
            activeforeground=self.TEXT,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=font,
            padx=padx,
            pady=pady,
        )
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hbg  # type: ignore[attr-defined]
        btn.bind("<Enter>", lambda _e, b=btn: b.configure(bg=b._hover_bg))
        btn.bind("<Leave>", lambda _e, b=btn: b.configure(bg=b._base_bg))
        return btn

    def _set_btn_colors(self, btn: tk.Button, bg: str, hover_bg: str) -> None:
        btn._base_bg = bg  # type: ignore[attr-defined]
        btn._hover_bg = hover_bg  # type: ignore[attr-defined]
        btn.configure(bg=bg, activebackground=hover_bg)

    def _apply_window_mode(self) -> None:
        if self._mini_mode:
            self.frm_main.pack_forget()
            self.frm_mini.pack(fill="both", expand=True)
            self.root.update_idletasks()
            w = max(self.MINI_W, self.frm_mini.winfo_reqwidth())
            h = self.frm_mini.winfo_reqheight()
            self.root.geometry(f"{w}x{h}")
            self.root.attributes("-topmost", True)
        else:
            self.frm_mini.pack_forget()
            self.frm_main.pack(fill="both", expand=True)
            self.root.update_idletasks()
            w = max(self.NORMAL_W, self.frm_main.winfo_reqwidth())
            h = self.frm_main.winfo_reqheight()
            self.root.geometry(f"{w}x{h}")
            self.root.attributes("-topmost", False)

    def _toggle_mini_mode(self) -> None:
        self._mini_mode = not self._mini_mode
        self.memory.mini_mode = self._mini_mode
        self.memory_store.save(self.memory)
        self._apply_window_mode()

    def _toggle_settings(self) -> None:
        self._settings_open = not self._settings_open
        if self._settings_open:
            self.frm_settings.pack(fill="x", pady=(8, 0))
        else:
            self.frm_settings.pack_forget()
        self._apply_window_mode()

    def _populate_app_choices(self, include_installed_cache: bool = False) -> None:
        entries: list[DesktopAppEntry] = [
            DesktopAppEntry(name=ALL_APPS_LABEL, target=ALL_APPS_SENTINEL, source="all")
        ]
        seen_targets: set[str] = {ALL_APPS_SENTINEL}

        def add_unique(item: DesktopAppEntry) -> None:
            key = item.target.lower()
            if key not in seen_targets:
                seen_targets.add(key)
                entries.append(item)

        if self.memory.selected_target and self.memory.selected_target != ALL_APPS_SENTINEL:
            add_unique(DesktopAppEntry(name=self.memory.selected_name, target=self.memory.selected_target, source="saved"))

        for open_app in discover_open_desktop_apps(exclude_pid=os.getpid()):
            add_unique(open_app)

        for rec in self.memory.recent_apps:
            if rec.get("name") and rec.get("target"):
                add_unique(DesktopAppEntry(name=rec["name"], target=rec["target"], source="saved"))

        if include_installed_cache:
            for inst in self.memory_store.load_cached_installed_apps():
                add_unique(inst)

        self._rebuild_dropdown(entries)

    def _rebuild_dropdown(self, entries: list[DesktopAppEntry]) -> None:
        self._label_to_entry.clear()
        labels: list[str] = []
        used_labels: set[str] = set()

        for entry in entries:
            if entry.source == "open":
                label = f"{entry.name} (Open)"
            else:
                label = entry.name
            if label in used_labels:
                label = f"{entry.name} ({Path(entry.target).name})"
            used_labels.add(label)
            self._label_to_entry[label] = entry
            labels.append(label)

        self.cmb_apps["values"] = labels

        for lbl, entry in self._label_to_entry.items():
            if entry.target.lower() == self.memory.selected_target.lower():
                self.var_app_choice.set(lbl)
                break

    def _start_background_app_scan(self) -> None:
        def worker() -> None:
            installed = discover_installed_desktop_apps()
            if installed:
                self.memory_store.save_cached_installed_apps(installed)
                self._ui_queue.put(("installed_apps", installed))

        threading.Thread(target=worker, name="AppShortcutScanner", daemon=True).start()

    def _resolve_current_entry(self) -> DesktopAppEntry:
        text = self.var_app_choice.get().strip()
        if text in self._label_to_entry:
            return self._label_to_entry[text]
        if not text:
            return DesktopAppEntry(name=ALL_APPS_LABEL, target=ALL_APPS_SENTINEL, source="all")
        name, target = resolve_shortcut_target(text)
        return DesktopAppEntry(name=name, target=target, source="saved")

    def _browse_app(self) -> None:
        path = filedialog.askopenfilename(
            title="Select Desktop App or Script",
            filetypes=[
                ("Desktop Apps & Scripts", "*.exe;*.lnk;*.bat;*.cmd;*.ps1;*.py"),
                ("All Files", "*.*"),
            ],
        )
        if not path:
            return
        name, target = resolve_shortcut_target(path)
        entry = DesktopAppEntry(name=name, target=target, source="saved")
        self.memory = self.memory_store.remember_app(self.memory, entry)
        self._populate_app_choices(include_installed_cache=True)
        self._on_app_selected(explicit_entry=entry)

    def _on_app_selected(self, explicit_entry: Optional[DesktopAppEntry] = None) -> None:
        entry = explicit_entry or self._resolve_current_entry()
        self.memory = self.memory_store.remember_app(self.memory, entry)
        self.lbl_memory_tag.configure(text="Saved ✓")
        self._update_app_hint()
        if self.engine.state == WorkerState.ARMED:
            self._arm_current_selection()

    def _save_preferences(self) -> None:
        try:
            threshold = int(self.var_threshold.get())
        except Exception:
            threshold = 20
        threshold = min(95, max(5, threshold))
        self.var_threshold.set(threshold)

        self.memory.battery_threshold = threshold
        self.memory.require_on_battery = bool(self.var_require_battery.get())
        self.memory.auto_arm = bool(self.var_auto_arm.get())
        self.memory.auto_start_windows = bool(self.var_auto_start_windows.get())
        self.memory.lock_on_sleep = bool(self.var_lock_on_sleep.get())
        self.memory.sleep_when_task_finishes = bool(self.var_sleep_on_finish.get())
        if self._runtime_dry_run is None:
            self.memory.dry_run = bool(self.var_dry_run.get())
        self.memory_store.save(self.memory)

        if self._sync_startup:
            sync_windows_startup(self.memory.auto_start_windows, self.base_dir)

        self.engine.config.battery_threshold = threshold
        self.engine.config.require_on_battery = self.memory.require_on_battery
        self.engine.config.lock_on_sleep = self.memory.lock_on_sleep
        self.engine.config.sleep_windows_when_task_finishes = self.memory.sleep_when_task_finishes
        self.engine.config.dry_run = bool(self.var_dry_run.get())

        if self.engine.config.dry_run:
            self.frm_sim.pack(fill="x", pady=(8, 0))
        else:
            self.frm_sim.pack_forget()
        if self._settings_open:
            self._apply_window_mode()

    def _build_task_spec(self) -> TaskSpec:
        if self._explicit_pid:
            return TaskSpec(mode="pid", pid=self._explicit_pid)
        entry = self._resolve_current_entry()
        if entry.target == ALL_APPS_SENTINEL:
            return TaskSpec(mode="app", command=ALL_APPS_SENTINEL, app_name=ALL_APPS_LABEL)
        return TaskSpec(
            mode="app",
            command=entry.target,
            app_name=entry.name,
            working_dir=str(Path(entry.target).parent) if os.path.exists(entry.target) else "",
        )

    def _arm_current_selection(self) -> None:
        self._save_preferences()
        try:
            self.engine.arm(self._build_task_spec())
        except Exception as exc:
            messagebox.showerror("Sleep Worker", str(exc))

    def _on_toggle_arm_clicked(self) -> None:
        if self.engine.state in (WorkerState.ARMED, WorkerState.SLEEPING):
            self.engine.disarm()
        else:
            self._arm_current_selection()

    def _on_sleep_now_clicked(self) -> None:
        self._save_preferences()
        try:
            if self.engine.state == WorkerState.IDLE:
                self.engine.arm(self._build_task_spec())
            self.engine.enter_sleep_mode(SleepTriggerSource.MANUAL_BUTTON)
        except Exception as exc:
            messagebox.showerror("Sleep Worker", str(exc))

    def _open_log_file(self) -> None:
        log_path = self.log_dir / "sleep_worker.log"
        if log_path.exists():
            subprocess.Popen(["notepad.exe", str(log_path)])

    def _update_app_hint(self) -> None:
        target = self.memory.selected_target
        if not target or target == ALL_APPS_SENTINEL:
            self.lbl_app_hint.configure(
                text="Keeps laptop working on lid close • Exits self on open",
                fg=self.MUTED,
            )
            return

        if self.engine.task_pid and self.engine.task_alive:
            self.lbl_app_hint.configure(
                text=f"Running (PID {self.engine.task_pid}) — stays open when you open lid",
                fg=self.GREEN,
            )
            return

        pids = find_pids_by_target(target, exclude_pid=os.getpid())
        if pids:
            self.lbl_app_hint.configure(
                text=f"Running now (PID {pids[0]}) — ready when lid closes",
                fg=self.GREEN,
            )
        else:
            self.lbl_app_hint.configure(
                text="Remembered — auto-starts when you close the lid",
                fg=self.MUTED,
            )

    def _poll_loop(self) -> None:
        if self._closing:
            return
        power = self.engine.tick_poll()
        self._update_power_labels(power)
        self._update_app_hint()
        self.root.after(2000, self._poll_loop)

    def _update_power_labels(self, power) -> None:
        if not power.has_battery or power.battery_percent is None:
            text = "AC"
            fg = self.ACCENT
        else:
            icon = "⚡" if power.ac_online else "🔋"
            text = f"{power.battery_percent}% {icon}"
            if power.ac_online:
                fg = self.GREEN if power.battery_percent > 20 else self.ACCENT
            elif power.battery_percent <= self.engine.config.battery_threshold:
                fg = self.RED
            elif power.battery_percent <= self.engine.config.battery_threshold + 10:
                fg = self.AMBER
            else:
                fg = self.ACCENT
        self.lbl_power.configure(text=text, fg=fg)
        self.lbl_mini_power.configure(text=text, fg=fg)

    def _enqueue_log(self, msg: str) -> None:
        self._logger.info(msg)
        self._ui_queue.put(("log", msg))

    def _enqueue_state(self, state: WorkerState) -> None:
        self._ui_queue.put(("state", state))

    def _enqueue_self_exit(self, reason: str) -> None:
        self._ui_queue.put(("exit", reason))

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        while True:
            try:
                kind, payload = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "log":
                short = payload if len(payload) <= 64 else payload[:61] + "..."
                self.lbl_footer.configure(text=short)
            elif kind == "state":
                self._apply_state_ui(payload)
            elif kind == "installed_apps":
                self._merge_installed_apps(payload)
            elif kind == "exit":
                self._perform_self_exit(payload)
                return

        self.root.after(120, self._drain_ui_queue)

    def _merge_installed_apps(self, installed: list[DesktopAppEntry]) -> None:
        existing_entries = list(self._label_to_entry.values())
        seen = {e.target.lower() for e in existing_entries}
        merged = list(existing_entries)
        for item in installed:
            if item.target.lower() not in seen:
                seen.add(item.target.lower())
                merged.append(item)
        self._rebuild_dropdown(merged)

    def _show_sleep_overlay(self) -> None:
        if self._sleep_overlay is not None or self.engine.config.dry_run:
            return
        ov = tk.Toplevel(self.root)
        ov.configure(bg="#000000")
        ov.attributes("-fullscreen", True)
        ov.attributes("-topmost", True)
        ov.overrideredirect(True)
        ov_box = tk.Frame(ov, bg="#000000")
        ov_box.place(relx=0.5, rely=0.5, anchor="center")
        if self._img_sleeping_lg is not None:
            art_lbl = tk.Label(ov_box, image=self._img_sleeping_lg, bg="#000000", bd=0)
            art_lbl.pack(pady=(0, 14))
        else:
            art_lbl = None
        app_name = self.memory.selected_name or "Your Task"
        lbl_title = tk.Label(
            ov_box,
            text=f"Sleep Worker Active  •  {app_name}",
            font=("Segoe UI", 13, "bold"),
            fg="#94a3b8",
            bg="#000000",
        )
        lbl_title.pack(pady=(0, 4))
        lbl = tk.Label(
            ov_box,
            text="Task keeps working  •  Click or press any key to wake (exits Sleep Worker, keeps app)",
            font=("Segoe UI", 10),
            fg="#475569",
            bg="#000000",
        )
        lbl.pack()

        def wake(_e=None) -> None:
            self.engine.on_system_resume()

        ov.bind("<Button-1>", wake)
        ov.bind("<Key>", wake)
        lbl.bind("<Button-1>", wake)
        lbl_title.bind("<Button-1>", wake)
        if art_lbl is not None:
            art_lbl.bind("<Button-1>", wake)
        ov.focus_force()
        self._sleep_overlay = ov

    def _hide_sleep_overlay(self) -> None:
        if self._sleep_overlay is not None:
            try:
                self._sleep_overlay.destroy()
            except Exception:
                pass
            self._sleep_overlay = None

    def _set_status_pill(self, dot_fg: str, pill_bg: str, pill_border: str, text: str) -> None:
        self.frm_status_pill.configure(bg=pill_bg, highlightbackground=pill_border)
        self.lbl_dot.configure(fg=dot_fg, bg=pill_bg)
        self.lbl_state.configure(text=text, bg=pill_bg)

    def _apply_state_ui(self, state: WorkerState) -> None:
        if state == WorkerState.ARMED:
            self._hide_sleep_overlay()
            self._set_status_pill(self.GREEN, self.GREEN_BG, "#166534", "Armed • Close Lid")
            self.lbl_mini_dot.configure(fg=self.GREEN)
            self.lbl_mini_state.configure(text="Armed")
            self.btn_mini_toggle.configure(text="Pause")
            self.btn_toggle_arm.configure(text="Pause")
            self._set_btn_colors(self.btn_toggle_arm, self.BTN_SEC, self.BTN_SEC_HOVER)
        elif state == WorkerState.SLEEPING:
            self._set_status_pill(self.PURPLE, self.PURPLE_BG, "#6b21a8", "Sleeping • Active")
            self.lbl_mini_dot.configure(fg=self.PURPLE)
            self.lbl_mini_state.configure(text="Sleeping")
            self.btn_mini_toggle.configure(text="Stop")
            self.btn_toggle_arm.configure(text="Stop Sleep Mode")
            self._set_btn_colors(self.btn_toggle_arm, self.BTN_SEC, self.BTN_SEC_HOVER)
            if self.engine.sleep_source == SleepTriggerSource.MANUAL_BUTTON:
                self._show_sleep_overlay()
        elif state == WorkerState.SHUTTING_DOWN:
            self._hide_sleep_overlay()
            self._set_status_pill(self.RED, self.RED_BG, "#991b1b", "Shutting Down <=20%")
            self.lbl_mini_dot.configure(fg=self.RED)
            self.lbl_mini_state.configure(text="Shutting down")
        else:
            self._hide_sleep_overlay()
            self._set_status_pill(self.MUTED, self.CARD, self.BORDER, "Paused")
            self.lbl_mini_dot.configure(fg=self.MUTED)
            self.lbl_mini_state.configure(text="Paused")
            self.btn_mini_toggle.configure(text="Arm")
            self.btn_toggle_arm.configure(text="Start & Arm")
            self._set_btn_colors(self.btn_toggle_arm, "#0284c7", "#0ea5e9")

    def _perform_self_exit(self, reason: str) -> None:
        if self._closing:
            return
        self._closing = True
        self._hide_sleep_overlay()
        self._logger.info(f"Sleep Worker exiting self (reason={reason}).")
        self.watcher.stop()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _on_window_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.engine.shutdown_cleanup()
        self.watcher.stop()
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0
