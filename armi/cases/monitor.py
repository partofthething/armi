"""
Following runs on every machine at once: launches, suite cases and code runs, yours and your team's.

What to follow is a *watch list*, ``~/.config/armi/runs.yaml`` (or ``$ARMI_RUNS``)::

    watch:
      - host: cluster                     # a host of the hosts file, or an ssh destination
        path: ~/runs/c5g7-study
        description: C5G7 lattice sweep
      - host: cluster
        path: /home/alex/armi-runs        # someone else's ARMI root: all of their launches
        owner: alex
    include:
      - /shared/team/runs.yaml            # another list, a team's, say; followed read-only

Every host of the hosts file (:py:mod:`armi.cases.hosts`) is followed without being listed: its root, where
:py:func:`~armi.cases.launches.launch` puts launches. A path with a ``launches`` folder is such a root, and its
launches are listed; any other path is a tree of runs.

On each machine the monitor runs :py:mod:`armi.utils.progress` (sent over ``ssh``, so the machine needs only a Python)
and gets back the tree of what is there: launches grouped by the directory they work in, the cases and code runs under
them with their progress records, and how busy the machine is. Only files are read; the one thing the monitor writes is
a stop request, and only for runs that are yours.

Reading someone else's files needs only that they can be read: the scan runs as you, so a colleague's runs on a shared
machine show up once their directories are readable by you.
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime
import getpass
import json
import os
import shlex
import subprocess
import threading
import time
from dataclasses import asdict, dataclass

from ruamel.yaml import YAML

from armi.cases import hosts as hostsModule
from armi.utils import caseWorker, launcher, progress

DEFAULT_RUNS_FILE = os.path.join("~", ".config", "armi", "runs.yaml")

#: Seconds a machine's scan is reused before it is asked again.
MAX_AGE_SECONDS = 15.0

#: Seconds a machine has to answer.
SCAN_TIMEOUT = 90.0

#: A finished group is listed for this long after its last news, unless everything is asked for.
RECENT_HOURS = 24.0

_BOOT = "import base64,sys;exec(compile(base64.b64decode(sys.argv.pop(1)),'armi-progress','exec'))"


@dataclass
class Watch:
    """Something to follow: a directory on a machine."""

    host: str
    path: str
    description: str | None = None
    owner: str | None = None
    readOnly: bool = False
    #: The watch list it came from; None for a host's own root.
    source: str | None = None

    @property
    def key(self) -> str:
        return f"{self.host}:{self.path}"

    @property
    def writable(self) -> bool:
        return not self.readOnly and (self.owner in (None, getpass.getuser()))


def runsFile(path: str | None = None) -> str:
    return os.path.expanduser(path or os.environ.get("ARMI_RUNS") or DEFAULT_RUNS_FILE)


def _readList(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return YAML(typ="safe").load(f) or {}


def loadWatches(path: str | None = None, hostsPath: str | None = None) -> list[Watch]:
    """Every host's own root, then the watch list's entries, then those of the lists it includes (read-only)."""
    watches = [Watch(host=name, path=host.root) for name, host in hostsModule.loadHosts(hostsPath).items()]
    seen: set = set()

    def read(listPath: str, included: bool):
        listPath = os.path.abspath(os.path.expanduser(listPath))
        if listPath in seen:
            return
        seen.add(listPath)
        entries = _readList(listPath)
        for entry in entries.get("watch") or []:
            watch = Watch(**{**entry, "source": listPath})
            watch.readOnly = watch.readOnly or included
            watches.append(watch)
        for other in entries.get("include") or []:
            read(os.path.join(os.path.dirname(listPath), os.path.expanduser(other)), True)

    read(runsFile(path), False)
    unique: dict = {}
    for watch in watches:
        unique.setdefault(watch.key, watch)
    return list(unique.values())


def addWatch(host: str, path: str, description=None, owner=None, readOnly=False, listPath=None) -> Watch:
    """Add a directory to follow to the watch list (or update its entry)."""
    listPath = runsFile(listPath)
    entries = _readList(listPath)
    watch = Watch(host, path, description, owner, readOnly)
    entry = {k: v for k, v in asdict(watch).items() if v not in (None, False) and k != "source"}
    kept = [e for e in entries.get("watch") or [] if (e.get("host"), e.get("path")) != (host, path)]
    entries["watch"] = [*kept, entry]
    _writeList(listPath, entries)
    return watch


def removeWatch(host: str, path: str, listPath=None) -> bool:
    """Stop following a directory; whether the watch list had it."""
    listPath = runsFile(listPath)
    entries = _readList(listPath)
    before = entries.get("watch") or []
    entries["watch"] = [e for e in before if (e.get("host"), e.get("path")) != (host, path)]
    _writeList(listPath, entries)
    return len(entries["watch"]) != len(before)


def _writeList(listPath: str, entries: dict) -> None:
    os.makedirs(os.path.dirname(listPath), exist_ok=True)
    yaml = YAML()
    yaml.default_flow_style = False
    with open(listPath, "w") as f:
        yaml.dump(entries, f)


def _when(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


class Monitor:
    """
    The runs of a watch list, gathered from their machines, machines asked at most every ``maxAge`` seconds.

    Safe to share between threads: the GUI serves it to whatever asks.
    """

    def __init__(self, runsPath: str | None = None, hostsPath: str | None = None, maxAge: float = MAX_AGE_SECONDS):
        self.runsPath = runsPath
        self.hostsPath = hostsPath
        self.maxAge = maxAge
        self._lock = threading.Lock()
        self._hostLocks: dict = {}
        self._scans: dict = {}  # host name -> (time, answer)
        self._source = None

    # -- machines ------------------------------------------------------------------------------------------------

    def host(self, name: str) -> hostsModule.Host:
        known = hostsModule.loadHosts(self.hostsPath)
        return known.get(name) or hostsModule.Host(name=name, address=name)

    def _call(self, host: hostsModule.Host, argv: list[str]) -> str:
        """Run :py:mod:`armi.utils.progress` with ``argv`` on ``host``; what it prints."""
        if host.isLocal:
            done = subprocess.run(
                [host.interpreter, progress.__file__, *argv],
                capture_output=True,
                text=True,
                timeout=SCAN_TIMEOUT,
                stdin=subprocess.DEVNULL,
            )
        else:
            if self._source is None:
                with open(progress.__file__, "rb") as f:
                    self._source = base64.b64encode(f.read()).decode()
            runner = host.runner()
            runner.ensureConnected()
            command = shlex.join([host.interpreter, "-c", _BOOT, self._source, *argv])
            done = subprocess.run(
                [*runner.sshCommand(), host.address, command],
                capture_output=True,
                text=True,
                timeout=SCAN_TIMEOUT,
                stdin=subprocess.DEVNULL,
            )
        if done.returncode != 0:
            message = (done.stderr or done.stdout or "").strip().splitlines()
            raise RuntimeError(message[-1] if message else f"exit code {done.returncode}")
        return done.stdout

    def _scanHost(self, name: str, watches: list[Watch], refresh: bool) -> dict:
        with self._lock:
            lock = self._hostLocks.setdefault(name, threading.Lock())
        with lock:
            cached = self._scans.get(name)
            if cached and not refresh and time.time() - cached[0] < self.maxAge:
                return cached[1]
            started = time.time()
            try:
                answer = json.loads(
                    self._call(self.host(name), ["scan", json.dumps([{"path": w.path} for w in watches])])
                )
                answer["error"] = None
            except subprocess.TimeoutExpired:
                answer = {"error": f"no answer in {SCAN_TIMEOUT:.0f} s", "entries": []}
            except Exception as error:
                answer = {"error": str(error) or type(error).__name__, "entries": []}
            answer["askedSeconds"] = round(time.time() - started, 2)
            answer["asked"] = progress.now()
            self._scans[name] = (time.time(), answer)
            return answer

    # -- the snapshot ---------------------------------------------------------------------------------------------

    def snapshot(self, refresh: bool = False, everything: bool = False) -> dict:
        """
        Every machine of the watch list and what runs there, as plain data.

        Groups (launches working in one directory, or a watched tree) that finished more than :py:data:`RECENT_HOURS`
        ago are left out unless ``everything`` is asked for; ``hidden`` counts them.
        """
        watches = loadWatches(self.runsPath, self.hostsPath)
        byHost: dict = {}
        for watch in watches:
            byHost.setdefault(watch.host, []).append(watch)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(byHost))) as pool:
            futures = {name: pool.submit(self._scanHost, name, ws, refresh) for name, ws in byHost.items()}
            answers = {name: future.result() for name, future in futures.items()}
        machines = []
        for name, ws in byHost.items():
            answer = answers[name]
            entries = []
            for watch, scanned in zip(ws, answer.get("entries") or [{}] * len(ws)):
                if watch.source is None and scanned.get("error"):
                    continue  # a host's root that is not there: nothing launched on it yet
                entries.append(_entry(watch, scanned, everything))
            machines.append(
                {
                    "name": name,
                    "error": answer.get("error"),
                    "machine": answer.get("machine"),
                    "asked": answer.get("asked"),
                    "askedSeconds": answer.get("askedSeconds"),
                    "entries": entries,
                }
            )
        return {"time": progress.now(), "user": getpass.getuser(), "machines": machines}

    # -- looking closer, and stopping ------------------------------------------------------------------------------

    def _watchFor(self, hostName: str, path: str) -> Watch:
        """The watch a path on a host falls under; a path under none of them is not the monitor's to touch."""
        path = os.path.normpath(path)
        for watch in loadWatches(self.runsPath, self.hostsPath):
            if watch.host != hostName:
                continue
            for root in self._roots(watch):
                if path == root or path.startswith(root.rstrip("/") + "/"):
                    return watch
        raise PermissionError(f"{path} on {hostName} is under nothing on the watch list")

    def _roots(self, watch: Watch) -> list[str]:
        """Where a watch reaches, as its machine's last scan saw it: its path, and where its launches work."""
        cached = self._scans.get(watch.host)
        for scanned in (cached[1].get("entries") or []) if cached else []:
            if scanned.get("given") == watch.path:
                return [scanned["path"], *(group["path"] for group in scanned.get("groups") or [])]
        local = self.host(watch.host).isLocal
        return [os.path.normpath(os.path.expanduser(watch.path) if local else watch.path)]

    def tail(self, hostName: str, path: str, lines: int = 200) -> str:
        """The end of a log or listing of a run being followed."""
        self._watchFor(hostName, os.path.dirname(path))
        return self._call(self.host(hostName), ["tail", path, str(int(lines))])

    def stop(self, hostName: str, path: str, kind: str) -> str:
        """
        Ask a launch or a case of yours to stop, by putting its stop file in its directory; what was asked.

        A launch stops its command and everything it started; a case's worker kills its task.
        """
        watch = self._watchFor(hostName, path)
        if not watch.writable:
            raise PermissionError(f"{path} on {hostName} is followed read-only ({watch.owner or 'shared list'})")
        names = {"launch": launcher.STOP_FILE, "case": caseWorker.STOP_FILE}
        if kind not in names:
            raise ValueError(f"Only a launch or a case can be stopped, not a {kind}")
        target = os.path.join(path, names[kind])
        host = self.host(hostName)
        if host.isLocal:
            with open(target, "w") as f:
                f.write("stop requested from the monitor\n")
        else:
            runner = host.runner()
            runner._ssh(f"touch {shlex.quote(target)}")
        self._scans.pop(hostName, None)
        return target


