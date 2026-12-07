# GoLogin Farm - Windows Setup & Execution Guide

Complete source code and runtime for GoLogin Farm optimized for Windows (Windows 10, Windows 11, and Windows Server).

---

## ⚡ 1-Click Quick Setup

1. **Install Python**:
   - Ensure Python 3.10, 3.11, or 3.12 is installed ([python.org](https://www.python.org/downloads/)).
   - **Crucial**: Check the option **"Add Python to PATH"** in the installer.

2. **Run Installer**:
   - Double-click **`setup_windows.bat`**.
   - It will automatically create the virtual environment (`.venv`), install all requirements, download the browser engine, and initialize local storage.

3. **Start GoLogin Farm**:
   - Double-click **`run_bot.bat`** to run the Telegram Bot & Web Panel concurrently.
   - Admin Seller Panel: `http://localhost:8080/omar` (or configured path)
   - Customer Portal: `http://localhost:8080/portal`

---

## 📁 Included Batch Scripts

- **`setup_windows.bat`**: Automated environment setup & browser installation.
- **`run_bot.bat`**: Starts the Telegram Bot + Web Panel in auto-restart loop.
- **`run_worker.bat`**: Runs as a distributed worker node connecting to master.
- **`run_health.bat`**: Runs system & solver diagnostics.

---

## ⚙️ Configuration (`config.yaml`)

- Pre-configured with Telegram bot token, allowed admin IDs, panel port (`8080`), and email service.
- Proxies are loaded from `storage/proxies.txt` (residential proxies pre-included).

---

## 🎮 Telegram Bot Commands

- `/start` - Main control interface with live monitor.
- `/status` - Live stats on proxies, threads, and stock.
- `/autofarm` - Continuous background farming and proxy harvesting.
- `/run [N] [threads]` - Manual batch signup.
- `/threads [N]` - Set dynamic thread count (1–50).
- `/stock` - Inventory and proxy stock balance.
- `/split [N]` - Generate customer proxy packages.
- `/panel` - Direct web links for Admin & Customer portals.
