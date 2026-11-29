"""
Storage Monitor for Enforcer MCP Server
Collects disk usage for the 4 Synology NASes, 8 attached WD Elements USB drives,
and Enforcer local drives (C:, D:) with a 5-minute TTL cache and SQLite rolling history.
"""

from __future__ import annotations

import datetime
import os
import shutil
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

CACHE_TTL_SECONDS = 300  # 5 minutes
SMB_PORT_TIMEOUT_SEC = 1.5
HISTORY_RETENTION_DAYS = 14


@dataclass(frozen=True)
class DriveTarget:
    id: str
    column: int          # 1..5
    row: int             # 1..3
    host: str            # NAS hostname or "enforcer"
    is_local: bool
    path: str            # UNC path or local drive root
    title: str
    subtitle: str
    alias: str           # e.g. "DS215j · 6 TB" or "ex-H: · 3 TB"
    role: str            # "nas" | "usb" | "local"


# 5 columns x 3 rows topology matching NAS_AND_WD_DRIVE_INVENTORY_AND_MAPPING.md
DRIVE_TARGETS: tuple[DriveTarget, ...] = (
    # Column 1: \\synology (DS215j)
    DriveTarget("synology_nas", 1, 1, "synology", False, r"\\synology\Media", r"\\synology", "DS215j · 6 TB", "Comics / Series / Music", "nas"),
    DriveTarget("synology_usb_h", 1, 2, "synology", False, r"\\synology\usb-backup", "usb-backup", "ex-H: · WD 3 TB", "Comics (DC/Image/Other)", "usb"),
    DriveTarget("synology_usb_o", 1, 3, "synology", False, r"\\synology\usb-backupseries", "usb-backupseries", "ex-O: · WD 3 TB", "Series (74 folders)", "usb"),

    # Column 2: \\synology2 (DS218play)
    DriveTarget("synology2_nas", 2, 1, "synology2", False, r"\\synology2\Media", r"\\synology2", "DS218play · 8 TB", "Series / Movies / Media2", "nas"),
    DriveTarget("synology2_usb_n", 2, 2, "synology2", False, r"\\synology2\usb-backupseries", "usb-backupseries", "ex-N: · WD 5 TB", "Series (353 folders)", "usb"),
    DriveTarget("synology2_usb_k", 2, 3, "synology2", False, r"\\synology2\usb-backupmovies", "usb-backupmovies", "ex-K: · WD 4 TB", "Movies / Concerts / Media2", "usb"),

    # Column 3: \\synology3 (DS220j)
    DriveTarget("synology3_nas", 3, 1, "synology3", False, r"\\synology3\Media", r"\\synology3", "DS220j · 8 TB", "Movies HQ / Series / Music", "nas"),
    DriveTarget("synology3_usb_i", 3, 2, "synology3", False, r"\\synology3\usb-backupmovieshq", "usb-backupmovieshq", "ex-I: · WD 4 TB", "Movies HQ", "usb"),
    DriveTarget("synology3_usb_j", 3, 3, "synology3", False, r"\\synology3\usb-backupseries", "usb-backupseries", "ex-J: · WD 4 TB", "Series (112) + Backups", "usb"),

    # Column 4: \\synology4 (DS223j)
    DriveTarget("synology4_nas", 4, 1, "synology4", False, r"\\synology4\Media", r"\\synology4", "DS223j · 8 TB", r"Comics\Marvel / ACT", "nas"),
    DriveTarget("synology4_usb_g", 4, 2, "synology4", False, r"\\synology4\usb-backup", "usb-backup", "ex-G: · WD 6 TB", r"Comics\Marvel Backup", "usb"),
    DriveTarget("synology4_usb_s", 4, 3, "synology4", False, r"\\synology4\usb-backupact", "usb-backupact", "ex-S: · WD 3 TB", "Agile Comic Tracker + 0-Day", "usb"),

    # Column 5: Enforcer Local SATA (Row 3 intentionally empty)
    DriveTarget("enforcer_c", 5, 1, "enforcer", True, "C:\\", "Enforcer C:", "OS_Install · 120 GB SSD", "Windows OS", "local"),
    DriveTarget("enforcer_d", 5, 2, "enforcer", True, "D:\\", "Enforcer D:", "Volume_D · 2 TB SATA", "ACT Mirror / Dev / Share", "local"),
)


_cache_lock = threading.RLock()
_cached_snapshot: dict[str, Any] | None = None
_cached_at_monotonic: float = 0.0


def _get_history_db_path() -> str:
    base = r"D:\Share\mcp_enforcer_logs" if os.path.exists(r"D:\Share") else os.path.dirname(os.path.abspath(__file__))
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "storage_history.db")


