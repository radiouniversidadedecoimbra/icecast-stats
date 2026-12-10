"""Launcher for icecast_stats.py on Windows (stands in for systemd's EnvironmentFile,
Restart=always and the journal). Run it with pythonw.exe so no console window appears.

- Reads KEY=VALUE lines from the settings file into the environment:
  ICECAST_STATS_ENV if set, otherwise icecast-stats.env in the folder above app\\.
- Sends all output to DATA_DIR\\icecast-stats.log (rotated at 5 MB, one old copy kept).
- Runs icecast_stats.py as a child process and starts it again 10 s after it stops,
  so a crash never leaves the stats down until the next reboot.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

APP = Path(__file__).resolve().parent
ROOT = APP.parent
ENV_FILE = Path(os.environ.get("ICECAST_STATS_ENV", ROOT / "icecast-stats.env"))
LOG_MAX = 5 * 1024 * 1024


def load_env():
    for line in ENV_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ[k.strip()] = v.strip()
    os.environ.setdefault("DATA_DIR", str(ROOT / "data"))


def open_log():
    log_path = Path(os.environ["DATA_DIR"]) / "icecast-stats.log"
    if log_path.exists() and log_path.stat().st_size > LOG_MAX:
        os.replace(log_path, log_path.with_suffix(".log.1"))
    return open(log_path, "a", buffering=1, encoding="utf-8")


def kill_with_me_job():
    """A Windows job object that kills its processes when this launcher exits in any way
    (task stopped, killed, crashed). Without it, stopping the scheduled task would leave
    icecast_stats.py running on its own, still holding the port. None if unavailable."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BasicLimits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    info = ExtendedLimits()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    ok = job and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))  # 9 = extended
    if not ok:
        return None
    return lambda proc: k32.AssignProcessToJobObject(job, int(proc._handle))


def main():
    load_env()
    os.makedirs(os.environ["DATA_DIR"], exist_ok=True)
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    add_to_job = kill_with_me_job()
    while True:
        log = open_log()
        log.write(time.strftime("%Y-%m-%d %H:%M:%S ") + "run.py: starting icecast_stats.py\n")
        started = time.time()
        proc = subprocess.Popen(
            [sys.executable, "-u", str(APP / "icecast_stats.py")],
            stdout=log, stderr=subprocess.STDOUT, cwd=str(APP), creationflags=no_window,
        )
        if add_to_job and not add_to_job(proc):
            log.write("run.py: warning: could not tie icecast_stats.py to this launcher\n")
        code = proc.wait()
        log.write(time.strftime("%Y-%m-%d %H:%M:%S ")
                  + f"run.py: icecast_stats.py stopped (exit code {code}); restarting in 10 s\n")
        log.close()
        # Back off a little more if it keeps dying right away (bad settings, port in use...).
        time.sleep(10 if time.time() - started > 60 else 60)


if __name__ == "__main__":
    main()
