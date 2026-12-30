"""
Long runs started on a host and left to run there, on frozen code, followed by name.

A study that runs for hours should not depend on the terminal or connection that started it, nor on the working
tree it was started from staying as it was. :py:func:`launch` sends a command to a :py:class:`~armi.cases.hosts.Host`
as a named launch:

* the code is frozen first (:py:mod:`~armi.cases.codeSnapshots`): ARMI, the application and its plugins, and any
  other repositories named, each at its commit, copied to the host once. A launch from a tree with uncommitted
  changes or untracked files is refused (:py:class:`DirtyTree`) before anything is sent, unless ``allowDirty``.
  The host builds a venv of them (:py:func:`venvSpec`): the third-party packages of the driving project's
  ``uv.lock``, the frozen copies installed (not editable, so their entry points work), once per set of commits, lock
  and Python, and then read-only. The command's ``python`` is that venv's, called directly, with no ``PYTHONPATH``;
* an ``inputs`` directory, if given, is copied into the launch's own directory, so the launch has its own copy to
  write into and later edits here do not reach it;
* the launch starts detached on the host (:py:mod:`armi.utils.launcher`, copied beside its job) with the host's setup
  and environment, including its memory guard floor, and keeps a status file there;
* it can come ``after`` other launches on the same host, and then starts only once they are done, and not at all if
  one of them failed or was stopped. A chain of stages, or a queue of runs, is a list of launches;
* it may say how much disk it will write (``diskGB``, under ``diskPath``), and is then refused, not started, if that
  would leave less than ``minFreeGB`` free there, counting what the launches running on that filesystem still expect
  to write (:py:func:`armi.utils.launcher.diskCheck`). Without ``after`` it is checked here, before it is sent, and
  again by the launcher as it starts; a launch that waits is checked when it starts.

Each launch is the directory ``<host root>/launches/<name>``: the job (``launch.json``, with the commits of
everything frozen), its status, its log and, by default, where the command runs. :py:class:`Launch` follows it from
here: its status, the tail of its log, waiting for it, stopping it. ``armi launch`` and ``armi launches`` do the same
from the command line.

A host must be POSIX (Linux, macOS): the launcher detaches with Python's ``os.setsid()`` and stops a run by its
process group. Launching needs ``bash``, ``nohup``, ``ssh``, ``rsync`` and ``git`` here, which on Windows means WSL.
"""

import datetime
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict

from armi import runLog
from armi.cases import codeSnapshots
from armi.cases.hosts import Host
from armi.utils import launcher

#: Where frozen code is kept on this machine before it is copied to a host.
#: The launcher as it is copied into each launch directory.
LAUNCHER_FILE = "launcher.py"

CODE_CACHE = os.environ.get("ARMI_CODE_CACHE") or os.path.join("~", ".cache", "armi", "code")


class DirtyTree(RuntimeError):
    """A launch refused because a repository it would freeze has uncommitted changes or untracked files."""


class Refused(RuntimeError):
    """A launch the host has no room for: what its disk check says."""


class _Shell:
    """Commands and copies on a host, wherever it is."""

    def __init__(self, host: Host):
        self.host = host
        self.runner = None if host.isLocal else host.runner()

    def run(self, command: str, capture: bool = False, check: bool = True) -> str:
        if self.runner is None:
            done = subprocess.run(
                ["bash", "-c", command], check=check, capture_output=capture, text=True, stdin=subprocess.DEVNULL
            )
        else:
            done = self.runner._ssh("bash -c " + shlex.quote(command), check=check, capture=capture)
        return (done.stdout or "") if capture else ""

    def copy(self, source: str, destination: str, files: Sequence[str] | None = None) -> None:
        """Copy the directory ``source`` here into ``destination`` there: all of it, or just ``files`` in it."""
        options, listing = [], None
        if files is not None:
            listing = "\n".join(files) + "\n"
            options = ["--files-from=-"]
        if self.runner is None:
            os.makedirs(destination, exist_ok=True)
            target = destination + "/"
        else:
            self.run(f"mkdir -p {shlex.quote(destination)}")
            self.runner.ensureConnected()
            options += ["-e", shlex.join(self.runner.sshCommand())]
            target = f"{self.host.address}:{destination}/"
        subprocess.run(["rsync", "-a", *options, source + "/", target], check=True, input=listing, text=True)

    def read(self, path: str) -> str | None:
        text = self.run(f"cat {shlex.quote(path)} 2>/dev/null || true", capture=True)
        return text or None

    def home(self) -> str:
        return self.run('printf %s "$HOME"', capture=True)


def _root(shell: _Shell) -> str:
    root = shell.host.root
    if root == "~" or root.startswith("~/"):
        root = shell.home() + root[1:]
    return root


def hostRoot(host: Host) -> str:
    """The host's root directory, as a path on the host (``~`` expanded there)."""
    return _root(_Shell(host))