def _init_history_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS storage_samples (
            ts_utc INTEGER NOT NULL,
            target_id TEXT NOT NULL,
            total_bytes INTEGER NOT NULL,
            used_bytes INTEGER NOT NULL,
            free_bytes INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_samples_target_ts ON storage_samples (target_id, ts_utc)")


def _record_and_compute_deltas(items: list[dict[str, Any]], now_epoch: int) -> dict[str, int | None]:
    """Persist online samples and return 24h used_bytes delta per target_id."""
    deltas: dict[str, int | None] = {}
    db_path = _get_history_db_path()
    cutoff_24h = now_epoch - 86400
    prune_before = now_epoch - (HISTORY_RETENTION_DAYS * 86400)

    try:
        with sqlite3.connect(db_path, timeout=5.0) as conn:
            _init_history_db(conn)
            for item in items:
                tid = item["id"]
                if item["status"] == "online":
                    conn.execute(
                        "INSERT INTO storage_samples (ts_utc, target_id, total_bytes, used_bytes, free_bytes) VALUES (?, ?, ?, ?, ?)",
                        (now_epoch, tid, item["total_bytes"], item["used_bytes"], item["free_bytes"]),
                    )
                    # Find closest sample around ~24h ago (or oldest available >= 1h ago if < 24h history exists)
                    row = conn.execute(
                        """
                        SELECT used_bytes FROM storage_samples
                        WHERE target_id = ? AND ts_utc <= ?
                        ORDER BY ts_utc DESC LIMIT 1
                        """,
                        (tid, cutoff_24h),
                    ).fetchone()
                    if row is None:
                        row = conn.execute(
                            """
                            SELECT used_bytes FROM storage_samples
                            WHERE target_id = ? AND ts_utc <= ?
                            ORDER BY ts_utc ASC LIMIT 1
                            """,
                            (tid, now_epoch - 3600),
                        ).fetchone()
                    deltas[tid] = (item["used_bytes"] - int(row[0])) if row is not None else None
                else:
                    deltas[tid] = None

            conn.execute("DELETE FROM storage_samples WHERE ts_utc < ?", (prune_before,))
            conn.commit()
    except Exception:
        pass
    return deltas


def _check_smb_host(host: str) -> bool:
    try:
        with socket.create_connection((host, 445), timeout=SMB_PORT_TIMEOUT_SEC):
            return True
    except OSError:
        return False


def _probe_target(target: DriveTarget, host_reachable: dict[str, bool]) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": target.id,
        "column": target.column,
        "row": target.row,
        "host": target.host,
        "is_local": target.is_local,
        "path": target.path,
        "title": target.title,
        "subtitle": target.subtitle,
        "alias": target.alias,
        "role": target.role,
    }

    if not target.is_local and not host_reachable.get(target.host, False):
        base.update({
            "status": "offline",
            "error": f"Host {target.host} unreachable on port 445",
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "percent_used": 0.0,
            "delta_24h_bytes": None,
        })
        return base

    try:
        usage = shutil.disk_usage(target.path)
        pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
        base.update({
            "status": "online",
            "error": None,
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "percent_used": pct,
            "delta_24h_bytes": None,
        })
    except Exception as exc:
        base.update({
            "status": "error",
            "error": str(exc),
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "percent_used": 0.0,
            "delta_24h_bytes": None,
        })
    return base


def _collect_fresh_snapshot() -> dict[str, Any]:
    nas_hosts = sorted({t.host for t in DRIVE_TARGETS if not t.is_local})
    with ThreadPoolExecutor(max_workers=len(nas_hosts) or 1) as pool:
        reach_futures = {h: pool.submit(_check_smb_host, h) for h in nas_hosts}
        host_reachable = {h: fut.result() for h, fut in reach_futures.items()}

    with ThreadPoolExecutor(max_workers=len(DRIVE_TARGETS)) as pool:
        items = list(pool.map(lambda t: _probe_target(t, host_reachable), DRIVE_TARGETS))

    now_epoch = int(time.time())
    deltas = _record_and_compute_deltas(items, now_epoch)
    for item in items:
        item["delta_24h_bytes"] = deltas.get(item["id"])

    def _sum_role(role: str) -> dict[str, int]:
        online = [i for i in items if i["role"] == role and i["status"] == "online"]
        return {
            "count_online": len(online),
            "count_total": sum(1 for i in items if i["role"] == role),
            "total_bytes": sum(i["total_bytes"] for i in online),
            "used_bytes": sum(i["used_bytes"] for i in online),
            "free_bytes": sum(i["free_bytes"] for i in online),
        }

    return {
        "generated_at_iso": datetime.datetime.now().isoformat(timespec="seconds"),
        "generated_at_epoch": now_epoch,
        "cache_ttl_seconds": CACHE_TTL_SECONDS,
        "summary": {
            "nas": _sum_role("nas"),
            "usb": _sum_role("usb"),
            "local": _sum_role("local"),
            "hotspots": sum(1 for i in items if i["status"] == "online" and i["percent_used"] >= 88.0),
        },
        "items": items,
    }


def get_storage_snapshot(force_refresh: bool = False) -> dict[str, Any]:
    """Return cached storage snapshot, refreshing if older than CACHE_TTL_SECONDS or forced."""
    global _cached_snapshot, _cached_at_monotonic
    with _cache_lock:
        now_mono = time.monotonic()
        if (
            not force_refresh
            and _cached_snapshot is not None
            and (now_mono - _cached_at_monotonic) < CACHE_TTL_SECONDS
        ):
            age = int(now_mono - _cached_at_monotonic)
            return {
                **_cached_snapshot,
                "from_cache": True,
                "cache_age_seconds": age,
                "next_refresh_seconds": max(0, CACHE_TTL_SECONDS - age),
            }

        snap = _collect_fresh_snapshot()
        _cached_snapshot = snap
        _cached_at_monotonic = time.monotonic()
        return {
            **snap,
            "from_cache": False,
            "cache_age_seconds": 0,
            "next_refresh_seconds": CACHE_TTL_SECONDS,
        }
