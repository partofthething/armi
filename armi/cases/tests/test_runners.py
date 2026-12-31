"""Tests for sweeps, design-built suites and suite runners."""

import json
import os
import pathlib
import subprocess
import threading
import time
import unittest
from unittest import mock

from armi.cases import runners, threadBudget
from armi.cases.inputModifiers.inputModifiers import (
    DesignFunctionModifier,
    DesignModifier,
    FunctionModifier,
    SettingsModifier,
)
from armi.cases.runners import (
    LOST,
    SKIPPED,
    TIMED_OUT,
    HostPool,
    LocalRunner,
    SlurmRunner,
    SshRunner,
    _timedOut,
    linkProducts,
)
from armi.cases.suiteBuilder import SuiteBuilder
from armi.cases.sweeps import Sweep
from armi.utils import caseWorker as worker, launcher
from armi.utils.directoryChangers import TemporaryDirectoryChanger

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
BLUEPRINTS = os.path.join(THIS_DIR, "..", "..", "testing", "reactors", "anl-afci-177", "anl-afci-177-blueprints.yaml")


def renderToy(design: dict, directory: str) -> dict:
    """Write a toy design's settings: the power and cycle length it holds, and the AFCI blueprints."""
    settingsPath = os.path.join(directory, "toy.yaml")
    with open(settingsPath, "w") as f:
        f.write("settings:\n")
        f.write(f"  power: {design['power']}\n")
        f.write(f"  cycleLength: {design['cycleLength']}\n")
        f.write(f"  loadingFile: {os.path.abspath(BLUEPRINTS)}\n")
    designPath = os.path.join(directory, "design.json")
    with open(designPath, "w") as f:
        json.dump(design, f)
    return {"settings": settingsPath, "design": designPath}


class Power(DesignModifier):
    def __init__(self, power):
        DesignModifier.__init__(self, {"power": power})
        self.power = power

    def modifyDesign(self, design):
        design["power"] = self.power
        return design


def reportPower(case, dependencies):
    with open(os.path.join(case.directory, "product.txt"), "w") as f:
        f.write(str(case.cs["power"]))
    return {"power": case.cs["power"], "cycleLength": case.cs["cycleLength"]}


def failingWithResults(case, dependencies):
    from armi.cases.tasks import TaskFailed

    with open(os.path.join(case.directory, "attempts.txt"), "a") as f:
        f.write("run\n")
    raise TaskFailed("the program stopped", {"stoppedAt": "step 2"})


def reportPythonPath(case, dependencies):
    return {"pythonPath": os.environ.get("PYTHONPATH")}


def reportMaxThreads(case, dependencies):
    return {"maxThreads": os.environ.get(threadBudget.MAX_THREADS_ENV)}


def sumDependencies(case, dependencies):
    total = 0.0
    for directory in dependencies.values():
        linkProducts(directory, os.path.join(case.directory, os.path.basename(directory)), ["product.txt"])
        with open(os.path.join(directory, "product.txt")) as f:
            total += float(f.read())
    return {"total": total}


def failing(case, dependencies):
    raise RuntimeError("deliberate failure")


def sleepy(case, dependencies):
    with open(os.path.join(case.directory, "grandchild.pid"), "w") as f:
        f.write(str(subprocess.Popen(["sleep", "60"]).pid))
    time.sleep(60)
    return {}


def toyBuilder():
    return SuiteBuilder(design={"name": "toy", "power": 1.0e6, "cycleLength": 100.0}, renderDesign=renderToy)


def nameByIndex(index, _case, _mods):
    return os.path.join(os.getcwd(), f"case{index}", f"toy{index}.yaml")


class TestTimedOutClassification(unittest.TestCase):
    """137 (SIGKILL) is ambiguous between a timeout's grace-period escalation and an external kill
    (the OOM killer); only 124, or a 137 that actually ran into a requested limit, is a timeout.
    """

    def test_no_timeout_is_never_a_timeout(self):
        self.assertFalse(_timedOut(124, None, None))
        self.assertFalse(_timedOut(137, None, 99.0))

    def test_124_with_timeout_is_a_timeout(self):
        self.assertTrue(_timedOut(124, 60.0, 60.5))

    def test_137_needs_the_limit_to_have_been_reached(self):
        # ran into the limit (the -k escalation): a timeout
        self.assertTrue(_timedOut(137, 60.0, 61.0))
        # killed well before the limit (OOM, say): not a timeout, report the real code
        self.assertFalse(_timedOut(137, 7200.0, 300.0))

    def test_137_with_unknown_elapsed_takes_a_requested_limit_at_its_word(self):
        # the async Slurm path cannot measure elapsed time, so a requested limit's 137 stands
        self.assertTrue(_timedOut(137, 60.0, None))

    def test_other_codes_are_not_timeouts(self):
        self.assertFalse(_timedOut(0, 60.0, 61.0))
        self.assertFalse(_timedOut(1, 60.0, 61.0))


class TestSweep(unittest.TestCase):
    def test_algebra(self):
        clean = Sweep.point(SettingsModifier("comment", "clean"))
        power = Sweep.axis(SettingsModifier("power", p) for p in (1, 2))
        cycle = Sweep.axis(SettingsModifier("cycleLength", c) for c in (10, 20, 30))
        sweep = clean + power * cycle
        self.assertEqual(len(sweep), 7)
        points = list(sweep)
        self.assertEqual([m.value for m in points[1]], [1, 10])
        self.assertEqual([m.value for m in points[3]], [1, 30])
        self.assertEqual(len(sweep.where(lambda v: v.get("cycleLength") != 20)), 5)
        self.assertEqual(len(power.zip(Sweep.axis(SettingsModifier("comment", c) for c in "ab"))), 2)
        with self.assertRaises(ValueError):
            power.zip(cycle)


