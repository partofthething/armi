"""
Run one launch in its directory, detached from whoever started it: ``python -I launcher.py <directory>``.

:py:func:`armi.cases.launches.launch` writes :py:data:`JOB_FILE` and a copy of this file into a launch directory on the
host and starts it there in a session of its own, so it outlives the connection that started it. It waits for the
launches it comes after, builds the launch's venv of its frozen code if no launch has (:py:func:`ensureVenv`), runs
the command with the launch's environment and that venv's ``python``, and keeps :py:data:`STATUS_FILE` current:
``waiting``, ``building``, ``running`` (with a heartbeat), then ``done``, ``failed``, ``stopped`` or ``skipped`` (a
launch it came after did not finish). The command's output goes to :py:data:`LOG_FILE`. A
:py:data:`STOP_FILE` in the directory stops the command and everything it started, and the status then lists under
``survivors`` whatever of it is still running (``[]`` when nothing is; None where that cannot be told).

A launch that says how much disk it will write (the job's ``disk``: ``{"estimateGB", "path", "minFreeGB"}``) is
``refused`` rather than started if that would leave less than ``minFreeGB`` free (:py:data:`MIN_FREE_GB` by default)
on the filesystem of ``path``, counting what the launches running on that filesystem still expect to write: their
estimates less what they have written so far, measured as the growth of their own ``path``. A launch with no estimate
is not checked. ``python -I launcher.py --disk <path> <estimate GB>
[<min free GB>]`` makes the same check from a shell (a runner's own preflight) and exits 1 if it fails.

It needs nothing but the standard library and the directory: no ARMI on the host, so a broken or slow ARMI there (an
MPI that hangs on import, say) cannot keep a launch from starting. :py:mod:`armi.utils.caseWorker` and the runners take
the process helpers here from it.
"""

import contextlib
import datetime
import json
import os
import shutil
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

FINISHED = ("done", "failed", "stopped", "skipped", "refused")

#: The least free disk a launch may leave, in GB, when its job does not say.
MIN_FREE_GB = float(os.environ.get("ARMI_MIN_FREE_GB") or 50)

#: Heartbeats between measurements of what a running launch has written (a walk of its directory).
DISK_EVERY = 10


