"""Tests of the thread budget: its arithmetic, how it follows other users' load, its cap and its fixed mode."""

import json
import os
import tempfile
import threading
import time
import unittest

from armi.cases import threadBudget
from armi.cases.runners import runGraph
from armi.cases.threadBudget import ProcLoad, ThreadBudget, physicalCores


class FakeLoad:
    """Other users' load, set by the test, in busy logical CPUs; ``otherUsers``, that of other user ids."""

    def __init__(self, busy=0.0, otherUsers=None):
        self.busy = busy
        self.otherUsers = otherUsers

    def initial(self):
        return self.busy

    def sample(self):
        return self.busy


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def adaptive(cores=48, busy=0.0, otherUsers=None, **options):
    load, clock = FakeLoad(busy, otherUsers), FakeClock()
    options = {"headroom": 2, "smoothingSeconds": 60.0, "sampleSeconds": 5.0, **options}
    return ThreadBudget(cores=cores, load=load, clock=clock, **options), load, clock


class TestArithmetic(unittest.TestCase):
    def test_idleMachine(self):
        """The cores less the headroom."""
        budget, _, _ = adaptive(cores=48)
        self.assertEqual(budget.limit(), 46)

    def test_othersLoadComesOff(self):
        budget, _, _ = adaptive(cores=48, busy=10.6)
        self.assertEqual(budget.limit(), 35)  # 48 - 10.6 - 2, rounded

    def test_othersHoldAtMostEveryCore(self):
        """Past every core the others' load takes nothing more, and the budget is never negative."""
        budget, _, _ = adaptive(cores=48, busy=80)
        self.assertEqual(budget.limit(), 0)

    def test_capBindsOnAnIdleMachine(self):
        budget, _, _ = adaptive(cores=48, maxThreads=20)
        self.assertEqual(budget.limit(), 20)

    def test_loadBindsBelowTheCap(self):
        budget, _, _ = adaptive(cores=48, busy=40, maxThreads=20)
        self.assertEqual(budget.limit(), 6)

    def test_fixedIgnoresTheLoad(self):
        budget = ThreadBudget(cores=48, adaptive=False, maxThreads=30, load=FakeLoad(40))
        self.assertEqual(budget.limit(), 30)
        self.assertEqual(ThreadBudget(cores=48, adaptive=False).limit(), 48)

    def test_fromEnvironment(self):
        budget = ThreadBudget.fromEnvironment(
            {
                "ARMI_MAX_THREADS": "72",
                "ARMI_THREAD_BUDGET": "fixed",
                "ARMI_THREAD_CPUS": "physical",
                "ARMI_THREAD_HEADROOM": "4",
            }
        )
        self.assertEqual((budget.maxThreads, budget.adaptive, budget.logical, budget.headroom), (72, False, False, 4))
        defaults = ThreadBudget.fromEnvironment({})
        self.assertEqual((defaults.maxThreads, defaults.adaptive, defaults.logical), (None, True, True))
        self.assertEqual(defaults.headroom, threadBudget.DEFAULT_HEADROOM)
        with self.assertRaises(ValueError):
            ThreadBudget.fromEnvironment({"ARMI_THREAD_BUDGET": "greedy"})


class TestFloor(unittest.TestCase):
    """A machine shared on terms: the user keeps 48 of 96 threads whatever the other users do, and more when idle."""

    def budget(self, others, otherUsers):
        budget, _, _ = adaptive(cores=96, busy=others, otherUsers=otherUsers, headroom=4, floor=48)
        return budget.limit()

    def test_anIdleMachineIsAllButTheHeadroom(self):
        self.assertEqual(self.budget(others=0.0, otherUsers=0.0), 92)

    def test_theOtherUsersCannotPushBelowTheFloor(self):
        self.assertEqual(self.budget(others=60.0, otherUsers=60.0), 48)
        self.assertEqual(self.budget(others=96.0, otherUsers=96.0), 48)

    def test_theUsersOwnOtherProcessesCountAgainstIt(self):
        # another of the user's runs keeps 30 busy: with the other users busy the floor's rest, idle the machine's
        self.assertEqual(self.budget(others=90.0, otherUsers=60.0), 18)
        self.assertEqual(self.budget(others=30.0, otherUsers=0.0), 62)

    def test_withoutTheUsersApartTheFloorIsWhole(self):
        self.assertEqual(self.budget(others=80.0, otherUsers=None), 48)

    def test_noFloorIsTheIdleCapacity(self):
        budget, _, _ = adaptive(cores=96, busy=80.0, otherUsers=80.0, headroom=4)
        self.assertEqual(budget.limit(), 12)

    def test_nothingNewStartsBelowTheMemoryFloor(self):
        budget, _, _ = adaptive(cores=96, minMemoryGb=40.0)
        budget.memory = lambda: 30.0
        self.assertTrue(budget.tryAcquire(8))  # nothing of the run's running: it starts
        self.assertFalse(budget.tryAcquire(8))
        budget.memory = lambda: 50.0
        self.assertTrue(budget.tryAcquire(8))

    def test_fromEnvironment(self):
        budget = ThreadBudget.fromEnvironment({"ARMI_THREAD_FLOOR": "48", "ARMI_MIN_MEMORY_GB": "40"})
        self.assertEqual((budget.floor, budget.minMemoryGb), (48, 40.0))
        self.assertIn("floor 48", repr(budget))
        self.assertEqual(
            (ThreadBudget.fromEnvironment({}).floor, ThreadBudget.fromEnvironment({}).minMemoryGb), (0, None)
        )


