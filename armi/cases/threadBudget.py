"""
The threads this machine has for a run's processes, shared by everything the run starts on it.

A run that starts many code processes (lattice decks, core solves, fits) used to cap them with a count of processes
at once, chosen for an empty machine. A :py:class:`ThreadBudget` caps them by threads instead: each process says how
many threads it takes, and starts only when they fit in the budget. Every stage of a run draws on the one budget of
the machine (:py:func:`hostBudget`), so stages that overlap share it rather than each assuming the whole machine.

The budget follows the machine's other users. By default it is the idle capacity measured when a process is about to
start: the machine's cores, less the load of everything that is not this run, less a little headroom. The load of the
others is the CPU time the whole machine used less the CPU time this process and its descendants used, read from
``/proc`` and smoothed over about a minute, so a short spike does not starve the run. It is looked at again before
every start: when someone starts a 40-core job the budget shrinks, and grows back when they finish. Nothing running
is ever stopped or slowed; only new starts wait.

A task bigger than the budget, or any task while the machine is full of other work, still starts when nothing of this
run's is running, so a run always makes progress, one task at a time if need be.

A pool of forked worker processes takes its size from the budget (:py:meth:`ThreadBudget.lease`); inside a forked
worker the machine's budget is not asked again.

Settings, from the environment when :py:func:`hostBudget` first builds the budget:

=========================== ============ ===========================================================================
``ARMI_MAX_THREADS``        unset        The most threads the run may use at once, whatever the machine has free.
``ARMI_THREAD_BUDGET``      ``adaptive`` ``adaptive`` follows the other users' load; ``fixed`` is the cap (or every
                                         core) whatever the load.
``ARMI_THREAD_CPUS``        ``logical``  What a core is: ``logical`` counts every logical CPU; ``physical`` counts
                                         physical cores only (an SMT sibling does not count).
``ARMI_THREAD_HEADROOM``    2            Cores an adaptive budget leaves free, for the run's own Python and the
                                         machine's housekeeping.
``ARMI_THREAD_FLOOR``       unset        Threads this machine's user keeps whatever the other users' load: an
                                         adaptive budget is never below this less what the user's other processes
                                         (not this run's) keep busy. For a machine shared on terms, e.g. half each.
``ARMI_MIN_MEMORY_GB``      unset        No new task starts while the machine's available memory
                                         (``MemAvailable``) is below this, unless nothing of this run's is running.
``ARMI_THREAD_TRACE``       unset        A file to append every budget decision to, one JSON object a line: when
                                         each task waited, started and ended, and the budget every few seconds.
=========================== ============ ===========================================================================

Logical CPUs are the default because the others' load is measured in them (busy time, which the kernel counts per
logical CPU), so a budget in the same unit leaves exactly the idle ones; and because the SMT siblings add work: two
compute-bound processes on the two siblings of one core get about 1.24 times the throughput of one alone. Counted in
physical cores, a machine whose other users keep more logical CPUs busy than it has cores leaves a budget of none,
and the run goes one task at a time on a machine with idle CPUs. ``physical`` suits work that loses more than it gains
from sharing a core (memory-bound codes, or tasks whose wall time matters more than the throughput).

With a floor, the other users are those with another user id: the load of the user's own other processes (another
run, another agent's jobs) counts against the floor, and the other users' load against the rest of the machine. When
they return the budget falls back to the floor; nothing running is stopped, and nothing new starts until the run is
back under it.

Every wait is logged with the reason (how many threads the run holds, the budget and what it is made of), and every
move of the budget by a tenth of its ceiling or more, so a run's log shows why it waited; the trace has every
sample.
"""

import contextlib
import json
import math
import os
import threading
import time
from collections.abc import Callable

from armi import runLog

MAX_THREADS_ENV = "ARMI_MAX_THREADS"
MODE_ENV = "ARMI_THREAD_BUDGET"
CPUS_ENV = "ARMI_THREAD_CPUS"
HEADROOM_ENV = "ARMI_THREAD_HEADROOM"
FLOOR_ENV = "ARMI_THREAD_FLOOR"
MEMORY_ENV = "ARMI_MIN_MEMORY_GB"
TRACE_ENV = "ARMI_THREAD_TRACE"

#: Cores an adaptive budget leaves free when ``ARMI_THREAD_HEADROOM`` does not say.
DEFAULT_HEADROOM = 2

#: Seconds over which the other users' load is averaged (the time constant of an exponential average).
SMOOTHING_SECONDS = 60.0

