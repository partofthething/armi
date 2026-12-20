"""
Run one case of a suite in its directory: ``python -m armi.utils.caseWorker <caseDirectory>``.

A :py:class:`~armi.cases.runners.SuiteRunner` writes a job file (:py:data:`JOB_FILE`) into the case directory and
starts this module there, on whatever machine runs the case. The worker reads the job, configures the application,
loads the case from its settings, runs its task and writes :py:data:`RESULT_FILE`. Everything it needs is in the case
directory, so a runner only has to get the directory to the machine and back.

The worker supervises the task in a child process with its own process group. On a timeout the whole group is
killed, including any codes the task started, and the result records ``"timeout"``. A :py:data:`STOP_FILE` appearing
in the case directory does the same and records ``"stopped"``: that is how a runner stops a job wherever it runs,
since all it needs to do is put a file in the directory.

A branch job (``"kind": "branch"``, written by :py:class:`~armi.cases.branches.SnapshotExecutor`) loads a snapshot of
a reactor from the middle of a run instead of a case, applies the branch's modifiers and runs its task.
"""

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import traceback

from armi.utils import progress

JOB_FILE = "suite-job.json"
RESULT_FILE = "suite-result.json"
LOG_FILE = "suite-worker.log"
STOP_FILE = "suite-stop"

#: Seconds between looks for a stop request or a timeout. Small enough that a stop is honored
#: promptly and a timeout fires close to its deadline, cheap enough to poll on a shared file system.
POLL_SECONDS = 1

#: Where Linux says how much memory is left.
MEMINFO = "/proc/meminfo"

#: Seconds between asking a timed-out task to stop and killing it.
GRACE_SECONDS = 10

#: Seconds between heartbeats in the case's progress record.
HEARTBEAT_SECONDS = 30


def readJson(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def readJob(directory) -> dict:
    with open(os.path.join(directory, JOB_FILE)) as f:
        return json.load(f)


def writeResult(directory, job, status, results=None, wallSeconds=None, error=None):
    result = {
        "title": job["title"],
        "hash": job["hash"],
        "status": status,
        "wallSeconds": wallSeconds,
        "independentVariables": job.get("independentVariables", {}),
        "results": results or {},
    }
    if error:
        result["error"] = error
    path = os.path.join(directory, RESULT_FILE)
    with open(path + ".tmp", "w") as f:
        json.dump(result, f, indent=1)
    os.replace(path + ".tmp", path)
    return result


def supervise(directory: str) -> int:
    """Run the task in a child process group, enforcing the job's timeout."""
    directory = os.path.abspath(directory)
    job = readJob(directory)
    resultPath = os.path.join(directory, RESULT_FILE)
    stopPath = os.path.join(directory, STOP_FILE)
    for stale in (resultPath, stopPath):
        if os.path.exists(stale):
            os.remove(stale)
    start = time.time()
    timeout = job.get("timeout")
    record(directory, job, state="running", started=progress.now(), finished=None, pid=os.getpid())
    beat = start
    with open(os.path.join(directory, LOG_FILE), "w") as log:
        child = subprocess.Popen(
            [sys.executable, "-m", "armi.utils.caseWorker", "--child", directory],
            cwd=directory,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        while True:
            try:
                child.wait(timeout=POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                pass
            if time.time() - beat > HEARTBEAT_SECONDS:
                record(directory, job)
                beat = time.time()
            if os.path.exists(stopPath):
                status = "stopped"
            elif timeout and time.time() - start > timeout:
                status = "timeout"
            else:
                continue
            killGroup(child)
            writeResult(directory, job, status, wallSeconds=round(time.time() - start, 1))
            record(directory, job, state=status, finished=progress.now(), wallSeconds=round(time.time() - start, 1))
            return 1
    result = readJson(resultPath)
    if result is None:
        with open(os.path.join(directory, LOG_FILE), errors="replace") as log:
            tail = log.read()[-3000:]
        result = writeResult(directory, job, "failed", wallSeconds=round(time.time() - start, 1), error=tail)
    record(directory, job, state=result["status"], finished=progress.now(), wallSeconds=result.get("wallSeconds"))
    return 0 if result["status"] == "ok" else 1


def record(directory: str, job: dict, **fields) -> dict:
    """Update the case's progress record (:py:mod:`armi.utils.progress`)."""
    return progress.write(
        directory,
        "case",
        kind="case",
        title=job.get("title"),
        task=job.get("task"),
        description=job.get("description"),
        **fields,
    )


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


def runTask(directory: str) -> int:
    """Configure the application, load the case and run its task (in the child process)."""
    import importlib

    import armi

    directory = os.path.abspath(directory)
    os.chdir(directory)
    job = readJob(directory)
    start = time.time()
    try:
        # configure before importing armi.cases, which needs a configured application
        if not armi.isConfigured():
            app = None
            if job.get("app"):
                moduleName, _, className = job["app"].partition(":")
                app = getattr(importlib.import_module(moduleName), className)()
            armi.configure(app)
        if job.get("kind") == "branch":
            from armi.cases import branches

            # the branch writes its own result, ok or failed
            return 0 if branches.runSnapshotBranch(directory, job)["status"] == "ok" else 1

        from armi import settings
        from armi.cases import case as armicase, tasks

        case = armicase.Case(settings.Settings(os.path.join(directory, job["settings"])))
        dependencies = {
            title: os.path.normpath(os.path.join(directory, path)) for title, path in job["dependencies"].items()
        }
        results = tasks.resolve(job["task"])(case, dependencies)
    except Exception:
        traceback.print_exc()
        writeResult(directory, job, "failed", wallSeconds=round(time.time() - start, 1), error=traceback.format_exc())
        return 1
    writeResult(directory, job, "ok", results, wallSeconds=round(time.time() - start, 1))
    return 0


def main(argv):
    if argv[:1] == ["--child"]:
        return runTask(argv[1])
    if len(argv) != 1:
        print(__doc__)
        return 2
    return supervise(argv[0])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