class TestFollowingTheLoad(unittest.TestCase):
    def test_shrinksWhenSomeoneStartsAndGrowsBackWhenTheyStop(self):
        budget, load, clock = adaptive(cores=48)
        self.assertEqual(budget.limit(), 46)
        load.busy = 40  # someone starts a 40-core job
        clock.now += 600  # ten minutes on, the average has caught up
        self.assertEqual(budget.limit(), 6)
        load.busy = 0
        clock.now += 600
        self.assertEqual(budget.limit(), 46)

    def test_aShortSpikeDoesNotStarveThePool(self):
        """Ten seconds of a 40-core spike take a few threads off, not the whole budget."""
        budget, load, clock = adaptive(cores=48)
        self.assertEqual(budget.limit(), 46)
        load.busy = 40
        clock.now += 10
        self.assertGreater(budget.limit(), 36)

    def test_looksAgainOnlyEverySampleTime(self):
        budget, load, clock = adaptive(cores=48)
        budget.limit()
        load.busy = 40
        clock.now += 1
        self.assertEqual(budget.limit(), 46)

    def test_heldThreadsAreNotTakenBack(self):
        """A budget that shrinks below what the run holds stops new starts; what runs goes on."""
        budget, load, clock = adaptive(cores=48)
        for _ in range(10):
            self.assertTrue(budget.tryAcquire(4))
        load.busy = 40
        clock.now += 600
        self.assertEqual(budget.inUse, 40)
        self.assertFalse(budget.tryAcquire(1))
        for _ in range(9):
            budget.release(4)
        self.assertTrue(budget.tryAcquire(2))  # 4 + 2 fit in 6
        self.assertFalse(budget.tryAcquire(1))


class TestHolding(unittest.TestCase):
    def test_aTaskStartsWhenItsThreadsFit(self):
        budget = ThreadBudget(cores=8, adaptive=False)
        self.assertTrue(budget.tryAcquire(4))
        self.assertTrue(budget.tryAcquire(4))
        self.assertFalse(budget.tryAcquire(1))
        budget.release(4)
        self.assertTrue(budget.tryAcquire(2))
        self.assertEqual(budget.inUse, 6)

    def test_aTaskBiggerThanTheBudgetRunsAlone(self):
        budget = ThreadBudget(cores=4, adaptive=False)
        self.assertTrue(budget.tryAcquire(16))
        self.assertFalse(budget.tryAcquire(1))
        budget.release(16)
        self.assertEqual(budget.inUse, 0)

    def test_aFullMachineStillRunsOneTaskAtATime(self):
        budget, _, _ = adaptive(cores=8, busy=8)
        self.assertEqual(budget.limit(), 0)
        self.assertTrue(budget.tryAcquire(2))
        self.assertFalse(budget.tryAcquire(1))

    def test_acquireWaitsForThreadsToComeBack(self):
        budget = ThreadBudget(cores=4, adaptive=False, sampleSeconds=0.05)
        budget.acquire(4)
        started = threading.Event()

        def second():
            with budget.threads(2):
                started.set()

        worker = threading.Thread(target=second)
        worker.start()
        time.sleep(0.2)
        self.assertFalse(started.is_set())
        budget.release(4)
        worker.join(5)
        self.assertTrue(started.is_set())
        self.assertEqual(budget.inUse, 0)

    def test_leaseTakesWhatIsFree(self):
        budget = ThreadBudget(cores=10, adaptive=False)
        budget.acquire(7)
        with budget.lease(8) as granted:
            self.assertEqual(granted, 3)
            self.assertEqual(budget.inUse, 10)
        self.assertEqual(budget.inUse, 7)
        budget.release(7)
        with budget.lease(64) as granted:
            self.assertEqual(granted, 10)


