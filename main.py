import asyncio
import re
import sqlite3
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).parent
DB_PATH = str(BASE_DIR / "adb_devices.db")
INDEX_HTML_PATH = str(BASE_DIR / "index.html")
SCRCPY_DIR = Path(r"D:\scrcpy\scrcpy-win64-v3.3.4\scrcpy-win64-v3.3.4")
SCRCPY_PATH = str(SCRCPY_DIR / "scrcpy.exe")
ADB_PATH = str(SCRCPY_DIR / "adb.exe")

WATCHDOG_INTERVAL_SECONDS = 10

TARGET_RE = re.compile(r"^\S+$")
IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")
PAIRING_CODE_RE = re.compile(r"^\d{6}$")
URL_RE = re.compile(r"^https?://\S+$")

running_procs: dict[str, subprocess.Popen] = {}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class DeviceCreate(BaseModel):
    target: str
    label: Optional[str] = ""


class PairRequest(BaseModel):
    ip: str
    pairing_port: int
    pairing_code: str
    connect_port: Optional[int] = 5555
    label: Optional[str] = ""


class OpenUrlRequest(BaseModel):
    url: str = "http://netappz.local"
    package: Optional[str] = "com.android.chrome"


# ---------------------------------------------------------------------------
# SQLite helpers (synchronous; callers wrap in asyncio.to_thread)
# ---------------------------------------------------------------------------

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    conn = get_conn()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT UNIQUE NOT NULL,
            label TEXT DEFAULT '',
            enabled INTEGER DEFAULT 1,
            last_state TEXT DEFAULT 'unknown',
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS connection_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL,
            event TEXT NOT NULL,
            prev_state TEXT,
            new_state TEXT,
            message TEXT,
            created_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log_event(target: str, event: str, prev_state: Optional[str], new_state: Optional[str], message: str) -> None:
    conn = get_conn()
    conn.execute(
        "INSERT INTO connection_logs (target, event, prev_state, new_state, message, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (target, event, prev_state, new_state, message, now_str()),
    )
    conn.commit()
    conn.close()


def upsert_device(target: str, label: str, enabled: int) -> None:
    conn = get_conn()
    conn.execute(
        """
        INSERT INTO devices (target, label, enabled, last_state, updated_at)
        VALUES (?, ?, ?, 'unknown', ?)
        ON CONFLICT(target) DO UPDATE SET
            label = excluded.label,
            enabled = excluded.enabled,
            updated_at = excluded.updated_at
        """,
        (target, label, enabled, now_str()),
    )
    conn.commit()
    conn.close()


def update_device_state(target: str, state: str) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE devices SET last_state = ?, updated_at = ? WHERE target = ?",
        (state, now_str(), target),
    )
    conn.commit()
    conn.close()


def get_last_state(target: str) -> str:
    conn = get_conn()
    row = conn.execute("SELECT last_state FROM devices WHERE target = ?", (target,)).fetchone()
    conn.close()
    return row["last_state"] if row else "unknown"


def get_all_devices() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM devices ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_enabled_devices() -> list[dict]:
    conn = get_conn()
    rows = conn.execute("SELECT * FROM devices WHERE enabled = 1").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def delete_device(target: str) -> None:
    conn = get_conn()
    conn.execute("DELETE FROM devices WHERE target = ?", (target,))
    conn.commit()
    conn.close()


def toggle_device(target: str, enabled: bool) -> None:
    conn = get_conn()
    conn.execute(
        "UPDATE devices SET enabled = ?, updated_at = ? WHERE target = ?",
        (1 if enabled else 0, now_str(), target),
    )
    conn.commit()
    conn.close()