class Launch:
    """A launch on a host, followed by name."""

    def __init__(self, host: Host, name: str):
        self.host = host
        self.name = name
        self._shell = _Shell(host)
        self.root = _root(self._shell)

    @property
    def directory(self) -> str:
        return os.path.join(self.root, "launches", self.name)

    def __repr__(self):
        return f"<Launch {self.name} on {self.host.name}>"

    def status(self) -> dict:
        """
        The launch's status as it stands (:py:func:`assessed`): its status file, ``dead`` or ``stale`` if the
        launcher is gone, or ``{"state": "unknown"}`` before it has written one.
        """
        quoted = shlex.quote(self.directory)
        out = self._shell.run(f"cd {quoted} 2>/dev/null && {{ {_PROBE}; _probe .; }} || true", capture=True)
        return _parseProbe(out).get(".", {"state": "unknown"})

    def job(self) -> dict | None:
        text = self._shell.read(os.path.join(self.directory, launcher.JOB_FILE))
        return json.loads(text) if text else None

    def log(self, lines: int = 40) -> str:
        path = shlex.quote(os.path.join(self.directory, launcher.LOG_FILE))
        return self._shell.run(f"tail -n {int(lines)} {path} 2>/dev/null || true", capture=True)

    def stop(self) -> None:
        """Ask the launch to stop: it stops its command and everything that started, or never starts it."""
        self._shell.run(f"touch {shlex.quote(os.path.join(self.directory, launcher.STOP_FILE))}")

    def wait(self, pollSeconds: float = 300.0) -> dict:
        """Wait for the launch to finish; its final status."""
        while (status := self.status())["state"] not in (*launcher.FINISHED, "dead"):
            time.sleep(pollSeconds)
        return status


def launch(
    host: Host,
    name: str,
    argv: Sequence[str],
    inputs: str | None = None,
    cwd: str | None = None,
    after: Sequence[str] = (),
    env: dict | None = None,
    freezeCode: bool = True,
    repositories: Sequence[str] = (),
    description: str | None = None,
    diskGB: float | None = None,
    diskPath: str | None = None,
    minFreeGB: float | None = None,
    lock: str | None = None,
    allowDirty: bool = False,
) -> Launch:
    """
    Start ``argv`` on ``host`` as the launch ``name``, and return it.

    Parameters
    ----------
    inputs : str, optional
        A local directory copied into the launch directory before it starts. In a git working tree, only what git
        sees is copied (tracked files, as they are now, and untracked ones it does not ignore), so the outputs of
        runs made there stay behind.
    cwd : str, optional
        Where the command runs: relative to the launch directory (the default), or absolute on the host.
    after : list of str
        Launches on the same host this one waits for.
    env : dict, optional
        More environment variables, over the host's own. A value starting ``~/`` is under the home directory on the
        host.
    freezeCode : bool
        Run on frozen code (the default), or on whatever the host's environment imports.
    repositories : list of str
        More git working trees to freeze with the application's, whose packages the command imports.
    description : str, optional
        What the launch is for, in a sentence, for whoever follows it (``armi runs``, the GUI's Runs view).
    diskGB : float, optional
        The most the launch will write, in GB: its estimate, counted against the disk until it has written it.
    diskPath : str, optional
        Where it writes (absolute on the host, ``~/`` allowed): the filesystem checked, and the directory whose growth
        is what it has written. The working directory by default.
    minFreeGB : float, optional
        The least free disk it may leave (:py:data:`armi.utils.launcher.MIN_FREE_GB`, 50 GB, by default).
    lock : str, optional
        The ``uv.lock`` of the project that drives the run, whose third-party packages the venv of the frozen code is
        built with (:py:func:`venvSpec`). Needed with ``freezeCode``.
    allowDirty : bool
        Freeze repositories with uncommitted changes (as ``git stash create`` commits, recorded as ``dirty``) rather
        than refuse the launch with :py:class:`DirtyTree`, before anything is sent, as by default.
    """
    if freezeCode and not lock:
        raise ValueError("A launch on frozen code needs the uv.lock its venv is built from (lock)")
    if freezeCode and not allowDirty:
        tops = codeSnapshots.repositoryTops(repositories=repositories)
        dirty = {top: status for top in tops if (status := codeSnapshots.uncommitted(top))}
        if dirty:
            listing = "\n".join(f"{top}:\n{status}" for top, status in dirty.items())
            raise DirtyTree(f"{name} not launched; commit or remove these first, or allow a dirty launch:\n{listing}")
    existing = Launch(host, name)
    state = existing.status()["state"]
    if state in ("waiting", "building", "running"):
        raise RuntimeError(f"{existing} is already {state}; stop it first, or launch under another name")
    shell, root, directory = existing._shell, existing.root, existing.directory
    shell.run(f"mkdir -p {shlex.quote(directory)}")

    scratch = tempfile.mkdtemp(prefix="armi-launch-")
    frozen, venv = [], None
    if freezeCode:
        cache = os.path.expanduser(CODE_CACHE)
        frozen = codeSnapshots.freeze(cache, repositories=repositories)
        codeRoot = os.path.join(root, "code")
        for repository in frozen:
            shell.copy(os.path.join(cache, repository.directory), os.path.join(codeRoot, repository.directory))
        venv = venvSpec(host, root, codeRoot, frozen, lock, scratch)
    inputRecord = None
    if inputs:
        shell.copy(os.path.abspath(inputs), directory, files=_inputFiles(inputs))
        inputRecord = {"source": os.path.abspath(inputs), **_describe(inputs)}

    job = {
        "name": name,
        "description": description,
        "argv": list(argv),
        "cwd": cwd,
        "after": list(after),
        "env": {**host.environment(), **(env or {})},
        "code": [asdict(r) for r in frozen],
        "venv": venv,
        "inputs": inputRecord,
        "disk": {
            "estimateGB": diskGB or 0.0,
            "path": diskPath or cwd,
            "minFreeGB": launcher.MIN_FREE_GB if minFreeGB is None else minFreeGB,
        },
        "submitted": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "submittedFrom": socket.gethostname(),
    }
    try:
        with open(os.path.join(scratch, launcher.JOB_FILE), "w") as f:
            json.dump(job, f, indent=1)
        # the launcher goes beside its job and runs from there on the standard library alone, so it starts the same
        # whatever ARMI (if any) the host has, and loading ARMI there cannot keep a launch from starting
        shutil.copy(launcher.__file__, os.path.join(scratch, LAUNCHER_FILE))
        shell.copy(scratch, directory)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    if diskGB and not after:
        _checkDisk(shell, host, directory, job)

    steps = [f"cd {shlex.quote(directory)}"]
    if host.setup:
        steps.append(host.setup)
    python = shlex.quote(host.interpreter)
    steps.append(
        f"(nohup {python} -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "
        f"{python} -I {LAUNCHER_FILE} . > launcher.out 2>&1 < /dev/null &)"
    )
    shell.run(" && ".join(steps))
    runLog.important(
        f"Launched {name} on {host.name}: {shlex.join(argv)}" + (f", after {', '.join(after)}" if after else "")
    )
    return existing


