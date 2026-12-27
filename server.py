"""
Enforcer Streamable-HTTP MCP Server (Aether -> Enforcer Bridge)
Location: D:\\Dev\\mcp_enforcer\\server.py
Exposes Enforcer's local Marvel RAG (`marvel_kb.db` + `vectors.f16.npy`),
Master Archive (`comics.db`), fast `.cbz` TOC / `.cbr` archive inspection on `S:\\`,
git hot-sync (`enforcer_git_sync`), and optional local Clio subagent invocation
over TLS (`https://192.168.178.36:8765/mcp`) with Uvicorn `--reload` auto-discovery.
"""

import ctypes
import datetime
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

MCP_ROOT = r"D:\Dev\mcp_enforcer" if os.path.exists(r"D:\Dev\mcp_enforcer") else r"C:\Dev\mcp_enforcer"
ACT_ROOT = r"D:\Dev\act-tracker" if os.path.exists(r"D:\Dev\act-tracker") else r"C:\Dev\act-tracker"
RAG_ROOT = r"D:\Dev\marvel_rag" if os.path.exists(r"D:\Dev\marvel_rag") else r"C:\Dev\marvel_rag"
DC_RAG_ROOT = r"D:\Dev\dc_rag" if os.path.exists(r"D:\Dev\dc_rag") else r"C:\Dev\dc_rag"
LOG_DIR = r"D:\Share\mcp_enforcer_logs" if os.path.exists(r"D:\Share") else os.path.join(MCP_ROOT, "logs")
MAX_LOG_BYTES = 5 * 1024  # 5 KB per file
MAX_LOG_FILES = 100       # Max 100 rolling timestamped files kept

for p in (MCP_ROOT, ACT_ROOT, RAG_ROOT, DC_RAG_ROOT):
    if p not in sys.path and os.path.exists(p):
        sys.path.insert(0, p)

# Dynamically unify 'src' namespace package so act-tracker, marvel_rag, and dc_rag resolve cleanly
try:
    import src  # type: ignore
    for _root in (ACT_ROOT, RAG_ROOT, DC_RAG_ROOT):
        _src_dir = os.path.join(_root, "src")
        if os.path.exists(_src_dir) and hasattr(src, "__path__") and _src_dir not in src.__path__:
            src.__path__.append(_src_dir)
except ImportError:
    pass

# Keep temporary agent session files off C:\
os.makedirs(r"D:\Temp", exist_ok=True)
os.environ.setdefault("TMP", r"D:\Temp")
os.environ.setdefault("TEMP", r"D:\Temp")


class TimestampedRollingLogHandler(logging.Handler):
    """
    Writes logs into `D:\\Share\\mcp_enforcer_logs\\mcp_enforcer_<YYYYMMDD_HHMMSS_mmm>.log`.
    Rolls over to a new timestamped file whenever file size reaches 5 KB (5,120 bytes)
    and prunes oldest files so at most 100 files are kept on disk.
    """

    def __init__(self, log_dir: str = LOG_DIR, max_bytes: int = MAX_LOG_BYTES, backup_count: int = MAX_LOG_FILES) -> None:
        super().__init__()
        self.log_dir = log_dir
        self.max_bytes = max_bytes
        self.backup_count = backup_count
        self._lock = threading.RLock()
        self._current_path: str | None = None
        self._current_size: int = 0
        self._seq: int = 0
        os.makedirs(self.log_dir, exist_ok=True)
        self._open_new_chunk()

    def _open_new_chunk(self) -> None:
        now = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        self._seq = (self._seq + 1) % 1000
        fname = f"mcp_enforcer_{now}_{self._seq:03d}.log"
        self._current_path = os.path.join(self.log_dir, fname)
        self._current_size = 0
        self._prune_old_files()

    def _prune_old_files(self) -> None:
        try:
            pattern = os.path.join(self.log_dir, "mcp_enforcer_*.log")
            files = sorted(glob.glob(pattern), key=lambda p: os.path.getmtime(p))
            while len(files) >= self.backup_count:
                oldest = files.pop(0)
                try:
                    os.remove(oldest)
                except OSError:
                    pass
        except Exception:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record) + "\n"
            encoded = msg.encode("utf-8", errors="replace")
            with self._lock:
                if self._current_path is None or (
                    self._current_size > 0 and self._current_size + len(encoded) > self.max_bytes
                ):
                    self._open_new_chunk()
                with open(self._current_path, "ab") as f:
                    f.write(encoded)
                self._current_size += len(encoded)
        except Exception:
            self.handleError(record)


def _setup_rolling_logger() -> logging.Logger:
    root_logger = logging.getLogger("enforcer_mcp")
    root_logger.setLevel(logging.INFO)
    if not any(isinstance(h, TimestampedRollingLogHandler) for h in root_logger.handlers):
        handler = TimestampedRollingLogHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root_logger.addHandler(handler)
        for logger_name in ("uvicorn.error", "uvicorn.access", "mcp"):
            lg = logging.getLogger(logger_name)
            lg.setLevel(logging.INFO)
            if not any(isinstance(h, TimestampedRollingLogHandler) for h in lg.handlers):
                lg.addHandler(handler)
    return root_logger


logger = _setup_rolling_logger()
logger.info("Enforcer MCP rolling logger initialized in %s (max_bytes=%d, max_files=%d)", LOG_DIR, MAX_LOG_BYTES, MAX_LOG_FILES)

# Auto-load API keys (GEMINI_API_KEY, OPENROUTER_API_KEY, GROQ_API_KEY, etc.) from .env files
for _env_path in (os.path.join(ACT_ROOT, ".env"), os.path.join(MCP_ROOT, ".env")):
    if os.path.exists(_env_path):
        with open(_env_path, "r", encoding="utf-8") as _ef:
            for _line in _ef:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

KB_DB_PATH = os.path.join(RAG_ROOT, "data", "marvel_kb.db")
VECTORS_PATH = os.path.join(RAG_ROOT, "data", "vectors.f16.npy")
DC_KB_DB_PATH = os.path.join(DC_RAG_ROOT, "data", "dc_kb.db")
DC_VECTORS_PATH = os.path.join(DC_RAG_ROOT, "data", "vectors.f16.npy")
COMICS_DB_PATH = r"\\synology4\Media\Agile Comic Tracker\Data\comics.db"
STAGING_ROOT = r"\\synology4\Media\Agile Comic Tracker"
CLIO_SKILL_PATH = r"D:\Dev\act-tracker\.agents\skills\archival-curator-and-librarian\SKILL.md"

_KB_PATHS: dict[str, dict[str, str]] = {
    "marvel": {"db": KB_DB_PATH, "vectors": VECTORS_PATH},
    "dc": {"db": DC_KB_DB_PATH, "vectors": DC_VECTORS_PATH},
}

mcp = MCPServer(
    "Enforcer-Archival-MCP",
    instructions=(
        "Remote MCP bridge running on Enforcer (192.168.178.36) from D:\\Dev\\mcp_enforcer "
        "with Uvicorn hot-reload enabled. Provides instant read-only access to Enforcer's "
        "local Marvel and DC Knowledge Bases (`marvel_kb.db` / `dc_kb.db` + `vectors.f16.npy`), "
        "`comics.db`, S:\\Agile Comic Tracker archive TOC inspection, and `enforcer_git_sync`."
    ),
)

_KB_CACHES: dict[str, dict[str, Any]] = {
    pub: {
        "loaded": False,
        "volumes_by_title": {},
        "reprints_by_title": {},
        "rag_instance": None,
    }
    for pub in ("marvel", "dc")
}
_KB_CACHE = _KB_CACHES["marvel"]


