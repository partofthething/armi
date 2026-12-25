"""
Long runs started on a host and left to run there, on frozen code, followed by name.

A study that runs for hours should not depend on the terminal or connection that started it, nor on the working
tree it was started from staying as it was. :py:func:`launch` sends a command to a :py:class:`~armi.cases.hosts.Host`
as a named launch:

* the code is frozen first (:py:mod:`~armi.cases.codeSnapshots`): ARMI, the application and its plugins, and any
  other repositories named, each at its commit, copied to the host once and imported from there;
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
import json
import os
import shlex
import shutil
import socket
import subprocess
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
        """The launch's status file: ``{"state": ...}``, or ``{"state": "unknown"}`` before it has written one."""
        text = self._shell.read(os.path.join(self.directory, launcher.STATUS_FILE))
        return json.loads(text) if text else {"state": "unknown"}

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
        while (status := self.status())["state"] not in launcher.FINISHED:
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
        The least free disk it may leave: :py:data:`armi.utils.launcher.MIN_FREE_GB` by default (10 GB, or the host's
        ``ARMI_MIN_FREE_GB``).
    """
    existing = Launch(host, name)
    state = existing.status()["state"]
    if state in ("waiting", "running"):
        raise RuntimeError(f"{existing} is already {state}; stop it first, or launch under another name")
    shell, root, directory = existing._shell, existing.root, existing.directory
    shell.run(f"mkdir -p {shlex.quote(directory)}")

    frozen, pythonPath = [], []
    if freezeCode:
        cache = os.path.expanduser(CODE_CACHE)
        frozen = codeSnapshots.freeze(cache, repositories=repositories)
        codeRoot = os.path.join(root, "code")
        for repository in frozen:
            shell.copy(os.path.join(cache, repository.directory), os.path.join(codeRoot, repository.directory))
        pythonPath = codeSnapshots.pythonPath(frozen, codeRoot)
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
        "pythonPath": pythonPath,
        "code": [asdict(r) for r in frozen],
        "inputs": inputRecord,
        "disk": {
            "estimateGB": diskGB or 0.0,
            "path": diskPath or cwd,
            "minFreeGB": launcher.MIN_FREE_GB if minFreeGB is None else minFreeGB,
        },
        "submitted": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "submittedFrom": socket.gethostname(),
    }
    with tempfile.TemporaryDirectory() as scratch:
        with open(os.path.join(scratch, launcher.JOB_FILE), "w") as f:
            json.dump(job, f, indent=1)
        # the launcher goes beside its job and runs from there on the standard library alone, so it starts the same
        # whatever ARMI (if any) the host has, and loading ARMI there cannot keep a launch from starting
        shutil.copy(launcher.__file__, os.path.join(scratch, LAUNCHER_FILE))
        shell.copy(scratch, directory)

    if diskGB and not after:
        _checkDisk(shell, host, directory, job)

    steps = [f"cd {shlex.quote(directory)}"]
    if host.setup:
        steps.append(host.setup)
    if pythonPath:
        steps.append("export PYTHONPATH=" + shlex.quote(os.pathsep.join(pythonPath)) + '"${PYTHONPATH:+:$PYTHONPATH}"')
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


def launches(host: Host) -> dict[str, dict]:
    """Every launch on a host, with its status, by name."""
    shell = _Shell(host)
    root = os.path.join(_root(shell), "launches")
    script = (
        f"cd {shlex.quote(root)} 2>/dev/null || exit 0; "
        'for d in */; do printf "%s\\t" "${d%/}"; '
        f'cat "${{d}}{launcher.STATUS_FILE}" 2>/dev/null | tr -d "\\n"; echo; done'
    )
    out = {}
    for line in shell.run(script, capture=True).splitlines():
        name, _, text = line.partition("\t")
        try:
            out[name] = json.loads(text) if text.strip() else {"state": "unknown"}
        except ValueError:
            out[name] = {"state": "unreadable"}
    return out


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