def venvSpec(host: Host, root: str, codeRoot: str, frozen, lock: str, scratch: str) -> dict:
    """
    How the launch's venv is built on ``host``, with its third-party requirements written into ``scratch``: those of
    ``lock`` (a ``uv.lock``), less the frozen repositories' own projects and the host's own packages
    (:py:attr:`Host.venvPackages`), which are installed from the frozen trees and the host. Its key, and so its
    directory under the host root, is a hash of everything it is built from: the frozen commits, the lock, the
    Python version and the host's packages.
    """
    lock = os.path.abspath(lock)
    projects = sorted(filter(None, (codeSnapshots.projectName(r.source) for r in frozen)))
    excluded = [*projects, *host.venvPackages]
    export = subprocess.run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-hashes",
            "--no-header",
            "--format",
            "requirements-txt",
            "--no-emit-project",
            "--project",
            os.path.dirname(lock),
            *[a for name in excluded for a in ("--no-emit-package", name)],
        ],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout
    with open(os.path.join(scratch, launcher.REQUIREMENTS_FILE), "w") as f:
        f.write(export)
    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    with open(lock, "rb") as f:
        lockSha = hashlib.sha256(f.read()).hexdigest()
    basis = {
        "commits": sorted((r.name, r.commit) for r in frozen),
        "lock": lockSha,
        "python": python,
        "packages": dict(sorted(host.venvPackages.items())),
    }
    key = hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()[:16]
    return {
        "key": key,
        "path": os.path.join(root, "venvs", key),
        "python": python,
        "lock": lock,
        "lockSha256": lockSha,
        "trees": [os.path.join(codeRoot, r.directory) for r in frozen],
        "packages": list(host.venvPackages.values()),
    }


def _checkDisk(shell: _Shell, host: Host, directory: str, job: dict) -> None:
    """Refuse a launch, before it is started, whose disk estimate the host has no room for (the launcher's check)."""
    disk = job["disk"]
    path = disk["path"] or "."
    if not path.startswith(("/", "~")):
        path = os.path.join(directory, path)
    if path.startswith("~/"):
        path = shell.home() + path[1:]
    command = (
        f"cd {shlex.quote(directory)} && ARMI_LAUNCHES_ROOT={shlex.quote(os.path.dirname(directory))} "
        f"{shlex.quote(host.interpreter)} -I {LAUNCHER_FILE} --disk {shlex.quote(path)} {disk['estimateGB']} "
        f'{disk["minFreeGB"]}; echo "rc=$?"'
    )
    out = shell.run(command, capture=True, check=False).strip().splitlines()
    if not out or out[-1] != "rc=0":
        raise Refused(f"{job['name']} refused on {host.name}: {' '.join(out[:-1]) or 'the disk check failed'}")


