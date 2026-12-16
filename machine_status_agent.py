"""Production PC status agent for Komax Gamma 253 (TopWin).

Reads D:\\komax\\Data:
  - XML\\MachineState.xml       -> live RUNNING / IDLE / POWER_OFF status
  - TopWin\\MachineStatistic.xml -> shift-wise MachineRunTime (seconds)
  - TraceGate\\TopWin\\TraceGates.txt -> live wire production count & pcs/hr
  - TopWin\\{GUID}.xml (QualityContainer) -> End 1 (F) & End 2 (R) CFM NG deltas

Includes full NSSM Windows service reliability (rotating logs, single-instance
lock, graceful shutdown, heartbeat, sleep/gap detection, exponential backoff,
watchdog, and --crash-after / --hang-after test flags).
Uses only Python standard library modules.
"""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
from datetime import datetime, timedelta
import getpass
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

VERSION = "1.0.0"
BASE_DIR = Path(__file__).resolve().parent
LOGS_DIR = BASE_DIR / "logs"
DATA_DIR = BASE_DIR / "data"
LOG_FILE = LOGS_DIR / "agent.log"
HEARTBEAT_FILE = DATA_DIR / "heartbeat.txt"
LAST_EXIT_FILE = DATA_DIR / "last_exit.txt"
LOCK_FILE = DATA_DIR / "agent.lock"

HEARTBEAT_FILE_INTERVAL_SEC = 60.0
DEFAULT_WATCHDOG_MINUTES = 5.0
BACKOFF_MIN_SEC = 2.0
BACKOFF_MAX_SEC = 60.0

stop_event = threading.Event()

RE_WIRE_USED = re.compile(r"<WPCS-Counter Check>\s+OnWireUsed\b")
RE_TRACE_UPTIME = re.compile(r"^\d+\.\s+(\d+(?:\.\d+)?)s\b")


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def has_console() -> bool:
    try:
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except Exception:
        return False


def is_pid_alive(pid: int) -> bool:
    """Check whether a Windows process with the given PID is currently running."""
    if pid <= 0 or pid == os.getpid():
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ctypes.GetLastError() == 5
    try:
        exit_code = ctypes.c_ulong()
        if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return exit_code.value == 259
        return False
    finally:
        kernel32.CloseHandle(handle)