def _entry(watch: Watch, scanned: dict, everything: bool) -> dict:
    """One watched path, as scanned, with its old groups left out unless everything is asked for."""
    entry = {
        "key": watch.key,
        "host": watch.host,
        "given": watch.path,
        "path": scanned.get("path", watch.path),
        "description": watch.description,
        "owner": watch.owner,
        "writable": watch.writable,
        "source": watch.source,
        "kind": scanned.get("kind"),
        "error": scanned.get("error"),
        "warning": scanned.get("warning"),
        "hidden": 0,
    }
    if scanned.get("kind") == "root":
        groups = [_withActivity(group) for group in scanned.get("groups") or []]
    elif scanned.get("kind") == "tree":
        # a folder followed on purpose is always shown, even before anything in it keeps progress records
        name = os.path.basename(entry["path"].rstrip("/")) or entry["path"]
        group = {"path": entry["path"], "name": name, "launches": [], "tree": scanned.get("tree"), "followed": True}
        groups = [_withActivity(group)]
    else:
        groups = []
    if not everything:
        kept = [g for g in groups if g["active"] or g["recent"] or g.get("followed")]
        entry["hidden"] = len(groups) - len(kept)
        groups = kept
    entry["groups"] = groups
    return entry


def _withActivity(group: dict) -> dict:
    """A group, marked active if anything in it is waiting or running, and recent if anything moved lately."""
    rollup = (group.get("tree") or {}).get("rollup") or {}
    states = {**rollup.get("states", {}), **rollup.get("caseStates", {})}
    launches = group.get("launches") or []
    active = any(launch.get("state") in progress.ACTIVE for launch in launches)
    active = active or any(states.get(state) for state in progress.ACTIVE)
    stamps = [_when(rollup.get("latest"))]
    for launch in launches:
        stamps += [_when(launch.get(key)) for key in ("heartbeat", "finished", "submitted")]
    latest = max((s for s in stamps if s), default=None)
    group["active"] = active
    group["latest"] = latest
    group["recent"] = bool(latest and time.time() - latest < RECENT_HOURS * 3600)
    return group
