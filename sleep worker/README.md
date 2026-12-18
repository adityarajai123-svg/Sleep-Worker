# 🌙 Sleep Worker

**Close your laptop lid. Keep your work running. Open it right where you left off.**

Modern Windows laptops use **Modern Standby (`S0 Low Power Idle`)** — the instant you close the lid, Windows freezes downloads, AI jobs, builds, renders, scripts, and desktop apps. **Sleep Worker** (`SleepWorker.exe`) is a lightweight, standalone Windows app that keeps your chosen desktop app or task running while your laptop lid is closed, automatically **exits itself** (without touching your running app) when you open your laptop, and protects your battery with an automatic **<= 20% sleep-only shutdown guard**.

---

## ✨ Key Features

- **💻 Works With the Lid Closed (Modern Standby Ready)**
  - Temporarily overrides Windows lid-close sleep (`LIDACTION`) and lock-screen display timeout (`VIDEOCONLOCK`) while holding native `SetThreadExecutionState` + `PowerRequestExecutionRequired` locks — preventing Windows from freezing background tasks on `S0` Modern Standby laptops.
- **🚪 Self-Exit on Wake — Your App Stays Alive**
  - Open your laptop lid and Sleep Worker immediately restores your original Windows power settings and **kills itself**, leaving your browser, script, download, or desktop app running untouched.
- **🔋 Smart 20% Battery Guard (Sleep Mode Only)**
  - If your laptop drains to **<= 20%** (configurable) while sleeping unplugged, Sleep Worker safely stops the tracked task, restores Windows power settings, and shuts down your laptop so it never dies at 0%.
  - **Never interrupts your work:** While your laptop is open and you are actively working, the 20% shutdown guard stays paused.
- **💤 Auto Full Sleep When Done**
  - Finished a long download, render, or script while the lid was closed? Sleep Worker detects task completion, releases power locks, and puts Windows into **full sleep** automatically.
- **🧠 Built-In Memory & Auto-Start**
  - Remembers your preferred desktop app (`data/memory.json`), auto-discovers open and installed Start Menu apps, and launches automatically on Windows sign-in (`HKCU\...\Run`) — just close your lid and go.
- **🪶 Compact Dark UI + Draggable Mini Pill**
  - Clean dark Windows 11 interface (`472×292`) with custom Fluent icons and a collapsible **Mini Mode** corner pill (`326×57`) that stays out of your way.
- **📦 Standalone `SleepWorker.exe`**
  - Single-file `18.8 MB` Windows executable — no Python setup required to run.

---

## 🔄 How It Works

| What You Do | What Sleep Worker Does | What Happens to Your App |
|---|---|---|
| **Open Sleep Worker** | Loads your remembered app and arms lid-close protection | Attaches if running, or waits until lid close |
| **Close Laptop Lid** | Keeps CPU/network awake and prevents Modern Standby freeze | Continues running at full speed |
| **Open Laptop Lid** | Restores Windows power settings and **exits itself** | **Stays running untouched** |
| **Task Finishes While Closed** | Restores power settings, triggers **full Windows sleep**, and exits | Completed cleanly |
| **Battery Hits <= 20% While Closed** | Stops the task safely, restores power settings, shuts down Windows | Stopped cleanly before power loss |
| **Battery Hits <= 20% While Open** | Does nothing (you're working!) | Keeps running normally |

---

## 🚀 Quick Start (`SleepWorker.exe`)

1. Double-click **[SleepWorker.exe](SleepWorker.exe)** (or **[Sleep Worker.lnk](Sleep%20Worker.lnk)** / search **Sleep Worker** in the Windows Start Menu).
2. Choose any open or installed **Desktop App** from the dropdown, or click **Browse** to pick a `.exe`, `.lnk`, `.bat`, `.ps1`, or `.py` file.
3. *(Optional)* Click **Mini** to collapse into a floating corner pill, or **Sleep Now** to enter sleep mode without closing the lid.
4. **Close your laptop lid** whenever you're ready — Sleep Worker handles the rest.

### Command-Line Options

```powershell
.\SleepWorker.exe --dry-run
.\SleepWorker.exe --cmd "Test Task (60s).bat" --threshold 20
```

Settings and logs are saved right next to `SleepWorker.exe` in `data/` and `logs/sleep_worker.log`.

---

## ⚙️ Settings (`⚙`)

- **Sleep battery limit (`−` / `+`):** Default `20%` (active only while sleeping).
- **Open automatically when Windows starts:** Launches `SleepWorker.exe` on Windows sign-in (`HKCU\...\Run`).
- **Auto-arm with remembered app when opened:** Zero-click readiness on every launch.
- **Full sleep when task finishes (while sleeping):** Automatically sleeps Windows after task completion.
- **Only shut down when unplugged (on battery):** Avoids shutdown while plugged into AC power.
- **Lock Windows screen when lid closes:** Optional workstation lock on lid close.
- **Test Mode:** Safely simulate lid close/open and battery shutdowns without turning off or shutting down your PC.

---

## 🛠️ For Developers

Run from source:

```powershell
python main.py
```

Run the test suite:

```powershell
python -m pytest -v
```

Rebuild `SleepWorker.exe`:

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name SleepWorker --icon "assets\app_logo.ico" --add-data "assets;assets" --hidden-import win32com.client --hidden-import pythoncom --hidden-import pywintypes --hidden-import PIL.ImageTk --exclude-module PySide6 --exclude-module PyQt6 --exclude-module PyQt5 --exclude-module customtkinter --exclude-module numpy --exclude-module matplotlib --exclude-module scipy --exclude-module pandas main.py
```
