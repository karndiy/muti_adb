# Multi-ADB Wi-Fi Watchdog & scrcpy Controller

## Overview
A lightweight, self-hosted web dashboard and FastAPI backend for managing multiple Android devices over Wireless ADB (`IP:5555`, Android 11+ Wireless Debugging pairing, or USB/mDNS serials), auto-reconnecting offline/disconnected devices via a background watchdog, logging connection events to SQLite, launching/stopping `scrcpy` windows on Windows, and remotely triggering a URL open (e.g. Chrome) on a device.

## Tech Stack
- **Backend:** Python 3.12, FastAPI, Uvicorn, `adbutils` (declared dependency; ADB itself is driven via raw `subprocess` + the CLI, not the `adbutils` API)
- **Database:** SQLite (`adb_devices.db`, single-file, zero external dependencies)
- **Frontend:** Single-file `index.html` using Tailwind CSS (CDN) + Vanilla JavaScript (no build step)
- **External Tools:** both hardcoded to absolute paths (no reliance on shell `PATH`) in `main.py`:
  - `adb.exe` → `D:\scrcpy\scrcpy-win64-v3.3.4\scrcpy-win64-v3.3.4\adb.exe` (the scrcpy-bundled copy, kept in sync with whatever `scrcpy` itself uses, newer than the separate `D:\platform-tools\adb.exe`)
  - `scrcpy.exe` → `D:\scrcpy\scrcpy-win64-v3.3.4\scrcpy-win64-v3.3.4\scrcpy.exe`

## Project Structure
- `main.py` — FastAPI app, SQLite helpers, `wifi_adb_watchdog` lifespan task, ADB/scrcpy/pairing/open-url endpoints
- `index.html` — Mobile-first responsive dashboard (auto-refreshes every 5s): Add Device form, tracked Devices grid, live "Live ADB Connections" grid (everything `adb devices -l` currently sees, tracked or not), recent Connection Logs table, and a "Pair Android 11+" modal
- `adb_devices.db` — Auto-created SQLite database (`devices` and `connection_logs` tables)
- `requirements.txt` — `fastapi`, `uvicorn`, `adbutils`

## Architecture & Coding Rules
1. **Always specify `-s <target>`:** Every `adb` or `scrcpy` command targeting a specific device MUST explicitly pass `-s <serial_or_ip_port>` to prevent `more than one device/emulator` errors. (Device-less commands — `adb connect`, `adb disconnect`, `adb pair` — take the target as a bare positional argument instead, per real `adb` CLI semantics.)
2. **Non-blocking Async:** Wrap blocking `subprocess.run()` and SQLite calls inside `asyncio.to_thread()` inside async routes and the `wifi_adb_watchdog` loop.
3. **Always enforce timeouts:** Every `subprocess.run()` call to `adb` MUST include a `timeout` (5–10 seconds) so an unreachable Wi-Fi device never hangs the server. `run_adb()` is the single chokepoint for this — all ADB calls go through it.
4. **Offline vs. Unauthorized handling:**
   - For `offline` or `disconnected` devices: run `adb disconnect <target>` BEFORE `adb connect <target>`.
   - For `unauthorized` devices: update state and log `UNAUTHORIZED`, but do NOT auto-reconnect in a loop (avoids dismissing the Allow USB Debugging prompt on the device).
   - Device state is read via `adb -s <target> get-state` (not by parsing `adb devices -l`), mapped to one of: `device`, `offline`, `unauthorized`, `bootloader`, `disconnected`.
5. **Time format:** Store and display all timestamps in 24-hour format (`YYYY-MM-DD HH:MM:SS` / `HH:mm:ss`, no AM/PM).
6. **UI Simplicity:** Keep frontend as a single `index.html` file served by FastAPI `FileResponse("index.html")` on `/`.
7. **Process tracking:** Track spawned `scrcpy` processes by `target` in `running_procs` using `subprocess.Popen` to prevent duplicate windows and allow clean `.terminate()`.
8. **Target format is not restricted to `IP:PORT`:** a tracked `target` may also be a USB serial or an mDNS service name (e.g. `adb-XXXXXXXX._adb-tls-connect._tcp`), discovered via Android 11+ Wireless Debugging pairing/auto-connect. `normalize_target()` only appends the default `:5555` port when the input is a bare IPv4 address; anything else (non-whitespace string) is accepted as-is.
9. **Dev server reload caveat (Windows):** `uvicorn --reload` has been observed to silently get stuck mid-reload when the process is launched detached/backgrounded on Windows (the supervisor logs "Reloading..." but the stale worker keeps serving old code). If `/openapi.json` doesn't reflect a just-added route after an edit, kill all `python.exe` processes with `uvicorn`/`multiprocessing` in their command line and restart the server fresh rather than trusting the reload.

## Database Schema
- `devices`: `id`, `target` (UNIQUE — `IP:Port`, USB serial, or mDNS service name), `label`, `enabled` (0/1), `last_state`, `updated_at`
- `connection_logs`: `id`, `target`, `event`, `prev_state`, `new_state`, `message`, `created_at`
  - `event` values include: `RECONNECTED`, `RECONNECT_FAILED`, `UNAUTHORIZED`, `PAIR_SUCCESS`, `PAIR_FAILED`, `OPEN_URL`, `OPEN_URL_FAILED`

## Key Endpoints
- `GET /` — Serves `index.html` dashboard
- `GET /wifi/devices` — List all watched devices from SQLite
- `GET /adb/live` — List every device currently visible to `adb devices -l` (regardless of SQLite tracking), each flagged `tracked: bool`
- `POST /wifi/devices` — Add device (`target`, `label`); bare IPv4 defaults to `:5555`, other target forms (serial/mDNS) kept as-is; connects/syncs state immediately
- `DELETE /wifi/devices/{target}` — Remove device and disconnect
- `PATCH /wifi/devices/{target}/toggle?enabled=true|false` — Pause/resume watchdog for a device
- `GET /wifi/logs?target=&limit=50` — Fetch recent connection logs
- `POST /wifi/reconnect-now` — Force check & reconnect all enabled devices
- `POST /wifi/pair` — Android 11+ Wireless Debugging pairing. Body: `{ip, pairing_port, pairing_code, connect_port=5555, label}`. Validates IP/port/6-digit code, runs `adb pair <ip>:<pairing_port> <code>`, logs `PAIR_SUCCESS`/`PAIR_FAILED`; on success (+ `connect_port`) upserts `<ip>:<connect_port>` into `devices` and immediately calls `reconnect_wifi_device()`. Returns `{paired, target, pair_message, connect_result}`.
- `POST /device/{target}/open-url` — Body: `{url, package="com.android.chrome"}`. Validates `url` starts with `http(s)://`, runs `adb -s <target> shell am start -a android.intent.action.VIEW -d <url> [package]` to launch a URL on-device (e.g. auto-open Chrome to an internal site). Logs `OPEN_URL`/`OPEN_URL_FAILED`. Returns `{target, opened, url, message}`.
- `POST /scrcpy/start/{target}` — Launch `scrcpy.exe -s <target>`
- `POST /scrcpy/stop/{target}` — Terminate running `scrcpy` window for `<target>`

## Development Commands
- Install dependencies: `pip install -r requirements.txt`
- Run dev server: `uvicorn main:app --host 0.0.0.0 --port 8000` (avoid `--reload` when launching detached/backgrounded on Windows — see rule 9 above; restart manually after edits instead)
- API docs: `http://127.0.0.1:8000/docs`