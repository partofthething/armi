"""
Run one launch in its directory, detached from whoever started it: ``python -I launcher.py <directory>``.

:py:func:`armi.cases.launches.launch` writes :py:data:`JOB_FILE` and a copy of this file into a launch directory on the
host and starts it there in a session of its own, so it outlives the connection that started it. It waits for the
launches it comes after, runs the command with the launch's environment and frozen code, and keeps
:py:data:`STATUS_FILE` current: ``waiting``, ``running`` (with a heartbeat), then ``done``, ``failed``, ``stopped`` or
``skipped`` (a launch it came after did not finish). The command's output goes to :py:data:`LOG_FILE`. A
:py:data:`STOP_FILE` in the directory stops the command and everything it started.

It needs nothing but the standard library and the directory: no ARMI on the host, so a broken or slow ARMI there (an
MPI that hangs on import, say) cannot keep a launch from starting. :py:mod:`armi.utils.caseWorker` and the runners take
the process helpers here from it.
"""

import contextlib
import datetime
import json
import os
import signal
import socket
import subprocess
import sys
import time

JOB_FILE = "launch.json"
STATUS_FILE = "launch-status.json"
LOG_FILE = "launch.log"
STOP_FILE = "launch-stop"

#: Set for the command to this launch's directory (``armi.utils.progress.LAUNCH_ENV``, repeated here to keep this file
#: standalone).
LAUNCH_ENV = "ARMI_LAUNCH"

#: Where Linux says how much memory is left.
MEMINFO = "/proc/meminfo"

#: Seconds between asking a timed-out task to stop and killing it.
GRACE_SECONDS = 10

#: Seconds between heartbeats, and between looks at the launches waited on.
POLL_SECONDS = float(os.environ.get("ARMI_LAUNCH_POLL_SECONDS") or 30)

FINISHED = ("done", "failed", "stopped", "skipped")


def readJson(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def killGroup(child):
    """
    Stop a process started with ``start_new_session`` and everything it started: politely, then not.

    On POSIX that is its process group. Windows has no process groups, so there the process tree is found with
    ``psutil`` when it is installed, and otherwise only the process itself is stopped.
    """
    if not hasattr(os, "killpg"):
        _killTree(child)
        return
    for sig, wait in ((signal.SIGTERM, GRACE_SECONDS), (signal.SIGKILL, None)):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            return
        try:
            child.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _killTree(child):
    try:
        import psutil
    except ImportError:
        processes = []
    else:
        try:
            processes = psutil.Process(child.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            processes = []
    for process in processes:
        with contextlib.suppress(Exception):
            process.terminate()
    child.terminate()
    try:
        child.wait(timeout=GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    for process in processes:
        with contextlib.suppress(Exception):
            process.kill()


def availableMemoryGB() -> float | None:
    """
    The memory this machine can still give out without swapping, in GB, or None where it cannot be told.

    Linux's ``MemAvailable``; elsewhere ``psutil``'s figure for the same, when it is installed.
    """
    try:
        with open(MEMINFO) as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024**2
    except OSError:
        pass
    try:
        import psutil
    except ImportError:
        return None
    return psutil.virtual_memory().available / 1024**3


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def writeStatus(directory: str, **status) -> dict:
    path = os.path.join(directory, STATUS_FILE)
    current = readJson(path) or {}
    current.update(status)
    with open(path + ".tmp", "w") as f:
        json.dump(current, f, indent=1)
    os.replace(path + ".tmp", path)
    return current


def _rounded(gb):
    return None if gb is None else round(gb, 1)


def waitFor(directory: str, job: dict) -> str | None:
    """Wait for the launches this one comes after; the name of one that did not finish well, if any."""
    stopPath = os.path.join(directory, STOP_FILE)
    for name in job.get("after", []):
        statusPath = os.path.join(os.path.dirname(directory), name, STATUS_FILE)
        while True:
            state = (readJson(statusPath) or {}).get("state")
            if state == "done":
                break
            if state in FINISHED:
                return name
            if os.path.exists(stopPath):
                return "a stop request"
            writeStatus(directory, heartbeat=now())
            time.sleep(POLL_SECONDS)
    return None


def run(directory: str) -> int:
    directory = os.path.abspath(directory)
    job = readJson(os.path.join(directory, JOB_FILE))
    stopPath = os.path.join(directory, STOP_FILE)
    if os.path.exists(stopPath):
        os.remove(stopPath)
    writeStatus(
        directory, state="waiting", host=socket.gethostname(), launcherPid=os.getpid(), submitted=job["submitted"]
    )
    blocker = waitFor(directory, job)
    if blocker:
        writeStatus(directory, state="skipped", finished=now(), reason=f"{blocker} did not finish")
        return 1
    # "~/..." in a value is this host's home, which whoever launched it need not know
    env = {**os.environ, **{k: os.path.expanduser(v) for k, v in job.get("env", {}).items()}}
    path = job.get("pythonPath", [])
    if path:
        env["PYTHONPATH"] = os.pathsep.join(path + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    # what the command runs notes where it keeps progress records, and its steps, in this launch (armi.utils.progress)
    env[LAUNCH_ENV] = directory
    cwd = os.path.join(directory, job.get("cwd") or ".")
    start = time.time()
    with open(os.path.join(directory, LOG_FILE), "a") as log:
        log.write(f"=== {now()} {' '.join(job['argv'])} (in {cwd})\n")
        log.flush()
        child = subprocess.Popen(
            job["argv"],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        writeStatus(directory, state="running", pid=child.pid, started=now())
        stopped = False
        while True:
            try:
                code = child.wait(timeout=POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                pass
            if os.path.exists(stopPath):
                killGroup(child)
                stopped, code = True, child.wait()
                break
            writeStatus(directory, heartbeat=now(), availableMemoryGB=_rounded(availableMemoryGB()))
    state = "stopped" if stopped else ("done" if code == 0 else "failed")
    writeStatus(directory, state=state, exitCode=code, finished=now(), wallSeconds=round(time.time() - start))
    return 0 if state == "done" else 1


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(run(sys.argv[1]))