def get_logs(target: Optional[str], limit: int) -> list[dict]:
    conn = get_conn()
    if target:
        rows = conn.execute(
            "SELECT * FROM connection_logs WHERE target = ? ORDER BY id DESC LIMIT ?",
            (target, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM connection_logs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# ADB helpers
# ---------------------------------------------------------------------------

def run_adb(args: list[str], timeout: int = 8) -> dict:
    try:
        proc = subprocess.run(
            [ADB_PATH, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except subprocess.TimeoutExpired:
        return {"returncode": -1, "stdout": "", "stderr": f"adb command timed out after {timeout}s"}
    except FileNotFoundError:
        return {"returncode": -1, "stdout": "", "stderr": f"adb executable not found at {ADB_PATH}"}


async def get_device_state(target: str) -> str:
    result = await asyncio.to_thread(run_adb, ["-s", target, "get-state"], 6)
    out = result["stdout"].strip().lower()
    err = result["stderr"].strip().lower()
    if result["returncode"] == 0 and out == "device":
        return "device"
    if out in ("offline", "unauthorized", "bootloader"):
        return out
    if "unauthorized" in err:
        return "unauthorized"
    return "disconnected"


async def reconnect_wifi_device(target: str) -> dict:
    prev_state = await asyncio.to_thread(get_last_state, target)
    state = await get_device_state(target)

    if state == "unauthorized":
        await asyncio.to_thread(update_device_state, target, state)
        await asyncio.to_thread(
            log_event, target, "UNAUTHORIZED", prev_state, state,
            "Device awaiting USB debugging authorization; skipping auto-reconnect",
        )
        return {"target": target, "state": state, "action": "skipped-unauthorized"}

    if state in ("offline", "disconnected", "bootloader"):
        await asyncio.to_thread(run_adb, ["disconnect", target], 8)
        connect_result = await asyncio.to_thread(run_adb, ["connect", target], 8)
        new_state = await get_device_state(target)
        event = "RECONNECTED" if new_state == "device" else "RECONNECT_FAILED"
        message = connect_result["stdout"] or connect_result["stderr"]
        await asyncio.to_thread(update_device_state, target, new_state)
        await asyncio.to_thread(log_event, target, event, prev_state, new_state, message)
        return {"target": target, "state": new_state, "action": event, "message": message}

    await asyncio.to_thread(update_device_state, target, state)
    return {"target": target, "state": state, "action": "already-connected"}


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

async def wifi_adb_watchdog() -> None:
    while True:
        try:
            devices = await asyncio.to_thread(get_enabled_devices)
            for device in devices:
                await reconnect_wifi_device(device["target"])
        except Exception as exc:  # noqa: BLE001 - keep the watchdog alive no matter what
            print(f"[watchdog] error: {exc}")
        await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await asyncio.to_thread(init_db)
    task = asyncio.create_task(wifi_adb_watchdog())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(lifespan=lifespan)


def normalize_target(target: str) -> str:
    target = target.strip()
    if IP_RE.match(target):
        target = f"{target}:5555"
    return target


def parse_adb_devices_output(stdout: str) -> list[dict]:
    entries = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        entry = {"target": parts[0], "state": parts[1]}
        for part in parts[2:]:
            key, sep, value = part.partition(":")
            if sep:
                entry[key] = value
        entries.append(entry)
    return entries


async def list_live_adb_devices() -> list[dict]:
    result = await asyncio.to_thread(run_adb, ["devices", "-l"], 8)
    if result["returncode"] != 0:
        return []
    return parse_adb_devices_output(result["stdout"])


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def root():
    return FileResponse(INDEX_HTML_PATH)


@app.get("/wifi/devices")
async def list_devices():
    devices = await asyncio.to_thread(get_all_devices)
    return {"devices": devices}


@app.get("/adb/live")
async def live_devices():
    live = await list_live_adb_devices()
    tracked = {d["target"] for d in await asyncio.to_thread(get_all_devices)}
    for entry in live:
        entry["tracked"] = entry["target"] in tracked
    return {"devices": live}


@app.post("/wifi/devices")
async def add_device(payload: DeviceCreate):
    target = normalize_target(payload.target)
    if not TARGET_RE.match(target):
        raise HTTPException(status_code=400, detail="Invalid target: must not be empty or contain whitespace")

    await asyncio.to_thread(upsert_device, target, payload.label or "", 1)
    result = await reconnect_wifi_device(target)
    return {"target": target, **result}


@app.delete("/wifi/devices/{target}")
async def remove_device(target: str):
    await asyncio.to_thread(run_adb, ["disconnect", target], 8)
    await asyncio.to_thread(delete_device, target)
    return {"target": target, "deleted": True}


@app.patch("/wifi/devices/{target}/toggle")
async def toggle(target: str, enabled: bool):
    await asyncio.to_thread(toggle_device, target, enabled)
    return {"target": target, "enabled": enabled}


@app.get("/wifi/logs")
async def logs(target: Optional[str] = None, limit: int = 50):
    rows = await asyncio.to_thread(get_logs, target, limit)
    return {"logs": rows}


@app.post("/wifi/reconnect-now")
async def reconnect_now():
    devices = await asyncio.to_thread(get_enabled_devices)
    results = [await reconnect_wifi_device(device["target"]) for device in devices]
    return {"results": results}


@app.post("/wifi/pair")
async def pair_device(payload: PairRequest):
    ip = payload.ip.strip()
    pairing_code = payload.pairing_code.strip()

    if not IP_RE.match(ip):
        raise HTTPException(status_code=400, detail="Invalid IP address")
    if not (1 <= payload.pairing_port <= 65535):
        raise HTTPException(status_code=400, detail="pairing_port must be between 1 and 65535")
    if not PAIRING_CODE_RE.match(pairing_code):
        raise HTTPException(status_code=400, detail="pairing_code must be a 6-digit code")

    pairing_target = f"{ip}:{payload.pairing_port}"
    pair_result = await asyncio.to_thread(
        run_adb, ["pair", pairing_target, pairing_code], 10
    )
    pair_message = pair_result["stdout"] or pair_result["stderr"]
    paired = pair_result["returncode"] == 0 and "successfully paired" in pair_message.lower()

    await asyncio.to_thread(
        log_event, pairing_target, "PAIR_SUCCESS" if paired else "PAIR_FAILED",
        None, None, pair_message,
    )

    response = {
        "paired": paired,
        "target": pairing_target,
        "pair_message": pair_message,
        "connect_result": None,
    }

    if paired and payload.connect_port:
        connect_target = f"{ip}:{payload.connect_port}"
        await asyncio.to_thread(upsert_device, connect_target, payload.label or "", 1)
        connect_result = await reconnect_wifi_device(connect_target)
        response["target"] = connect_target
        response["connect_result"] = connect_result

    return response


@app.post("/device/{target}/open-url")
async def open_url(target: str, payload: OpenUrlRequest):
    url = payload.url.strip()
    if not URL_RE.match(url):
        raise HTTPException(status_code=400, detail="url must start with http:// or https://")

    args = ["-s", target, "shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", url]
    if payload.package:
        args.append(payload.package)

    result = await asyncio.to_thread(run_adb, args, 10)
    output = result["stdout"] or result["stderr"]
    opened = result["returncode"] == 0 and "Error" not in output

    await asyncio.to_thread(
        log_event, target, "OPEN_URL" if opened else "OPEN_URL_FAILED",
        None, None, f"{url} -> {output}",
    )
    return {"target": target, "opened": opened, "url": url, "message": output}


@app.post("/scrcpy/start/{target}")
async def scrcpy_start(target: str):
    existing = running_procs.get(target)
    if existing and existing.poll() is None:
        return {"target": target, "started": False, "message": "scrcpy already running for this target"}

    try:
        proc = await asyncio.to_thread(subprocess.Popen, [SCRCPY_PATH, "-s", target])
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="scrcpy executable not found")

    running_procs[target] = proc
    return {"target": target, "started": True}


@app.post("/scrcpy/stop/{target}")
async def scrcpy_stop(target: str):
    proc = running_procs.get(target)
    if not proc or proc.poll() is not None:
        running_procs.pop(target, None)
        return {"target": target, "stopped": False, "message": "No running scrcpy process for this target"}

    proc.terminate()
    running_procs.pop(target, None)
    return {"target": target, "stopped": True}
