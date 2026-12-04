"""Runs a replay in ONE background Blender process, under a memory and time watchdog.

Source-only: this module starts a program, so it is left out of the add-on
zip (build_zip.SOURCE_ONLY); inside Blender use the Replay Session panel.

Safety rules, in the order they are applied:

1. The computer's memory use is measured first; above the limit (85% by
   default), or when it cannot be measured, nothing is started.
2. The Blender path must be a Blender executable, not ``blender-launcher``
   (on Windows the launcher starts a second process the watchdog would not
   own).
3. Blender runs with ``-b --factory-startup --disable-autoexec -noaudio``
   and a fresh temporary profile (user config, scripts, data files and
   extensions folders), so no installed add-on, startup file or saved
   preference is loaded and nothing in the user's profile is written.
4. The watchdog measures only the process it started (private memory on
   Windows, resident plus swapped memory on Linux) and kills only that
   process, when it passes the memory limit (4096 MB by default) or the time
   limit (300 s by default). No other process is looked at or touched.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

SUMMARY_PREFIX = "TESSERA_REPLAY_SUMMARY "
RUNNER = Path(__file__).resolve().with_name("blender_runner.py")
PACKAGE_ROOT = Path(__file__).resolve().parent.parent

EXIT_MATCHED, EXIT_DIVERGED, EXIT_REFUSED, EXIT_TIMEOUT, EXIT_MEMORY, EXIT_ERROR = 0, 1, 2, 3, 4, 5
DEFAULT_TIMEOUT = 300.0
DEFAULT_MAX_MEMORY_MB = 4096
DEFAULT_MAX_SYSTEM_RAM_PERCENT = 85.0


class LaunchRefused(Exception):
    """Nothing was started; the message says why."""


# ------------------------------------------------------------------ memory

def system_ram_percent():
    """Percent of physical memory in use, or None when it cannot be measured."""
    if sys.platform == "win32":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) or not status.ullTotalPhys:
            return None
        return 100.0 * (status.ullTotalPhys - status.ullAvailPhys) / status.ullTotalPhys
    try:
        fields = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, _, rest = line.partition(":")
            fields[key] = int(rest.split()[0])
        total, available = fields["MemTotal"], fields["MemAvailable"]
    except (OSError, KeyError, ValueError, IndexError):
        return None
    return 100.0 * (total - available) / total if total else None


def _windows_private_mb(handle):
    import ctypes
    from ctypes import wintypes

    class COUNTERS(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t)]

    counters = COUNTERS()
    counters.cb = ctypes.sizeof(COUNTERS)
    function = ctypes.windll.kernel32.K32GetProcessMemoryInfo
    function.argtypes = [wintypes.HANDLE, ctypes.POINTER(COUNTERS), wintypes.DWORD]
    if not function(wintypes.HANDLE(int(handle)), ctypes.byref(counters), counters.cb):
        return None
    return max(counters.PrivateUsage, counters.WorkingSetSize) / (1024.0 * 1024.0)


def process_memory_mb(proc):
    """Memory of the process we started, in MB, or None when it cannot be read."""
    if sys.platform == "win32":
        handle = getattr(proc, "_handle", None)
        return _windows_private_mb(handle) if handle is not None else None
    try:
        total_kb = 0
        for line in Path("/proc/%d/status" % proc.pid).read_text(encoding="ascii").splitlines():
            if line.startswith(("VmRSS:", "VmSwap:")):
                total_kb += int(line.split()[1])
        return total_kb / 1024.0
    except (OSError, ValueError, IndexError):
        return None


# ------------------------------------------------------------------ blender

def resolve_blender(path):
    """The Blender executable to run. Refuses the Windows launcher and anything that is not a file."""
    if not path:
        raise LaunchRefused("no Blender given: pass --blender PATH (or set TESSERA_RECORDER_BLENDER)")
    candidate = Path(path).expanduser()
    if candidate.is_dir():
        for name in ("blender.exe", "blender", "Blender"):
            if (candidate / name).is_file():
                candidate = candidate / name
                break
        else:
            if (candidate / "Contents" / "MacOS" / "Blender").is_file():
                candidate = candidate / "Contents" / "MacOS" / "Blender"
    if not candidate.is_file():
        raise LaunchRefused("Blender executable not found: %s" % candidate)
    if "launcher" in candidate.name.lower():
        raise LaunchRefused("refusing %s: the launcher starts a second process the watchdog would not "
                            "own; pass blender.exe instead" % candidate.name)
    return candidate.resolve()


def sandbox_env(sandbox, base=None):
    """Environment for a Blender that uses a fresh profile inside sandbox."""
    env = dict(os.environ if base is None else base)
    sandbox = Path(sandbox)
    folders = {"BLENDER_USER_RESOURCES": "resources", "BLENDER_USER_CONFIG": "config",
               "BLENDER_USER_SCRIPTS": "scripts", "BLENDER_USER_DATAFILES": "datafiles",
               "BLENDER_USER_EXTENSIONS": "extensions"}
    for key, name in folders.items():
        (sandbox / name).mkdir(parents=True, exist_ok=True)
        env[key] = str(sandbox / name)
    (sandbox / "tmp").mkdir(exist_ok=True)
    for key in ("TMP", "TEMP", "TMPDIR"):
        env[key] = str(sandbox / "tmp")
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "BLENDER_SYSTEM_SCRIPTS",
                "BLENDER_SYSTEM_PYTHON", "TESSERA_RECORDINGS_DIR"):
        env.pop(key, None)
    env["PYTHONNOUSERSITE"] = "1"
    env["TESSERA_RECORDER_REPLAY"] = "1"
    return env


def build_command(blender, job_file, start_blend=None, runner=RUNNER):
    command = [str(blender), "-b", "--factory-startup", "--disable-autoexec", "-noaudio"]
    if start_blend:
        command.append(str(start_blend))
    command += ["--python-exit-code", "9", "--python", str(runner), "--", str(job_file)]
    return command


# ---------------------------------------------------------------- watchdog

def watch(command, env, timeout=DEFAULT_TIMEOUT, max_memory_mb=DEFAULT_MAX_MEMORY_MB, poll=0.25, cwd=None):
    """Run one process and watch it. Kills only that process. Returns a dict.

    Keys: exit_code, killed ("timeout", "memory" or None), peak_memory_mb,
    elapsed_s, lines (its output, last 400 lines) and pid.
    """
    flags = 0
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(command, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=flags)
    lines = []

    def read():
        for raw in proc.stdout:
            lines.append(raw.decode("utf-8", "replace").rstrip("\r\n"))
            if len(lines) > 2000:
                del lines[:1000]

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    started = time.monotonic()
    peak, killed = 0.0, None
    while proc.poll() is None:
        used = process_memory_mb(proc)
        if used is not None:
            peak = max(peak, used)
            if used > max_memory_mb:
                killed = "memory"
        if time.monotonic() - started > timeout:
            killed = "timeout"
        if killed:
            proc.kill()  # this process only: no process tree, no name matching
            break
        time.sleep(poll)
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=30)
    reader.join(timeout=5)
    return {"exit_code": proc.returncode, "killed": killed, "peak_memory_mb": round(peak, 1),
            "elapsed_s": round(time.monotonic() - started, 2), "lines": lines[-400:], "pid": proc.pid}


def parse_summary(lines):
    for line in reversed(lines):
        if line.startswith(SUMMARY_PREFIX):
            try:
                value = json.loads(line[len(SUMMARY_PREFIX):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def check_system_ram(limit=DEFAULT_MAX_SYSTEM_RAM_PERCENT, probe=system_ram_percent):
    used = probe()
    if used is None:
        raise LaunchRefused("the computer's memory use cannot be measured, so Blender is not started")
    if used > limit:
        raise LaunchRefused("memory is %.0f%% used (limit %.0f%%), so Blender is not started" % (used, limit))
    return used


def run_replay(blender, session_dir, report_path, until_step=None, out=None, start_blend=None,
               timeout=DEFAULT_TIMEOUT, max_memory_mb=DEFAULT_MAX_MEMORY_MB,
               max_system_ram_percent=DEFAULT_MAX_SYSTEM_RAM_PERCENT, keep_sandbox=False,
               ram_probe=system_ram_percent):
    """Replay a session in one watched background Blender. Returns (exit code, result dict)."""
    ram = check_system_ram(max_system_ram_percent, ram_probe)
    executable = resolve_blender(blender)
    sandbox = Path(tempfile.mkdtemp(prefix="tessera_replay_"))
    job = {"package_root": str(PACKAGE_ROOT), "session": str(Path(session_dir).resolve()),
           "report": str(Path(report_path).resolve()), "until_step": until_step,
           "out": str(Path(out).resolve()) if out else None,
           "start_blend": str(Path(start_blend).resolve()) if start_blend else None}
    job_file = sandbox / "job.json"
    job_file.write_text(json.dumps(job), encoding="utf-8")
    command = build_command(executable, job_file, job["start_blend"])
    watched = watch(command, sandbox_env(sandbox), timeout, max_memory_mb, cwd=str(sandbox))
    summary = parse_summary(watched["lines"])
    result = {"blender": str(executable), "system_ram_percent_before": round(ram, 1),
              "exit_code_blender": watched["exit_code"], "killed": watched["killed"],
              "peak_memory_mb": watched["peak_memory_mb"], "elapsed_s": watched["elapsed_s"],
              "pid": watched["pid"], "sandbox": str(sandbox) if keep_sandbox else None, "summary": summary}
    if watched["killed"] == "timeout":
        code = EXIT_TIMEOUT
    elif watched["killed"] == "memory":
        code = EXIT_MEMORY
    elif summary is None or summary.get("error"):
        code = EXIT_REFUSED if summary and summary.get("refused") else EXIT_ERROR
        result["log_tail"] = watched["lines"][-40:]
    else:
        code = EXIT_MATCHED if summary.get("result") == "matched" else EXIT_DIVERGED
    if not keep_sandbox:
        _remove_sandbox(sandbox)
    return code, result


def _remove_sandbox(sandbox):
    """Delete the temporary profile folder this run created (and nothing else)."""
    import shutil

    sandbox = Path(sandbox)
    if sandbox.name.startswith("tessera_replay_") and Path(tempfile.gettempdir()).resolve() in sandbox.resolve().parents:
        shutil.rmtree(sandbox, ignore_errors=True)