def setup_logging() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("g253_agent")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler.setFormatter(formatter)
    logger.addHandler(handler)

    def handle_exception(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))

    def handle_thread_exception(args: threading.ExceptHookArgs):
        if args.exc_type is SystemExit:
            return
        logger.critical(
            "Uncaught thread exception in %s",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception
    return logger


def acquire_lock(logger: logging.Logger) -> bool:
    if LOCK_FILE.exists():
        try:
            old_pid = int(LOCK_FILE.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            old_pid = -1
        if is_pid_alive(old_pid):
            logger.error("Another instance is already running (PID %d). Exiting.", old_pid)
            return False
        logger.warning("Taking over stale lock file (old PID %d).", old_pid)
    LOCK_FILE.write_text(str(os.getpid()), encoding="utf-8")
    return True


def check_previous_run(logger: logging.Logger) -> None:
    if HEARTBEAT_FILE.exists():
        try:
            last_hb = HEARTBEAT_FILE.read_text(encoding="utf-8").strip()
            logger.info("Previous run last heartbeat: %s", last_hb)
        except OSError as exc:
            logger.warning("Could not read heartbeat.txt: %s", exc)

    clean = False
    if LAST_EXIT_FILE.exists():
        try:
            content = LAST_EXIT_FILE.read_text(encoding="utf-8").strip()
            clean = content.startswith("clean_shutdown")
        except OSError:
            clean = False
        try:
            LAST_EXIT_FILE.unlink()
        except OSError as exc:
            logger.warning("Could not delete last_exit.txt: %s", exc)

    if not clean:
        logger.warning("Previous run did not shut down cleanly (crash, kill or power loss)")


def register_signals() -> None:
    def on_signal(_signum, _frame):
        stop_event.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            signal.signal(sig, on_signal)


def check_dependencies(logger: logging.Logger) -> bool:
    required = ("json", "xml.etree.ElementTree", "urllib.request", "logging.handlers", "ctypes", "subprocess")
    for mod in required:
        try:
            __import__(mod)
        except ImportError as exc:
            logger.critical("Missing required Python module '%s': %s", mod, exc)
            return False
    return True


def load_config(config_path: Path) -> dict[str, Any]:
    resolved = config_path if config_path.is_absolute() else (BASE_DIR / config_path)
    if not resolved.exists():
        raise FileNotFoundError(f"Config file not found: {resolved}")
    with resolved.open("r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict):
        raise ValueError(f"Config must be a JSON object: {resolved}")
    missing = [k for k in ("machine_id", "server_url", "data_dir") if not str(cfg.get(k) or "").strip()]
    if missing:
        raise ValueError(f"Missing required config key(s): {', '.join(missing)}")
    return cfg


def is_process_running(process_name: str) -> bool:
    """Return True if the given Windows process name is currently running."""
    if not process_name:
        return True
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            creationflags=creationflags,
        )
        target = process_name.lower()
        return any(target in line.lower() for line in res.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        return True


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def get_prod_date_and_shift(dt_local: datetime) -> tuple[str, str]:
    """Return (YYYYMMDD prod_date, shift_id) for 06:00->06:00 production day."""
    mins = dt_local.hour * 60 + dt_local.minute
    if mins < 360:
        prod_day = (dt_local - timedelta(days=1)).strftime("%Y%m%d")
        shift_id = "C"
    elif mins < 870:
        prod_day = dt_local.strftime("%Y%m%d")
        shift_id = "A"
    elif mins < 1380:
        prod_day = dt_local.strftime("%Y%m%d")
        shift_id = "B"
    else:
        prod_day = dt_local.strftime("%Y%m%d")
        shift_id = "C"
    return prod_day, shift_id


class G253Tracker:
    """Tracks Komax Gamma 253 live state, runtime, production count & CFM errors."""

    def __init__(self, data_dir: Path, logger: logging.Logger) -> None:
        self.data_dir = data_dir
        self.logger = logger
        self.current_date: str = ""
        self.trace_offset: int = 0
        self.trace_size: int = 0
        self.log_status: str = "IDLE"
        self.state_code: int = 3
        self.state_name: str = "Ready"
        self.last_event: str = "Initialized"
        self.last_crimp_at: str | None = None
        self.last_heartbeat_at: str | None = None
        self._crimp_times: deque[datetime] = deque()
        self._quality_baselines: dict[str, tuple[int, int]] = {}  # key -> (prev_all, prev_ng)
        self.shifts: dict[str, dict[str, Any]] = self._empty_shifts()

    @staticmethod
    def _empty_shifts() -> dict[str, dict[str, Any]]:
        return {
            "A": {"production_count": 0, "runtime_seconds": 0.0, "cfm_error_f": 0, "cfm_error_r": 0},
            "B": {"production_count": 0, "runtime_seconds": 0.0, "cfm_error_f": 0, "cfm_error_r": 0},
            "C": {"production_count": 0, "runtime_seconds": 0.0, "cfm_error_f": 0, "cfm_error_r": 0},
        }

    def _state_file_for(self, prod_date_str: str) -> Path:
        return DATA_DIR / f"daily_state_{prod_date_str}.json"

    def _load_daily_state(self, prod_date_str: str) -> None:
        self.current_date = prod_date_str
        self.shifts = self._empty_shifts()
        self._crimp_times.clear()
        self._quality_baselines.clear()
        self.trace_offset = 0
        self.trace_size = 0

        sf = self._state_file_for(prod_date_str)
        loaded_prod = 0
        backfilled_done = False
        if sf.exists():
            try:
                saved = json.loads(sf.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for sid in ("A", "B", "C"):
                        if sid in saved.get("shifts", {}):
                            self.shifts[sid].update(saved["shifts"][sid])
                    self.trace_offset = int(saved.get("trace_offset", 0))
                    self.trace_size = int(saved.get("trace_size", 0))
                    self._quality_baselines = {
                        k: (int(v[0]), int(v[1]))
                        for k, v in saved.get("quality_baselines", {}).items()
                        if isinstance(v, list) and len(v) == 2
                    }
                    loaded_prod = sum(int(self.shifts[s]["production_count"]) for s in ("A", "B", "C"))
                    backfilled_done = bool(saved.get("backfilled_from_trace", False))
            except (OSError, ValueError, TypeError):
                pass

        if loaded_prod == 0 or not backfilled_done:
            saved_counts = {s: int(self.shifts[s]["production_count"]) for s in ("A", "B", "C")}
            for s in ("A", "B", "C"):
                self.shifts[s]["production_count"] = 0
            self._backfill_trace_for_day(prod_date_str)
            for s in ("A", "B", "C"):
                self.shifts[s]["production_count"] = max(
                    saved_counts[s],
                    int(self.shifts[s]["production_count"]),
                )
            self._save_daily_state()

    def _backfill_one_trace_file(self, path: Path, prod_date_str: str) -> int:
        if not path.exists():
            return 0
        try:
            st = path.stat()
            mtime_dt = datetime.fromtimestamp(st.st_mtime)
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return 0

        last_u = None
        for line in reversed(lines):
            m = RE_TRACE_UPTIME.match(line)
            if m:
                last_u = float(m.group(1))
                break
        if last_u is None:
            return 0

        session_end_u = last_u
        session_end_dt = mtime_dt
        prev_u = last_u
        prev_ev_dt = mtime_dt
        added = 0
        one_hr_ago = datetime.now() - timedelta(hours=1)
        for line in reversed(lines):
            m = RE_TRACE_UPTIME.match(line)
            if not m:
                continue
            u = float(m.group(1))
            if u > prev_u + 5.0:
                # TopWin restarted mid-day; anchor the earlier session to prev_ev_dt.
                session_end_u = u
                session_end_dt = prev_ev_dt
            prev_u = u
            ev_dt = session_end_dt - timedelta(seconds=(session_end_u - u))
            prev_ev_dt = ev_dt
            ev_prod, ev_shift = get_prod_date_and_shift(ev_dt)
            if ev_prod < prod_date_str:
                break
            if ev_prod == prod_date_str and RE_WIRE_USED.search(line):
                self.shifts[ev_shift]["production_count"] += 1
                added += 1
                if ev_dt >= one_hr_ago:
                    self._crimp_times.appendleft(ev_dt)
        return added

    def _backfill_trace_for_day(self, prod_date_str: str) -> None:
        """Reconstruct today's (06:00->06:00) OnWireUsed counts per shift on first startup."""
        trace_dir = self.data_dir / "TraceGate" / "TopWin"
        tg_back = trace_dir / "TraceGatesBack.txt"
        tg = trace_dir / "TraceGates.txt"

        if tg_back.exists():
            try:
                back_prod, _ = get_prod_date_and_shift(datetime.fromtimestamp(tg_back.stat().st_mtime))
                if back_prod >= prod_date_str:
                    self._backfill_one_trace_file(tg_back, prod_date_str)
            except OSError:
                pass

        if tg.exists():
            try:
                st = tg.stat()
                self.trace_offset = st.st_size
                self.trace_size = st.st_size
            except OSError:
                pass
            self._backfill_one_trace_file(tg, prod_date_str)

    def _save_daily_state(self) -> None:
        if not self.current_date:
            return
        sf = self._state_file_for(self.current_date)
        payload = {
            "prod_date": self.current_date,
            "backfilled_from_trace": True,
            "shifts": self.shifts,
            "trace_offset": self.trace_offset,
            "trace_size": self.trace_size,
            "quality_baselines": {k: list(v) for k, v in self._quality_baselines.items()},
        }
        try:
            sf.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def _prune_crimps(self, now_dt: datetime | None = None) -> None:
        cutoff = (now_dt or datetime.now()) - timedelta(hours=1)
        while self._crimp_times and self._crimp_times[0] < cutoff:
            self._crimp_times.popleft()

    def get_pcs_per_hr(self) -> int:
        self._prune_crimps()
        return len(self._crimp_times)

    def read_machine_state(self) -> bool:
        """Read XML\\MachineState.xml for live status."""
        ms_path = self.data_dir / "XML" / "MachineState.xml"
        if not ms_path.exists():
            return False

        prev_status = self.log_status
        try:
            root = ET.parse(ms_path).getroot()
            sw = root.find("SoftwareState")
            if sw is None:
                return False

            ms_code = int((sw.findtext("MachineState") or "0").strip())
            power_state = int((sw.findtext("PowerState") or "0").strip())

            if power_state != 2 or ms_code in (0, 1):
                self.log_status = "POWER_OFF"
                self.state_name = f"PowerOff({ms_code})"
            elif ms_code >= 3:
                self.log_status = "RUNNING"
                self.state_name = f"Running({ms_code})"
            else:
                self.log_status = "IDLE"
                self.state_name = "Ready" if ms_code == 2 else f"Idle({ms_code})"

            self.state_code = ms_code
            self.last_event = f"MachineState={ms_code}, PowerState={power_state}"
            self.last_heartbeat_at = datetime.now().isoformat(timespec="milliseconds")
        except (ET.ParseError, OSError, ValueError):
            return False

        return self.log_status != prev_status

    def read_runtime_stats(self, prod_date_str: str) -> None:
        """Read shift-wise MachineRunTime (seconds) from TopWin\\MachineStatistic.xml."""
        stat_path = self.data_dir / "TopWin" / "MachineStatistic.xml"
        if not stat_path.exists():
            return

        try:
            root = ET.parse(stat_path).getroot()
            shift_totals = {"A": 0.0, "B": 0.0, "C": 0.0}
            matched_shift = False

            for sh in root.findall("./ShiftList/Shift"):
                d = (sh.attrib.get("date") or "").strip()
                t = (sh.attrib.get("time") or "000000").strip()
                if len(d) != 8 or len(t) != 6:
                    continue
                try:
                    dt = datetime.strptime(f"{d}{t}", "%Y%m%d%H%M%S")
                except ValueError:
                    continue
                # Shift A in MachineStatistic.xml often starts a few minutes before 06:00 (e.g. 05:56:06)
                mins = dt.hour * 60 + dt.minute
                if 330 <= mins < 870:
                    p_date, sid = d, "A"
                else:
                    p_date, sid = get_prod_date_and_shift(dt)
                if p_date == prod_date_str and sid in shift_totals:
                    rt_txt = sh.findtext("MachineRunTime")
                    if rt_txt is not None:
                        shift_totals[sid] += float(rt_txt)
                        matched_shift = True

            if not matched_shift:
                # Fallback to DayList if ShiftList has no entries for prod_date_str
                for day in root.findall("./DayList/Day"):
                    if (day.attrib.get("date") or "").strip() == prod_date_str:
                        rt_txt = day.findtext("MachineRunTime")
                        if rt_txt is not None:
                            shift_totals["A"] = float(rt_txt)
                        break

            for sid in ("A", "B", "C"):
                self.shifts[sid]["runtime_seconds"] = round(shift_totals[sid], 1)
        except (ET.ParseError, OSError, ValueError):
            pass

    def poll_trace_production(self, now_dt: datetime) -> bool:
        """Tail TraceGate\\TopWin\\TraceGates.txt for new OnWireUsed production events."""
        tg = self.data_dir / "TraceGate" / "TopWin" / "TraceGates.txt"
        if not tg.exists():
            return False

        added = 0
        try:
            size = tg.stat().st_size
            if size < self.trace_offset:
                self.trace_offset = 0
            if size == self.trace_offset:
                self._prune_crimps(now_dt)
                return False

            with tg.open("rb") as fh:
                fh.seek(self.trace_offset)
                raw = fh.read()
                last_nl = raw.rfind(b"\n")
                if last_nl == -1:
                    return False
                chunk = raw[: last_nl + 1].decode("utf-8", errors="replace")
                self.trace_offset += last_nl + 1
                self.trace_size = size

            for line in chunk.splitlines():
                if RE_WIRE_USED.search(line):
                    added += 1
                    self._crimp_times.append(now_dt)
        except OSError:
            return False

        if added > 0:
            _p_date, sid = get_prod_date_and_shift(now_dt)
            self.shifts[sid]["production_count"] += added
            self.last_crimp_at = now_dt.isoformat(timespec="milliseconds")
            self._prune_crimps(now_dt)
            return True

        self._prune_crimps(now_dt)
        return False

    def poll_cfm_quality(self, now_dt: datetime) -> bool:
        """Read QualityContainer XMLs ({GUID}.xml) in TopWin\\ for End 1 (F) & End 2 (R) NG deltas."""
        topwin_dir = self.data_dir / "TopWin"
        if not topwin_dir.exists():
            return False

        changed = False
        _p_date, sid = get_prod_date_and_shift(now_dt)

        for xml_path in sorted(topwin_dir.glob("{*}.xml")):
            try:
                root = ET.parse(xml_path).getroot()
            except (ET.ParseError, OSError):
                continue
            if root.tag != "QualityContainer":
                continue

            for end_el in root.findall("./StatisticFp/LeadSet/End"):
                end_no = end_el.attrib.get("no", "")
                since_learn = end_el.find("SinceLearn")
                if since_learn is None or end_no not in ("1", "2"):
                    continue
                all_txt = since_learn.findtext("./AllValue/Count")
                good_txt = since_learn.findtext("./GoodValue/Count")
                if all_txt is None or good_txt is None:
                    continue
                try:
                    all_cnt = int(all_txt)
                    good_cnt = int(good_txt)
                except ValueError:
                    continue

                ng_cnt = max(0, all_cnt - good_cnt)
                key = f"{xml_path.stem}:End{end_no}"
                prev = self._quality_baselines.get(key)
                if prev is None:
                    self._quality_baselines[key] = (all_cnt, ng_cnt)
                    continue

                prev_all, prev_ng = prev
                if all_cnt < prev_all:
                    # Counter reset (new Learn): treat current ng_cnt as new errors
                    delta_ng = ng_cnt
                else:
                    delta_ng = max(0, ng_cnt - prev_ng)

                self._quality_baselines[key] = (all_cnt, ng_cnt)
                if delta_ng > 0:
                    field = "cfm_error_f" if end_no == "1" else "cfm_error_r"
                    self.shifts[sid][field] += delta_ng
                    changed = True

        return changed

    def poll(self, prod_date_str: str) -> bool:
        now_dt = datetime.now()
        if self.current_date != prod_date_str:
            self._load_daily_state(prod_date_str)

        st_changed = self.read_machine_state()
        self.read_runtime_stats(prod_date_str)
        prod_changed = self.poll_trace_production(now_dt)
        cfm_changed = self.poll_cfm_quality(now_dt)
        if prod_changed or cfm_changed:
            self._save_daily_state()
        return st_changed or prod_changed or cfm_changed


def post_status(server_url: str, payload: dict[str, Any], timeout: float) -> tuple[bool, str | None]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        server_url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return True, None
            return False, f"HTTP {resp.status}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, str(exc)


def build_payload(
    cfg: dict[str, Any],
    tracker: G253Tracker,
    proc_running: bool,
    date_str: str,
) -> dict[str, Any]:
    require_proc = bool(cfg.get("require_process", False))
    if require_proc and not proc_running:
        effective_status = "POWER_OFF"
        state_code = 1
        state_name = "ProcessNotRunning"
    else:
        effective_status = tracker.log_status
        state_code = tracker.state_code
        state_name = tracker.state_name

    shifts = tracker.shifts
    runtime_sec = round(sum(s["runtime_seconds"] for s in shifts.values()), 1)
    prod_day_total = sum(s["production_count"] for s in shifts.values())
    err_f_total = sum(s["cfm_error_f"] for s in shifts.values())
    err_r_total = sum(s["cfm_error_r"] for s in shifts.values())

    return {
        "machine_id": cfg["machine_id"],
        "machine_name": cfg.get("machine_name", cfg["machine_id"]),
        "status": effective_status,
        "state_code": state_code,
        "state_name": state_name,
        "pcs_per_hr": tracker.get_pcs_per_hr(),
        "production_count_today": prod_day_total,
        "runtime_seconds_today": runtime_sec,
        "runtime_formatted_today": format_duration(runtime_sec),
        "prod_date": f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}",
        "shifts": shifts,
        "cfm_f": {"error_count": err_f_total, "wave_records": 0, "last_value": None, "last_time": None},
        "cfm_r": {"error_count": err_r_total, "wave_records": 0, "last_value": None, "last_time": None},
        "cfm_error_total_today": err_f_total + err_r_total,
        "process_running": proc_running,
        "cfm_connected": effective_status != "POWER_OFF",
        "last_crimp_at": tracker.last_crimp_at or tracker.last_heartbeat_at,
        "last_heartbeat_at": tracker.last_heartbeat_at,
        "last_event": tracker.last_event,
        "log_file": "MachineState.xml",
        "timestamp": datetime.now().isoformat(timespec="milliseconds"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Production PC Komax Gamma 253 status agent")
    parser.add_argument("--config", default=str(BASE_DIR / "config.json"), help="Path to config.json")
    parser.add_argument("--date", default=None, help="Override YYYYMMDD production date")
    parser.add_argument("--once", action="store_true", help="Read current data, send once, and exit")
    parser.add_argument("--crash-after", type=float, default=None, help="Simulated crash after N seconds")
    parser.add_argument("--hang-after", type=float, default=None, help="Simulated hang after N seconds")
    args = parser.parse_args()

    logger = setup_logging()
    register_signals()

    py_ver = " ".join(sys.version.splitlines())
    logger.info(
        "Startup | version=%s | pid=%d | exe=%s | python=%s | cwd=%s | user=%s | console=%s",
        VERSION, os.getpid(), sys.executable, py_ver, os.getcwd(), getpass.getuser(), has_console(),
    )

    if not check_dependencies(logger):
        return 1
    if not acquire_lock(logger):
        return 1
    check_previous_run(logger)

    try:
        cfg = load_config(Path(args.config))
    except (OSError, ValueError) as exc:
        logger.critical("Fatal config error: %s", exc)
        if LOCK_FILE.exists():
            try:
                if LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    LOCK_FILE.unlink()
            except OSError:
                pass
        return 1

    data_dir = Path(cfg["data_dir"])
    server_url = cfg["server_url"]
    process_name = cfg.get("process_name", "MIControllerSS_SWL.exe")
    poll_sec = max(0.2, float(cfg.get("poll_interval_sec", 1.0)))
    heartbeat_sec = max(0.5, float(cfg.get("heartbeat_interval_sec", 2.0)))
    timeout_sec = max(1.0, float(cfg.get("request_timeout_sec", 3.0)))
    watchdog_sec = max(30.0, float(cfg.get("watchdog_minutes", DEFAULT_WATCHDOG_MINUTES)) * 60.0)
    gap_threshold_sec = max(3.0 * poll_sec, 10.0)

    tracker = G253Tracker(data_dir, logger)
    last_sent_at = 0.0
    last_hb_file_wall = 0.0
    last_effective_status: str | None = None
    network_ok: bool | None = None
    backoff_sec = BACKOFF_MIN_SEC
    next_retry_mono = 0.0

    start_wall = time.time()
    last_progress_mono = time.monotonic()
    last_sleep_end_wall: float | None = None
    tick = 0
    hanging = False

    def watchdog_loop() -> None:
        while not stop_event.wait(10.0):
            stalled = time.monotonic() - last_progress_mono
            if stalled > watchdog_sec:
                logger.critical(
                    "Watchdog timeout: no main loop progress for %.1fs (limit %.1fs); exiting for restart",
                    stalled, watchdog_sec,
                )
                os._exit(1)

    threading.Thread(target=watchdog_loop, name="watchdog", daemon=True).start()
    logger.info("Configured machine_id=%s | server_url=%s | data_dir=%s", cfg["machine_id"], server_url, data_dir)

    try:
        while not stop_event.is_set():
            now_wall = time.time()
            uptime = now_wall - start_wall

            if args.crash_after is not None and uptime >= args.crash_after:
                logger.error("Simulated crash triggered after %.1fs (--crash-after)", uptime)
                return 1
            if args.hang_after is not None and uptime >= args.hang_after and not hanging:
                hanging = True
                logger.warning("Simulated hang triggered after %.1fs (--hang-after); stopping ticks", uptime)

            if not hanging:
                try:
                    tick += 1
                    if last_sleep_end_wall is not None:
                        gap = now_wall - last_sleep_end_wall
                        if gap > gap_threshold_sec:
                            logger.warning("Gap detected: %.1fs since last tick (possible sleep/hibernate/freeze)", gap)
                            last_sent_at = 0.0
                            next_retry_mono = 0.0
                            backoff_sec = BACKOFF_MIN_SEC

                    date_str = args.date or get_prod_date_and_shift(datetime.now())[0]
                    state_changed = tracker.poll(date_str)
                    proc_running = is_process_running(process_name)
                    payload = build_payload(cfg, tracker, proc_running, date_str)

                    now_mono = time.monotonic()
                    status_flipped = payload["status"] != last_effective_status
                    should_send = state_changed or status_flipped or (now_mono - last_sent_at >= heartbeat_sec)

                    if should_send and now_mono >= next_retry_mono:
                        ok, err_msg = post_status(server_url, payload, timeout_sec)
                        last_sent_at = now_mono
                        if ok:
                            if network_ok is not True:
                                logger.info("network OK (%s)", server_url)
                                network_ok = True
                            backoff_sec = BACKOFF_MIN_SEC
                            next_retry_mono = 0.0
                            if state_changed or status_flipped or tick == 1:
                                logger.info(
                                    "%s -> %s (%s) | Prod=%s pcs/hr=%s Run=%s Err(F/R)=%s/%s",
                                    payload["machine_id"],
                                    payload["status"],
                                    payload["state_name"],
                                    payload["production_count_today"],
                                    payload["pcs_per_hr"],
                                    payload["runtime_formatted_today"],
                                    payload["cfm_f"]["error_count"],
                                    payload["cfm_r"]["error_count"],
                                )
                            last_effective_status = payload["status"]
                        else:
                            if network_ok is not False:
                                logger.warning("network DOWN (%s): %s", server_url, err_msg)
                                network_ok = False
                            wait_s = min(BACKOFF_MAX_SEC, backoff_sec * random.uniform(0.8, 1.2))
                            next_retry_mono = now_mono + wait_s
                            backoff_sec = min(BACKOFF_MAX_SEC, backoff_sec * 2.0)

                    if now_wall - last_hb_file_wall >= HEARTBEAT_FILE_INTERVAL_SEC or tick == 1:
                        last_hb_file_wall = now_wall
                        HEARTBEAT_FILE.write_text(
                            f"{now_str()} | tick={tick} | status={payload['status']} | prod={payload['production_count_today']} | cfm={payload['cfm_error_total_today']}\n",
                            encoding="utf-8",
                        )

                    last_progress_mono = time.monotonic()
                except Exception:
                    logger.exception("Unhandled error in main loop iteration")
                    last_progress_mono = time.monotonic()

            if args.once:
                break
            last_sleep_end_wall = time.time()
            stop_event.wait(poll_sec)

        if stop_event.is_set():
            logger.info("Shutdown signal received")
            tracker._save_daily_state()
            LAST_EXIT_FILE.write_text(f"clean_shutdown | {now_str()}\n", encoding="utf-8")
            logger.info("Stopped cleanly")
        return 0
    finally:
        if LOCK_FILE.exists():
            try:
                if LOCK_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    LOCK_FILE.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