class TestDesignSuite(unittest.TestCase):
    def test_buildFromDesign(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            longCycle = FunctionModifier(lambda cs, bp: (cs.modified(newSettings={"cycleLength": 500.0}), bp))
            builder.addSweep(
                Sweep.axis(Power(p) for p in (1.0e6, 2.0e6))
                * Sweep.axis([DesignFunctionModifier(lambda d: d, cycle="design"), longCycle])
            )
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")
            cases = list(suite)
            self.assertEqual(len(cases), 4)
            self.assertEqual(cases[2].design["power"], 2.0e6)
            self.assertEqual(cases[2].cs["power"], 2.0e6)
            self.assertEqual(cases[3].cs["cycleLength"], 500.0)
            self.assertEqual(cases[2].independentVariables, {"power": 2.0e6, "cycle": "design"})
            self.assertTrue(any(p.endswith("design.json") for p in cases[0].extraInputFiles))
            self.assertEqual(cases[0].task, f"{__name__}:reportPower")

    def test_designModifierNeedsDesign(self):
        with self.assertRaises(TypeError):
            Power(1.0)(None, None)
        with self.assertRaises(ValueError):
            SuiteBuilder(design={"power": 1})


class TestLocalRunner(unittest.TestCase):
    def test_aFailedTaskKeepsItsResultsAndIsNeverCached(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6,)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:failingWithResults")
            first = suite.run(LocalRunner(maxWorkers=1, timeout=120))["toy0"]
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["results"], {"stoppedAt": "step 2"})
            self.assertIn("the program stopped", first["error"])
            again = suite.run(LocalRunner(maxWorkers=1, timeout=120))["toy0"]
            self.assertNotEqual(again["outcome"], "cached")
            with open(os.path.join(next(iter(suite)).directory, "attempts.txt")) as f:
                self.assertEqual(f.read().count("run"), 2, "a failed case runs again")

    def test_aTaskDoesNotPassTheRunnersPythonPathOn(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6,)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPythonPath")
            results = suite.run(LocalRunner(maxWorkers=1, timeout=120))
            self.assertEqual(results["toy0"]["status"], "ok", results["toy0"])
            self.assertIsNone(results["toy0"]["results"]["pythonPath"], "a program the task starts gets none")

    def test_aResultWithNumpyValuesIsWritten(self):
        """A task's numpy scalars and arrays are written as plain numbers, not lost with the run."""
        import numpy as np

        with TemporaryDirectoryChanger() as tmp:
            job = {"title": "t", "hash": "h"}
            worker.writeResult(tmp.destination, job, "ok", {"peak": [np.int64(3)], "map": np.arange(2.0)})
            with open(os.path.join(tmp.destination, worker.RESULT_FILE)) as f:
                self.assertEqual(json.load(f)["results"], {"peak": [3], "map": [0.0, 1.0]})

    def test_workersSplitAFixedBudget(self):
        """N case workers under a fixed budget get a share each, not the whole cap N times over."""
        fixed = threadBudget.ThreadBudget(maxThreads=24, adaptive=False, cores=96)
        share = lambda workers, jobs: LocalRunner(maxWorkers=workers, budget=fixed).workerShare(jobs)
        self.assertEqual(share(4, 11), {threadBudget.MAX_THREADS_ENV: "6"})
        self.assertEqual(share(11, 2), {threadBudget.MAX_THREADS_ENV: "12"}, "only the jobs there are run at once")
        self.assertEqual(share(None, 3), {threadBudget.MAX_THREADS_ENV: "8"})
        self.assertEqual(share(48, 48), {threadBudget.MAX_THREADS_ENV: "1"}, "never below one thread")
        self.assertEqual(share(1, 5), {}, "one worker keeps the whole budget")
        adaptive = threadBudget.ThreadBudget(maxThreads=24, adaptive=True, cores=96)
        self.assertEqual(LocalRunner(maxWorkers=4, budget=adaptive).workerShare(4), {})

    def test_eachWorkerSeesItsShare(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6, 2.0e6, 3.0e6)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportMaxThreads")
            fixed = threadBudget.ThreadBudget(maxThreads=12, adaptive=False, cores=96)
            results = suite.run(LocalRunner(maxWorkers=3, timeout=120, budget=fixed))
            self.assertEqual([r["results"]["maxThreads"] for r in results.values()], ["4"] * 3)

    def test_runCacheAndTable(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6, 2.0e6, 3.0e6)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")
            results = suite.run(LocalRunner(maxWorkers=3, timeout=120))
            self.assertEqual([r["status"] for r in results.values()], ["ok"] * 3)
            self.assertEqual([r["outcome"] for r in results.values()], ["ok"] * 3)
            self.assertEqual(results["toy0"]["results"]["power"], 1.0e6)
            table = suite.resultsTable()
            self.assertEqual([row["power"] for row in table], [1.0e6, 2.0e6, 3.0e6])
            self.assertEqual(table[0]["cycleLength"], 100.0)
            suite.writeResultsTable("table.csv")
            with open("table.csv") as f:
                self.assertTrue(f.readline().startswith("case,status,wallSeconds,power"))

            # nothing changed: everything is cached and the results stay put
            stamp = os.path.getmtime(os.path.join(next(iter(suite)).directory, worker.RESULT_FILE))
            again = suite.run(LocalRunner(maxWorkers=3))
            self.assertEqual([r["outcome"] for r in again.values()], ["cached"] * 3)
            self.assertEqual([r["status"] for r in again.values()], ["ok"] * 3)
            self.assertEqual(stamp, os.path.getmtime(os.path.join(next(iter(suite)).directory, worker.RESULT_FILE)))

            # change one design: only that case reruns
            builder.modifierSets[1] = (Power(2.5e6),)
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")
            suite.run(LocalRunner(maxWorkers=3))
            self.assertEqual(stamp, os.path.getmtime(os.path.join(next(iter(suite)).directory, worker.RESULT_FILE)))
            self.assertEqual(suite.resultsTable()[1]["power"], 2.5e6)

    def test_aChangedCaseRunsItsNewInputs(self):
        """A case changed since its inputs were written gets them written again, so it runs what it says."""
        from armi import cases, settings
        from armi.testing import TESTING_ROOT

        base = cases.Case(
            settings.Settings(os.path.join(TESTING_ROOT, "reactors", "smallestTestReactor", "armiRunSmallest.yaml"))
        )

        def suiteAt(power):
            builder = SuiteBuilder(base)
            builder.addSweep(Sweep.point(SettingsModifier("power", power)))
            return builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")

        with TemporaryDirectoryChanger():
            first = suiteAt(1.0e6).run(LocalRunner(maxWorkers=1, timeout=120))
            self.assertEqual(first["toy0"]["results"]["power"], 1.0e6)
            self.assertTrue(runners.inputsOnDiskMatch(next(iter(suiteAt(1.0e6)))))
            again = suiteAt(1.0e6).run(LocalRunner(maxWorkers=1, timeout=120))
            self.assertEqual(again["toy0"]["outcome"], "cached")

            changed = suiteAt(2.0e6)
            self.assertFalse(runners.inputsOnDiskMatch(next(iter(changed))))
            result = changed.run(LocalRunner(maxWorkers=1, timeout=120))
            self.assertEqual(result["toy0"]["outcome"], "ok")
            self.assertEqual(result["toy0"]["results"]["power"], 2.0e6)
            self.assertTrue(runners.inputsOnDiskMatch(next(iter(changed))))

    def test_casesKeepProgressRecords(self):
        """Each case's directory gets a progress record: waiting, then running, then how it ended."""
        from armi.utils import progress

        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6, 2.0e6)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")
            first, second = list(suite)
            second.task = f"{__name__}:failing"
            suite.run(LocalRunner(maxWorkers=2, timeout=120))
            records = {}
            for case in suite:
                with open(progress.recordPath(case.directory, "case")) as f:
                    records[case.title] = json.load(f)
            self.assertEqual(records[first.title]["state"], "ok")
            self.assertEqual(records[second.title]["state"], "failed")
            self.assertEqual(records[first.title]["title"], first.title)
            self.assertIsNotNone(records[first.title]["finished"])

    def test_dependenciesAndFailures(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addSweep(Sweep.axis(Power(p) for p in (1.0e6, 2.0e6, 3.0e6)))
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:reportPower")
            first, second, total = list(suite)
            total.task = f"{__name__}:sumDependencies"
            total.addExplicitDependency(first)
            total.addExplicitDependency(second)
            results = suite.run(LocalRunner(maxWorkers=3, timeout=120))
            self.assertEqual(results[total.title]["results"]["total"], 3.0e6)
            self.assertTrue(os.path.islink(os.path.join(total.directory, "case0", "product.txt")))

            # a failing dependency skips its dependents
            second.task = f"{__name__}:failing"
            results = suite.run(LocalRunner(maxWorkers=3, timeout=120))
            self.assertEqual(results[second.title]["status"], "failed")
            self.assertIn("deliberate failure", results[second.title]["error"])
            self.assertEqual(results[total.title]["status"], "skipped")
            statuses = {row["case"]: row["status"] for row in suite.resultsTable()}
            self.assertEqual(statuses[first.title], "ok")

    def test_timeoutKillsTheWholeTask(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addModifierSet(())
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:sleepy")
            (case,) = list(suite)
            # the timeout only has to outlast the worker's start-up (it imports ARMI before the task
            # runs); keep a wide margin so this is not flaky on a slow or loaded CI runner
            results = suite.run(LocalRunner(maxWorkers=1, timeout=8))
            self.assertEqual(results[case.title]["status"], "timeout")
            with open(os.path.join(case.directory, "grandchild.pid")) as f:
                pid = int(f.read())
            time.sleep(0.5)
            self.assertFalse(
                os.path.exists(f"/proc/{pid}") and "sleep" in pathlib.Path(f"/proc/{pid}/cmdline").read_text()
            )

    def test_stopRequestEndsTheWholeTask(self):
        with TemporaryDirectoryChanger():
            builder = toyBuilder()
            builder.addModifierSet(())
            suite = builder.buildSuite(namingFunc=nameByIndex, task=f"{__name__}:sleepy")
            (case,) = list(suite)
            runner = LocalRunner(maxWorkers=1, timeout=60)
            pidFile = os.path.join(case.directory, "grandchild.pid")

            def stopOnceStarted():
                while not os.path.exists(pidFile):
                    time.sleep(0.1)
                runner.requestStop(case.directory)

            stopper = threading.Thread(target=stopOnceStarted, daemon=True)
            stopper.start()
            start = time.time()
            results = suite.run(runner)
            self.assertEqual(results[case.title]["status"], "stopped")
            self.assertLess(time.time() - start, 40)
            with open(pidFile) as f:
                pid = int(f.read())
            time.sleep(0.5)
            self.assertFalse(
                os.path.exists(f"/proc/{pid}") and "sleep" in pathlib.Path(f"/proc/{pid}/cmdline").read_text()
            )


class TestMemoryGuard(unittest.TestCase):
    """The youngest command is stopped when memory runs short, and run again when there is room."""

    def test_theYoungestCommandStartsOverAndBothFinish(self):
        """The stopped command starts over in a clean directory, once what stopping it freed is back."""
        memory = {"gb": 100.0}
        guard = runners.MemoryGuard(floorGB=10.0, pollSeconds=0.05)
        realKill, realAdmit = launcher.killGroup, guard.admit
        admitted = []

        def kill(process):
            realKill(process)
            memory["gb"] = 12.0  # stopping it freed 7 GB; the restart waits for 17
            threading.Timer(0.5, memory.update, kwargs={"gb": 100.0}).start()

        def admit(needGB=0.0, label=""):
            admitted.append(needGB)
            realAdmit(needGB, label)

        with (
            TemporaryDirectoryChanger() as tmp,
            mock.patch.object(runners, "memoryGuard", guard),
            mock.patch.object(runners, "availableMemoryGB", lambda: memory["gb"]),
            mock.patch.object(launcher, "killGroup", kill),
            mock.patch.object(guard, "admit", admit),
        ):
            directories = [os.path.join(tmp.destination, name) for name in ("old", "young")]
            codes = {}

            def run(directory):
                os.makedirs(directory)
                # A file a run leaves behind stops the next run in the same directory, as DRAGON's compiled deck does.
                command = f"test ! -e leftover && touch leftover && echo x >> {directory}.starts && sleep 1"
                codes[directory] = LocalRunner().runCommand(directory, ["bash", "-c", command])

            threads = []
            for directory in directories:
                threads.append(threading.Thread(target=run, args=(directory,)))
                threads[-1].start()
                time.sleep(0.2)
            memory["gb"] = 5.0
            for thread in threads:
                thread.join()
            starts = [pathlib.Path(f"{d}.starts").read_text().count("x") for d in directories]
        self.assertEqual(list(codes.values()), [0, 0])
        self.assertEqual(starts, [1, 2])
        self.assertEqual(sorted(admitted), [0.0, 0.0, 7.0])

    def test_theLastStoppedRunKeepsWhatItWrote(self):
        """No run follows the last one the guard stops, so its log stays, and nothing waits on a measurement."""
        guard = runners.MemoryGuard(floorGB=10.0, maxEvictions=1)
        stopped = []

        def runOnce(directory, argv, timeout, stdin, stdout, nested, extraEnv=None):
            pathlib.Path(directory, stdout).write_text(f"run {len(stopped) + 1}")
            pathlib.Path(directory, f"partial{len(stopped) + 1}").touch()
            stopped.append(runners._Watched(mock.Mock(), time.monotonic(), evicted=True))
            stopped[-1].measured = mock.Mock()
            return -9, stopped[-1]

        runner = LocalRunner()
        with (
            TemporaryDirectoryChanger(),
            mock.patch.object(runners, "memoryGuard", guard),
            mock.patch.object(runners, "availableMemoryGB", return_value=100.0),
            mock.patch.object(runner, "_runOnce", side_effect=runOnce),
        ):
            os.makedirs("case")
            code = runner.runCommand("case", ["true"], stdout="worker.log")
            left = sorted(os.listdir("case"))
            log = pathlib.Path("case", "worker.log").read_text()

        self.assertEqual(code, runners.OUT_OF_MEMORY)
        self.assertEqual(left, ["partial2", "worker.log"])
        self.assertEqual(log, "run 2")
        stopped[0].measured.wait.assert_called_once()
        stopped[1].measured.wait.assert_not_called()

    def _watchUntilMeasured(self, guard, watched, memory, kill):
        """Run the guard's loop over ``watched`` until it has dealt with the first of them."""
        guard._watched.extend(watched)
        thread = threading.Thread(target=guard._watch, daemon=True)
        with (
            mock.patch.object(runners, "availableMemoryGB", side_effect=memory),
            mock.patch.object(launcher, "killGroup", side_effect=kill),
        ):
            thread.start()
            measured = watched[0].measured.wait(2)
            stillWatching = thread.is_alive()
            with guard._lock:
                guard._watched.clear()
            thread.join(2)
        self.assertTrue(measured)
        self.assertTrue(stillWatching)

    def test_aCommandThatCannotBeStoppedEndsAsItself(self):
        """It is not called stopped, so its own exit code is its result, and the next youngest is stopped instead."""
        guard = runners.MemoryGuard(floorGB=10.0, pollSeconds=0.01)
        old, young = (runners._Watched(mock.Mock(pid=pid), started) for pid, started in ((1, 0.0), (2, 1.0)))
        old.process.poll.return_value = young.process.poll.return_value = None

        def kill(process):
            if process is young.process:
                raise PermissionError("not permitted")
            process.poll.return_value = -15

        self._watchUntilMeasured(guard, [old, young], lambda: 5.0, kill)
        self.assertTrue(young.measured.is_set())
        self.assertEqual((young.evicted, young.unstoppable), (False, True))
        self.assertEqual((old.evicted, old.unstoppable), (True, False))

    def test_aStoppedCommandRerunsThoughTheMeasurementFailed(self):
        """The guard keeps watching, and the rerun waits for the least headroom rather than for nothing."""
        guard = runners.MemoryGuard(floorGB=10.0, pollSeconds=0.01)
        watched = runners._Watched(mock.Mock(pid=1), 0.0)
        watched.process.poll.return_value = None
        readings = iter([5.0])

        def memory():
            try:
                return next(readings)
            except StopIteration:
                raise OSError("no reading") from None

        def kill(process):
            process.poll.return_value = -15

        self._watchUntilMeasured(guard, [watched], memory, kill)
        self.assertTrue(watched.evicted)
        self.assertEqual(watched.freedGB, runners.LEAST_HEADROOM_GB)

    def test_withoutAFloorNothingIsWatched(self):
        guard = runners.MemoryGuard(floorGB=0.0)
        self.assertFalse(guard.active)
        guard.admit(1e9)


@unittest.skipIf(runners.sharedRegister() is None, "needs file locks")
class TestSharedRegister(unittest.TestCase):
    """Guards in different processes stop one command at a time, the machine's youngest, and a case worker last."""

    def setUp(self):
        self.tmp = TemporaryDirectoryChanger()
        self.tmp.__enter__()
        directory = os.path.join(self.tmp.destination, "register")
        # two live processes that are not this one stand in for the guards of two suites
        self.ours = runners._Register(directory, owner=os.getpid())
        self.theirs = runners._Register(directory, owner=os.getppid())
        self.guard = runners.MemoryGuard(floorGB=10.0, register=self.ours)

    def tearDown(self):
        self.tmp.__exit__(None, None, None)

    def _theirs(self, started, nested=False, floorGB=10.0):
        """A command the other guard watches; a live process stands in for it."""
        watched = runners._Watched(mock.Mock(pid=os.getppid()), started, nested)
        self.theirs.add(watched, floorGB)
        return watched

    def _choice(self, mine, patient=False, available=5.0):
        with self.ours.turn(1.0) as turn:
            return self.guard._choose(mine, turn.theirs, available, patient)

    def test_theYoungestOnTheMachineIsStopped(self):
        """An older command of ours is left alone for another guard's younger one, which that guard stops."""
        old = runners._Watched(mock.Mock(pid=1), 1.0)
        self._theirs(2.0)
        self.assertIsNone(self._choice([old]))
        young = runners._Watched(mock.Mock(pid=2), 3.0)
        self.assertIs(self._choice([old, young]), young)

    def test_aCaseWorkerIsStoppedLast(self):
        """A nested command is passed over for any other, and stopped only once memory has stayed short a while."""
        case = runners._Watched(mock.Mock(pid=1), 3.0, nested=True)
        deck = self._theirs(1.0)
        self.assertIsNone(self._choice([case]))
        self.assertIsNone(self._choice([case], patient=True))
        self.theirs.remove(deck)
        self.assertIsNone(self._choice([case]))
        self.assertIs(self._choice([case], patient=True), case)

    def test_aGuardThatSeesNoShortageIsNotWaitedFor(self):
        """Another guard's command counts only when memory is under that guard's own floor."""
        mine = runners._Watched(mock.Mock(pid=1), 1.0)
        self._theirs(2.0, floorGB=3.0)
        self.assertIs(self._choice([mine], available=5.0), mine)

    def test_oneStopAtATime(self):
        """After a stop, no guard stops another until what it freed has been seen."""
        with self.ours.turn(60.0) as turn:
            self.assertEqual(turn.theirs, [])
            turn.stopped = True
        with self.theirs.turn(60.0) as turn:
            self.assertIsNone(turn.theirs)

    def test_deadProcessesLeaveTheRegister(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.theirs.add(runners._Watched(dead, 1.0), 10.0)
        self.assertEqual(self.ours.others(), [])
        self.assertEqual([n for n in os.listdir(self.ours.directory) if n.endswith(".json")], [])

    def test_caseWorkersRunNested(self):
        runner = LocalRunner()
        with mock.patch.object(runner, "runCommand") as run:
            runner.execute(mock.Mock(directory="case"))
        self.assertTrue(run.call_args.kwargs["nested"])


class TestRunCommands(unittest.TestCase):
    def test_runCommandsLocally(self):
        with TemporaryDirectoryChanger():
            for name in ("a", "b"):
                os.makedirs(name)
                with open(os.path.join(name, "deck.in"), "w") as f:
                    f.write(f"deck {name}\n")
            os.makedirs("slow")
            runner = LocalRunner(maxWorkers=3)
            codes = runner.runCommands(
                [
                    {"directory": "a", "argv": ["cat"], "stdin": "deck.in", "stdout": "deck.out"},
                    {"directory": "b", "argv": ["cat"], "stdin": "deck.in", "stdout": "deck.out"},
                    {"directory": "slow", "argv": ["sleep", "30"], "timeout": 1},
                ]
            )
            self.assertEqual(codes, [0, 0, TIMED_OUT])
            with open(os.path.join("b", "deck.out")) as f:
                self.assertEqual(f.read(), "deck b\n")

    def test_aCommandKilledFromOutsideIsNotATimeout(self):
        """SIGKILL from outside (an out-of-memory kill, say) gives -9, which must not read as a timeout."""
        with TemporaryDirectoryChanger():
            os.makedirs("killed")
            code = LocalRunner(maxWorkers=1).runCommand("killed", ["sh", "-c", "kill -9 $$"])
            self.assertEqual(code, -9)
            self.assertNotIn(code, (TIMED_OUT, SKIPPED, LOST))

    def test_orderedCommands(self):
        with TemporaryDirectoryChanger():
            for name in "abcd":
                os.makedirs(name)
            runner = LocalRunner(maxWorkers=4)
            codes = runner.runCommands(
                [
                    {"directory": "a", "argv": ["sh", "-c", "sleep 0.5; echo ref > ref.out"]},
                    {"directory": "b", "argv": ["false"]},
                    {"directory": "c", "argv": ["true"], "after": [1]},
                    {"directory": "d", "argv": ["cp", "../a/ref.out", "."], "after": [0]},
                ]
            )
            self.assertEqual(codes, [0, 1, SKIPPED, 0])
            self.assertTrue(os.path.exists(os.path.join("d", "ref.out")))
            with self.assertRaises(RuntimeError):
                runner.runCommands([{"directory": "a", "argv": ["true"], "after": [0]}])

    def test_threadsPerJob(self):
        """Each command takes its threads from the machine's budget; no count of commands caps them."""
        runner = LocalRunner(threadsPerJob=4)
        self.assertEqual(runner.env["OMP_NUM_THREADS"], "4")
        self.assertIsNone(runner.maxWorkers)
        self.assertIs(runner.budget, threadBudget.hostBudget())
        self.assertEqual(runner.claims([4, 1]), [(runner.budget, 4), (runner.budget, 1)])


def fakeSbatch(submitted):
    """Stand in for ``sbatch --wait``: run the script (each array element in turn) with bash."""

    def sbatch(self, script, extra, timeout):
        submitted.append((script, extra, timeout))
        array = [e for e in extra if e.startswith("--array=")]
        indices = range(int(array[0].split("=")[1].split("-")[1].split("%")[0]) + 1) if array else [None]
        for index in indices:
            env = {**os.environ, **({"SLURM_ARRAY_TASK_ID": str(index)} if index is not None else {})}
            subprocess.run(["bash", script], env=env)
        return 0

    return sbatch


class TestSlurmRunner(unittest.TestCase):
    def test_singleJobsAndArrays(self):
        with TemporaryDirectoryChanger():
            for name in "abc":
                os.makedirs(os.path.join("run", name))
                with open(os.path.join("run", name, "deck.in"), "w") as f:
                    f.write(f"deck {name}\n")
            runner = SlurmRunner(maxWorkers=2, setup="export GREETING=hi", cpusPerJob=3)
            submitted = []
            with mock.patch.object(SlurmRunner, "_sbatch", fakeSbatch(submitted)):
                code = runner.runCommand(
                    "run/a", ["sh", "-c", "cat; echo $GREETING $OMP_NUM_THREADS"], 60, "deck.in", "o"
                )
                self.assertEqual(code, 0)
                with open(os.path.join("run", "a", "o")) as f:
                    self.assertEqual(f.read(), "deck a\nhi 3\n")
                with open(os.path.join("run", "a", SlurmRunner.SCRIPT_FILE)) as f:
                    script = f.read()
                self.assertIn("timeout -k 10 60 sh -c", script)
                self.assertNotIn("PYTHONPATH", script)

                codes = runner.runCommands(
                    [
                        {"directory": "run/a", "argv": ["cat"], "stdin": "deck.in", "stdout": "deck.out"},
                        {"directory": "run/b", "argv": ["sh", "-c", "exit 4"]},
                        {"directory": "run/c", "argv": ["sleep", "5"], "timeout": 0.2},
                    ]
                )
            self.assertEqual(codes, [0, 4, TIMED_OUT])
            arrayScript, extra, _timeout = submitted[-1]
            self.assertEqual(os.path.dirname(arrayScript), os.path.abspath("run"))
            self.assertIn("--array=0-2%2", extra)
            with open(os.path.join("run", "a", "deck.out")) as f:
                self.assertEqual(f.read(), "deck a\n")

            # a job that never recorded an exit code (cancelled, say) is lost
            with mock.patch.object(SlurmRunner, "_sbatch", lambda self, script, extra, timeout: 0):
                self.assertEqual(runner.runCommand("run/b", ["true"]), LOST)

    def test_sbatchArguments(self):
        runner = SlurmRunner(cpusPerJob=2, sbatchArgs=["--partition=short"])
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
            runner._sbatch("/x/job.sh", ["--job-name=x"], timeout=600)
        args = run.call_args.args[0]
        self.assertEqual(args[:4], ["sbatch", "--wait", "--parsable", "--cpus-per-task=2"])
        self.assertEqual(args[4], "--time=12")  # 600 s plus grace, in minutes
        self.assertEqual(args[-3:], ["--partition=short", "--job-name=x", "/x/job.sh"])

    def test_exitCodeTellsTimeoutFromOomKill(self):
        # the script records "<code> <elapsed seconds>", so a 137 (SIGKILL) is only a timeout once
        # the run actually reached the limit; an OOM kill well before it reports the real code
        with TemporaryDirectoryChanger():
            os.makedirs("run")
            exitFile = os.path.join("run", SlurmRunner.EXIT_FILE)
            runner = SlurmRunner()
            cases = [
                ("137 300\n", 7200, 137),  # SIGKILLed at 5 min of a 2 h limit: OOM, not a timeout
                ("137 7300\n", 7200, TIMED_OUT),  # the -k escalation ran past the limit
                ("124 7200\n", 7200, TIMED_OUT),  # timeout's own "command timed out" code
                ("137 5\n", None, 137),  # no limit was set, so nothing is ever a timeout
                ("0 1\n", None, 0),  # a clean run
            ]
            for content, timeout, expected in cases:
                with open(exitFile, "w") as f:
                    f.write(content)
                self.assertEqual(runner._exitCode("run", timeout=timeout), expected, msg=content.strip())


class TestSshRunner(unittest.TestCase):
    def test_commandsItSends(self):
        runner = SshRunner("me@host", "/remote/root", python="/venv/bin/python", setup="source env.sh")
        runner.localRoot = "/local/root"
        sent = []
        finished = mock.Mock(wait=mock.Mock(return_value=0))
        with (
            mock.patch.object(SshRunner, "_ssh", side_effect=lambda cmd, check=True: sent.append(cmd) or 0),
            mock.patch.object(SshRunner, "_sshStart", side_effect=lambda cmd: sent.append(cmd) or finished),
            mock.patch.object(SshRunner, "_rsync", side_effect=lambda a, b, **kw: sent.append(("rsync", a, b))),
        ):
            code = runner.runCommand("/local/root/run/c1", ["solver"], timeout=60, stdin="case.inp", stdout="case.out")
        self.assertEqual(code, 0)
        self.assertEqual(sent[0], "mkdir -p /remote/root/run/c1")
        self.assertEqual(sent[1], ("rsync", "/local/root/run/c1/", "me@host:/remote/root/run/c1/"))
        self.assertEqual(
            sent[2],
            "bash -c 'rm -f /remote/root/run/c1/.armi-exit; cd /remote/root/run/c1 && source env.sh && "
            "timeout -k 10 60 solver < case.inp > case.out 2>&1; code=$?; "
            "echo $code > /remote/root/run/c1/.armi-exit; exit $code'",
        )
        self.assertEqual(sent[3], ("rsync", "me@host:/remote/root/run/c1/", "/local/root/run/c1/"))


class TestSshRunnerLostConnection(unittest.TestCase):
    def _run(self, sshCode, recorded):
        with TemporaryDirectoryChanger() as here:
            directory = os.path.join(here.destination, "c1")
            os.makedirs(directory)
            runner = SshRunner("me@host", "/remote/root")
            runner.localRoot = here.destination

            def copyBack(source, destination, **kw):
                if source.startswith("me@host:") and recorded is not None and not kw.get("quiet"):
                    pathlib.Path(directory, runners.EXIT_FILE).write_text(f"{recorded}\n")

            process = mock.Mock(wait=mock.Mock(return_value=sshCode))
            with (
                mock.patch.object(SshRunner, "_ssh", return_value=0),
                mock.patch.object(SshRunner, "_sshStart", return_value=process),
                mock.patch.object(SshRunner, "_rsync", side_effect=copyBack),
            ):
                code = runner.runCommand(directory, ["solver"])
            self.assertFalse(os.path.exists(os.path.join(directory, runners.EXIT_FILE)), "the record does not stay")
            return code

    def test_aRunThatFinishedThroughALostConnectionKeepsItsExitCode(self):
        self.assertEqual(self._run(255, 0), 0)
        self.assertEqual(self._run(255, 3), 3)

    def test_aLostConnectionWithNoRecordIsSshsFailure(self):
        self.assertEqual(self._run(255, None), 255)

    def test_sshsOwnCodeStandsOtherwise(self):
        self.assertEqual(self._run(0, 0), 0)
        self.assertEqual(self._run(2, 2), 2)


class TestSshRunnerStaging(unittest.TestCase):
    """Links to what the host does not share go there as copies, and do not come back."""

    def test_linksOutsideTheSharedPathsAreCopied(self):
        with TemporaryDirectoryChanger() as here:
            for name in ("shared", "local", "run"):
                os.makedirs(name)
            for name in ("shared/library", "local/restart"):
                pathlib.Path(name).write_text(name)
            os.symlink(os.path.abspath("shared/library"), "run/library")
            os.symlink(os.path.abspath("local/restart"), "run/restart")
            pathlib.Path("run/deck").write_text("deck")
            runner = SshRunner("me@host", "/remote/root", sharedPaths=[os.path.join(here.destination, "shared")])
            self.assertEqual(runner.linksToCopy("run"), ["restart"])
            self.assertEqual(SshRunner("me@host", "/remote/root").linksToCopy("run"), [], "all shared by default")

            calls = []
            finished = mock.Mock(wait=mock.Mock(return_value=0))
            with (
                mock.patch.object(SshRunner, "_ssh", side_effect=lambda cmd, check=True: calls.append(cmd)),
                mock.patch.object(SshRunner, "_sshStart", return_value=finished),
                mock.patch.object(SshRunner, "_rsync", side_effect=lambda a, b, **kw: calls.append((a, b, kw))),
            ):
                runner.keepRemote = False
                self.assertEqual(runner.runCommand(os.path.abspath("run"), ["solver"]), 0)
            there, copy, back, remove = calls[1:]
            self.assertEqual(there[2], {"options": ["--exclude=/restart"]})
            self.assertEqual(copy[2], {"options": ["--copy-links", "--files-from=-"], "files": ["restart"]})
            self.assertTrue(back[0].startswith("me@host:"))
            self.assertEqual(back[2], {"options": ["--exclude=/restart"]})
            self.assertTrue(remove.startswith("rm -rf /remote/root/"))


class TestSshRunnerUnreachable(unittest.TestCase):
    def test_aHostThatRefusesIsAFailedRunNotAnError(self):
        runner = SshRunner("me@host", "/remote/root", keepRemote=False)
        runner.localRoot = "/local/root"
        calls = []

        def ssh(command, check=True):
            calls.append(command)
            if command.startswith("mkdir") and len(calls) == 1:
                raise subprocess.CalledProcessError(255, ["ssh"])

        with mock.patch.object(SshRunner, "_ssh", side_effect=ssh), mock.patch.object(SshRunner, "_rsync"):
            self.assertEqual(runner.runCommand("/local/root/c1", ["solver"]), runners.UNREACHABLE)
        self.assertEqual(calls[-1], "rm -rf /remote/root/c1", "the remote copy goes either way")


class TestHostPool(unittest.TestCase):
    def test_commandsFillTheFirstRunnerFirstAndNeverOverfillOne(self):
        with TemporaryDirectoryChanger():
            first, second = LocalRunner(env={"WHO": "first"}), LocalRunner(env={"WHO": "second"})
            pool = HostPool([(first, 1), (second, 2)])
            self.assertEqual(pool.maxWorkers, 3)
            busiest = {}
            lock = threading.Lock()
            original = LocalRunner.runCommand

            def counted(runner, *args, **kwargs):
                with lock:
                    runner.running = getattr(runner, "running", 0) + 1
                    busiest[id(runner)] = max(busiest.get(id(runner), 0), runner.running)
                try:
                    return original(runner, *args, **kwargs)
                finally:
                    with lock:
                        runner.running -= 1

            for k in range(6):
                os.makedirs(f"c{k}")
            with mock.patch.object(LocalRunner, "runCommand", counted):
                codes = pool.runCommands(
                    [{"directory": f"c{k}", "argv": ["sh", "-c", "echo $WHO > who; sleep 0.3"]} for k in range(6)]
                )
            self.assertEqual(codes, [0] * 6)
            self.assertEqual(busiest, {id(first): 1, id(second): 2})
            who = [pathlib.Path(f"c{k}/who").read_text().strip() for k in range(6)]
            self.assertEqual(who[0], "first")
            self.assertEqual(sorted(set(who)), ["first", "second"])

    def test_aPoolNeedsRoom(self):
        with self.assertRaises(ValueError):
            HostPool([(LocalRunner(), 0)])

    def test_poolsFromTheHostsFile(self):
        from armi.cases import hosts

        with TemporaryDirectoryChanger():
            pathlib.Path("hosts.yaml").write_text(
                "far:\n  address: me@far\n  cores: 16\n  sharedPaths: [/data]\nnear: {cores: 4}\n"
            )
            pool = hosts.pool(["local:3", "far", "near"], path="hosts.yaml")
            self.assertEqual(pool.places, [3, 16, 4])
            local, far, near = pool.runners
            self.assertIsInstance(local, LocalRunner)
            self.assertIsInstance(far, SshRunner)
            self.assertEqual((far.host, far.sharedPaths, far.keepRemote), ("me@far", ["/data"], False))
            self.assertIsInstance(near, LocalRunner)
            with self.assertRaises(KeyError):
                hosts.pool(["nowhere"], path="hosts.yaml")


class TestSshRunnerFollowing(unittest.TestCase):
    def test_copiesBackWhileItRuns(self):
        runner = SshRunner("me@host", "/remote/root", syncEvery=5)
        runner.localRoot = "/local/root"
        process = mock.Mock(wait=mock.Mock(side_effect=[subprocess.TimeoutExpired("ssh", 5)] * 2 + [0]))
        with (
            mock.patch.object(SshRunner, "_ssh", return_value=0),
            mock.patch.object(SshRunner, "_sshStart", return_value=process),
            mock.patch.object(SshRunner, "_rsync") as rsync,
        ):
            self.assertEqual(runner.runCommand("/local/root/c1", ["solver"]), 0)
        following = [c for c in rsync.call_args_list if c.kwargs.get("quiet")]
        self.assertEqual(len(following), 2)
        self.assertEqual(following[0].args, ("me@host:/remote/root/c1/", "/local/root/c1/"))

    def test_rsyncConnectsWithTheRunnersSshOptions(self):
        runner = SshRunner("me@host", "/remote/root", sshOptions=["-F", "/cfg"])
        with mock.patch("subprocess.run") as run:
            runner._rsync("a/", "me@host:b/")
        self.assertEqual(
            run.call_args.args[0], ["rsync", "-a", "-e", "ssh -o BatchMode=yes -F /cfg", "a/", "me@host:b/"]
        )

    def test_connectRunsOnlyWhenSshFails(self):
        def connects(probeCode):
            runner = SshRunner("me@host", "/remote/root", connect="refresh-cert", connectEvery=3600)
            with mock.patch("subprocess.run", return_value=mock.Mock(returncode=probeCode)) as run:
                runner._ssh("true")
                runner._ssh("true")
            calls = [c.args[0] for c in run.call_args_list]
            probes = [c for c in calls if c[-1] == "true" and "ConnectTimeout=15" in c]
            self.assertEqual(len(probes), 1)  # a working connection is trusted for connectEvery
            return calls.count(["bash", "-c", "refresh-cert"])

        self.assertEqual(connects(0), 0)
        self.assertEqual(connects(255), 1)

    def test_connectAfterAProbeTimesOut(self):
        runner = SshRunner("me@host", "/remote/root", connect="refresh-cert")

        def run(args, **kwargs):
            if "ConnectTimeout=15" in args:
                raise subprocess.TimeoutExpired(args, 30)
            return mock.Mock(returncode=0)

        with mock.patch("subprocess.run", side_effect=run) as patched:
            runner.ensureConnected()
        self.assertIn(
            mock.call(["bash", "-c", "refresh-cert"], check=True, stdin=mock.ANY, stdout=mock.ANY),
            patched.call_args_list,
        )

    def test_stopIsAFileOnTheHost(self):
        runner = SshRunner("me@host", "/remote/root")
        runner.localRoot = "/local/root"
        with mock.patch.object(SshRunner, "_ssh", return_value=0) as ssh:
            runner.requestStop("/local/root/c1")
        ssh.assert_called_once_with(f"touch /remote/root/c1/{worker.STOP_FILE}")