#: Seconds between looks at the load, and between a waiting task's looks at the budget.
SAMPLE_SECONDS = 5.0


def availableMemoryGb(meminfo: str = "/proc/meminfo") -> float:
    """The machine's available memory (``MemAvailable``), GB; infinite where it cannot be read."""
    try:
        with open(meminfo) as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024**2
    except OSError:
        pass
    return math.inf


def logicalCpus() -> int:
    """The logical CPUs this process may run on."""
    try:
        return len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return os.cpu_count() or 1


def physicalCores(root: str = "/sys/devices/system/cpu") -> int:
    """
    The physical cores among the logical CPUs this process may run on: the distinct sets of SMT siblings the kernel
    lists for them. The logical CPUs, where the topology cannot be read.
    """
    try:
        allowed = os.sched_getaffinity(0)
    except (AttributeError, OSError):
        allowed = range(os.cpu_count() or 1)
    cores = set()
    for cpu in allowed:
        path = os.path.join(root, f"cpu{cpu}", "topology", "thread_siblings_list")
        try:
            with open(path) as f:
                cores.add(f.read().strip())
        except OSError:
            return logicalCpus()
    return len(cores) or logicalCpus()


class ProcLoad:
    """
    The CPU load of everything on this machine but this process and its descendants, from ``/proc``.

    Each :py:meth:`sample` is the average since the one before, in logical CPUs kept busy: the busy time of the whole
    machine (``/proc/stat``) less the CPU time of this process and every process under it. A descendant's time counts
    as this run's even after it has ended, since its parent then holds it (``cutime``), so a process ending between
    two samples is not mistaken for someone else's load.

    It also keeps, as :py:attr:`otherUsers`, the load of the processes of other user ids: the machine's busy time less
    the CPU time of every process of this one's user.
    """

    def __init__(self, proc: str = "/proc", pid: int | None = None):
        self.proc = proc
        self.pid = pid or os.getpid()
        self.ticks = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        self._last = None
        self.uid = os.getuid() if hasattr(os, "getuid") else None
        #: The other user ids' load, in busy logical CPUs, at the last :py:meth:`initial` or :py:meth:`sample`.
        self.otherUsers: float | None = None

    def initial(self) -> float:
        """The others' load to start from: the 1-minute load average, less this run's own running processes."""
        with open(os.path.join(self.proc, "loadavg")) as f:
            average = float(f.read().split()[0])
        self._last = self._read()
        self.otherUsers = max(0.0, average - self._userRunning())
        return max(0.0, average - self._ownRunning())

    def sample(self) -> float:
        """The others' load, in busy logical CPUs, averaged since the previous sample."""
        now = self._read()
        last, self._last = self._last, now
        if last is None:
            return 0.0
        busy, total, own, user = (a - b for a, b in zip(now, last))
        if total <= 0:
            return 0.0
        cpus = self._cpus()
        machine = busy / total * cpus
        elapsed = total / cpus / self.ticks
        rate = (lambda ticks: ticks / self.ticks / elapsed) if elapsed > 0 else (lambda ticks: 0.0)
        # a process of the user's that ended since the last sample takes its time with it: never below this run's
        self.otherUsers = max(0.0, machine - max(rate(user), rate(own)))
        return max(0.0, machine - rate(own))

    def _cpus(self) -> int:
        with open(os.path.join(self.proc, "stat")) as f:
            return sum(1 for line in f if line.startswith("cpu") and line[3].isdigit()) or 1

    def _read(self) -> tuple[int, int, int, int]:
        """
        Busy and total ticks of the whole machine, the CPU ticks of this process and its descendants, and those of
        every process of this user's.
        """
        with open(os.path.join(self.proc, "stat")) as f:
            fields = [int(v) for v in f.readline().split()[1:]]
        user, nice, system, idle, iowait, irq, softirq, steal = (fields + [0] * 8)[:8]
        busy = user + nice + system + irq + softirq + steal
        stats = self._stats()
        own = sum(cpu for _, cpu, _ in self._tree(stats))
        mine = sum(cpu for cpu, _, uid in stats.values() if uid == self.uid)
        return busy, busy + idle + iowait, own, mine

    def _ownRunning(self) -> int:
        return sum(1 for _, _, state in self._tree(self._stats()) if state == "R")

    def _userRunning(self) -> int:
        return sum(1 for _, state, uid in self._stats().values() if uid == self.uid and state == "R")

    def _stats(self) -> dict[int, tuple[int, str, int | None]]:
        """(CPU ticks including reaped children, state, user id) of every process, by pid; parents in ``_ppids``."""
        stats, self._ppids = {}, {}
        for name in os.listdir(self.proc):
            if not name.isdigit():
                continue
            try:
                with open(os.path.join(self.proc, name, "stat")) as f:
                    text = f.read()
            except OSError:
                continue
            # the command name is in parentheses and may hold spaces; the fields after it are fixed
            rest = text[text.rindex(")") + 2 :].split()
            state, ppid = rest[0], int(rest[1])
            cpu = sum(int(v) for v in rest[11:15])  # utime, stime, cutime, cstime
            stats[int(name)] = (cpu, state, self._uid(name))
            self._ppids[int(name)] = ppid
        return stats

    def _uid(self, pid: str) -> int | None:
        """The user id a process runs as (its ``/proc`` entry's owner)."""
        try:
            return os.stat(os.path.join(self.proc, pid)).st_uid
        except OSError:
            return None

    def _tree(self, stats) -> list[tuple[int, int, str]]:
        """(pid, CPU ticks including reaped children, state) of this process and every process under it."""
        children = {}
        for pid, ppid in self._ppids.items():
            children.setdefault(ppid, []).append(pid)
        tree, todo = [], [self.pid]
        while todo:
            pid = todo.pop()
            if pid in stats:
                tree.append((pid, *stats[pid][:2]))
            todo.extend(children.get(pid, ()))
        return tree