def readJson(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def killGroup(child) -> list[dict] | None:
    """
    Stop a process started with ``start_new_session`` and everything it started: politely, then not. Returns the
    processes it started still alive afterwards (``[]`` when none), or None where that cannot be told.

    On POSIX that is its session, and on Linux every process descended from it and every session one of them leads
    (:py:func:`treeMembers`). A command can move its children into process groups of their own (``timeout`` does)
    or into sessions of their own (a case worker runs its task in one, so the codes the task starts are there); both
    are found. Nothing else is touched: a process is only signalled for being in the child's tree or in a session
    a member of it leads. Every process gets the polite signal and some seconds to go, and whatever is left gets the
    other. Windows has no process groups, so there the process tree is found with ``psutil`` when it is installed,
    and otherwise only the process itself is stopped.
    """
    if not hasattr(os, "killpg"):
        _killTree(child)
        return None
    sessions = {child.pid}
    for sig, wait in ((signal.SIGTERM, GRACE_SECONDS), (signal.SIGKILL, GRACE_SECONDS)):
        _signalTree(child.pid, sessions, sig)
        if _treeEnds(child, sessions, wait):
            break
    return survivors(child.pid, sessions)


def _processTable() -> dict[int, tuple[int, int]] | None:
    """``{pid: (ppid, session)}`` of every live process, or None where ``/proc`` cannot tell."""
    if not os.path.isdir("/proc/self"):
        return None
    table = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat") as f:
                stat = f.read()
        except OSError:
            continue  # gone meanwhile
        # after the command name in parentheses: state, ppid, pgrp, session, ...
        fields = stat[stat.rfind(")") + 2 :].split()
        if len(fields) > 3 and fields[0] not in "ZX":
            table[int(name)] = (int(fields[1]), int(fields[3]))
    return table


def treeMembers(root: int, sessions: set[int] | None = None) -> list[int] | None:
    """
    The live processes of ``root``'s tree, other than this one, or None where ``/proc`` cannot tell: ``root``, its
    descendants, the members of the sessions in ``sessions`` (``root``'s own when not given), and of every session
    one of them leads, to the end. ``sessions`` is updated with the sessions found, so a session whose leader has
    ended (its members handed to init) is still followed on the next look, and loses those left empty.
    """
    table = _processTable()
    if table is None:
        return None
    sessions = {root} if sessions is None else sessions
    children: dict[int, list[int]] = {}
    for pid, (ppid, _sid) in table.items():
        children.setdefault(ppid, []).append(pid)
    while True:
        members = {pid for pid, (_ppid, sid) in table.items() if sid in sessions}
        if root in table:
            members.add(root)
        stack = list(members)
        while stack:
            for kid in children.get(stack.pop(), []):
                if kid not in members:
                    members.add(kid)
                    stack.append(kid)
        led = {pid for pid in members if table[pid][1] == pid} - sessions
        if not led:
            break
        sessions |= led  # the caller's set too: followed on its next look
    # a session followed only while it has members: an id is never reused while a process still has it
    sessions &= {sid for _ppid, sid in table.values()} | {root}
    members.discard(os.getpid())
    return sorted(members)


def survivors(sid: int, sessions: set[int] | None = None) -> list[dict] | None:
    """The live processes of ``sid``'s tree (:py:func:`treeMembers`) with their command lines, or None."""
    members = treeMembers(sid, sessions)
    if members is None:
        return None
    found = []
    for pid in members:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                command = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
        except OSError:
            continue
        found.append({"pid": pid, "command": command})
    return found


def _signalTree(root: int, sessions: set[int], sig):
    """Signal each live member of the tree by pid; without ``/proc``, the root's process group."""
    members = treeMembers(root, sessions)
    if members is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(root, sig)
        return
    for pid in members:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


def _describeSurvivors(left: list[dict] | None) -> str:
    if left is None:
        return "whether anything it started is still running cannot be told here"
    if not left:
        return "nothing it started is still running"
    return f"{len(left)} processes it started are still running: " + "; ".join(
        f"{p['pid']} {p['command']}" for p in left
    )


def _treeEnds(child, sessions: set[int], seconds: float) -> bool:
    """Whether the child has ended and nothing of its tree is left within ``seconds``."""
    deadline = time.time() + seconds
    while True:
        if child.poll() is not None and not treeMembers(child.pid, sessions):
            return True
        if time.time() > deadline:
            return False
        time.sleep(0.1)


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


def treeBytes(path: str) -> int:
    """The bytes held by the files under ``path`` (each file once, however many hard links; symlinks not followed)."""
    total, seen = 0, set()
    for top, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                st = os.lstat(os.path.join(top, name))
                if (st.st_dev, st.st_ino) in seen:
                    continue
                seen.add((st.st_dev, st.st_ino))
                total += st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
    return total


def _existing(path: str) -> str:
    """``path``, or the nearest directory above it that exists (a run's directory may not be made yet)."""
    path = os.path.abspath(path)
    while not os.path.exists(path):
        path = os.path.dirname(path)
    return path


def diskPath(directory: str, job: dict) -> str:
    """Where a launch writes: its job's disk path, or its working directory (its ``cwd`` under its directory)."""
    cwd = os.path.join(directory, job.get("cwd") or ".")
    return os.path.expanduser((job.get("disk") or {}).get("path") or cwd)


def stillToWrite(launchesRoot: str, device: int, besides: str | None = None) -> float:
    """
    The GB the launches running under ``launchesRoot`` on filesystem ``device`` still expect to write: each one's
    estimate less what it has written so far (its last measurement), none below zero.
    """
    pending = 0.0
    with contextlib.suppress(OSError):
        for entry in os.scandir(launchesRoot):
            if not entry.is_dir() or entry.path == besides:
                continue
            status = readJson(os.path.join(entry.path, STATUS_FILE)) or {}
            job = readJson(os.path.join(entry.path, JOB_FILE)) or {}
            disk = job.get("disk") or {}
            if status.get("state") != "running" or not disk.get("estimateGB"):
                continue
            try:
                if os.stat(_existing(diskPath(entry.path, job))).st_dev != device:
                    continue
            except OSError:
                continue
            pending += max(0.0, float(disk["estimateGB"]) - float(status.get("diskWrittenGB") or 0.0))
    return pending


def diskCheck(path: str, estimateGB: float, minFreeGB: float = MIN_FREE_GB, launchesRoot: str | None = None,
              besides: str | None = None) -> str | None:  # fmt: skip
    """
    Why a run writing ``estimateGB`` under ``path`` should not start, or None if it may: what would be left free on
    the filesystem after it and the running launches (under ``launchesRoot``) have written what they expect.
    """
    where = _existing(path)
    usage = shutil.disk_usage(where)
    free = usage.free / 1e9
    pending = stillToWrite(launchesRoot, os.stat(where).st_dev, besides) if launchesRoot else 0.0
    left = free - pending - estimateGB
    if left >= minFreeGB:
        return None
    return (
        f"disk: {free:.0f} GB free on {where}, the running launches expect to write {pending:.0f} GB more and this "
        f"run {estimateGB:.0f} GB, which would leave {left:.0f} GB, below the {minFreeGB:.0f} GB floor"
    )


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


#: In a launch's directory: the third-party requirements its venv is built from (``uv export`` of its lock), and the
#: record of the venv it ran in (its key, its path and its ``uv pip freeze``).
REQUIREMENTS_FILE = "venv-requirements.txt"
VENV_RECORD_FILE = "venv.json"
#: In a venv's directory, written last: the venv is whole.
VENV_DONE = ".armi-venv-done"


def ensureVenv(directory: str, spec: dict, log) -> str:
    """
    The interpreter of the launch's venv (``spec``: its ``key``, ``path``, ``python``, the frozen ``trees`` and the
    host's own ``packages``), built here with ``uv`` if no launch has built it yet, then left read-only.

    The third-party packages come from the launch's requirements (its lock), the host's own packages (a build of a
    compiled package that must match the host) and the frozen trees are installed after them without dependencies,
    and not editable, so the venv holds the frozen code itself and its entry points work. One build at a time per
    venv: a second launch with the same key waits for the first and then uses its venv.
    """
    import fcntl

    venv = os.path.expanduser(spec["path"])
    python = os.path.join(venv, "bin", "python")
    os.makedirs(os.path.dirname(venv), exist_ok=True)
    with open(venv + ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not os.path.exists(os.path.join(venv, VENV_DONE)):
            _buildVenv(directory, spec, venv, python, log)
    freeze = subprocess.run(
        [_uv(), "pip", "freeze", "--python", python], check=True, capture_output=True, text=True
    ).stdout
    with open(os.path.join(directory, VENV_RECORD_FILE), "w") as f:
        json.dump(
            {"key": spec["key"], "path": venv, "python": spec["python"], "freeze": freeze.splitlines()}, f, indent=1
        )
    return python


def _uv() -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is not on this host's PATH, so the launch's venv cannot be built")
    return uv


def _buildVenv(directory: str, spec: dict, venv: str, python: str, log) -> None:
    shutil.rmtree(venv, ignore_errors=True)  # a build that stopped partway
    uv = _uv()
    install = [uv, "pip", "install", "--compile-bytecode", "--python", python]
    steps = [
        [uv, "venv", "--quiet", venv, "--python", spec["python"]],
        [*install, "-r", os.path.join(directory, REQUIREMENTS_FILE)],
        *[[*install, "--no-deps", os.path.expanduser(p)] for p in spec["packages"]],
        [*install, "--no-deps", *[os.path.expanduser(t) for t in spec["trees"]]],
    ]
    log.write(f"=== {now()} building venv {venv}\n")
    log.flush()
    for step in steps:
        subprocess.run(step, check=True, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    with open(os.path.join(venv, VENV_DONE), "w") as f:
        f.write(f"{spec['key']}\n")
    for top, dirs, files in os.walk(venv):
        for name in dirs + files:
            path = os.path.join(top, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode & ~0o222)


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
    if job is None:
        print(f"no readable {JOB_FILE} in {directory}", file=sys.stderr)
        return 2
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
    cwd = os.path.join(directory, job.get("cwd") or ".")
    disk = job.get("disk") or {}
    writesTo = diskPath(directory, job)
    if disk.get("estimateGB"):
        refusal = diskCheck(
            writesTo,
            float(disk["estimateGB"]),
            float(MIN_FREE_GB if disk.get("minFreeGB") is None else disk["minFreeGB"]),
            launchesRoot=os.path.dirname(directory),
            besides=directory,
        )
        if refusal:
            writeStatus(directory, state="refused", finished=now(), reason=refusal)
            return 1
    diskStart = treeBytes(writesTo) if disk.get("estimateGB") else None
    # nothing reaches the command through PYTHONPATH: frozen code runs from the launch's venv, called directly
    env.pop("PYTHONPATH", None)
    # what the command runs notes where it keeps progress records, and its steps, in this launch (armi.utils.progress)
    env[LAUNCH_ENV] = directory
    argv = list(job["argv"])
    start = time.time()
    with open(os.path.join(directory, LOG_FILE), "a") as log:
        if job.get("venv"):
            writeStatus(directory, state="building", venv=job["venv"]["key"])
            try:
                python = ensureVenv(directory, job["venv"], log)
            except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
                log.write(f"=== {now()} could not build the venv: {error}\n")
                writeStatus(directory, state="failed", finished=now(), reason=f"venv: {error}")
                return 1
            env["VIRTUAL_ENV"] = os.path.dirname(os.path.dirname(python))
            env["PATH"] = os.path.dirname(python) + os.pathsep + env.get("PATH", "")
            if argv and argv[0] in ("python", "python3"):
                argv[0] = python
        log.write(f"=== {now()} {' '.join(argv)} (in {cwd})\n")
        log.flush()
        try:
            child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            # a command that cannot start (not found, not executable, no such directory) is a failed launch, not
            # one left waiting for good
            log.write(f"=== {now()} could not start: {error}\n")
            writeStatus(directory, state="failed", finished=now(), reason=f"could not start: {error}")
            return 1
        writeStatus(directory, state="running", pid=child.pid, started=now())
        stopped, beats = False, 0
        while True:
            try:
                code = child.wait(timeout=POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                pass
            if os.path.exists(stopPath):
                left = killGroup(child)
                stopped, code = True, child.wait()
                writeStatus(directory, survivors=left)
                log.write(f"=== {now()} stopped; {_describeSurvivors(left)}\n")
                break
            beats += 1
            written = {}
            if diskStart is not None and beats % DISK_EVERY == 0:
                written = {"diskWrittenGB": _rounded(max(0, treeBytes(writesTo) - diskStart) / 1e9)}
            writeStatus(directory, heartbeat=now(), availableMemoryGB=_rounded(availableMemoryGB()), **written)
    state = "stopped" if stopped else ("done" if code == 0 else "failed")
    writeStatus(directory, state=state, exitCode=code, finished=now(), wallSeconds=round(time.time() - start))
    return 0 if state == "done" else 1


def _checkFromShell(args) -> int:
    """``--disk <path> <estimate GB> [<min free GB>]``: the disk check, against the launches running on this host."""
    path, estimate = args[0], float(args[1])
    floor = float(args[2]) if len(args) > 2 else MIN_FREE_GB
    root = os.environ.get("ARMI_LAUNCHES_ROOT") or os.path.expanduser(os.path.join("~", "armi-runs", "launches"))
    mine = os.environ.get(LAUNCH_ENV)
    refusal = diskCheck(path, estimate, floor, launchesRoot=root, besides=mine)
    print(refusal or f"disk: room for {estimate:.0f} GB under {_existing(path)}, keeping {floor:.0f} GB free")
    return 1 if refusal else 0


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--disk":
        sys.exit(_checkFromShell(sys.argv[2:]))
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(run(sys.argv[1]))