class TestTrace(unittest.TestCase):
    def test_everyDecisionIsTraced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "budget.jsonl")
            budget, _, clock = adaptive(cores=8, busy=0, trace=path)
            budget.tryAcquire(4, "deck a")
            budget.tryAcquire(4, "deck b")  # 8 > 6: refused
            clock.now += 10
            budget.release(4, "deck a")
            with open(path) as f:
                events = [json.loads(line) for line in f]
        kinds = [(e["event"], e.get("label")) for e in events]
        self.assertIn(("start", "deck a"), kinds)
        self.assertIn(("end", "deck a"), kinds)
        self.assertNotIn(("start", "deck b"), kinds)
        self.assertEqual(events[0]["event"], "sample")
        self.assertEqual(events[0]["budget"], 6)


class TestRunGraph(unittest.TestCase):
    def test_threadsBoundWhatRunsAtOnce(self):
        budget = ThreadBudget(cores=6, adaptive=False)
        running, most, lock = [0], [0], threading.Lock()

        def execute(i):
            with lock:
                running[0] += threads[i]
                most[0] = max(most[0], running[0])
            time.sleep(0.05)
            with lock:
                running[0] -= threads[i]
            return True

        threads = [4, 2, 2, 2, 4, 1]
        claims = [(budget, t) for t in threads]
        outcomes = runGraph(len(threads), [[]] * len(threads), execute, bool, claims=claims)
        self.assertEqual(outcomes, [True] * len(threads))
        self.assertLessEqual(most[0], 6)
        self.assertEqual(budget.inUse, 0)

    def test_theFirstReadyThatFitsGoesFirst(self):
        """4 + 2 fill the budget of 6; then the 1-thread item goes ahead of the 4-thread one behind the first two."""
        budget = ThreadBudget(cores=6, adaptive=False)
        order, gate = [], threading.Event()

        def execute(i):
            order.append(i)
            if i in (0, 1):
                gate.wait(5)
            return True

        threads = [4, 2, 4, 1]
        timer = threading.Timer(0.2, gate.set)
        timer.start()
        runGraph(4, [[], [], [], []], execute, bool, claims=[(budget, t) for t in threads])
        self.assertEqual(order[:2], [0, 1])
        self.assertEqual(set(order[2:]), {2, 3})

    def test_aWaitIsTracedOnceWithItsReason(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "budget.jsonl")
            budget = ThreadBudget(cores=2, adaptive=False, trace=path)
            runGraph(3, [[]] * 3, lambda i: time.sleep(0.05) or True, bool, claims=[(budget, 2)] * 3)
            with open(path) as f:
                waits = [json.loads(line) for line in f if '"wait"' in line]
        self.assertGreaterEqual(len(waits), 1)
        self.assertLessEqual(len(waits), 2)  # one for each wait, not each pass
        self.assertIn("more ready", waits[0]["label"])

    def test_waitsOnAndSkipsAsBefore(self):
        budget = ThreadBudget(cores=2, adaptive=False)
        outcomes = runGraph(3, [[], [0], [1]], lambda i: i != 0, bool, claims=[(budget, 1)] * 3, labels=["a", "b", "c"])
        self.assertEqual(outcomes, [False, None, None])
        self.assertEqual(budget.inUse, 0)

    def test_waitsForThreadsAnotherStageHolds(self):
        """Two graphs share one budget: the second starts as the first gives threads back."""
        budget = ThreadBudget(cores=4, adaptive=False, sampleSeconds=0.05)
        budget.acquire(4, "another stage")
        threading.Timer(0.2, budget.release, args=(4,)).start()
        started = time.monotonic()
        outcomes = runGraph(2, [[], []], lambda i: True, bool, claims=[(budget, 2)] * 2)
        self.assertEqual(outcomes, [True, True])
        self.assertGreater(time.monotonic() - started, 0.15)


