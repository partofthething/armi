"""
Run the cases of a suite in parallel, locally, on another machine over SSH, or (by subclassing) on a batch system.

A :py:class:`SuiteRunner` turns each case into a job:

* **Cached.** A job's hash covers its input files, its task and the hashes of the jobs it depends on. A case whose
  directory already holds a successful result with the same hash is not run again, so a suite can be rerun after
  adding cases, after a crash or after editing one input, and only what changed runs. Pass ``rerun=True`` to force it.
* **Ordered.** Jobs run as soon as the cases they depend on (``Case.addExplicitDependency`` or plugin-defined
  dependencies) have succeeded, up to ``maxWorkers`` at once. Dependents of a failed case are skipped. A task receives
  its dependencies' directories, to reuse what they produced (see :py:func:`linkProducts`).
* **Self-contained.** The job file, the inputs and the results all live in the case directory, and the worker
  (:py:mod:`armi.utils.caseWorker`) only needs that directory. Paths between dependent cases are stored relative to each
  other, so a tree of cases can be run anywhere it is copied.

Backends implement one primitive, :py:meth:`SuiteRunner.runCommand`: run a command in a directory, wherever the backend
runs things, and leave the directory holding what it wrote. A case job is just the worker command run in the case
directory. :py:class:`LocalRunner` runs commands as subprocesses; :py:class:`SshRunner` copies the directory to a
remote host with rsync, runs the command there and copies it back; :py:class:`SlurmRunner` submits each command as a
batch job on a cluster that shares the file system, and many at once as a job array; :py:class:`HostPool` spreads
commands over several of these, each taking as many at once as it has room for. Another batch system (PBS, say)
follows the Slurm runner: write a script that runs the command in the directory, submit it and wait for it.

Because the primitive knows nothing about cases, the same runners serve work in the middle of a run:
:py:meth:`SuiteRunner.runCommands` runs many external code inputs (one directory each, optionally ordered) in parallel
on whichever backend it is given, and :py:func:`armi.cases.branches.runBranches` can hand perturbed copies of the
live reactor to a runner as snapshots. Collective operations within one calculation (scatter blocks, gather
results) stay with :py:mod:`armi.mpiActions`.

Typical use::

    suite = builder.buildSuite(namingFunc=..., task="mypackage.tasks:screen")
    results = suite.run(LocalRunner(maxWorkers=10, timeout=600))
    suite.writeResultsTable("screen.csv")
"""

import concurrent.futures
import contextlib
import hashlib
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from armi import runLog
from armi.cases import tasks
from armi.utils import caseWorker as worker, launcher, progress

# The runners' own return codes sit below every code a command can return: ``subprocess`` gives a command ended by
# signal N the code -N, so a command killed from outside (SIGKILL, -9) must not read as one of these.

#: What :py:meth:`SuiteRunner.runCommand` returns for a command killed at its timeout.
TIMED_OUT = -1000

#: What :py:meth:`SuiteRunner.runCommands` returns for a command not run because one it runs after failed.
SKIPPED = -1001

#: What :py:class:`SlurmRunner` returns for a job that ended without recording an exit code (cancelled, say, or
#: killed at the batch system's time limit).
LOST = -1002

#: What :py:class:`LocalRunner` returns for a command the :py:class:`MemoryGuard` stopped more often than it reruns
#: one.
OUT_OF_MEMORY = -1003

#: What :py:class:`SshRunner` returns when copying a command's directory to or from the host, or starting the command
#: there, failed (the host refused the connection, say): the command may not have run, and a retry may well succeed.
UNREACHABLE = -1004
#: The file in a remote run's directory that holds its command's exit code, so a run outlives a lost connection.
EXIT_FILE = ".armi-exit"
#: The exit code ssh gives when the connection itself fails.
SSH_FAILED = 255


def _timedOut(returnCode: int, timeout: float | None, elapsed: float | None) -> bool:
    """Whether ``returnCode`` means a command ran into its ``timeout``.

    ``timeout`` exits 124 when it ends a command at the limit, and 137 (128+9, SIGKILL) when the
    command ignored SIGTERM and the grace period escalated to SIGKILL. But an external SIGKILL -- the
    OOM killer, say -- is *also* 137, at any elapsed time, so 137 alone does not prove a timeout: only
    call it one when a limit was set and, where the elapsed time is known, the run actually lasted that
    long. With no limit there is no ``timeout`` wrapper, so neither code is a timeout. ``elapsed`` is
    ``None`` when the caller cannot measure it (an asynchronously-run batch job, say), and a 137 under a
    requested limit is then taken at its word.
    """
    if not timeout or returnCode not in (124, 137):
        return False
    if returnCode == 124:
        return True
    return elapsed is None or elapsed >= timeout


if TYPE_CHECKING:
    from armi.cases.case import Case
    from armi.cases.threadBudget import ThreadBudget


@dataclass(eq=False)
class Job:
    """One case, ready to run: where it runs, what it runs and what it waits for."""

    case: "Case"
    directory: str
    settingsFile: str
    inputFiles: list[str]
    dependencies: list["Job"] = field(default_factory=list)
    hash: str = ""

    @property
    def title(self) -> str:
        return self.case.title

    @property
    def task(self) -> str:
        return self.case.task or tasks.DEFAULT_TASK

    def result(self) -> dict | None:
        """The result in the case directory, if any."""
        return launcher.readJson(os.path.join(self.directory, worker.RESULT_FILE))

    def isDone(self) -> bool:
        """Whether the directory already holds a successful result for exactly these inputs."""
        result = self.result()
        return bool(result) and result["status"] == "ok" and result["hash"] == self.hash

    def record(self, **fields) -> dict:
        """Update the case's progress record (:py:mod:`armi.utils.progress`) in its directory."""
        return worker.record(
            self.directory,
            {"title": self.title, "task": self.task, "description": self.case.cs["comment"] or None},
            **fields,
        )

    def spec(self, app: str | None, timeout: float | None) -> dict:
        return {
            "title": self.title,
            "hash": self.hash,
            "settings": self.settingsFile,
            "task": self.task,
            "description": self.case.cs["comment"] or None,
            "app": app,
            "timeout": timeout,
            "dependencies": {d.title: os.path.relpath(d.directory, self.directory) for d in self.dependencies},
            "independentVariables": _jsonable(self.case.independentVariables),
        }