class ThreadBudget:
    """
    Threads a run may use at once on one machine; a task starts when its threads fit.

    Parameters
    ----------
    maxThreads : int, optional
        The most threads at once, whatever is free; every core when not given.
    adaptive : bool
        Follow the load of the machine's other users (the cores, less their load, less ``headroom``); otherwise the
        budget is ``maxThreads`` (or every core) whatever the load.
    logical : bool
        Count logical CPUs (the default) rather than physical cores.
    headroom : int
        Cores an adaptive budget leaves free.
    floor : int
        Threads the machine's user keeps whatever the other users' load (0, the default, for none): an adaptive budget
        is never below this less the load of the user's own other processes (the load's ``otherUsers``).
    minMemoryGb : float, optional
        No task starts while the machine's ``MemAvailable`` is below this, unless the run holds none.
    cores : int, optional
        The machine's cores, when not counted (:py:func:`physicalCores`, :py:func:`logicalCpus`).
    load : optional
        What measures the others' load (:py:class:`ProcLoad` by default): ``initial()`` and ``sample()``, each in
        busy logical CPUs.
    smoothingSeconds, sampleSeconds : float
        The time constant of the load's average, and the seconds between samples.
    clock : callable
        Seconds, monotonic; a test's own clock.
    trace : str, optional
        A file to append each decision to, as JSON lines.
    """

    def __init__(
        self,
        maxThreads: int | None = None,
        adaptive: bool = True,
        logical: bool = True,
        headroom: int = DEFAULT_HEADROOM,
        floor: int = 0,
        minMemoryGb: float | None = None,
        cores: int | None = None,
        load=None,
        smoothingSeconds: float = SMOOTHING_SECONDS,
        sampleSeconds: float = SAMPLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        trace: str | None = None,
    ):
        self.logical = logical
        self.cores = cores or (logicalCpus() if logical else physicalCores())
        self.maxThreads = maxThreads
        self.adaptive = adaptive
        self.headroom = headroom
        self.floor = int(floor)
        self.minMemoryGb = minMemoryGb
        self.memory = availableMemoryGb
        self.load = load if load is not None or not adaptive else ProcLoad()
        self.smoothingSeconds = smoothingSeconds
        self.sampleSeconds = sampleSeconds
        self.clock = clock
        self.trace = trace
        self.inUse = 0
        self.others: float | None = None
        #: The smoothed load of other user ids; None while the load does not tell them apart.
        self.otherUsers: float | None = None
        self._sampled = None
        self._last = None
        self._logged = None
        self._lock = threading.Condition()
        self._watcher = None

    def __repr__(self):
        kind = "adaptive" if self.adaptive else "fixed"
        cap = f", at most {self.maxThreads}" if self.maxThreads else ""
        floor = f", floor {self.floor}" if self.floor else ""
        memory = f", {self.minMemoryGb:g} GB available kept" if self.minMemoryGb else ""
        return f"<ThreadBudget {kind}, {self.cores} {'logical CPUs' if self.logical else 'cores'}{cap}{floor}{memory}>"

    @classmethod
    def fromEnvironment(cls, environ=None) -> "ThreadBudget":
        """The budget the ``ARMI_THREAD_*`` variables (and ``ARMI_MAX_THREADS``) describe."""
        environ = os.environ if environ is None else environ
        mode = environ.get(MODE_ENV, "adaptive").strip().lower()
        cpus = environ.get(CPUS_ENV, "logical").strip().lower()
        if mode not in ("adaptive", "fixed"):
            raise ValueError(f"{MODE_ENV} is adaptive or fixed, not {mode}")
        if cpus not in ("physical", "logical"):
            raise ValueError(f"{CPUS_ENV} is physical or logical, not {cpus}")
        cap = environ.get(MAX_THREADS_ENV, "").strip()
        memory = environ.get(MEMORY_ENV, "").strip()
        return cls(
            maxThreads=int(cap) if cap else None,
            adaptive=mode == "adaptive",
            logical=cpus == "logical",
            headroom=int(environ.get(HEADROOM_ENV) or DEFAULT_HEADROOM),
            floor=int(environ.get(FLOOR_ENV) or 0),
            minMemoryGb=float(memory) if memory else None,
            trace=environ.get(TRACE_ENV) or None,
        )

    # -- the budget ---------------------------------------------------------------------------------------------

    @property
    def ceiling(self) -> int:
        """The budget with the machine to itself: the cores, or the cap if lower."""
        return min(self.cores, self.maxThreads) if self.maxThreads else self.cores

    def limit(self) -> int:
        """The threads the run may hold now."""
        with self._lock:
            return self._limit()

    def _limit(self) -> int:
        if not self.adaptive:
            return self.ceiling
        sampled = self._sample()
        # an SMT sibling's work takes a core from no one until the physical cores are all busy, so the others hold
        # at most every core
        others = min(self.others, self.cores)
        budget = self.cores - others - self.headroom
        if self.floor:
            # the user's own other processes count against the floor; only the other users' load can push below it
            mine = max(0.0, others - self.otherUsers) if self.otherUsers is not None else 0.0
            budget = max(budget, self.floor - mine)
        budget = max(0, min(self.ceiling, round(budget)))
        self._last = budget
        # the log tells of moves worth a look (a tenth of the ceiling, at least 2); the trace has every sample
        if self._logged is None:
            self._logged = budget
        elif abs(budget - self._logged) >= max(2, self.ceiling // 10):
            runLog.info(f"Thread budget {self._logged} -> {budget}: {self._why(budget)}")
            self._logged = budget
        if sampled:
            self._record("sample")
        return budget

    def _sample(self) -> bool:
        """Look at the others' load again if a sample's time has passed; whether it did."""
        now = self.clock()
        if self.others is None:
            self.others = self.load.initial()
            self.otherUsers = getattr(self.load, "otherUsers", None)
        else:
            elapsed = now - self._sampled
            if elapsed < self.sampleSeconds:
                return False
            weight = 1.0 - math.exp(-elapsed / self.smoothingSeconds)
            self.others += weight * (self.load.sample() - self.others)
            users = getattr(self.load, "otherUsers", None)
            if users is not None:
                self.otherUsers = (
                    users if self.otherUsers is None else self.otherUsers + weight * (users - self.otherUsers)
                )
        self._sampled = now
        return True

    def _why(self, budget: int) -> str:
        unit = "logical CPUs" if self.logical else "cores"
        if not self.adaptive:
            return f"{budget} of {self.cores} {unit}, fixed"
        cap = f", cap {self.maxThreads}" if self.maxThreads and self.maxThreads < self.cores else ""
        floor = ""
        if self.floor:
            users = f" ({self.otherUsers:.1f} other users')" if self.otherUsers is not None else ""
            floor = f", floor {self.floor}{users}"
        if self.minMemoryGb:
            floor += f", {self.memory():.0f} GB available (starts need {self.minMemoryGb:g})"
        return (
            f"{self.cores} {unit} - {self.others:.1f} others' load - {self.headroom} headroom{cap}{floor}; "
            f"{self.inUse} held by this run"
        )

    # -- holding threads ----------------------------------------------------------------------------------------

    def tryAcquire(self, threads: int, label: str = "") -> bool:
        """Take ``threads`` if they fit now (or if this run holds none); whether they were taken."""
        with self._lock:
            return self._take(threads, label)

    def _take(self, threads: int, label: str) -> bool:
        limit = self._limit()
        if self.inUse and self.inUse + threads > limit:
            return False
        if self.inUse and self.minMemoryGb and self.memory() < self.minMemoryGb:
            return False
        self.inUse += threads
        self._record("start", label, threads)
        return True

    def acquire(self, threads: int, label: str = "") -> None:
        """Take ``threads``, waiting until they fit."""
        with self._lock:
            if self._take(threads, label):
                return
            self._waiting(label, threads)
            while not self._take(threads, label):
                self._lock.wait(self.sampleSeconds)

    def release(self, threads: int, label: str = "") -> None:
        """Give back ``threads`` taken before."""
        with self._lock:
            self.inUse -= threads
            self._record("end", label, threads)
            self._lock.notify_all()

    def wait(self, timeout: float | None = None) -> None:
        """Wait until threads are given back, or ``timeout`` seconds (a sample's time by default)."""
        with self._lock:
            self._lock.wait(self.sampleSeconds if timeout is None else timeout)

    @contextlib.contextmanager
    def threads(self, threads: int, label: str = ""):
        """Hold ``threads`` while the block runs, waiting for them first."""
        self.acquire(threads, label)
        try:
            yield threads
        finally:
            self.release(threads, label)

    @contextlib.contextmanager
    def lease(self, wanted: int, label: str = ""):
        """
        Hold as many of ``wanted`` threads as are free, at least one (waiting for that), while the block runs; yield
        how many. For a pool of worker processes sized to what the machine has free.
        """
        with self._lock:
            waited = False
            while True:
                budget = self._limit()
                granted = max(1, min(wanted, budget - self.inUse if self.inUse else budget))
                if self._take(granted, label):
                    break
                if not waited:
                    self._waiting(label, 1)
                    waited = True
                self._lock.wait(self.sampleSeconds)
        try:
            yield granted
        finally:
            self.release(granted, label)

    def _watch(self) -> None:
        while self.trace:
            time.sleep(self.sampleSeconds)
            self.limit()

    def explainWait(self, threads: int, label: str = "") -> None:
        """Log and trace why a task that ``threads`` does not fit waits (for a caller that does not block here)."""
        with self._lock:
            self._waiting(label, threads)

    def _waiting(self, label: str, threads: int) -> None:
        budget = self._limit()
        runLog.info(
            f"{label or 'A task'} waits for {threads} threads: {self.inUse} of {budget} held ({self._why(budget)})"
        )
        self._record("wait", label, threads)

    def _record(self, event: str, label: str = "", threads: int = 0) -> None:
        if not self.trace:
            return
        if self.adaptive and self._watcher is None:
            # a traced budget is sampled every few seconds even while nothing starts (a long pool of fits, say)
            self._watcher = threading.Thread(target=self._watch, name="thread-budget-trace", daemon=True)
            self._watcher.start()
        entry = {"t": round(time.time(), 2), "event": event, "inUse": self.inUse}
        if label:
            entry["label"] = label
        if threads:
            entry["threads"] = threads
        if self.adaptive and self.others is not None:
            entry["others"] = round(self.others, 2)
        entry["budget"] = self._last if self.adaptive else self.ceiling
        try:
            with open(self.trace, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError as error:
            runLog.warning(f"Thread budget trace {self.trace} could not be written ({error}); not tracing")
            self.trace = None


_host: ThreadBudget | None = None
_hostLock = threading.Lock()


def hostBudget() -> ThreadBudget:
    """The budget of this machine every stage of this process draws on, built from the environment at first use."""
    global _host
    with _hostLock:
        if _host is None:
            _host = ThreadBudget.fromEnvironment()
            runLog.info(f"Thread budget: {_host}")
        return _host


def _forked() -> None:
    """
    In a forked child, the parent's budget -- with threads held by threads of the parent that are not here -- is not
    this process's. The parent sized its pool of forked workers to its budget (:py:meth:`ThreadBudget.lease`), so a
    worker does not ask again: its runs go as a fixed budget of every logical CPU lets them.
    """
    global _host, _hostLock
    _hostLock = threading.Lock()
    _host = ThreadBudget(adaptive=False, cores=logicalCpus())


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forked)


def setHostBudget(budget: ThreadBudget | None) -> None:
    """Make ``budget`` this machine's (None: build it from the environment again at next use)."""
    global _host
    with _hostLock:
        _host = budget
