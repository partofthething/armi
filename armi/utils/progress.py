"""
Progress of runs, kept in files beside them, and a scan that gathers it into a tree.

Whatever runs a case or a code writes a small JSON *record* of how it is going into a ``.armi-progress`` folder in
the directory it works in: what it is, its state (``waiting``, ``running``, ``done``, ``failed``, ``cached``, or for a
case the status it ended with), when it started and finished, which process on which machine runs it, and, while it
runs, how far it has got if its code can tell (``done`` of ``total`` steps, and a line of ``detail``). ARMI writes them
for suite cases (:py:mod:`armi.utils.caseWorker`) and code runs (:py:class:`armi.physics.executers.CodeRun`); a code
says how far a run of it has got through its ``progress`` function, so a plugin that knows its code's listing can
report steps.

A command run as a launch can work anywhere: the launcher tells it its launch (:py:data:`LAUNCH_ENV`), every record
written under it notes its directory in the launch (:py:data:`LAUNCH_FOLLOWS`), and a scan shows those directories
under the launch wherever they are. The command can also say which of its steps it is on (:py:func:`step`, or
``python -m armi.utils.progress step <title> [done total]`` from a shell script), shown on the launch.

:py:func:`scan` walks directories on one machine and builds the tree a monitor shows: launches
(:py:mod:`armi.utils.launcher`) grouped by the directory they work in, under each the directories that hold records,
nested as they are on disk, with counts rolled up. A record that says it is running but whose process is gone on this
machine comes back ``lost``.

Like :py:mod:`armi.utils.launcher` this needs nothing but the standard library, and nothing else of ARMI, so a monitor
can send this file to a machine that has no ARMI and run it there (``python3 - scan <json>``).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import socket
import sys
import time

#: The folder of records in a directory a run works in.
RECORDS = ".armi-progress"

#: A run's launch files (:py:mod:`armi.utils.launcher`), repeated here to keep this file standalone.
LAUNCH_JOB = "launch.json"
LAUNCH_STATUS = "launch-status.json"
LAUNCH_LOG = "launch.log"
CASE_LOG = "suite-worker.log"

#: The launch directory a launched command runs under, set by the launcher for everything the command starts.
LAUNCH_ENV = "ARMI_LAUNCH"

#: The folder of a launch where the records written under it note their directories, one file each.
LAUNCH_FOLLOWS = ".armi-follows"

#: The step a launched command says it is on (:py:func:`step`).
LAUNCH_STEP = "launch-step.json"

#: Steps a launch remembers having finished.
MAX_STEPS = 30

#: States in which a record's process is expected to be alive.
ACTIVE = ("waiting", "building", "running")

#: Directories a scan does not look into: a code run's scratch, caches, version control.
SKIP_SUFFIXES = (".run",)
SKIP_NAMES = ("__pycache__", "node_modules")

#: The most directories one scan of a tree visits, so pointing a monitor at a home directory stays cheap.
MAX_DIRECTORIES = 20000
MAX_DEPTH = 8


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# -- writing records -------------------------------------------------------------------------------------------------


def recordPath(directory: str, name: str) -> str:
    return os.path.join(directory, RECORDS, name + ".json")


def write(directory: str, name: str, **fields) -> dict:
    """
    Merge ``fields`` into the record ``name`` of ``directory``, stamped with this machine and the time, and return it.

    A record that cannot be written (a read-only directory, a full disk) is not worth failing a run over, so this
    never raises for that; it returns what it would have written.
    """
    path = recordPath(directory, name)
    record = _readJson(path) or {}
    record.update(fields)
    record.setdefault("name", name)
    record["host"] = socket.gethostname()
    record["heartbeat"] = now()
    _writeJson(path, record)
    follow(directory)
    return record


def _writeJson(path: str, value) -> None:
    """Write ``value`` whole or not at all; a file that cannot be written is let go."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        scratch = f"{path}.{os.getpid()}.tmp"
        with open(scratch, "w") as f:
            json.dump(value, f, indent=1)
        os.replace(scratch, path)
    except OSError:
        pass


#: Directories this process has already noted in its launch.
_followed: set = set()