class SuiteRunner:
    """
    Runs a suite's cases as cached, dependency-ordered jobs, ``maxWorkers`` at a time, or as their threads fit in the
    runner's :py:attr:`budget`.

    Parameters
    ----------
    maxWorkers : int, optional
        Jobs running at once; no cap but the :py:attr:`budget` when None.
    timeout : float, optional
        Seconds a job may run before it and everything it started is killed.
    rerun : bool
        Run every job even if its directory holds a result for the same inputs.
    """

    #: The interpreter that runs case workers, wherever this runner runs them.
    python = "python3"

    #: The threads of the machine this runner's commands draw on (:py:class:`~armi.cases.threadBudget.ThreadBudget`);
    #: None where only ``maxWorkers`` bounds them.
    budget = None

    #: Threads a job, or a command that does not say, takes.
    threadsPerJob = 1

    def __init__(self, maxWorkers: int | None = 1, timeout: float | None = None, rerun: bool = False):
        self.maxWorkers = maxWorkers
        self.timeout = timeout
        self.rerun = rerun

    def claims(self, threads: Sequence[int]) -> list | None:
        """What items of ``threads`` each hold of :py:attr:`budget` (:py:func:`runGraph`); None without a budget."""
        budget = self.budget
        return None if budget is None else [(budget, t) for t in threads]

    def run(self, suite) -> dict[str, dict]:
        """Run the suite and return each case's result, by title."""
        jobs = self.plan(suite)
        app = _appSpec()
        pending = [job for job in jobs if self.rerun or not job.isDone()]
        statuses = {job.title: "cached" for job in jobs if job not in pending}
        runLog.important(f"{type(self).__name__}: {len(pending)} of {len(jobs)} cases to run, {len(statuses)} cached")
        for job in pending:
            job.record(state="waiting", queued=progress.now(), started=None, finished=None, pid=os.getpid())
        self.prepare(pending)

        position = {id(job): i for i, job in enumerate(pending)}
        waitsOn = [[position[id(d)] for d in job.dependencies if id(d) in position] for job in pending]
        outcomes = runGraph(
            len(pending),
            waitsOn,
            lambda i: self._runJob(pending[i], app),
            lambda s: s == "ok",
            self.maxWorkers,
            claims=self.claims([self.threadsPerJob] * len(pending)),
            labels=[job.title for job in pending],
        )
        for job, status in zip(pending, outcomes):
            if status is None:
                runLog.warning(f"Skipped {job.title}: a case it depends on did not succeed")
                job.record(state="skipped", finished=progress.now())
            statuses[job.title] = status or "skipped"

        return {job.title: self._finalResult(job, statuses[job.title]) for job in jobs}

    def _runJob(self, job: Job, app: str | None) -> str:
        """Write the job file, run the job and return its status."""
        with open(os.path.join(job.directory, worker.JOB_FILE), "w") as f:
            json.dump(job.spec(app, self.timeout), f, indent=1)
        try:
            self.execute(job)
        except Exception as error:
            runLog.error(f"{job.title}: the runner failed: {error}")
            return "failed"
        result = job.result()
        status = result["status"] if result and result["hash"] == job.hash else "failed"
        wall = result.get("wallSeconds") if result else None
        runLog.important(f"{job.title}: {status}" + (f" in {wall:.1f} s" if wall is not None else ""))
        return status

    @staticmethod
    def _finalResult(job, status) -> dict:
        """
        The job's result file if it belongs to these inputs, else just its status.

        Either way ``"outcome"`` says what happened this time: ``"cached"`` for a case whose earlier result stood,
        otherwise the status it ran to (or ``"skipped"``).
        """
        result = job.result()
        if result and result["hash"] == job.hash:
            return dict(result, outcome=status)
        return {"title": job.title, "hash": job.hash, "status": status, "outcome": status}

    def plan(self, suite) -> list[Job]:
        """Jobs for every enabled case, in dependency order, with their hashes."""
        cases = [c for c in suite if c.enabled]
        jobs = {}
        for case in cases:
            if not os.path.exists(case.cs.path) or not inputsOnDiskMatch(case):
                # A case changed since its inputs were written would otherwise run its old inputs, and its result
                # would stand under its old hash: write what the case says now.
                case.writeInputs(sourceDir=suite.cs.inputDirectory)
            directory = os.path.abspath(case.directory)
            jobs[case] = Job(
                case=case,
                directory=directory,
                settingsFile=os.path.relpath(os.path.abspath(case.cs.path), directory),
                inputFiles=_inputFiles(case),
            )
        for case, job in jobs.items():
            job.dependencies = [jobs[d] for d in case.dependencies if d in jobs]

        ordered: list[Job] = []
        seen: set = set()
        visiting: set = set()

        def visit(job):
            if job in seen:
                return
            if job in visiting:
                raise RuntimeError(f"Circular dependency through {job.title}")
            visiting.add(job)
            for dep in job.dependencies:
                visit(dep)
            visiting.discard(job)
            job.hash = _hashJob(job)
            seen.add(job)
            ordered.append(job)

        for job in jobs.values():
            visit(job)
        return ordered

    def prepare(self, jobs: Sequence[Job]):
        """Hook before any job runs, e.g. to check a remote host or copy shared files."""

    def requestStop(self, directory: str):
        """Ask the case job running in ``directory`` to stop; its result then records ``"stopped"``."""
        with open(os.path.join(directory, worker.STOP_FILE), "w") as f:
            f.write("stop requested\n")

    def execute(self, job: Job):
        """Run the worker for ``job``, which leaves its result in ``job.directory``."""
        self.runCommand(job.directory, [self.python, "-m", "armi.utils.caseWorker", "."])

    def runCommand(
        self,
        directory: str,
        argv: Sequence[str],
        timeout: float | None = None,
        stdin: str | None = None,
        stdout: str | None = None,
    ) -> int:
        """
        Run ``argv`` in ``directory`` (wherever this runner runs things) and return its exit code.

        This is the one primitive a backend implements. The directory is the unit of work: everything the command
        reads must be in it, and everything it writes must be there afterwards. ``stdin`` and ``stdout`` are file
        names in the directory. A command still running after ``timeout`` seconds is killed with everything it
        started, and :py:data:`TIMED_OUT` is returned.
        """
        raise NotImplementedError

    def runCommands(self, commands: Sequence[dict]) -> list[int]:
        """
        Run many commands, ``maxWorkers`` at a time or as their threads fit in the :py:attr:`budget`, and return their
        exit codes in order.

        Each command is a dict of :py:meth:`runCommand` arguments. This serves the middle of a run as well as a
        suite: an interface that needs a hundred external code runs (code inputs, say) writes each into its own
        directory and hands them here, and they run locally, on another machine or on a batch system depending only
        on the runner it was given.

        A command may also list, under ``"after"``, the positions of commands it must follow (a branch calculation
        after the reference it restarts from, say). It starts once they have all exited with 0, and is not run at all
        (:py:data:`SKIPPED`) if any of them did not. It may say under ``"threads"`` how many threads it takes
        (:py:attr:`threadsPerJob` if not).
        """
        commands = [{"timeout": self.timeout, **c} for c in commands]
        waitsOn = [list(c.pop("after", ())) for c in commands]
        threads = [c.pop("threads", self.threadsPerJob) for c in commands]
        codes = runGraph(
            len(commands),
            waitsOn,
            lambda i: self.runCommand(**commands[i]),
            lambda code: code == 0,
            self.maxWorkers,
            claims=self.claims(threads),
            labels=[f"{c['argv'][0]} in {c['directory']}" for c in commands],
        )
        return [SKIPPED if code is None else code for code in codes]


#: The memory left on this machine (:py:func:`armi.utils.launcher.availableMemoryGB`).
availableMemoryGB = launcher.availableMemoryGB

#: The least memory, beyond the floor, a stopped command waits for before it runs again: what stopping it freed can
#: measure as nothing (the other commands took it at once), and at the floor alone it would be stopped again.
LEAST_HEADROOM_GB = 0.5