class TestForking(unittest.TestCase):
    def test_aForkedWorkerDoesNotWaitOnItsParentsThreads(self):
        """The parent holds every thread for its pool of forked workers; a worker's own runs still start."""
        budget = ThreadBudget(cores=2, adaptive=False)
        previous = threadBudget._host
        threadBudget.setHostBudget(budget)
        try:
            with budget.lease(2):
                pid = os.fork()
                if pid == 0:  # the worker
                    ok = threadBudget.hostBudget() is not budget and threadBudget.hostBudget().tryAcquire(1)
                    os._exit(0 if ok else 1)
                _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        finally:
            threadBudget.setHostBudget(previous)


class TestMeasuring(unittest.TestCase):
    def test_physicalCoresFromTheSiblings(self):
        with tempfile.TemporaryDirectory() as root:
            cpus = sorted(os.sched_getaffinity(0))
            for cpu in cpus:
                os.makedirs(os.path.join(root, f"cpu{cpu}", "topology"))
                with open(os.path.join(root, f"cpu{cpu}", "topology", "thread_siblings_list"), "w") as f:
                    f.write(f"{cpu // 2 * 2}-{cpu // 2 * 2 + 1}\n")  # pairs of SMT siblings
            self.assertEqual(physicalCores(root), len({cpu // 2 for cpu in cpus}))

    def test_othersLoadLeavesThisRunsOwnOut(self):
        """The machine kept 3 CPUs busy for 10 s; this process and its child used 1 of them: the others, 2."""
        with tempfile.TemporaryDirectory() as proc:

            def write(busy, idle, own, child):
                with open(os.path.join(proc, "stat"), "w") as f:
                    f.write(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\n")
                    for n in range(4):
                        f.write(f"cpu{n} 0 0 0 0 0 0 0 0 0 0\n")
                for pid, ppid, ticks in ((100, 1, own), (101, 100, child), (200, 1, 999)):
                    os.makedirs(os.path.join(proc, str(pid)), exist_ok=True)
                    with open(os.path.join(proc, str(pid), "stat"), "w") as f:
                        fields = ["R", str(ppid)] + ["0"] * 9 + [str(ticks), "0", "0", "0"] + ["0"] * 10
                        f.write(f"{pid} (a name (with) spaces) {' '.join(fields)}\n")
                with open(os.path.join(proc, "loadavg"), "w") as f:
                    f.write("3.5 2.0 1.0 3/300 4000\n")

            write(busy=0, idle=0, own=0, child=0)
            load = ProcLoad(proc, pid=100)
            self.assertAlmostEqual(load.initial(), 1.5)  # 3.5 less this run's two running processes
            # 10 s on 4 CPUs at 100 ticks a second: 4000 ticks, 3000 of them busy, 1000 of those this run's
            write(busy=3000, idle=1000, own=400, child=600)
            self.assertAlmostEqual(load.sample(), 2.0)

    def test_otherUsersLeaveTheUsersOwnOut(self):
        """Of the others' 2 CPUs, process 200 (the user's, not this run's) kept 0.5 busy: the other users, 1.5."""
        with tempfile.TemporaryDirectory() as proc:

            def write(busy, idle, own, mine):
                with open(os.path.join(proc, "stat"), "w") as f:
                    f.write(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\n")
                    for n in range(4):
                        f.write(f"cpu{n} 0 0 0 0 0 0 0 0 0 0\n")
                for pid, ppid, ticks in ((100, 1, own), (200, 1, mine), (300, 1, 0)):
                    os.makedirs(os.path.join(proc, str(pid)), exist_ok=True)
                    with open(os.path.join(proc, str(pid), "stat"), "w") as f:
                        fields = ["R", str(ppid)] + ["0"] * 9 + [str(ticks), "0", "0", "0"] + ["0"] * 10
                        f.write(f"{pid} (name) {' '.join(fields)}\n")
                with open(os.path.join(proc, "loadavg"), "w") as f:
                    f.write("3.0 2.0 1.0 3/300 4000\n")

            class Users(ProcLoad):
                def _uid(self, pid):
                    return 1000 if pid in ("100", "200") else 2000

            write(busy=0, idle=0, own=0, mine=0)
            load = Users(proc, pid=100)
            load.uid = 1000
            self.assertAlmostEqual(load.initial(), 2.0)  # 3.0 less this run's one running process
            self.assertAlmostEqual(load.otherUsers, 1.0)  # less the user's two
            write(busy=3000, idle=1000, own=1000, mine=500)
            self.assertAlmostEqual(load.sample(), 2.0)
            self.assertAlmostEqual(load.otherUsers, 1.5)


if __name__ == "__main__":
    unittest.main()