def follow(directory: str) -> None:
    """
    Note ``directory`` in the launch this process runs under, if any, so a scan shows its records under the launch.

    Each directory is its own file, named by a hash of its path, so processes of one launch never write the same file.
    """
    launch = os.environ.get(LAUNCH_ENV)
    directory = os.path.abspath(directory)
    if not launch or directory in _followed:
        return
    _followed.add(directory)
    name = hashlib.sha1(directory.encode()).hexdigest()[:16] + ".json"
    path = os.path.join(launch, LAUNCH_FOLLOWS, name)
    if not os.path.exists(path):
        _writeJson(path, {"path": directory})


def step(title: str, done=None, total=None, detail: str | None = None) -> dict | None:
    """
    Say which step a launched command is on: ``step("core states", 12, 40)``. Nothing outside a launch.

    A new title closes the step before it, which the launch keeps (the last :py:data:`MAX_STEPS`), so a monitor shows
    the steps done as well as the one going.
    """
    launch = os.environ.get(LAUNCH_ENV)
    if not launch:
        return None
    path = os.path.join(launch, LAUNCH_STEP)
    record = _readJson(path) or {}
    stamp = now()
    history = list(record.get("history") or [])
    if record.get("title") and record["title"] != title:
        history.append({"title": record["title"], "since": record.get("since"), "until": stamp})
    since = record.get("since") if record.get("title") == title else stamp
    record = {"title": title, "done": done, "total": total, "detail": detail, "since": since, "updated": stamp}
    record["history"] = history[-MAX_STEPS:]
    _writeJson(path, record)
    return record


def _readJson(path: str):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# -- scanning --------------------------------------------------------------------------------------------------------


def _alive(pid) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError, ValueError):
        return True  # someone else's process: it exists
    return True


def _checked(record: dict, pidKey: str = "pid") -> dict:
    """The record, with an active one whose process is gone from this machine marked ``lost``."""
    mine = record.get("host") == socket.gethostname()
    if record.get("state") in ACTIVE and mine and not _alive(record.get(pidKey)):
        record = dict(record, state="lost")
    return record


def _settingsComment(directory: str, settingsFile: str | None) -> str | None:
    """A case's ``comment`` setting, read without YAML, for jobs written before the job carried it."""
    if not settingsFile:
        return None
    try:
        with open(os.path.join(directory, settingsFile)) as f:
            for line in f:
                key, _, value = line.strip().partition(":")
                if key == "comment":
                    value = value.strip().strip("'\"")
                    return value or None
    except OSError:
        return None
    return None


def _records(directory: str) -> list[dict]:
    folder = os.path.join(directory, RECORDS)
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except OSError:
        return []
    out = []
    for name in names:
        record = _readJson(os.path.join(folder, name))
        if isinstance(record, dict):
            out.append(_checked(record))
    return out


def _caseOf(directory: str, records: list[dict]) -> dict | None:
    """The case run in a directory: its record, filled in from the job and result files a suite leaves there."""
    record = next((r for r in records if r.get("kind") == "case"), None)
    job = _readJson(os.path.join(directory, "suite-job.json"))
    if record is None and job is None:
        return None
    case: dict = dict(record or {"kind": "case", "state": "unknown"})
    if job:
        case.setdefault("title", job.get("title"))
        case.setdefault("task", job.get("task"))
        case["description"] = case.get("description") or job.get("description")
        case["description"] = case["description"] or _settingsComment(directory, job.get("settings"))
    result = _readJson(os.path.join(directory, "suite-result.json"))
    if result and case.get("state") not in ACTIVE:
        case["state"] = result.get("status", case.get("state"))
        case.setdefault("wallSeconds", result.get("wallSeconds"))
    case["log"] = os.path.join(directory, CASE_LOG)
    return case


class _Budget:
    def __init__(self, directories: int):
        self.left = directories
        self.exhausted = False