@dataclass(eq=False)
class _Watched:
    process: subprocess.Popen
    #: When it started, in seconds since the epoch, so guards in different processes can compare.
    started: float
    #: It runs commands of its own under their own guard (a case worker), so they are stopped first.
    nested: bool = False
    evicted: bool = False
    freedGB: float = 0.0
    #: The guard tried to stop the process and could not, so it no longer tries.
    unstoppable: bool = False
    #: Set once the guard has measured what stopping the process freed.
    measured: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class _Entry:
    """A command some guard on this machine watches, as the guards' shared register lists it."""

    started: float
    nested: bool
    floorGB: float
    #: The process whose guard watches it, which is the only one that stops it.
    guard: int
    pid: int


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


class _Register:
    """
    The commands every guard on this machine watches, so that they stop one command at a time, the youngest.

    Guards in separate processes (two suites, or a suite and the case workers it runs) all see the same memory. On
    their own, each stops its youngest command when memory runs short, so one shortage stops a command in every one
    of them. Here each guard lists what it watches in a shared directory, one file per command, and stops something
    only when the machine's youngest command is its own, with a lock and a short quiet time after each stop so that
    the next guard sees what that freed before it decides.
    """

    def __init__(self, directory: str, owner: int | None = None):
        self.directory = directory
        #: The process whose guard lists its commands here.
        self.owner = owner or os.getpid()

    def _path(self, watched: _Watched) -> str:
        return os.path.join(self.directory, f"{watched.process.pid}.json")

    def add(self, watched: _Watched, floorGB: float):
        entry = {"started": watched.started, "nested": watched.nested, "floorGB": floorGB, "guard": self.owner}
        try:
            os.makedirs(self.directory, exist_ok=True)
            tmp = self._path(watched) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(entry, f)
            os.replace(tmp, self._path(watched))
        except OSError as ee:
            # the other guards just do not see it; this one still watches it
            runLog.warning(f"Could not list process {watched.process.pid} for the other memory guards: {ee}")

    def remove(self, watched: _Watched):
        with contextlib.suppress(OSError):
            os.remove(self._path(watched))

    def others(self) -> list[_Entry]:
        """What the other guards watch, dropping entries left by processes that have died."""
        entries = []
        try:
            names = os.listdir(self.directory)
        except OSError:
            return entries
        for name in names:
            if not name.endswith(".json"):
                continue
            path = os.path.join(self.directory, name)
            try:
                with open(path) as f:
                    entry = _Entry(pid=int(name[: -len(".json")]), **json.load(f))
            except (OSError, ValueError, TypeError):
                continue
            if not (_alive(entry.guard) and _alive(entry.pid)):
                with contextlib.suppress(OSError):
                    os.remove(path)
            elif entry.guard != self.owner:
                entries.append(entry)
        return entries

    @contextlib.contextmanager
    def turn(self, quietSeconds: float):
        """
        A :py:class:`_Turn` whose ``theirs`` is what the other guards watch if this guard may stop a command now, or
        None if not: while another guard decides, or within ``quietSeconds`` of the last stop. Setting ``stopped``
        starts the quiet time.
        """
        import fcntl

        try:
            os.makedirs(self.directory, exist_ok=True)
            lock = open(os.path.join(self.directory, "lock"), "a+")  # noqa: SIM115, closed by the with below
        except OSError:
            # without the register, the guard decides alone as if it were the only one
            yield _Turn([])
            return
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield _Turn(None)
                return
            lock.seek(0)
            try:
                quietUntil = float(lock.read() or 0.0)
            except ValueError:
                quietUntil = 0.0
            turn = _Turn(self.others() if time.time() >= quietUntil else None)
            yield turn
            if turn.stopped:
                lock.seek(0)
                lock.truncate()
                lock.write(str(time.time() + quietSeconds))


@dataclass
class _Turn:
    #: What the other guards watch, or None if it is not this guard's turn to stop anything.
    theirs: list[_Entry] | None
    stopped: bool = False


def sharedRegister() -> _Register | None:
    """The register every guard of this user on this machine shares; None where file locks are not available."""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return None
    user = os.environ.get("USER") or os.environ.get("USERNAME") or str(os.getuid())
    return _Register(os.path.join(tempfile.gettempdir(), f"armi-memory-guard-{user}"))


class MemoryGuard:
    """
    Keeps the commands this process runs from taking the machine's memory.

    Codes whose memory grows as they run (a depletion, say) can together outgrow a machine that held them all at the
    start, and then the kernel's out-of-memory killer picks a victim, often the whole run. The guard watches the
    memory left (:py:func:`availableMemoryGB`) instead. Below ``floorGB`` it stops the youngest command (the one that
    loses least by starting over), with everything it started, and the command is run again from the start once the
    floor plus what stopping it freed is available. New commands wait for the floor before they start. A command
    stopped ``maxEvictions`` times returns :py:data:`OUT_OF_MEMORY` instead.

    With a ``register`` (:py:func:`sharedRegister`), the youngest is the youngest of every guard's commands on the
    machine, and only one is stopped at a time. A *nested* command, one that runs commands of its own under their own
    guard (a case worker), is passed over while any other command could be stopped, and is stopped only once memory
    has stayed short for ``nestedGraceSeconds``: stopping it loses everything it is running, while the guard inside
    it can stop just one of those.

    There is one guard per process (:py:data:`memoryGuard`), shared by every :py:class:`LocalRunner`, since memory
    is a resource of the machine, not of a runner. Its floor is ``ARMI_MEMORY_FLOOR_GB`` unless set; with no floor
    (the default) it does nothing. It reads the memory left from Linux's ``/proc/meminfo``, or elsewhere from
    ``psutil`` (the ``memprof`` extra); with neither it does nothing.
    """

    def __init__(
        self,
        floorGB: float | None = None,
        pollSeconds: float = 10.0,
        maxEvictions: int = 3,
        register: _Register | None = None,
        nestedGraceSeconds: float = 300.0,
    ):
        if floorGB is None:
            floorGB = float(os.environ.get("ARMI_MEMORY_FLOOR_GB") or 0.0)
        self.floorGB = floorGB
        self.pollSeconds = pollSeconds
        self.maxEvictions = maxEvictions
        self.register = register
        self.nestedGraceSeconds = nestedGraceSeconds
        self._watched: list[_Watched] = []
        self._lock = threading.Lock()
        self._thread = None

    @property
    def active(self) -> bool:
        return self.floorGB > 0.0 and availableMemoryGB() is not None

    def admit(self, needGB: float = 0.0, label: str = "") -> None:
        """Wait until the floor and ``needGB`` more are available."""
        if not self.active:
            return
        warned = None
        while (available := availableMemoryGB()) < self.floorGB + needGB:
            if warned is None or time.monotonic() - warned > 600:
                runLog.warning(
                    f"{label or 'A command'} waits for {self.floorGB + needGB:.1f} GB of memory; {available:.1f} GB "
                    "are available"
                )
                warned = time.monotonic()
            time.sleep(self.pollSeconds)

    @contextlib.contextmanager
    def watching(self, process: subprocess.Popen, nested: bool = False):
        """Watch ``process`` (started with ``start_new_session``) while the block runs; yields its record."""
        watched = _Watched(process, time.time(), nested)
        if not self.active:
            yield watched
            return
        with self._lock:
            self._watched.append(watched)
            if self.register:
                self.register.add(watched, self.floorGB)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._watch, name="armi-memory-guard", daemon=True)
                self._thread.start()
        try:
            yield watched
        finally:
            with self._lock:
                self._watched.remove(watched)
                if self.register:
                    self.register.remove(watched)

    @contextlib.contextmanager
    def _decide(self):
        if self.register is None:
            yield _Turn([])
        else:
            with self.register.turn(self.pollSeconds) as turn:
                yield turn

    def _choose(self, mine: list[_Watched], theirs: list[_Entry], available: float, patient: bool):
        """The command to stop: the youngest that is not nested or, ``patient``, any; None if it is not ours."""
        pool = [(w.started, w.nested, w) for w in mine]
        pool += [(e.started, e.nested, None) for e in theirs if available < e.floorGB]
        pool = [p for p in pool if not p[1]] or (pool if patient else [])
        return max(pool, key=lambda p: p[0])[2] if pool else None

    def _watch(self):
        shortSince = None
        while True:
            time.sleep(self.pollSeconds)
            with self._lock:
                if not self._watched:
                    self._thread = None
                    return
                mine = [w for w in self._watched if not (w.evicted or w.unstoppable) and w.process.poll() is None]
            before = availableMemoryGB()
            if before is None or before >= self.floorGB:
                shortSince = None
                continue
            shortSince = shortSince or time.monotonic()
            patient = time.monotonic() - shortSince >= self.nestedGraceSeconds
            with self._decide() as turn:
                if turn.theirs is None:
                    continue
                victim = self._choose(mine, turn.theirs, before, patient)
                if victim is not None:
                    turn.stopped = True
                    self._stop(victim, before)

    def _stop(self, victim: _Watched, before: float):
        runLog.warning(
            f"{before:.1f} GB of memory left, under the {self.floorGB:.1f} GB floor: stopping process "
            f"{victim.process.pid} to run it again later"
        )
        # set before the process dies, since its runner asks as soon as it has
        victim.evicted = True
        try:
            launcher.killGroup(victim.process)
            time.sleep(min(self.pollSeconds, 2.0))
            victim.freedGB = max((availableMemoryGB() or before) - before, LEAST_HEADROOM_GB)
        except Exception as ee:
            if victim.process.poll() is None:
                # still running: it ends with its own exit code, and the next youngest is stopped instead
                victim.evicted, victim.unstoppable = False, True
                runLog.error(f"Could not stop process {victim.process.pid} for memory: {ee}")
            else:
                victim.freedGB = LEAST_HEADROOM_GB
                runLog.error(f"Could not tell what stopping process {victim.process.pid} freed: {ee}")
        finally:
            if self.register:
                self.register.remove(victim)
            victim.measured.set()