def _norm_title(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


@dataclass
class VolumeStat:
    series: str
    volume: int
    start_year: int | None = None
    end_year: int | None = None
    issue_count: int = 0


def _norm_publisher(publisher: str) -> str:
    pub = (publisher or "marvel").strip().lower()
    if pub not in _KB_PATHS:
        raise ValueError(f"Unsupported publisher '{publisher}'. Expected 'marvel' or 'dc'.")
    return pub


def _ensure_kb_cache(publisher: str = "marvel") -> dict[str, Any]:
    pub = _norm_publisher(publisher)
    cache = _KB_CACHES[pub]
    db_path = _KB_PATHS[pub]["db"]
    if cache["loaded"] or not os.path.exists(db_path):
        return cache
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # Pre-compute min_year, max_year, and issue_count per (series, volume) from issue_continuity
    vol_stats: dict[tuple[str, int], VolumeStat] = {}
    reprints_by_title: dict[str, list[dict[str, Any]]] = {}

    for row in conn.execute(
        "SELECT title, series, volume, issue, legacy_number, release_date, year, reprint_of_json, events_json "
        "FROM issue_continuity"
    ):
        ser = (row["series"] or "").strip()
        vol_raw = row["volume"]
        vol = int(vol_raw) if str(vol_raw or "").isdigit() else 1
        yr_raw = row["year"]
        yr = int(yr_raw) if str(yr_raw or "").isdigit() else None
        key = (ser.lower(), vol)
        st = vol_stats.get(key)
        if st is None:
            st = VolumeStat(series=ser, volume=vol, start_year=yr, end_year=yr, issue_count=0)
            vol_stats[key] = st
        st.issue_count += 1
        if yr is not None:
            if st.start_year is None or yr < st.start_year:
                st.start_year = yr
            if st.end_year is None or yr > st.end_year:
                st.end_year = yr

        rep_raw = row["reprint_of_json"]
        if rep_raw and rep_raw != "[]":
            d = dict(row)
            t_norm = _norm_title(d["title"] or "")
            if t_norm:
                reprints_by_title.setdefault(t_norm, []).append(d)

    vols_by_title: dict[str, list[dict[str, Any]]] = {}
    seen_vol_keys: set[tuple[str, int]] = set()
    for row in conn.execute(
        "SELECT title, series, volume, format, status, writers_json, parts_notes_json FROM volume_summaries"
    ):
        d = dict(row)
        ser = (d["series"] or "").strip()
        vol = int(d["volume"]) if d["volume"] is not None else 1
        key = (ser.lower(), vol)
        seen_vol_keys.add(key)
        st = vol_stats.get(key)
        entry = {
            "volume_title": d["title"],
            "series_title": ser,
            "volume_number": vol,
            "start_year": st.start_year if st else None,
            "end_year": st.end_year if st else None,
            "issue_count": st.issue_count if st else 0,
            "format": d["format"],
            "status": d["status"],
        }
        for variant in {_norm_title(ser), _norm_title(re.sub(r"^the\s+", "", ser, flags=re.I))}:
            if variant:
                vols_by_title.setdefault(variant, []).append(entry)

    # Also include any (series, volume) present in issue_continuity but missing from volume_summaries
    for key, st in vol_stats.items():
        if key not in seen_vol_keys and st.series:
            ser = st.series
            entry = {
                "volume_title": f"{ser} Vol {st.volume}",
                "series_title": ser,
                "volume_number": st.volume,
                "start_year": st.start_year,
                "end_year": st.end_year,
                "issue_count": st.issue_count,
                "format": None,
                "status": None,
            }
            for variant in {_norm_title(ser), _norm_title(re.sub(r"^the\s+", "", ser, flags=re.I))}:
                if variant:
                    vols_by_title.setdefault(variant, []).append(entry)

    conn.close()
    cache["volumes_by_title"] = vols_by_title
    cache["reprints_by_title"] = reprints_by_title
    cache["loaded"] = True
    return cache


def _path_exists_fast(path: str, timeout: float = 2.0) -> bool | None:
    """Check os.path.exists with a bounded timeout so sleeping NAS shares never stall enforcer_ping."""
    result: list[bool] = []

    def _probe() -> None:
        try:
            result.append(os.path.exists(path))
        except OSError:
            result.append(False)

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None
    return result[0] if result else False


@mcp.tool()
def enforcer_ping(warm_cache: bool = False) -> dict[str, Any]:
    """Health check returning Enforcer host status, hot-reload watch paths, and mounted database availability."""
    if warm_cache:
        marvel_cache = _ensure_kb_cache("marvel")
        dc_cache = _ensure_kb_cache("dc")
    else:
        marvel_cache = _KB_CACHES["marvel"]
        dc_cache = _KB_CACHES["dc"]
    return {
        "status": "online",
        "host": "Enforcer (192.168.178.36)",
        "server_root": MCP_ROOT,
        "hot_reload_enabled": True,
        "watched_dirs": [
            MCP_ROOT,
            os.path.join(ACT_ROOT, "src"),
            os.path.join(RAG_ROOT, "src"),
            os.path.join(DC_RAG_ROOT, "src"),
        ],
        "marvel_kb_exists": os.path.exists(KB_DB_PATH),
        "vectors_exists": os.path.exists(VECTORS_PATH),
        "dc_kb_exists": os.path.exists(DC_KB_DB_PATH),
        "dc_vectors_exists": os.path.exists(DC_VECTORS_PATH),
        "comics_db_exists": _path_exists_fast(COMICS_DB_PATH),
        "staging_root_exists": _path_exists_fast(STAGING_ROOT),
        "marvel_kb_loaded": bool(marvel_cache["loaded"]),
        "dc_kb_loaded": bool(dc_cache["loaded"]),
        "cached_volume_keys": len(marvel_cache["volumes_by_title"]),
        "cached_reprint_editions": len(marvel_cache["reprints_by_title"]),
        "dc_cached_volume_keys": len(dc_cache["volumes_by_title"]),
        "dc_cached_reprint_editions": len(dc_cache["reprints_by_title"]),
    }


@mcp.tool()
def enforcer_git_sync(repo: str = "all") -> dict[str, Any]:
    """
    Pull latest commits from `origin/main` on Enforcer (`mcp_enforcer`, `act-tracker`, `marvel_rag`, `dc_rag`, or `all`).
    When `.py` files in `D:\\Dev\\mcp_enforcer`, `act-tracker/src/`, `marvel_rag/src/`, or `dc_rag/src/` are updated,
    Uvicorn's filewatcher automatically hot-reloads the MCP server within ~1 second!
    """
    targets = []
    if repo in ("all", "mcp_enforcer", "mcp-enforcer"):
        targets.append(("mcp_enforcer", MCP_ROOT))
    if repo in ("all", "act-tracker", "act_tracker"):
        targets.append(("act-tracker", ACT_ROOT))
    if repo in ("all", "marvel_rag", "marvel-rag"):
        targets.append(("marvel_rag", RAG_ROOT))
    if repo in ("all", "dc_rag", "dc-rag") and os.path.exists(os.path.join(DC_RAG_ROOT, ".git")):
        targets.append(("dc_rag", DC_RAG_ROOT))

    results: dict[str, Any] = {}
    for name, path in targets:
        try:
            proc = subprocess.run(
                ["git", "-C", path, "pull", "--ff-only", "origin", "main"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            results[name] = {
                "returncode": proc.returncode,
                "stdout": proc.stdout.strip(),
                "stderr": proc.stderr.strip(),
            }
        except Exception as e:
            results[name] = {"error": str(e)}
    return {
        "synced": results,
        "note": "If any watched .py file changed, Uvicorn --reload will automatically restart the worker within 1s.",
    }


# -----------------------------------------------------------------------------
# Remote Administration & Mutation Tools (Aether -> Enforcer Control Suite)
# -----------------------------------------------------------------------------

_LAST_ACTIVITY_TIME = time.time()
_LAST_NIGHTLY_SLEEP_DATE: str | None = None
_ONE_SHOT_SLEEP_OVERRIDE: dict[str, int] | None = None
_WATCHDOG_POLL_SECONDS = 60
_WATCHDOG_CONFIG: dict[str, Any] = {
    "enabled": False,
    "idle_timeout_seconds": 900,  # 15 minutes default
    "sleep_plan_guid": "",
    "sleep_plan_name": "",
    "nightly_sleep_enabled": True,
    "nightly_sleep_hour": 2,
    "nightly_sleep_minute": 0,
    "nightly_sleep_window_minutes": 5,
}


def _get_powerplans() -> list[dict[str, Any]]:
    """Parse output of `powercfg /list`."""
    try:
        out = subprocess.check_output(
            ["powercfg", "/list"],
            text=True,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return []
    plans = []
    for line in out.splitlines():
        m = re.search(r"Power Scheme GUID:\s+([a-f0-9\-]+)\s+\((.*?)\)(\s*\*|\s*$)", line, re.I)
        if m:
            guid = m.group(1).strip()
            name = m.group(2).strip()
            is_active = "*" in m.group(3)
            plans.append({"guid": guid, "name": name, "is_active": is_active})
    return plans


def _compute_md5(fp: str) -> str:
    h = hashlib.md5()
    with open(fp, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@mcp.tool()
def execute_manifest(manifest: dict[str, Any], dry_run: bool = True) -> dict[str, Any]:
    """
    Execute verified archival file mutations (moves, renames, duplicate evacuations)
    locally on Enforcer with strict reversibility and cryptographic rollback manifests.
    
    If dry_run=True (default), verifies all source files exist, hashes match,
    and target collision checks pass without modifying files.
    
    If dry_run=False, moves/renames files, writes a persistent rollback manifest JSON to
    `D:\\Dev\\act-tracker\\Data\\rollbacks\\` and `D:\\Share\\`, and creates a 1-click Python restore script.
    """
    raw_items = manifest.get("items")
    if not raw_items:
        if "source" in manifest and "target" in manifest:
            raw_items = [manifest]
        else:
            return {"error": "Manifest must contain an 'items' list with 'source' and 'target' paths."}

    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    action_type = manifest.get("action", "relocate")
    reason = manifest.get("reason", "Archival mutation")

    verified_items = []
    errors = []

    for idx, item in enumerate(raw_items):
        src = item.get("source") or item.get("source_path")
        dst = item.get("target") or item.get("target_path")
        if not src or not dst:
            errors.append(f"Item #{idx}: missing 'source' or 'target'")
            continue

        if not os.path.exists(src):
            errors.append(f"Item #{idx}: source does not exist: {src}")
            continue

        src_size = os.path.getsize(src)
        expected_size = item.get("expected_size")
        if expected_size is not None and src_size != expected_size:
            errors.append(f"Item #{idx}: size mismatch for {src} (expected {expected_size}, got {src_size})")
            continue

        expected_md5 = item.get("expected_md5") or item.get("md5")
        actual_md5 = ""
        if expected_md5 or not dry_run:
            actual_md5 = _compute_md5(src)
            if expected_md5 and actual_md5.lower() != str(expected_md5).lower():
                errors.append(f"Item #{idx}: MD5 mismatch for {src} (expected {expected_md5}, got {actual_md5})")
                continue

        if os.path.exists(dst):
            errors.append(f"Item #{idx}: target collision exists: {dst}")
            continue

        verified_items.append({
            "source": src,
            "target": dst,
            "size_bytes": src_size,
            "md5": actual_md5,
        })

    if errors:
        return {
            "status": "validation_failed",
            "dry_run": dry_run,
            "verified_count": len(verified_items),
            "error_count": len(errors),
            "errors": errors,
        }

    if dry_run:
        return {
            "status": "dry_run_passed",
            "dry_run": True,
            "action": action_type,
            "reason": reason,
            "items_to_process": len(verified_items),
            "items": verified_items,
            "message": "All source paths verified, hashes/sizes matched, zero target collisions. Ready for execution.",
        }

    # Execute mutations
    executed = []
    rollback_records = []

    for item in verified_items:
        src = item["source"]
        dst = item["target"]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        executed.append({
            "original_source": src,
            "current_location": dst,
            "size_bytes": item["size_bytes"],
            "md5": item["md5"],
        })
        rollback_records.append({
            "source": dst,
            "target": src,
            "size_bytes": item["size_bytes"],
            "md5": item["md5"],
        })

    rollback_manifest = {
        "timestamp": ts,
        "action": f"rollback_{action_type}",
        "original_reason": reason,
        "items": rollback_records,
    }

    rollback_dir = r"D:\Dev\act-tracker\Data\rollbacks"
    os.makedirs(rollback_dir, exist_ok=True)
    mpath = os.path.join(rollback_dir, f"rollback_manifest_{ts}.json")
    with open(mpath, "w", encoding="utf-8") as f:
        json.dump(rollback_manifest, f, indent=2)

    share_mpath = os.path.join(r"D:\Share", f"rollback_manifest_{ts}.json")
    try:
        shutil.copy2(mpath, share_mpath)
    except Exception:
        pass

    rscript_content = f'''"""1-Click Rollback Script for execution {ts}"""
import json, os, shutil

MANIFEST_PATH = r"{mpath}"

def rollback():
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    items = manifest.get("items", [])
    print(f"Rolling back {{len(items)}} items from manifest {ts}...")
    restored = 0
    for it in items:
        src, dst = it["source"], it["target"]
        if os.path.exists(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            print(f"Restored: {{src}} -> {{dst}}")
            restored += 1
        else:
            print(f"Warning: {{src}} not found!")
    print(f"Rollback complete: {{restored}}/{{len(items)}} restored.")

if __name__ == "__main__":
    rollback()
'''
    rscript_path = os.path.join(rollback_dir, f"rollback_{ts}.py")
    with open(rscript_path, "w", encoding="utf-8") as f:
        f.write(rscript_content)
    try:
        shutil.copy2(rscript_path, os.path.join(r"D:\Share", f"rollback_{ts}.py"))
    except Exception:
        pass

    return {
        "status": "success",
        "dry_run": False,
        "action": action_type,
        "reason": reason,
        "executed_count": len(executed),
        "rollback_manifest": mpath,
        "rollback_manifest_share": share_mpath,
        "rollback_script": rscript_path,
        "executed_items": executed,
    }


@mcp.tool()
def enforcer_terminal(command: str, timeout_seconds: int = 60, detached: bool = False) -> dict[str, Any]:
    """
    Execute a PowerShell command directly on Enforcer with local user/admin privileges.
    When `detached=True`, launches the process in the background and immediately returns its `pid`
    (useful for long-running Robocopy jobs that would exceed HTTP/tool timeouts).
    """
    cmd_args = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
    try:
        if detached:
            flags = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            proc = subprocess.Popen(
                cmd_args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            return {
                "command": command,
                "detached": True,
                "pid": proc.pid,
            }
        proc = subprocess.run(
            cmd_args,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "command": command,
            "detached": False,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except subprocess.TimeoutExpired:
        return {"command": command, "error": f"Command timed out after {timeout_seconds}s"}
    except Exception as e:
        return {"command": command, "error": str(e)}


@mcp.tool()
def enforcer_powerplan(action: str = "list", plan: str = "") -> dict[str, Any]:
    """
    Manage Windows Power Plans on Enforcer via `powercfg`.
    - action="list": Lists all power plans, GUIDs, and indicates which one is active (*).
    - action="set": Activates the power plan matching `plan` (by name substring or GUID).
    """
    plans = _get_powerplans()
    active_plan = next((p for p in plans if p["is_active"]), None)

    if action == "list":
        return {
            "active_plan": active_plan,
            "available_plans": plans,
        }

    if action == "set":
        if not plan:
            return {"error": "Must specify `plan` name or GUID to activate", "available_plans": plans}
        target = None
        q = plan.lower().strip()
        for p in plans:
            if q == p["guid"].lower() or q == p["name"].lower():
                target = p
                break
        if not target:
            for p in plans:
                if q in p["name"].lower() or q in p["guid"].lower():
                    target = p
                    break
        if not target:
            return {
                "error": f"No power plan matching '{plan}' found",
                "available_plans": plans,
            }

        res = subprocess.run(["powercfg", "/setactive", target["guid"]], capture_output=True, text=True)
        updated_plans = _get_powerplans()
        new_active = next((p for p in updated_plans if p["is_active"]), None)
        return {
            "success": res.returncode == 0,
            "activated": target,
            "active_plan": new_active,
            "stdout": res.stdout.strip(),
            "stderr": res.stderr.strip(),
        }

    return {"error": f"Unknown action '{action}'. Use 'list' or 'set'."}


def _trigger_system_sleep(delay_seconds: int = 2) -> int:
    """Spawn a detached subprocess that suspends Windows after `delay_seconds` and return its PID."""
    delay = max(1, int(delay_seconds))
    cmd = (
        f"import ctypes, time; from ctypes import wintypes; time.sleep({delay}); "
        "LUID=type('LUID',(ctypes.Structure,),{'_fields_':[('LowPart',wintypes.DWORD),('HighPart',wintypes.LONG)]}); "
        "LA=type('LA',(ctypes.Structure,),{'_fields_':[('Luid',LUID),('Attributes',wintypes.DWORD)]}); "
        "TP=type('TP',(ctypes.Structure,),{'_fields_':[('PrivilegeCount',wintypes.DWORD),('Privileges',LA*1)]}); "
        "a=ctypes.WinDLL('advapi32',use_last_error=True); k=ctypes.WinDLL('kernel32',use_last_error=True); "
        "h=wintypes.HANDLE(); a.OpenProcessToken(k.GetCurrentProcess(),0x28,ctypes.byref(h)); "
        "l=LUID(); a.LookupPrivilegeValueW(None,'SeShutdownPrivilege',ctypes.byref(l)); "
        "tp=TP(1,(LA*1)(LA(l,2))); a.AdjustTokenPrivileges(h,False,ctypes.byref(tp),0,None,None); k.CloseHandle(h); "
        "ctypes.windll.powrprof.SetSuspendState(0,1,0)"
    )
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [sys.executable, "-c", cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation,
    )
    return proc.pid


@mcp.tool()
def enforcer_system_power(action: str = "sleep", delay_seconds: int = 60) -> dict[str, Any]:
    """
    Control Enforcer system power state:
    - action="sleep": Put machine into sleep / standby immediately.
    - action="shutdown": Schedule a clean Windows shutdown with countdown.
    - action="restart": Schedule a clean Windows reboot.
    - action="abort": Cancel a scheduled shutdown or restart.
    """
    if action == "sleep":
        delay = max(1, min(int(delay_seconds), 10)) if delay_seconds != 60 else 2
        pid = _trigger_system_sleep(delay)
        return {"action": "sleep", "status": "scheduled", "delay_seconds": delay, "pid": pid}

    elif action == "shutdown":
        res = subprocess.run(["shutdown.exe", "/s", "/t", str(delay_seconds), "/c", "Shutdown requested remotely from Aether via FastMCP"], capture_output=True, text=True)
        return {"action": "shutdown", "delay_seconds": delay_seconds, "returncode": res.returncode, "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}

    elif action == "restart":
        res = subprocess.run(["shutdown.exe", "/r", "/t", str(delay_seconds), "/c", "Reboot requested remotely from Aether via FastMCP"], capture_output=True, text=True)
        return {"action": "restart", "delay_seconds": delay_seconds, "returncode": res.returncode, "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}

    elif action == "abort":
        res = subprocess.run(["shutdown.exe", "/a"], capture_output=True, text=True)
        return {"action": "abort", "returncode": res.returncode, "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}

    return {"error": f"Unknown action '{action}'. Use 'sleep', 'shutdown', 'restart', or 'abort'."}


@mcp.tool()
def enforcer_watchdog_config(
    enabled: bool | None = None,
    idle_minutes: int | None = None,
    sleep_plan: str | None = None,
    nightly_sleep_enabled: bool | None = None,
    nightly_sleep_hour: int | None = None,
    nightly_sleep_minute: int | None = None,
    nightly_sleep_window_minutes: int | None = None,
) -> dict[str, Any]:
    """
    Configure or inspect the Enforcer MCP inactivity watchdog and nightly sleep curfew.
    When enabled, switches to `sleep_plan` if no FastMCP requests arrive for `idle_minutes`.
    """
    global _WATCHDOG_CONFIG
    if enabled is not None:
        _WATCHDOG_CONFIG["enabled"] = enabled
    if idle_minutes is not None and idle_minutes > 0:
        _WATCHDOG_CONFIG["idle_timeout_seconds"] = idle_minutes * 60
    if nightly_sleep_enabled is not None:
        _WATCHDOG_CONFIG["nightly_sleep_enabled"] = nightly_sleep_enabled
    if nightly_sleep_hour is not None and 0 <= nightly_sleep_hour <= 23:
        _WATCHDOG_CONFIG["nightly_sleep_hour"] = nightly_sleep_hour
    if nightly_sleep_minute is not None and 0 <= nightly_sleep_minute <= 59:
        _WATCHDOG_CONFIG["nightly_sleep_minute"] = nightly_sleep_minute
    if nightly_sleep_window_minutes is not None and 1 <= nightly_sleep_window_minutes <= 60:
        _WATCHDOG_CONFIG["nightly_sleep_window_minutes"] = nightly_sleep_window_minutes
    if sleep_plan is not None:
        plans = _get_powerplans()
        target = None
        q = sleep_plan.lower().strip()
        for p in plans:
            if q == p["guid"].lower() or q == p["name"].lower() or q in p["name"].lower():
                target = p
                break
        if target:
            _WATCHDOG_CONFIG["sleep_plan_guid"] = target["guid"]
            _WATCHDOG_CONFIG["sleep_plan_name"] = target["name"]
        else:
            return {"error": f"Could not find power plan matching '{sleep_plan}'", "config": _WATCHDOG_CONFIG}

    idle_seconds_current = round(time.time() - _LAST_ACTIVITY_TIME, 1)
    return {
        "watchdog_config": {
            "enabled": _WATCHDOG_CONFIG["enabled"],
            "idle_timeout_minutes": _WATCHDOG_CONFIG["idle_timeout_seconds"] / 60,
            "sleep_plan_name": _WATCHDOG_CONFIG["sleep_plan_name"],
            "sleep_plan_guid": _WATCHDOG_CONFIG["sleep_plan_guid"],
            "nightly_sleep_enabled": _WATCHDOG_CONFIG["nightly_sleep_enabled"],
            "nightly_sleep_time": f"{_WATCHDOG_CONFIG['nightly_sleep_hour']:02d}:{_WATCHDOG_CONFIG['nightly_sleep_minute']:02d}",
            "nightly_sleep_window_minutes": _WATCHDOG_CONFIG["nightly_sleep_window_minutes"],
            "last_nightly_sleep_date": _LAST_NIGHTLY_SLEEP_DATE,
            "one_shot_sleep_time": (
                f"{_ONE_SHOT_SLEEP_OVERRIDE['hour']:02d}:{_ONE_SHOT_SLEEP_OVERRIDE['minute']:02d}"
                if _ONE_SHOT_SLEEP_OVERRIDE
                else None
            ),
        },
        "seconds_since_last_activity": idle_seconds_current,
    }


@mcp.tool()
def enforcer_sleep_override_once(time_hhmm: str = "", clear: bool = False) -> dict[str, Any]:
    """
    Arm a one-shot sleep override at `time_hhmm` (24-hour 'HH:MM', e.g. '22:15').
    Fires once within the configured window, switches to Balanced, suspends Enforcer,
    and auto-clears itself while leaving the recurring 02:00 curfew unchanged.
    Pass `clear=True` (or `time_hhmm='clear'`) to disarm, or omit both to inspect.
    """
    global _ONE_SHOT_SLEEP_OVERRIDE
    nightly_str = f"{_WATCHDOG_CONFIG['nightly_sleep_hour']:02d}:{_WATCHDOG_CONFIG['nightly_sleep_minute']:02d}"
    raw = (time_hhmm or "").strip()

    if clear or raw.lower() in ("none", "clear", "off"):
        _ONE_SHOT_SLEEP_OVERRIDE = None
        return {
            "status": "cleared",
            "one_shot_sleep_time": None,
            "nightly_sleep_time": nightly_str,
        }

    if not raw:
        current = (
            f"{_ONE_SHOT_SLEEP_OVERRIDE['hour']:02d}:{_ONE_SHOT_SLEEP_OVERRIDE['minute']:02d}"
            if _ONE_SHOT_SLEEP_OVERRIDE
            else None
        )
        return {
            "one_shot_sleep_time": current,
            "nightly_sleep_time": nightly_str,
        }

    m = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if not m:
        return {"error": f"Invalid time '{time_hhmm}'. Expected 24-hour 'HH:MM' (e.g. '22:15')."}

    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return {"error": f"Invalid time '{time_hhmm}'. Hour must be 0-23 and minute 0-59."}

    window_m = max(1, int(_WATCHDOG_CONFIG.get("nightly_sleep_window_minutes", 5)))
    _ONE_SHOT_SLEEP_OVERRIDE = {
        "hour": hour,
        "minute": minute,
        "window_minutes": window_m,
    }
    return {
        "status": "armed",
        "one_shot_sleep_time": f"{hour:02d}:{minute:02d}",
        "window_minutes": window_m,
        "nightly_sleep_time": nightly_str,
        "note": "Fires once and auto-clears; recurring nightly curfew remains unchanged.",
    }


_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_KEEP_AWAKE_SECONDS = 7200  # 2 hours from last MCP request
_PERF_PLAN_GUID = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"      # Hoge prestaties (High Performance)
_BALANCED_PLAN_GUID = "381b4222-f694-41f0-9685-ff5bb260df2e"  # Gebalanceerd (Balanced)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _has_active_robocopy() -> bool:
    """Return True if any robocopy.exe process is currently running on Windows."""
    if sys.platform != "win32":
        return False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq robocopy.exe", "/NH"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=_NO_WINDOW,
        )
        return "robocopy.exe" in out.lower()
    except Exception:
        return False


def _ensure_powerplan(target_guid: str, reason: str = "") -> None:
    """Switch Windows active power scheme to ``target_guid`` if not already active."""
    if sys.platform != "win32" or not target_guid:
        return
    try:
        plans = _get_powerplans()
        active = next((p for p in plans if p["is_active"]), None)
        if active and active["guid"].lower() != target_guid.lower():
            logger.info("[Watchdog] Switching powerplan to %s (%s)", target_guid, reason)
            subprocess.run(
                ["powercfg", "/setactive", target_guid],
                capture_output=True,
                text=True,
                creationflags=_NO_WINDOW,
            )
    except Exception:
        pass


def _is_one_shot_sleep_due(now: datetime.datetime | None = None) -> bool:
    """Return True if a one-shot sleep override is armed and within its trigger window."""
    if _ONE_SHOT_SLEEP_OVERRIDE is None:
        return False
    now = now or datetime.datetime.now()
    start_mins = _ONE_SHOT_SLEEP_OVERRIDE["hour"] * 60 + _ONE_SHOT_SLEEP_OVERRIDE["minute"]
    now_mins = now.hour * 60 + now.minute
    window_m = max(1, int(_ONE_SHOT_SLEEP_OVERRIDE.get("window_minutes", 5)))
    return ((now_mins - start_mins) % 1440) < window_m


def _get_curfew_date_if_due(now: datetime.datetime | None = None) -> str | None:
    """Return the curfew date string (YYYY-MM-DD) if nightly sleep is due and not yet triggered today."""
    if not _WATCHDOG_CONFIG.get("nightly_sleep_enabled", True):
        return None
    now = now or datetime.datetime.now()
    target_h = int(_WATCHDOG_CONFIG.get("nightly_sleep_hour", 2))
    target_m = int(_WATCHDOG_CONFIG.get("nightly_sleep_minute", 0))
    window_m = max(1, int(_WATCHDOG_CONFIG.get("nightly_sleep_window_minutes", 5)))

    start_mins = target_h * 60 + target_m
    now_mins = now.hour * 60 + now.minute
    elapsed = (now_mins - start_mins) % 1440
    if elapsed >= window_m:
        return None

    curfew_date = (now - datetime.timedelta(minutes=elapsed)).date().isoformat()
    if _LAST_NIGHTLY_SLEEP_DATE == curfew_date:
        return None
    return curfew_date


def _watchdog_loop() -> None:
    global _LAST_NIGHTLY_SLEEP_DATE, _ONE_SHOT_SLEEP_OVERRIDE
    while True:
        try:
            if _ONE_SHOT_SLEEP_OVERRIDE is not None:
                if _is_one_shot_sleep_due():
                    scheduled = f"{_ONE_SHOT_SLEEP_OVERRIDE['hour']:02d}:{_ONE_SHOT_SLEEP_OVERRIDE['minute']:02d}"
                    _ONE_SHOT_SLEEP_OVERRIDE = None  # blanks immediately on execution
                    logger.info(
                        "[Watchdog] One-shot sleep override reached (%s). Switching to Balanced and suspending Enforcer.",
                        scheduled,
                    )
                    _ensure_powerplan(_BALANCED_PLAN_GUID, "one-shot sleep override")
                    _trigger_system_sleep(delay_seconds=2)
                    time.sleep(_WATCHDOG_POLL_SECONDS)
                    continue
            else:
                curfew_date = _get_curfew_date_if_due()
                if curfew_date is not None:
                    _LAST_NIGHTLY_SLEEP_DATE = curfew_date
                    logger.info(
                        "[Watchdog] Nightly sleep curfew reached (%s). Switching to Balanced and suspending Enforcer.",
                        curfew_date,
                    )
                    _ensure_powerplan(_BALANCED_PLAN_GUID, "nightly curfew sleep")
                    _trigger_system_sleep(delay_seconds=2)
                    time.sleep(_WATCHDOG_POLL_SECONDS)
                    continue

            idle = time.time() - _LAST_ACTIVITY_TIME
            if idle < _KEEP_AWAKE_SECONDS or _has_active_robocopy():
                _ensure_powerplan(_PERF_PLAN_GUID, "active MCP/robocopy keep-awake")
            else:
                idle_guid = _WATCHDOG_CONFIG.get("sleep_plan_guid") or _BALANCED_PLAN_GUID
                _ensure_powerplan(idle_guid, f"idle {idle:.0f}s >= {_KEEP_AWAKE_SECONDS}s")

            time.sleep(_WATCHDOG_POLL_SECONDS)
            if not _WATCHDOG_CONFIG.get("enabled"):
                continue
            timeout = _WATCHDOG_CONFIG.get("idle_timeout_seconds", 900)
            target_guid = _WATCHDOG_CONFIG.get("sleep_plan_guid")
            if not target_guid:
                continue

            idle = time.time() - _LAST_ACTIVITY_TIME
            if idle >= timeout and not _has_active_robocopy():
                _ensure_powerplan(target_guid, f"watchdog timeout {idle:.0f}s >= {timeout}s")
        except Exception:
            pass


_watchdog_thread = threading.Thread(target=_watchdog_loop, daemon=True)
_watchdog_thread.start()


@mcp.tool()
def kb_resolve_volume(
    series_title: str = "",
    title: str = "",
    year: int | None = None,
    issue_number: int | None = None,
    issue: int | None = None,
    publisher: str = "marvel",
) -> dict[str, Any]:
    """
    Resolve canonical volume (vN), publication year bounds, issue count,
    and master archive (`comics.db`) continuity for a Marvel or DC series title on Enforcer.
    `publisher` must be `"marvel"` or `"dc"`. Accepts either `series_title` or `title`
    (and `issue_number` or `issue`).
    """
    pub = _norm_publisher(publisher)
    cache = _ensure_kb_cache(pub)
    series_title = (series_title or title or "").strip()
    if issue_number is None and issue is not None:
        issue_number = issue
    norm = _norm_title(series_title)
    norm_no_the = _norm_title(re.sub(r"^the\s+", "", series_title, flags=re.I))

    candidates = list(cache["volumes_by_title"].get(norm, []))
    if norm_no_the != norm:
        for c in cache["volumes_by_title"].get(norm_no_the, []):
            if c not in candidates:
                candidates.append(c)

    candidates.sort(key=lambda x: (x.get("volume_number") or 0, x.get("start_year") or 0))

    filtered = candidates
    if year is not None:
        year_matches = [
            c for c in candidates
            if (c.get("start_year") or 0) - 1 <= year <= (c.get("end_year") or 9999) + 1
        ]
        if year_matches:
            filtered = year_matches

    if issue_number is not None and len(filtered) > 1:
        iss_matches = [
            c for c in filtered
            if (c.get("issue_count") or 999) + 2 >= issue_number
        ]
        if iss_matches:
            filtered = iss_matches

    master_runs = []
    if os.path.exists(COMICS_DB_PATH):
        try:
            conn = sqlite3.connect(f"file:{COMICS_DB_PATH}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT volume, MIN(issue_number) AS min_iss, MAX(issue_number) AS max_iss, "
                "MIN(year) AS min_yr, MAX(year) AS max_yr, COUNT(*) AS cnt "
                "FROM comics WHERE LOWER(series_title) = LOWER(?) GROUP BY volume ORDER BY volume",
                (series_title.strip(),),
            ).fetchall()
            master_runs = [dict(r) for r in rows]
            conn.close()
        except Exception as e:
            master_runs = [{"error": str(e)}]

    return {
        "publisher": pub,
        "query_series": series_title,
        "query_year": year,
        "query_issue": issue_number,
        "best_matches": filtered[:10],
        "all_kb_volumes_count": len(candidates),
        "comics_db_runs": master_runs,
    }


@mcp.tool()
def kb_resolve_tpb(
    search_title: str = "",
    title: str = "",
    series_title: str = "",
    year: int | None = None,
    publisher: str = "marvel",
) -> dict[str, Any]:
    """
    Query `issue_continuity.reprint_of_json` in `marvel_kb.db` or `dc_kb.db`
    to find exact collected issues, contiguous vs. non-contiguous ranges, and parent volumes.
    `publisher` must be `"marvel"` or `"dc"`. Accepts `search_title`, `title`, or `series_title`.
    """
    pub = _norm_publisher(publisher)
    cache = _ensure_kb_cache(pub)
    search_title = (search_title or title or series_title or "").strip()
    tokens = [t for t in _norm_title(search_title).split() if t not in {"tpb", "vol", "v", "the", "of", "and"}]
    matches = []
    for k, rows in cache["reprints_by_title"].items():
        if all(tok in k for tok in tokens):
            for r in rows:
                ry_raw = r.get("year")
                ry = int(ry_raw) if str(ry_raw or "").isdigit() else None
                if year is None or ry is None or abs(ry - year) <= 2:
                    reprints = json.loads(r["reprint_of_json"] or "[]")
                    matches.append({
                        "title": r["title"],
                        "series_title": r.get("series"),
                        "volume_number": r.get("volume"),
                        "issue_number": r.get("issue"),
                        "release_year": ry,
                        "release_date": r.get("release_date"),
                        "collected_issues": reprints,
                    })
    matches.sort(key=lambda x: (int(x.get("release_year") or 0), x.get("title") or ""))
    return {
        "publisher": pub,
        "query": search_title,
        "year": year,
        "match_count": len(matches),
        "matches": matches[:20],
    }


@mcp.tool()
def kb_hybrid_search(query: str, top_k: int = 5, publisher: str = "marvel") -> dict[str, Any]:
    """Run hybrid FTS5 lexical + BGE/nomic dense vector search against Enforcer's `marvel_kb.db` or `dc_kb.db`."""
    pub = _norm_publisher(publisher)
    cache = _KB_CACHES[pub]
    paths = _KB_PATHS[pub]
    if cache["rag_instance"] is None:
        if pub == "dc":
            from src.dc_rag import DCRAG  # type: ignore
            cache["rag_instance"] = DCRAG(db_path=paths["db"], vectors_path=paths["vectors"])
        else:
            from src.marvel_rag import MarvelRAG  # type: ignore
            cache["rag_instance"] = MarvelRAG(db_path=paths["db"], vectors_path=paths["vectors"])
    rag = cache["rag_instance"]
    chunks = rag.retrieve(query=query, top_k=top_k)
    results = [
        {
            "chunk_id": c.chunk_id,
            "page_id": c.page_id,
            "title": c.title,
            "universe": c.universe,
            "template_type": c.template_type,
            "section": c.section,
            "display_text": c.display_text,
            "score": c.score,
            "retrieval_source": c.retrieval_source,
        }
        for c in chunks
    ]
    return {"publisher": pub, "query": query, "results": results}


@mcp.tool()
def marvel_resolve_volume(
    series_title: str = "",
    title: str = "",
    year: int | None = None,
    issue_number: int | None = None,
    issue: int | None = None,
) -> dict[str, Any]:
    """Backwards-compatible Marvel wrapper around `kb_resolve_volume(publisher='marvel', ...)`."""
    return kb_resolve_volume(
        series_title=series_title,
        title=title,
        year=year,
        issue_number=issue_number,
        issue=issue,
        publisher="marvel",
    )


@mcp.tool()
def marvel_resolve_tpb(
    search_title: str = "",
    title: str = "",
    series_title: str = "",
    year: int | None = None,
) -> dict[str, Any]:
    """Backwards-compatible Marvel wrapper around `kb_resolve_tpb(publisher='marvel', ...)`."""
    return kb_resolve_tpb(
        search_title=search_title,
        title=title,
        series_title=series_title,
        year=year,
        publisher="marvel",
    )


@mcp.tool()
def marvel_hybrid_search(query: str, top_k: int = 5) -> dict[str, Any]:
    """Backwards-compatible Marvel wrapper around `kb_hybrid_search(publisher='marvel', ...)`."""
    return kb_hybrid_search(query=query, top_k=top_k, publisher="marvel")


@mcp.tool()
def enforcer_inspect_archive(file_path: str) -> dict[str, Any]:
    """
    Fast, read-only inspection of a `.cbz` or `.cbr` archive on `S:\\Agile Comic Tracker`.
    Reads `.cbz` Central Directory TOC (`< 2 ms`) without extracting bytes or transferring over SMB.
    """
    full_path = file_path if os.path.isabs(file_path) else os.path.join(STAGING_ROOT, file_path)
    if not os.path.exists(full_path):
        return {"exists": False, "path": full_path}

    size_bytes = os.path.getsize(full_path)
    size_mb = round(size_bytes / (1024 * 1024), 2)
    ext = os.path.splitext(full_path)[1].lower()
    pages = None
    mode = "SIZE_EST"
    sample_entries: list[str] = []

    if ext == ".cbz":
        try:
            with zipfile.ZipFile(full_path, "r") as zf:
                names = zf.namelist()
                imgs = [n for n in names if re.search(r"\.(jpg|jpeg|png|webp|gif)$", n, re.I)]
                pages = len(imgs)
                mode = "CBZ_TOC"
                sample_entries = imgs[:5]
        except Exception:
            pages = max(1, round(size_mb / 1.65))
    else:
        pages = max(1, round(size_mb / 1.65))

    classification = "SINGLE_ISSUE"
    if pages < 5 or size_mb < 3.0:
        classification = "COVER_ONLY_ARCHIVE"
    elif pages > 400 or size_mb > 450.0:
        classification = "OMNIBUS_OR_ANTHOLOGY_BRICK"
    elif pages >= 80 or size_mb >= 85.0:
        classification = "TPB_OR_COLLECTION"

    return {
        "exists": True,
        "path": full_path,
        "filename": os.path.basename(full_path),
        "size_mb": size_mb,
        "pages": pages,
        "page_count_mode": mode,
        "classification": classification,
        "sample_entries": sample_entries,
    }


@mcp.tool()
def enforcer_list_staging(
    subfolder: str = "Marvel",
    filter_substring: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """List folders and files inside `S:\\Agile Comic Tracker\\<subfolder>` with fast metadata."""
    target_dir = os.path.join(STAGING_ROOT, subfolder)
    if not os.path.exists(target_dir):
        return {"exists": False, "target_dir": target_dir}

    entries = sorted(os.listdir(target_dir))
    if filter_substring:
        q = filter_substring.lower()
        entries = [e for e in entries if q in e.lower()]

    items = []
    for name in entries[:limit]:
        fp = os.path.join(target_dir, name)
        is_dir = os.path.isdir(fp)
        info: dict[str, Any] = {"name": name, "is_dir": is_dir}
        if is_dir:
            try:
                children = [c for c in os.listdir(fp) if c.lower().endswith((".cbz", ".cbr"))]
                info["comic_file_count"] = len(children)
            except Exception:
                info["comic_file_count"] = 0
        else:
            info["size_mb"] = round(os.path.getsize(fp) / (1024 * 1024), 2)
        items.append(info)

    return {
        "target_dir": target_dir,
        "total_matching": len(entries),
        "returned": len(items),
        "items": items,
    }


@mcp.tool()
def enforcer_sql_query(database: str = "marvel_kb", sql_query: str = "SELECT * FROM volume_summaries LIMIT 10") -> dict[str, Any]:
    """
    Execute a strictly READ-ONLY SQLite SELECT query on Enforcer's local `marvel_kb` (`marvel_kb.db`),
    `dc_kb` (`dc_kb.db`), or `comics` (`comics.db`) database.
    """
    q_strip = sql_query.strip()
    if not re.match(r"^(SELECT|WITH|PRAGMA)\b", q_strip, re.I):
        return {"error": "Only read-only SELECT / WITH / PRAGMA queries are permitted."}

    db_low = database.lower()
    if db_low in ("marvel_kb", "kb", "marvel"):
        db_target = KB_DB_PATH
    elif db_low in ("dc_kb", "dc"):
        db_target = DC_KB_DB_PATH
    else:
        db_target = COMICS_DB_PATH
    if not os.path.exists(db_target):
        return {"error": f"Database not found: {db_target}"}

    try:
        conn = sqlite3.connect(f"file:{db_target}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(q_strip).fetchmany(250)
        data = [dict(r) for r in rows]
        conn.close()
        return {"database": database, "row_count": len(data), "rows": data}
    except Exception as e:
        return {"database": database, "error": str(e)}


@mcp.tool()
def enforcer_batch_audit_files(
    subfolder: str = "Marvel",
    limit: int = 50,
    offset: int = 0,
    filter_substring: str = "",
    exclude_omnibus_epic: bool = True,
) -> dict[str, Any]:
    """
    High-speed local archival pre-enrichment on Enforcer (zero API cost).
    Scans up to `limit` comic files in `S:\\Agile Comic Tracker\\<subfolder>`, computes `.cbz` TOC
    page counts (`< 2 ms/file`), parses with `act-tracker`'s `parser.py`, and attaches matching
    `marvel_kb.db` volumes, `reprint_of_json` TPB contents, and `comics.db` master runs so
    Clio on Aether (running on your Google AI Pro subscription) can audit & propose renames directly!
    """
    pub = "dc" if subfolder.strip().lower() == "dc" else "marvel"
    _ensure_kb_cache(pub)
    from src.core.parser import parse_incoming_file  # type: ignore
    from src.core.rename_cleaner import scrub_release_groups  # type: ignore

    target_dir = os.path.join(STAGING_ROOT, subfolder)
    if not os.path.exists(target_dir):
        return {"exists": False, "target_dir": target_dir}

    candidates: list[tuple[str, str, str]] = []
    for root, _dirs, files in os.walk(target_dir):
        rel_folder = os.path.relpath(root, target_dir)
        parent_label = f"[Root: {subfolder}]" if rel_folder == "." else rel_folder
        for fn in sorted(files):
            ext = os.path.splitext(fn)[1].lower()
            if ext not in (".cbz", ".cbr"):
                continue
            fn_low = fn.lower()
            if exclude_omnibus_epic and any(k in fn_low for k in ("omnibus", "epic collection", "masterworks")):
                continue
            if filter_substring and filter_substring.lower() not in f"{parent_label}/{fn}".lower():
                continue
            candidates.append((parent_label, fn, os.path.join(root, fn)))

    sliced = candidates[offset : offset + limit]
    enriched = []
    for parent_label, fn, fp in sliced:
        size_mb = round(os.path.getsize(fp) / (1024 * 1024), 2)
        pages = max(1, round(size_mb / 1.65))
        mode = "SIZE_EST"
        if fn.lower().endswith(".cbz"):
            try:
                with zipfile.ZipFile(fp, "r") as zf:
                    imgs = [n for n in zf.namelist() if re.search(r"\.(jpg|jpeg|png|webp|gif)$", n, re.I)]
                    if imgs:
                        pages = len(imgs)
                        mode = "CBZ_TOC"
            except Exception:
                pass

        parsed = parse_incoming_file(fn, target_dir, f"[{subfolder}]")
        stitle = parsed.get("series_title") or ""
        f_year = parsed.get("year")
        f_iss = parsed.get("issue_number")
        vol_info = kb_resolve_volume(stitle, year=f_year, issue_number=f_iss, publisher=pub) if stitle else {}
        tpb_info = kb_resolve_tpb(stitle or fn, year=f_year, publisher=pub) if (parsed.get("is_tpb") or pages >= 80) else {}

        enriched.append({
            "parent_folder": parent_label,
            "filename": fn,
            "scrubbed_filename": scrub_release_groups(fn),
            "size_mb": size_mb,
            "pages": pages,
            "page_mode": mode,
            "parsed": parsed,
            "kb_best_volumes": vol_info.get("best_matches", [])[:5],
            "comics_db_runs": vol_info.get("comics_db_runs", []),
            "kb_tpb_matches": tpb_info.get("matches", [])[:5],
        })

    return {
        "subfolder": subfolder,
        "total_matching_files": len(candidates),
        "offset": offset,
        "returned_count": len(enriched),
        "items": enriched,
    }


# Expose ASGI app at module level so `uvicorn` can import `"server:app"` with `reload=True`
_HOST = os.environ.get("ENFORCER_MCP_HOST", "0.0.0.0")
_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)
_mcp_starlette = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    json_response=True,
    stateless_http=True,
    transport_security=_SECURITY,
    host=_HOST,
)


def _nudge_keep_awake() -> None:
    """Reset Windows idle sleep timer on incoming MCP requests without altering power plans."""
    if sys.platform == "win32":
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_SYSTEM_REQUIRED)
        except Exception:
            pass


@mcp.tool()
def enforcer_screenshot(save_path: str = r"D:\Temp\enforcer_screen.png") -> dict[str, Any]:
    """
    Capture a live PNG screenshot of Enforcer's interactive desktop (Session 1) with an overlaid timestamp.
    Also accessible in any browser via `GET /screen` (30s auto-refresh) and `GET /screenshot.png`.
    """
    return _capture_desktop_screenshot(save_path=save_path)


STORAGE_PANE_URI = "ui://enforcer/storage-pane.html"
STORAGE_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": STORAGE_PANE_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Enforcer Storage"},
        ]
    },
}


@mcp.resource(
    STORAGE_PANE_URI,
    name="Enforcer Storage Pane",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def enforcer_storage_pane_html() -> str:
    """Self-contained MCP App HTML for the Antigravity side pane."""
    pane_path = os.path.join(MCP_ROOT, "storage_pane_app.html")
    with open(pane_path, "r", encoding="utf-8") as f:
        return f.read()


@mcp.tool(title="Enforcer Storage", meta=STORAGE_PANE_META)
async def enforcer_storage_status(force_refresh: bool = False) -> dict[str, Any]:
    """
    Return disk usage for the 4 Synology NASes, 8 attached WD USB backup drives, and Enforcer C:/D:.
    Uses a 5-minute TTL cache unless force_refresh=True. Also served at `GET /storage` and `GET /api/storage`,
    and renders as an Antigravity side-pane MCP App ("Enforcer Storage").
    """
    import asyncio
    from storage_monitor import get_storage_snapshot
    return await asyncio.to_thread(get_storage_snapshot, force_refresh=force_refresh)


def _capture_desktop_screenshot(save_path: str = r"D:\Temp\enforcer_screen.png") -> dict[str, Any]:
    """Capture Enforcer's primary/virtual screen to `save_path` with a timestamp banner using .NET System.Drawing."""
    os.makedirs(os.path.dirname(save_path) or r"D:\Temp", exist_ok=True)
    ts_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ps_script = rf"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$bounds = [System.Windows.Forms.SystemInformation]::VirtualScreen
$bmp = New-Object System.Drawing.Bitmap($bounds.Width, $bounds.Height)
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.CopyFromScreen($bounds.Location, [System.Drawing.Point]::Empty, $bounds.Size)
$font = New-Object System.Drawing.Font('Consolas', 16, [System.Drawing.FontStyle]::Bold)
$text = 'Enforcer | {ts_str}'
$sz = $g.MeasureString($text, $font)
$pad = 10
$rx = [int]($bounds.Width - $sz.Width - $pad * 2 - 16)
$ry = 16
$bgBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(200, 15, 23, 42))
$fgBrush = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 248, 250, 252))
$g.FillRectangle($bgBrush, $rx, $ry, [int]($sz.Width + $pad * 2), [int]($sz.Height + $pad))
$g.DrawString($text, $font, $fgBrush, ($rx + $pad), ($ry + [int]($pad / 2)))
$bmp.Save('{save_path.replace("'", "''")}', [System.Drawing.Imaging.ImageFormat]::Png)
$g.Dispose()
$bmp.Dispose()
"""
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=_NO_WINDOW,
    )
    if proc.returncode != 0 or not os.path.exists(save_path):
        return {
            "success": False,
            "error": proc.stderr.strip() or "Screenshot capture failed",
            "timestamp": ts_str,
        }
    return {
        "success": True,
        "path": save_path,
        "bytes": os.path.getsize(save_path),
        "timestamp": ts_str,
    }


class _AcceptHeaderNormalizer:
    """
    1. Ensures MCP clients sending only `Accept: application/json` never get 406 Not Acceptable.
    2. Logs every incoming HTTP / JSON-RPC tool call and response status to `D:\\Share\\mcp_enforcer_logs`.
    """

    def __init__(self, inner_app: Any) -> None:
        self.inner_app = inner_app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.inner_app(scope, receive, send)
            return

        path = scope.get("path", "/mcp")
        method = scope.get("method", "POST")

        if method == "GET" and path in ("/storage", "/storage/"):
            html_path = os.path.join(MCP_ROOT, "storage_dashboard.html")
            if os.path.exists(html_path):
                with open(html_path, "rb") as f:
                    body = f.read()
                await send({
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/html; charset=utf-8"),
                        (b"cache-control", b"no-store"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                })
                await send({"type": "http.response.body", "body": body})
            else:
                msg = b"storage_dashboard.html not found"
                await send({
                    "type": "http.response.start",
                    "status": 404,
                    "headers": [(b"content-type", b"text/plain"), (b"content-length", str(len(msg)).encode("ascii"))],
                })
                await send({"type": "http.response.body", "body": msg})
            return

        if method == "GET" and path == "/api/storage":
            import asyncio
            from storage_monitor import get_storage_snapshot
            qs = scope.get("query_string", b"").decode("utf-8", errors="ignore")
            force = "refresh=1" in qs or "refresh=true" in qs.lower()
            snap = await asyncio.to_thread(get_storage_snapshot, force_refresh=force)
            payload = json.dumps(snap).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": payload})
            return

        if method == "GET" and path == "/screenshot.png":
            res = _capture_desktop_screenshot()
            if res.get("success") and os.path.exists(res["path"]):
                with open(res["path"], "rb") as f:
                    data = f.read()
                await send({
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"image/png"),
                        (b"cache-control", b"no-store, no-cache, must-revalidate"),
                        (b"x-captured-at", res["timestamp"].encode("ascii")),
                        (b"content-length", str(len(data)).encode("ascii")),
                    ],
                })
                await send({"type": "http.response.body", "body": data})
            else:
                err = json.dumps(res).encode("utf-8")
                await send({
                    "type": "http.response.start",
                    "status": 500,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(err)).encode("ascii"))],
                })
                await send({"type": "http.response.body", "body": err})
            return

        if method == "GET" and path in ("/screen", "/screen/"):
            html = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Enforcer Screen Watcher</title>
<style>
  body { margin: 0; background: #0f172a; color: #e2e8f0; font-family: system-ui, -apple-system, sans-serif; display: flex; flex-direction: column; height: 100vh; }
  header { display: flex; align-items: center; justify-content: space-between; padding: 10px 18px; background: #1e293b; border-bottom: 1px solid #334155; font-size: 14px; }
  .meta { display: flex; gap: 16px; align-items: center; }
  .badge { background: #0f172a; padding: 4px 10px; border-radius: 6px; border: 1px solid #334155; font-family: monospace; }
  button { background: #2563eb; color: #fff; border: 0; padding: 6px 12px; border-radius: 6px; cursor: pointer; font-weight: 600; }
  button.secondary { background: #334155; }
  main { flex: 1; display: flex; align-items: center; justify-content: center; overflow: auto; padding: 10px; }
  img { max-width: 100%; max-height: 100%; object-fit: contain; border: 1px solid #334155; border-radius: 6px; box-shadow: 0 10px 30px rgba(0,0,0,0.45); }
</style>
</head>
<body>
<header>
  <div><strong>Enforcer Screen Watcher</strong> (192.168.178.36)</div>
  <div class="meta">
    <span class="badge" id="ts">Loading...</span>
    <span class="badge" id="cd">Next: 30s</span>
    <button onclick="refreshNow()">Refresh Now</button>
    <button class="secondary" id="toggleBtn" onclick="togglePause()">Pause</button>
  </div>
</header>
<main><img id="scr" alt="Enforcer desktop" /></main>
<script>
  const INTERVAL = 30;
  let sec = INTERVAL, paused = false;
  const img = document.getElementById('scr');
  const ts = document.getElementById('ts');
  const cd = document.getElementById('cd');
  const btn = document.getElementById('toggleBtn');
  function refreshNow() {
    const now = new Date();
    img.src = '/screenshot.png?t=' + now.getTime();
    ts.textContent = 'Updated: ' + now.toLocaleString();
    sec = INTERVAL;
    cd.textContent = paused ? 'Paused' : ('Next: ' + sec + 's');
  }
  function togglePause() {
    paused = !paused;
    btn.textContent = paused ? 'Resume' : 'Pause';
    cd.textContent = paused ? 'Paused' : ('Next: ' + sec + 's');
  }
  setInterval(() => {
    if (paused) return;
    sec -= 1;
    if (sec <= 0) refreshNow();
    else cd.textContent = 'Next: ' + sec + 's';
  }, 1000);
  refreshNow();
</script>
</body>
</html>""".encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(html)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": html})
            return

        global _LAST_ACTIVITY_TIME
        _LAST_ACTIVITY_TIME = time.time()
        _nudge_keep_awake()

        headers = list(scope.get("headers", []))
        new_headers = [(k, v) for k, v in headers if k.lower() != b"accept"]
        new_headers.append((b"accept", b"application/json, text/event-stream"))
        scope = dict(scope, headers=new_headers)

        client = scope.get("client") or ("unknown", 0)
        body_chunks: list[bytes] = []
        status_code_holder: list[int] = [0]

        async def wrapped_receive() -> dict[str, Any]:
            msg = await receive()
            if msg.get("type") == "http.request":
                body_chunks.append(msg.get("body", b""))
            return msg

        async def wrapped_send(msg: dict[str, Any]) -> None:
            if msg.get("type") == "http.response.start":
                status_code_holder[0] = msg.get("status", 0)
            await send(msg)

        try:
            await self.inner_app(scope, wrapped_receive, wrapped_send)
        except Exception:
            logger.exception("Unhandled exception on %s %s from %s:%s", method, path, client[0], client[1])
            raise
        finally:
            raw_body = b"".join(body_chunks).decode("utf-8", errors="replace")
            rpc_summary = ""
            if raw_body:
                try:
                    j = json.loads(raw_body)
                    rpc_method = j.get("method", "")
                    params = j.get("params") or {}
                    tool_name = params.get("name", "") if isinstance(params, dict) else ""
                    tool_args = params.get("arguments", {}) if isinstance(params, dict) else {}
                    rpc_summary = f" rpc={rpc_method}" + (f" tool={tool_name} args={json.dumps(tool_args)[:300]}" if tool_name else "")
                except Exception:
                    rpc_summary = f" body={raw_body[:200]}"
            logger.info(
                "%s:%s - \"%s %s\" %d%s",
                client[0],
                client[1],
                method,
                path,
                status_code_holder[0],
                rpc_summary,
            )


app = _AcceptHeaderNormalizer(_mcp_starlette)


def _terminate_existing_instances(port: int = 8765) -> None:
    """Terminates any previous mcp_enforcer instance bound to `port` before starting a new parent server."""
    my_pid = os.getpid()
    parent_pid = os.getppid()
    try:
        out = subprocess.check_output(["netstat", "-aon"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if f":{port}" in line and "LISTENING" in line:
                parts = line.split()
                if parts and parts[-1].isdigit():
                    old_pid = int(parts[-1])
                    if old_pid not in (0, my_pid, parent_pid):
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(old_pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                        )
    except Exception:
        pass


def main() -> None:
    host = _HOST
    port = int(os.environ.get("ENFORCER_MCP_PORT", "8765"))
    _terminate_existing_instances(port)
    cert_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "certs")
    cert_file = os.path.join(cert_dir, "enforcer.crt")
    key_file = os.path.join(cert_dir, "enforcer.key")

    use_tls = os.path.exists(cert_file) and os.path.exists(key_file)
    scheme = "https" if use_tls else "http"

    reload_dirs = [
        d for d in (
            MCP_ROOT,
            os.path.join(ACT_ROOT, "src"),
            os.path.join(RAG_ROOT, "src"),
        )
        if os.path.exists(d)
    ]

    print(
        f"🚀 Enforcer MCP Server (Hot-Reload Enabled) listening on "
        f"{scheme}://{host}:{port}/mcp (LAN: {scheme}://192.168.178.36:{port}/mcp)\n"
        f"👀 Watching directories for .py changes: {reload_dirs}"
    )
    uvicorn.run(
        "server:app",
        app_dir=MCP_ROOT,
        host=host,
        port=port,
        reload=True,
        reload_dirs=reload_dirs,
        reload_includes=["*.py"],
        ssl_certfile=cert_file if use_tls else None,
        ssl_keyfile=key_file if use_tls else None,
        timeout_graceful_shutdown=3,
        log_level="info",
    )


if __name__ == "__main__":
    main()