def _scanTree(path: str, depth: int, budget: _Budget) -> dict | None:
    """The directory as a node, if it or anything under it holds records or a case; None otherwise."""
    budget.left -= 1
    if budget.left < 0:
        budget.exhausted = True
        return None
    records = _records(path)
    case = _caseOf(path, records)
    runs = [r for r in records if r.get("kind") != "case"]
    for run in runs:
        listing = run.get("listing")
        if listing and run.get("state") == "running" and run.get("runDir"):
            run["log"] = os.path.join(run["runDir"], os.path.basename(listing))
        elif listing:
            run["log"] = os.path.join(path, listing)
    children = []
    if depth < MAX_DEPTH:
        try:
            entries = sorted(os.scandir(path), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name in SKIP_NAMES or name.endswith(SKIP_SUFFIXES):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            child = _scanTree(entry.path, depth + 1, budget)
            if child is not None:
                children.append(child)
    if case is None and not runs and not children:
        return None
    node = {"name": os.path.basename(path) or path, "path": path, "case": case, "runs": runs, "children": children}
    node["rollup"] = _rollup(node)
    return node


def _runFraction(run: dict) -> float:
    state = run.get("state")
    if state in ("done", "cached", "failed"):
        return 1.0
    if state == "running" and run.get("total"):
        return max(0.0, min(1.0, float(run.get("done") or 0) / float(run["total"])))
    return 0.0


def _rollup(node: dict) -> dict:
    """Counts of the code runs and cases at and under a node, and the fraction of the known work done."""
    counts: dict = {"runs": 0, "cases": 0, "states": {}, "caseStates": {}, "work": 0.0}
    for run in node["runs"]:
        counts["runs"] += 1
        counts["states"][run.get("state", "unknown")] = counts["states"].get(run.get("state", "unknown"), 0) + 1
        counts["work"] += _runFraction(run)
    if node["case"]:
        state = node["case"].get("state", "unknown")
        counts["cases"] += 1
        counts["caseStates"][state] = counts["caseStates"].get(state, 0) + 1
    for child in node["children"]:
        sub = child["rollup"]
        counts["runs"] += sub["runs"]
        counts["cases"] += sub["cases"]
        counts["work"] += sub["work"]
        for key in ("states", "caseStates"):
            for state, n in sub[key].items():
                counts[key][state] = counts[key].get(state, 0) + n
    counts["fraction"] = counts["work"] / counts["runs"] if counts["runs"] else None
    beats = [r.get("heartbeat") for r in node["runs"] if r.get("heartbeat")]
    beats += [node["case"]["heartbeat"]] if node["case"] and node["case"].get("heartbeat") else []
    beats += [c["rollup"]["latest"] for c in node["children"] if c["rollup"].get("latest")]
    counts["latest"] = max(beats) if beats else None
    starts = [r.get("started") for r in node["runs"] if r.get("started")]
    starts += [c["rollup"]["firstStarted"] for c in node["children"] if c["rollup"].get("firstStarted")]
    counts["firstStarted"] = min(starts) if starts else None
    return counts


def _launch(launchesDir: str, name: str) -> dict:
    directory = os.path.join(launchesDir, name)
    status = _readJson(os.path.join(directory, LAUNCH_STATUS)) or {"state": "unknown"}
    job = _readJson(os.path.join(directory, LAUNCH_JOB)) or {}
    status = _checked(status, "launcherPid")
    cwd = job.get("cwd")
    workdir = directory if not cwd else os.path.normpath(os.path.join(directory, os.path.expanduser(cwd)))
    return {
        "kind": "launch",
        "name": name,
        "path": directory,
        "workdir": workdir,
        "description": job.get("description"),
        "argv": job.get("argv"),
        "after": job.get("after") or [],
        "submittedFrom": job.get("submittedFrom"),
        "log": os.path.join(directory, LAUNCH_LOG),
        "step": _readJson(os.path.join(directory, LAUNCH_STEP)),
        "follows": _follows(directory),
        **{k: v for k, v in status.items() if k not in ("name",)},
    }


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _follows(launchDir: str) -> list[str]:
    """The directories a launch's records were written in, as its processes noted them (:py:func:`follow`)."""
    folder = os.path.join(launchDir, LAUNCH_FOLLOWS)
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    paths = [(_readJson(os.path.join(folder, n)) or {}).get("path") for n in names if n.endswith(".json")]
    return sorted(p for p in paths if isinstance(p, str))


def _outermost(paths: list[str]) -> list[str]:
    """The paths that are not inside another of them, in order."""
    out: list[str] = []
    for path in sorted(set(paths)):
        if not any(_within(path, kept) for kept in out):
            out.append(path)
    return out


def _treeOf(workdir: str, follows: list[str], budget: _Budget) -> dict | None:
    """
    The tree of a group of launches: their working directory, with every directory they wrote records in outside it
    as a child named by its whole path.
    """
    tree = _scanTree(workdir, 0, budget) if os.path.isdir(workdir) else None
    elsewhere = [p for p in _outermost(follows) if not _within(p, workdir)]
    children = []
    for path in elsewhere:
        child = _scanTree(path, 0, budget) if os.path.isdir(path) else None
        if child is not None:
            child["name"] = path
            children.append(child)
    if not children:
        return tree
    if tree is None:
        tree = {"name": os.path.basename(workdir) or workdir, "path": workdir, "case": None, "runs": [], "children": []}
    tree["children"] = tree["children"] + children
    tree["rollup"] = _rollup(tree)
    return tree


def _scanRoot(root: str, budget: _Budget) -> dict:
    """An ARMI host root: its launches, grouped by the directory each works in, each with its tree."""
    launchesDir = os.path.join(root, "launches")
    try:
        names = sorted(n for n in os.listdir(launchesDir) if os.path.isfile(os.path.join(launchesDir, n, LAUNCH_JOB)))
    except OSError:
        names = []
    groups: dict = {}
    for name in names:
        launch = _launch(launchesDir, name)
        groups.setdefault(launch["workdir"], []).append(launch)
    out = []
    for workdir, launches in groups.items():
        launches.sort(key=lambda launch: launch.get("submitted") or "")
        tree = _treeOf(workdir, [p for launch in launches for p in launch["follows"]], budget)
        out.append({"path": workdir, "name": os.path.basename(workdir), "launches": launches, "tree": tree})
    out.sort(key=lambda group: max(launch.get("submitted") or "" for launch in group["launches"]), reverse=True)
    return {"groups": out}


def _machine() -> dict:
    info: dict = {"hostname": socket.gethostname(), "cpus": os.cpu_count(), "time": now()}
    try:
        info["load"] = os.getloadavg()[0]
    except (AttributeError, OSError):
        info["load"] = None
    try:
        with open("/proc/meminfo") as f:
            meminfo = {line.split(":")[0]: line.split()[1] for line in f}
        info["memTotalGB"] = round(int(meminfo["MemTotal"]) / 2**20, 1)
        info["memAvailableGB"] = round(int(meminfo["MemAvailable"]) / 2**20, 1)
    except (OSError, KeyError, IndexError, ValueError):
        pass
    return info


def scan(entries: list[dict]) -> dict:
    """
    The tree of every entry on this machine, and how busy the machine is.

    Each entry is ``{"path": ...}`` (``~`` is this machine's home). A path with a ``launches`` folder is an ARMI host
    root: its launches are listed, grouped by where they work. Any other path is a tree of runs on its own.
    """
    started = time.time()
    out = {"machine": _machine(), "entries": []}
    for entry in entries:
        path = os.path.abspath(os.path.expanduser(entry["path"]))
        budget = _Budget(MAX_DIRECTORIES)
        scanned: dict = {"path": path, "given": entry["path"]}
        if not os.path.isdir(path):
            scanned["error"] = "not a directory here, or not readable"
        elif os.path.isdir(os.path.join(path, "launches")):
            scanned.update(kind="root", **_scanRoot(path, budget))
        else:
            scanned.update(kind="tree", tree=_scanTree(path, 0, budget))
        if budget.exhausted:
            scanned["warning"] = f"stopped after {MAX_DIRECTORIES} directories"
        out["entries"].append(scanned)
    out["seconds"] = round(time.time() - started, 2)
    return out


def tail(path: str, lines: int = 200, maxBytes: int = 200_000) -> str:
    """The end of a text file."""
    path = os.path.expanduser(path)
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - maxBytes))
            text = f.read().decode("utf-8", errors="replace")
    except OSError as error:
        return f"(cannot read {path}: {error.strerror})"
    return "\n".join(text.splitlines()[-lines:])


def main(argv: list[str]) -> int:
    """
    ``scan <json list of entries>``, ``tail <path> [lines]``: print the answer (scan as JSON).
    ``step <title> [done total [detail]]``: say which step the launch this runs under is on.
    """
    command = argv[0] if argv else ""
    if command == "scan":
        json.dump(scan(json.loads(argv[1])), sys.stdout)
        return 0
    if command == "step":
        done, total = (argv[2], argv[3]) if len(argv) > 3 else (None, None)
        step(argv[1], int(done) if done else None, int(total) if total else None, " ".join(argv[4:]) or None)
        return 0
    if command == "tail":
        sys.stdout.write(tail(argv[1], int(argv[2]) if len(argv) > 2 else 200))
        return 0
    sys.stderr.write(
        "usage: progress.py scan '<json entries>' | tail <path> [lines] | step <title> [done total [detail]]\n"
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