def _removeAddedSince(directory: str, given: set[str]) -> None:
    """Remove what was added to ``directory`` since it held only the entries ``given``."""
    for name in set(os.listdir(directory)) - given:
        path = os.path.join(directory, name)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path)
        else:
            os.remove(path)


#: The guard every :py:class:`LocalRunner` command runs under.
memoryGuard = MemoryGuard(register=sharedRegister())


class LocalRunner(SuiteRunner):
    """
    Run jobs and commands as subprocesses on this machine.

    Case workers get this interpreter and its ``sys.path``, so tasks and applications importable here (including
    modules found through ``sys.path`` changes made by a driver script) import the same way in the workers. Every
    command runs under the :py:data:`memoryGuard`, and they start as their threads fit in the machine's thread budget
    (:py:func:`armi.cases.threadBudget.hostBudget`), which every runner here shares.

    Parameters
    ----------
    maxWorkers : int, optional
        Commands running at once, at most; no cap but the thread budget when not given.
    env : dict, optional
        Extra environment variables for every command.
    threadsPerJob : int, optional
        Threads each job (and each command that does not say) takes from the budget, passed to the codes it runs as
        ``OMP_NUM_THREADS``.
    budget : ThreadBudget, optional
        A budget of its own instead of the machine's.
    """

    def __init__(
        self, maxWorkers: int | None = None, timeout=None, rerun=False, env=None, threadsPerJob=None, budget=None
    ):
        super().__init__(maxWorkers, timeout, rerun)
        self.python = sys.executable
        self.env = dict(env or {})
        self.threadsPerJob = threadsPerJob or 1
        self._budget = budget
        if threadsPerJob:
            self.env.setdefault("OMP_NUM_THREADS", str(threadsPerJob))

    @property
    def budget(self):
        from armi.cases import threadBudget

        return self._budget or threadBudget.hostBudget()

    def __repr__(self):
        return "<LocalRunner>"

    def prepare(self, jobs: Sequence[Job]):
        super().prepare(jobs)
        self._workerEnv = self.workerShare(len(jobs))

    def workerShare(self, jobs: int) -> dict[str, str]:
        """
        The environment that splits a fixed thread budget across the case workers that run at once.

        A case worker builds its own budget from the environment (:py:func:`armi.cases.threadBudget.hostBudget`), so
        under ``ARMI_THREAD_BUDGET=fixed`` each of ``N`` workers would take the whole cap for its own code runs, ``N``
        times the machine's share. Each gets ``ARMI_MAX_THREADS`` = the budget's ceiling // ``N`` instead (at least 1),
        ``N`` being ``maxWorkers`` or the number of ``jobs``, whichever is smaller. The share is set when the suite
        starts: a worker keeps it when others finish. An adaptive budget is left alone, since each worker counts its
        siblings' load as the others' and leaves it to them.
        """
        from armi.cases import threadBudget

        budget = self.budget
        concurrent = min(self.maxWorkers or jobs, jobs)
        if budget is None or budget.adaptive or concurrent <= 1:
            return {}
        share = max(1, budget.ceiling // concurrent)
        runLog.important(f"{concurrent} case workers share {budget!r}: {share} threads each")
        return {threadBudget.MAX_THREADS_ENV: str(share)}

    def execute(self, job: Job):
        """Run the worker for ``job``; its code runs (a study's lattices, say) are guarded one by one inside it."""
        self.runCommand(
            job.directory,
            [self.python, "-m", "armi.utils.caseWorker", "."],
            nested=True,
            env=getattr(self, "_workerEnv", None),
        )

    def runCommand(self, directory, argv, timeout=None, stdin=None, stdout=None, nested=False, env=None) -> int:
        """
        Run ``argv`` in ``directory`` under the :py:data:`memoryGuard`.

        ``nested`` says the command runs commands of its own under their own guard, so the guard stops it only when
        there is nothing smaller to stop (see :py:class:`MemoryGuard`).

        A command the guard stops runs again from the start, in its directory as it was first given: whatever the
        stopped run added is removed first, since a code can trip over its own half-written files (DRAGON cannot
        create the compiled deck a killed run left behind). The last run the guard stops is not followed by another, so
        what it wrote (its log, most of all) is left to show how far it got.
        """
        given = set(os.listdir(directory))
        needGB = 0.0
        for attempt in range(memoryGuard.maxEvictions + 1):
            memoryGuard.admit(needGB, label=f"{argv[0]} in {directory}")
            code, watched = self._runOnce(directory, argv, timeout, stdin, stdout, nested, env)
            if not watched.evicted:
                return code
            if attempt == memoryGuard.maxEvictions:
                break
            # the process is gone before the guard has measured what that freed
            watched.measured.wait(timeout=60.0)
            needGB = watched.freedGB
            _removeAddedSince(directory, given)
            runLog.warning(f"{argv[0]} in {directory} was stopped for memory; it runs again with {needGB:.1f} GB free")
        return OUT_OF_MEMORY

    def _runOnce(self, directory, argv, timeout, stdin, stdout, nested=False, extraEnv=None):
        env = {**os.environ, **self.env, **(extraEnv or {}), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        with contextlib.ExitStack() as files:
            inFile = files.enter_context(open(os.path.join(directory, stdin))) if stdin else subprocess.DEVNULL
            outFile = files.enter_context(open(os.path.join(directory, stdout), "w")) if stdout else subprocess.DEVNULL
            process = subprocess.Popen(
                argv,
                cwd=directory,
                env=env,
                stdin=inFile,
                stdout=outFile,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            with memoryGuard.watching(process, nested) as watched:
                try:
                    return process.wait(timeout=timeout), watched
                except subprocess.TimeoutExpired:
                    launcher.killGroup(process)
                    return TIMED_OUT, watched


class SshRunner(SuiteRunner):
    """
    Run jobs and commands on another machine: copy each directory there with rsync, run, copy it back.

    The local tree under ``localRoot`` is mirrored under ``remoteRoot``, so dependent cases find each other there by
    the same relative paths. For case jobs, the remote host needs ARMI, the application and the task's module
    importable by ``python`` after ``setup`` runs.

    Parameters
    ----------
    host : str
        ``[user@]host`` as ``ssh`` takes it.
    remoteRoot : str
        Directory on the host that mirrors ``localRoot``.
    python : str
        The interpreter to run on the host.
    setup : str, optional
        Bash commands run before each command, e.g. ``"source ~/project/env.sh"``.
    localRoot : str, optional
        Local directory mirrored to ``remoteRoot``. For a suite it defaults to the deepest directory holding every
        case; for bare commands, to each directory's parent.
    syncEvery : float, optional
        Seconds between copies of the directory back here while its command runs, so its progress (logs, a database
        written as it goes) can be followed locally. By default it is copied back only when the command ends.
    sshOptions : list of str, optional
        More ``ssh`` options, for rsync's connections too, e.g. ``["-F", "~/.ssh/cluster-config"]``.
    connect : str, optional
        A local bash command that makes ``ssh`` to the host work, run before connecting when it has not run for
        ``connectEvery`` seconds: refreshing a short-lived SSH certificate, say. It runs only when ``ssh`` fails.
    connectEvery : float
        Seconds a working connection is trusted before ``ssh`` is tried again.
    sharedPaths : list of str, optional
        Directories the host has at the same paths as here (a nuclear data library, a code build). A symbolic link in a
        command's directory (a large data file a :py:class:`~armi.physics.executers.CodeRun` links rather than copies)
        that points into one of them goes as a link; one that points anywhere else goes as a copy of its file, and is
        not copied back. Without ``sharedPaths`` every link goes as a link, so the host must have every target.
    keepRemote : bool
        Keep each command's directory on the host after it has been copied back. A suite needs it (dependent cases
        find each other there); bare commands, each in a directory of its own, do not.
    """

    def __init__(
        self,
        host: str,
        remoteRoot: str,
        python: str = "python3",
        setup: str | None = None,
        localRoot: str | None = None,
        maxWorkers: int = 1,
        timeout=None,
        rerun=False,
        syncEvery: float | None = None,
        sshOptions: Sequence[str] = (),
        connect: str | None = None,
        connectEvery: float = 1800.0,
        sharedPaths: Sequence[str] | None = None,
        keepRemote: bool = True,
    ):
        super().__init__(maxWorkers, timeout, rerun)
        self.host = host
        self.remoteRoot = remoteRoot
        self.python = python
        self.setup = setup
        self.localRoot = localRoot
        self.syncEvery = syncEvery
        self.sshOptions = [os.path.expanduser(o) for o in sshOptions]
        self.connect = connect
        self.connectEvery = connectEvery
        self.sharedPaths = None if sharedPaths is None else [os.path.expanduser(p) for p in sharedPaths]
        self.keepRemote = keepRemote
        self._connected = None
        self._connectLock = threading.Lock()

    def plan(self, suite):
        jobs = super().plan(suite)
        self.mirror(jobs)
        return jobs

    def mirror(self, jobs: Sequence[Job]):
        """Mirror the deepest directory holding every job's under ``remoteRoot``, unless ``localRoot`` was given."""
        if self.localRoot is None and jobs:
            self.localRoot = os.path.commonpath([j.directory for j in jobs] + [os.path.dirname(jobs[0].directory)])

    def __repr__(self):
        return f"<SshRunner {self.host}>"

    def remoteDirectory(self, directory: str) -> str:
        root = self.localRoot or os.path.dirname(os.path.abspath(directory))
        return os.path.join(self.remoteRoot, os.path.relpath(os.path.abspath(directory), root))

    def runCommand(self, directory, argv, timeout=None, stdin=None, stdout=None) -> int:
        directory = os.path.abspath(directory)
        remote = self.remoteDirectory(directory)
        command = shlex.join(argv)
        if timeout:
            command = f"timeout -k {launcher.GRACE_SECONDS} {timeout} {command}"
        if stdin:
            command += f" < {shlex.quote(stdin)}"
        command += f" > {shlex.quote(stdout)} 2>&1" if stdout else " > /dev/null 2>&1"
        steps = [f"cd {shlex.quote(remote)}"]
        if self.setup:
            steps.append(self.setup)
        steps.append(command)
        # The command's own exit code is kept on the host: ssh's 255 for a lost connection is not the command's.
        exitFile = shlex.quote(f"{remote}/{EXIT_FILE}")
        script = f"rm -f {exitFile}; " + " && ".join(steps) + f"; code=$?; echo $code > {exitFile}; exit $code"
        try:
            return self._runThere(directory, remote, script, timeout)
        except subprocess.CalledProcessError as error:
            runLog.warning(f"{self.host} could not run {argv[0]} in {directory}: {error}")
            return UNREACHABLE
        finally:
            if not self.keepRemote:
                self._ssh(f"rm -rf {shlex.quote(remote)}", check=False)

    def _runThere(self, directory: str, remote: str, script: str, timeout) -> int:
        """Copy ``directory`` to ``remote``, run ``script`` there through bash, copy it back; the exit code."""
        copied = self.linksToCopy(directory)
        exclude = [f"--exclude=/{name}" for name in copied]
        self._ssh(f"mkdir -p {shlex.quote(remote)}")
        self._rsync(directory + "/", f"{self.host}:{remote}/", options=exclude)
        if copied:
            self._rsync(
                directory + "/", f"{self.host}:{remote}/", options=["--copy-links", "--files-from=-"], files=copied
            )
        # the remote login shell may not be bash (fish, say), so run the steps through bash explicitly
        start = time.monotonic()
        process = self._sshStart("bash -c " + shlex.quote(script))
        while True:
            try:
                returnCode = process.wait(timeout=self.syncEvery)
                break
            except subprocess.TimeoutExpired:
                # a copy taken mid-write is replaced by the next one, so a failure here is not worth stopping for
                self._rsync(f"{self.host}:{remote}/", directory + "/", check=False, quiet=True, options=exclude)
        elapsed = time.monotonic() - start
        self._rsync(f"{self.host}:{remote}/", directory + "/", options=exclude)
        returnCode = _commandExit(directory, returnCode)
        return TIMED_OUT if _timedOut(returnCode, timeout, elapsed) else returnCode

    def linksToCopy(self, directory: str) -> list[str]:
        """The symbolic links in ``directory`` (relative paths) whose targets the host does not share."""
        if self.sharedPaths is None:
            return []
        shared = [os.path.realpath(p) for p in self.sharedPaths]
        links = []
        for root, _dirs, files in os.walk(directory):
            for name in files:
                path = os.path.join(root, name)
                if not os.path.islink(path):
                    continue
                target = os.path.realpath(path)
                if not any(os.path.commonpath([target, p]) == p for p in shared):
                    links.append(os.path.relpath(path, directory))
        return sorted(links)

    def requestStop(self, directory: str):
        remote = os.path.join(self.remoteDirectory(directory), worker.STOP_FILE)
        self._ssh(f"touch {shlex.quote(remote)}")

    def ensureConnected(self) -> None:
        """
        Make sure ``ssh`` to the host works, running ``connect`` only when it does not.

        A working connection is trusted for ``connectEvery`` seconds. After that ``ssh`` is tried again, and
        ``connect`` runs only if the try fails, so a credential that is still valid is never refreshed.
        """
        if not self.connect:
            return
        with self._connectLock:
            if self._connected is not None and time.monotonic() - self._connected < self.connectEvery:
                return
            if not self._reachable():
                subprocess.run(
                    ["bash", "-c", self.connect], check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL
                )
            self._connected = time.monotonic()

    def _reachable(self) -> bool:
        """Whether a short ``ssh`` to the host succeeds as things stand."""
        probe = [*self.sshCommand(), "-o", "ConnectTimeout=15", self.host, "true"]
        try:
            result = subprocess.run(
                probe, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
            )
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    def sshCommand(self) -> list[str]:
        """``ssh`` with this runner's options, before the host."""
        return ["ssh", "-o", "BatchMode=yes", *self.sshOptions]

    def _sshStart(self, command) -> subprocess.Popen:
        self.ensureConnected()
        return subprocess.Popen([*self.sshCommand(), self.host, command], stdin=subprocess.DEVNULL)

    def _ssh(self, command, check=True, capture=False) -> subprocess.CompletedProcess:
        self.ensureConnected()
        return subprocess.run(
            [*self.sshCommand(), self.host, command],
            check=check,
            stdin=subprocess.DEVNULL,
            capture_output=capture,
            text=capture,
        )

    def _rsync(self, source, destination, check=True, quiet=False, options=(), files=None):
        """``rsync -a`` with ``options``; ``files`` (relative paths) are fed to ``--files-from=-``."""
        self.ensureConnected()
        output = subprocess.DEVNULL if quiet else None
        subprocess.run(
            ["rsync", "-a", *options, "-e", shlex.join(self.sshCommand()), source, destination],
            check=check,
            input="".join(f"{f}\n" for f in files) if files is not None else None,
            stdin=None if files is not None else subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            text=files is not None,
        )


class SlurmRunner(SuiteRunner):
    """
    Run jobs and commands as Slurm batch jobs, on a cluster whose compute nodes share this file system.

    Each command becomes a script in its directory (:py:attr:`SCRIPT_FILE`), submitted with ``sbatch --wait``, which
    returns when the job ends; up to ``maxWorkers`` are in the queue at once. :py:meth:`runCommands` submits all its
    commands as one job array instead, throttled to ``maxWorkers`` running at once, which suits a hundred branch
    calculations in the middle of a run far better than a hundred separate submissions. Each script records its
    command's exit code in its directory, so every array element reports its own.

    Nothing is copied: the directories must be on a file system the compute nodes see at the same path (as cluster
    home and project directories usually are).

    Parameters
    ----------
    python : str, optional
        The interpreter on the compute nodes. Defaults to this one, which a shared file system usually makes
        available there.
    setup : str, optional
        Bash commands run before each command, e.g. ``"module load openmpi && source ~/venv/bin/activate"``.
    cpusPerJob : int
        ``--cpus-per-task`` for each job, also passed to its codes as ``OMP_NUM_THREADS``.
    walltime : float, optional
        Seconds to request per job (``--time``). Defaults to a little over the command's timeout, or the
        cluster's default if there is none.
    sbatchArgs : list of str, optional
        More ``sbatch`` options, e.g. ``["--partition=short", "--account=myproject", "--mem=8G"]``.
    useArrays : bool
        Whether :py:meth:`runCommands` submits job arrays.
    """

    SCRIPT_FILE = "slurm-job.sh"
    EXIT_FILE = "slurm-job.exit"

    def __init__(
        self,
        maxWorkers: int = 100,
        timeout=None,
        rerun=False,
        python: str | None = None,
        setup: str | None = None,
        cpusPerJob: int = 1,
        walltime: float | None = None,
        sbatchArgs: Sequence[str] = (),
        useArrays: bool = True,
    ):
        super().__init__(maxWorkers, timeout, rerun)
        self.python = python or sys.executable
        self.setup = setup
        self.cpusPerJob = cpusPerJob
        self.walltime = walltime
        self.sbatchArgs = list(sbatchArgs)
        self.useArrays = useArrays

    def writeScript(self, directory, argv, timeout=None, stdin=None, stdout=None) -> str:
        """Write the script that runs ``argv`` in ``directory`` and records its exit code there; return its path."""
        directory = os.path.abspath(directory)
        command = shlex.join(argv)
        if timeout:
            command = f"timeout -k {launcher.GRACE_SECONDS} {timeout} {command}"
        if stdin:
            command += f" < {shlex.quote(stdin)}"
        command += f" > {shlex.quote(stdout)} 2>&1" if stdout else ""
        lines = ["#!/bin/bash", f"cd {shlex.quote(directory)} || exit 1"]
        if self.setup:
            lines.append(self.setup)
        lines.append(f"export OMP_NUM_THREADS={self.cpusPerJob}")
        # record the command's elapsed seconds next to its exit code, so _exitCode can tell a
        # timeout's SIGKILL (137 after the limit) from an OOM kill (137 well before it). bash
        # resets SECONDS at script start, so __t0 brackets just the command.
        lines += [
            "__t0=$SECONDS",
            command,
            "code=$?",
            f'echo "$code $((SECONDS - __t0))" > {self.EXIT_FILE}',
            "exit $code",
        ]
        exitFile = os.path.join(directory, self.EXIT_FILE)
        if os.path.exists(exitFile):
            os.remove(exitFile)
        path = os.path.join(directory, self.SCRIPT_FILE)
        with open(path, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(path, 0o755)
        return path

    def runCommand(self, directory, argv, timeout=None, stdin=None, stdout=None) -> int:
        directory = os.path.abspath(directory)
        script = self.writeScript(directory, argv, timeout, stdin, stdout)
        name = os.path.basename(directory)
        self._sbatch(script, [f"--job-name={name}", f"--output={os.path.join(directory, 'slurm-%j.out')}"], timeout)
        return self._exitCode(directory, timeout)

    def runCommands(self, commands: Sequence[dict]) -> list[int]:
        """Run the commands as one job array, unless they are ordered (``"after"``) or arrays are off."""
        if len(commands) < 2 or not self.useArrays or any(c.get("after") for c in commands):
            return super().runCommands(commands)
        commands = [{"timeout": self.timeout, **c} for c in commands]
        directories = [os.path.abspath(c["directory"]) for c in commands]
        scripts = [self.writeScript(**c) for c in commands]
        arrayDir = os.path.commonpath(directories)
        handle, arrayScript = tempfile.mkstemp(prefix="slurm-array-", suffix=".sh", dir=arrayDir)
        with os.fdopen(handle, "w") as f:
            f.write("#!/bin/bash\n")
            f.write("scripts=(" + " ".join(shlex.quote(s) for s in scripts) + ")\n")
            f.write('exec bash "${scripts[$SLURM_ARRAY_TASK_ID]}"\n')
        timeouts = [c["timeout"] for c in commands if c["timeout"]]
        runLog.important(f"Submitting {len(commands)} commands as a Slurm job array, {self.maxWorkers} at a time")
        try:
            self._sbatch(
                arrayScript,
                [
                    f"--array=0-{len(commands) - 1}%{self.maxWorkers}",
                    f"--job-name={os.path.basename(arrayDir)}",
                    f"--output={os.path.join(arrayDir, 'slurm-%A_%a.out')}",
                ],
                max(timeouts) if len(timeouts) == len(commands) else None,
            )
        finally:
            # sbatch --wait has returned, so the scheduler has read the array script; do not litter
            # the (shared) case directory with one of these per run
            os.remove(arrayScript)
        return [self._exitCode(d, c["timeout"]) for d, c in zip(directories, commands)]

    def _sbatch(self, script: str, extra: list[str], timeout: float | None) -> int:
        """Submit ``script`` and wait for it (or, for an array, all of it) to end."""
        args = ["sbatch", "--wait", "--parsable", f"--cpus-per-task={self.cpusPerJob}"]
        walltime = self.walltime or (timeout + 2 * launcher.GRACE_SECONDS + 60 if timeout else None)
        if walltime:
            args.append(f"--time={math.ceil(walltime / 60)}")
        args += self.sbatchArgs + extra + [script]
        return subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL).returncode

    def _exitCode(self, directory: str, timeout: float | None = None) -> int:
        try:
            with open(os.path.join(directory, self.EXIT_FILE)) as f:
                fields = f.read().split()
            code = int(fields[0])
            # the script writes "<code> <elapsed seconds>"; the elapsed time is what lets _timedOut
            # tell a timeout's SIGKILL (137 after the limit) from an OOM kill (137 before it)
            elapsed = float(fields[1]) if len(fields) > 1 else None
        except (OSError, ValueError, IndexError):
            return LOST
        return TIMED_OUT if _timedOut(code, timeout, elapsed) else code


class HostPool(SuiteRunner):
    """
    Spread commands over several runners -- this machine and others over SSH, say -- each taking up to its own number
    at once.

    A command goes to the first runner, in the order given, with a free place, so the first should be the one to fill
    first (this machine, or the biggest). It waits while every place is taken. Each runner stages files its own way
    (:py:class:`SshRunner` copies the command's directory there and back), and the command's directory holds what it
    wrote afterwards wherever it ran. :py:meth:`SuiteRunner.runCommands` and
    :py:func:`armi.physics.executers.runAll` keep up to :py:attr:`maxWorkers` going, the places of all the runners
    together.

    Parameters
    ----------
    runners : list of (SuiteRunner, int)
        Each runner and how many commands it takes at once.
    timeout : float, optional
        Seconds a command may run, when its caller gives none.
    """

    def __init__(self, runners: Sequence[tuple["SuiteRunner", int]], timeout: float | None = None, rerun=False):
        runners = [(runner, int(places)) for runner, places in runners if places > 0]
        if not runners:
            raise ValueError("A host pool needs at least one runner with room for a command")
        super().__init__(sum(places for _, places in runners), timeout, rerun)
        self.runners = [runner for runner, _ in runners]
        self.places = [places for _, places in runners]
        self.busy = [0] * len(self.runners)
        self._free = threading.Condition()
        self._where: dict[str, int] = {}

    def __repr__(self):
        return f"<HostPool {', '.join(f'{r!r}: {n}' for r, n in zip(self.runners, self.places))}>"

    @contextlib.contextmanager
    def _place(self, directory: str):
        """Hold a place on the first runner that has one, waiting for one if need be; yield the runner."""
        with self._free:
            while True:
                index = next((i for i, n in enumerate(self.places) if self.busy[i] < n), None)
                if index is not None:
                    break
                self._free.wait()
            self.busy[index] += 1
            self._where[os.path.abspath(directory)] = index
        try:
            yield self.runners[index]
        finally:
            with self._free:
                self.busy[index] -= 1
                self._where.pop(os.path.abspath(directory), None)
                self._free.notify()

    def plan(self, suite):
        jobs = super().plan(suite)
        for runner in self.runners:
            if isinstance(runner, SshRunner):
                runner.mirror(jobs)
        return jobs

    def prepare(self, jobs: Sequence[Job]):
        for runner in self.runners:
            runner.prepare(jobs)

    def runCommand(self, directory, argv, timeout=None, stdin=None, stdout=None) -> int:
        with self._place(directory) as runner:
            runLog.debug(f"{argv[0]} in {directory} runs on {runner!r}")
            return runner.runCommand(directory, argv, timeout=timeout or self.timeout, stdin=stdin, stdout=stdout)

    def execute(self, job: Job):
        with self._place(job.directory) as runner:
            runner.execute(job)

    def requestStop(self, directory: str):
        index = self._where.get(os.path.abspath(directory))
        if index is None:
            super().requestStop(directory)
        else:
            self.runners[index].requestStop(directory)


def runGraph(
    count: int,
    waitsOn: Sequence[Sequence[int]],
    execute: Callable[[int], object],
    succeeded: Callable[[object], bool],
    maxWorkers: int | None = None,
    claims: Sequence[tuple["ThreadBudget", int] | None] | None = None,
    labels: Sequence[str] | None = None,
) -> list:
    """
    Run ``execute(i)`` for ``i`` in ``range(count)``, each once those it waits on succeeded.

    ``waitsOn[i]`` lists the items ``i`` waits on, and ``succeeded`` judges what ``execute`` returned. An item is not
    run if something it waits on did not succeed (or was itself not run). Returns what ``execute`` returned for each
    item, in order, with ``None`` for those not run.

    What may run at once is bounded two ways, either or both. ``maxWorkers`` caps the items running at once.
    ``claims[i]``, a ``(budget, threads)`` pair (:py:class:`~armi.cases.threadBudget.ThreadBudget`), says item ``i``
    holds that many threads of that budget while it runs, and starts only when they fit. Of the items ready, the first
    in order goes first; a later one that fits goes ahead of an earlier one that does not. ``labels`` name the items in
    the budget's log.
    """
    outcomes: list = [None] * count
    finished = [False] * count
    ok = [False] * count
    pending = list(range(count))
    running = {}
    claims = claims or [None] * count

    def name(i):
        return labels[i] if labels else f"item {i}"

    def run(i):
        try:
            return execute(i)
        finally:
            if claims[i] is not None:
                budget, threads = claims[i]
                budget.release(threads, name(i))

    def start(i) -> bool:
        if maxWorkers is not None and len(running) >= maxWorkers:
            return False
        if claims[i] is not None:
            budget, threads = claims[i]
            return budget.tryAcquire(threads, name(i))
        return True

    budgets = {id(c[0]): c[0] for c in claims if c is not None}
    retry = min((b.sampleSeconds for b in budgets.values()), default=None)
    waiting = False
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(count, maxWorkers or count))) as pool:
        while pending or running:
            held = progressed = False
            refused = []
            for i in list(pending):
                if any(finished[d] and not ok[d] for d in waitsOn[i]):
                    finished[i] = True
                elif not all(ok[d] for d in waitsOn[i]):
                    continue
                elif start(i):
                    running[pool.submit(run, i)] = i
                else:
                    held = True
                    if claims[i] is not None:
                        refused.append(i)
                    continue
                pending.remove(i)
                progressed = True
            if refused and not waiting:
                # once a wait, not every pass: the first run held back says why
                budget, threads = claims[refused[0]]
                budget.explainWait(threads, f"{name(refused[0])} (and {len(refused) - 1} more ready)")
            waiting = bool(refused)
            if not running:
                if pending and not progressed and not held:
                    raise RuntimeError(f"Items {pending} wait on each other in a cycle")
                if held:
                    # every thread is held by other work of this process: wait for some to come back
                    next(iter(budgets.values())).wait()
                continue
            done, _ = concurrent.futures.wait(
                running, timeout=retry if held else None, return_when=concurrent.futures.FIRST_COMPLETED
            )
            for future in done:
                i = running.pop(future)
                outcomes[i] = future.result()
                finished[i] = True
                ok[i] = succeeded(outcomes[i])
    return outcomes


def resultRow(title: str, result: dict | None, independentVariables: dict | None = None) -> dict:
    """
    A table row for one result: its title, status and wall time, independent variables, then scalar results.

    Non-scalar results (lists, nested dicts) stay in the result file.
    """
    result = result or {}
    row = {"case": title, "status": result.get("status", "not run"), "wallSeconds": result.get("wallSeconds")}
    row.update(independentVariables or result.get("independentVariables", {}))
    row.update(
        {k: v for k, v in result.get("results", {}).items() if isinstance(v, (str, int, float, bool, type(None)))}
    )
    return row


def writeTable(rows: Sequence[dict], path: str) -> str:
    """Write rows as CSV, with a column for every key any row has."""
    import csv

    columns = list(dict.fromkeys(k for row in rows for k in row))
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    return path


def linkProducts(source: str, destination: str, patterns: Sequence[str]) -> list[str]:
    """
    Symlink the files in ``source`` matching ``patterns`` into ``destination``, for a task to reuse a dependency's
    products (e.g. cross section libraries) instead of recomputing them. Returns the links made.
    """
    import glob

    os.makedirs(destination, exist_ok=True)
    links = []
    for pattern in patterns:
        for path in sorted(glob.glob(os.path.join(source, pattern))):
            link = os.path.join(destination, os.path.basename(path))
            if os.path.lexists(link):
                os.remove(link)
            os.symlink(os.path.relpath(path, destination), link)
            links.append(link)
    return links


def _commandExit(directory: str, sshCode: int) -> int:
    """
    The exit code of a command run over ssh: ssh's own, unless ssh failed (a connection lost to a suspended client,
    say) after the command finished on the host and left its exit code in ``directory`` (copied back).
    """
    path = os.path.join(directory, EXIT_FILE)
    try:
        with open(path) as f:
            recorded = int(f.read().strip())
    except (OSError, ValueError):
        return sshCode
    finally:
        if os.path.exists(path):
            os.remove(path)
    if sshCode == SSH_FAILED and recorded != SSH_FAILED:
        runLog.warning(f"ssh lost its connection to a run in {directory}; the command itself exited {recorded}")
        return recorded
    return sshCode


def inputsOnDiskMatch(case) -> bool:
    """
    Whether a case's settings and blueprints files say what the case says: the same given settings, compared as
    written (the loading file and the code versions aside, which writing a case renames and stamps), the same
    independent variables, and the same blueprints, compared as they would be written.
    """
    import io

    from armi import settings
    from armi.cases.case import Case
    from armi.reactor import blueprints
    from armi.settings.fwSettings.globalSettings import CONF_LOADING_FILE, CONF_VERSIONS

    onDisk = settings.Settings(case.cs.path)
    skip = {CONF_LOADING_FILE, CONF_VERSIONS, "independentVariables"}  # versions: the writer stamps them

    def given(cs):
        return {name: s.dump() for name, s in cs.items() if s.isGiven() and name not in skip}

    if given(onDisk) != given(case.cs):
        return False
    if Case(onDisk).independentVariables != case.independentVariables:
        return False
    if case._bp is None:
        return True  # the case reads its blueprints from the file it names
    if not os.path.isfile(os.path.join(onDisk.inputDirectory, onDisk[CONF_LOADING_FILE])):
        return False

    def dumped(bp):
        stream = io.StringIO()
        blueprints.Blueprints.dump(bp, stream)
        return stream.getvalue()

    return dumped(blueprints.loadFromCs(onDisk, roundTrip=True)) == dumped(case.bp)


def _inputFiles(case) -> list[str]:
    """
    The settings, blueprints and any extra input files of a case, as absolute paths: the blueprints the settings file
    on disk names, which the job runs (a case that was not written again may still name its source's).
    """
    from armi import settings
    from armi.settings.fwSettings.globalSettings import CONF_LOADING_FILE

    paths = {os.path.abspath(case.cs.path)}
    cs = settings.Settings(case.cs.path) if os.path.isfile(case.cs.path) else case.cs
    loadingFile = cs[CONF_LOADING_FILE]
    if loadingFile:
        paths.add(os.path.abspath(os.path.join(cs.inputDirectory, loadingFile)))
    paths.update(os.path.abspath(p) for p in case.extraInputFiles)
    return sorted(p for p in paths if os.path.isfile(p))


def _hashJob(job: Job) -> str:
    """
    A hash of what determines a job's results: its task, its input files (by name and content, so the tree can move)
    and the hashes of its dependencies.
    """
    digest = hashlib.sha256(job.task.encode())
    for path in job.inputFiles:
        digest.update(os.path.basename(path).encode())
        with open(path, "rb") as f:
            digest.update(f.read())
    for dep in sorted(job.dependencies, key=lambda d: d.title):
        digest.update(dep.hash.encode())
    return digest.hexdigest()


def _appSpec() -> str | None:
    """``module:Class`` of the configured application, for the workers to configure it too."""
    import armi

    if not armi.isConfigured():
        return None
    app = armi.getApp()
    return f"{type(app).__module__}:{type(app).__qualname__}"


def _jsonable(values: dict) -> dict:
    return {k: v if isinstance(v, (str, int, float, bool, type(None))) else repr(v) for k, v in values.items()}