#: The states of a launch not yet finished, by its record.
ACTIVE = ("waiting", "building", "running")
#: A launch active by its record whose last heartbeat (or start) is older than this, in seconds, is ``stale``.
STALE_SECONDS = float(os.environ.get("ARMI_LAUNCH_STALE_SECONDS") or 1800)

#: Shell: ``_probe <launch dir>`` prints the host's name and clock, then the launch's name, whether its launcher's
#: pid is alive on the host (``/proc`` sees everyone's processes), and its status file on one line.
_PROBE = (
    'printf "#\\t%s\\t%s\\n" "$(uname -n)" "$(date +%s)"; '
    '_probe() { f="$1/' + launcher.STATUS_FILE + '"; '
    'pid=$(sed -n \'s/.*"launcherPid": *\\([0-9][0-9]*\\).*/\\1/p\' "$f" 2>/dev/null | head -n 1); '
    'a=0; [ -n "$pid" ] && [ -d "/proc/$pid" ] && a=1; '
    'printf "%s\\t%s\\t" "${1%/}" "$a"; cat "$f" 2>/dev/null | tr -d "\\n"; echo; }'
)


def _parseProbe(out: str) -> dict[str, dict]:
    hostName, hostClock, statuses = None, None, {}
    for line in out.splitlines():
        if line.startswith("#\t"):
            _, hostName, clock = line.split("\t")
            hostClock = float(clock)
            continue
        name, _, rest = line.partition("\t")
        alive, _, text = rest.partition("\t")
        try:
            status = json.loads(text) if text.strip() else {"state": "unknown"}
        except ValueError:
            status = {"state": "unreadable"}
        statuses[name] = assessed(status, hostName=hostName, launcherAlive=alive == "1", hostClock=hostClock)
    return statuses


def _epoch(stamp: str | None) -> float | None:
    try:
        return datetime.datetime.fromisoformat(stamp).timestamp() if stamp else None
    except ValueError:
        return None


def assessed(status: dict, hostName: str | None, launcherAlive: bool, hostClock: float | None) -> dict:
    """
    A launch's status as it stands, read from its record and its host; the record itself is never changed.

    A record still ``waiting``, ``building`` or ``running`` whose launcher's process is gone from the host it ran on
    is ``dead`` (a launcher that crashed, or a host that rebooted); one whose last heartbeat, or start, is older than
    :py:data:`STALE_SECONDS` by the host's clock is ``stale`` (a launcher hung, a pid reused, or a record from another
    host's name). Either keeps the state its record says in ``recordedState``.
    """
    state = status.get("state")
    if state not in ACTIVE:
        return status
    if status.get("launcherPid") and status.get("host") == hostName and not launcherAlive:
        return dict(status, state="dead", recordedState=state)
    last = max(
        (t for t in map(_epoch, (status.get("heartbeat"), status.get("started"), status.get("submitted"))) if t),
        default=None,
    )
    if last is not None and hostClock is not None and hostClock - last > STALE_SECONDS:
        return dict(status, state="stale", recordedState=state)
    return status


def launches(host: Host) -> dict[str, dict]:
    """Every launch on a host, with its status as it stands (:py:func:`assessed`), by name."""
    shell = _Shell(host)
    root = os.path.join(_root(shell), "launches")
    script = f'cd {shlex.quote(root)} 2>/dev/null || exit 0; {_PROBE}; for d in */; do _probe "${{d%/}}"; done'
    return _parseProbe(shell.run(script, capture=True))


def _inputFiles(path: str) -> list[str] | None:
    """The files of an inputs directory git sees, relative to it; None (everything) outside a working tree."""
    if codeSnapshots.repositoryOf(os.path.abspath(path)) is None:
        return None
    listing = codeSnapshots._git(os.path.abspath(path), "ls-files", "--cached", "--others", "--exclude-standard", ".")
    return [f for f in listing.splitlines() if os.path.isfile(os.path.join(path, f))]


def _describe(path: str) -> dict:
    """The commit of a directory in a git working tree, and whether it has changes since."""
    top = codeSnapshots.repositoryOf(os.path.abspath(path))
    if top is None:
        return {}
    relative = os.path.relpath(os.path.abspath(path), top)
    try:
        commit = codeSnapshots._git(top, "rev-parse", "--verify", "HEAD")
    except subprocess.CalledProcessError:
        commit = None  # a repository with nothing committed yet
    return {
        "commit": commit,
        "dirty": bool(codeSnapshots._git(top, "status", "--porcelain", "--", relative)),
    }
