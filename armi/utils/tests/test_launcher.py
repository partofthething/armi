"""The launcher's portable process helpers: stopping a process tree, and the memory left."""

import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from armi.utils import launcher

#: A process that starts another and both sleep.
PARENT = (
    "import subprocess, sys, time; "
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
)


def _psutil():
    try:
        import psutil
    except ImportError:
        raise unittest.SkipTest("psutil is not installed") from None
    return psutil


class TestKillTree(unittest.TestCase):
    """Where there are no process groups (Windows), the process and what it started are stopped as a tree."""

    def test_theChildAndItsGrandchildStop(self):
        psutil = _psutil()
        child = subprocess.Popen([sys.executable, "-c", PARENT])
        deadline = time.time() + 20
        while not psutil.Process(child.pid).children() and time.time() < deadline:
            time.sleep(0.1)
        grandchildren = psutil.Process(child.pid).children(recursive=True)
        self.assertTrue(grandchildren)
        launcher._killTree(child)
        self.assertIsNotNone(child.poll())
        for process in grandchildren:
            with self.assertRaises(psutil.NoSuchProcess):
                process.wait(timeout=10)
                process.status()


#: A process that starts another in a process group of its own, as ``timeout`` does, says its pid and sleeps.
REGROUPS = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], process_group=0); "
    "print(p.pid, flush=True); time.sleep(60)"
)


#: A process that starts one in a session of its own, as a case worker starts its task, which starts another in a
#: session of its own, as the task starts a code; it says the pids of both and sleeps.
NESTS = (
    "import subprocess, sys, time; "
    "inner = 'import subprocess, sys, time; "
    'p = subprocess.Popen([sys.executable, \\"-c\\", \\"import time; time.sleep(60)\\"], start_new_session=True); '
    "print(p.pid, flush=True); time.sleep(60)'; "
    "p = subprocess.Popen([sys.executable, '-c', inner], stdout=subprocess.PIPE, text=True, start_new_session=True); "
    "print(p.pid, p.stdout.readline().strip(), flush=True); time.sleep(60)"
)


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc to see a session")
class TestKillNestedSessions(unittest.TestCase):
    """Stopping a launch stops what its command started in sessions of their own, and nothing outside it."""

    def setUp(self):
        self.outsider = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        self.child = subprocess.Popen(
            [sys.executable, "-c", NESTS], stdout=subprocess.PIPE, text=True, start_new_session=True
        )
        self.nested = [int(p) for p in self.child.stdout.readline().split()]
        self.addCleanup(self.child.stdout.close)

    def tearDown(self):
        for pid in (*self.nested, self.child.pid, self.outsider.pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.child.wait()
        self.outsider.wait()

    def test_theTreeHoldsTheNestedSessions(self):
        self.assertEqual(len(self.nested), 2)
        for pid in self.nested:
            self.assertEqual(os.getsid(pid), pid)  # each leads a session of its own
        members = set(launcher.treeMembers(self.child.pid))
        self.assertEqual(members, {self.child.pid, *self.nested})
        self.assertNotIn(self.outsider.pid, members)

    def test_aStopEndsTheNestedSessionsAndNothingElse(self):
        self.assertEqual(launcher.killGroup(self.child), [])
        for pid in self.nested:
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)  # reaped by init once its parent went
        self.assertIsNone(self.outsider.poll())

    def test_aSessionWhoseLeaderEndedIsStillFollowed(self):
        sessions = {self.child.pid}
        launcher.treeMembers(self.child.pid, sessions)
        self.assertEqual(sessions, {self.child.pid, *self.nested})
        os.kill(self.nested[0], signal.SIGKILL)  # the worker goes first; its task's code is handed to init
        time.sleep(0.5)
        self.assertIn(self.nested[1], launcher.treeMembers(self.child.pid, sessions))


@unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc to see a session")
class TestKillGroup(unittest.TestCase):
    """Stopping a session stops what moved to a process group of its own, and says what is left."""

    def setUp(self):
        self.child = subprocess.Popen(
            [sys.executable, "-c", REGROUPS], stdout=subprocess.PIPE, text=True, start_new_session=True
        )
        self.grandchild = int(self.child.stdout.readline())
        self.addCleanup(self.child.stdout.close)

    def tearDown(self):
        for pid in (self.grandchild, self.child.pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.child.wait()

    def test_survivorsListsTheSession(self):
        pids = {p["pid"] for p in launcher.survivors(self.child.pid)}
        self.assertEqual(pids, {self.child.pid, self.grandchild})
        self.assertNotEqual(os.getpgid(self.grandchild), self.child.pid)

    def test_aProcessInItsOwnGroupStopsToo(self):
        self.assertEqual(launcher.killGroup(self.child), [])
        self.assertIsNotNone(self.child.poll())
        self.assertFalse(_alive(self.grandchild))


def _alive(pid):
    """Whether pid runs (a zombie waiting for its parent does not)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            stat = f.read()
    except OSError:
        return False
    return stat[stat.rfind(")") + 2] not in "ZX"


class TestAvailableMemory(unittest.TestCase):
    def test_withoutProcMeminfoPsutilSaysHowMuchIsLeft(self):
        psutil = _psutil()
        with mock.patch.object(launcher, "MEMINFO", "/nonexistent/meminfo"):
            available = launcher.availableMemoryGB()
        self.assertAlmostEqual(available, psutil.virtual_memory().available / 1024**3, delta=1.0)

    def test_withNeitherNothingIsKnown(self):
        with (
            mock.patch.object(launcher, "MEMINFO", "/nonexistent/meminfo"),
            mock.patch.dict(sys.modules, {"psutil": None}),
        ):
            self.assertIsNone(launcher.availableMemoryGB())


class TestDiskCheck(unittest.TestCase):
    """A launch that says how much it will write is refused if that would leave too little disk."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.td.name, "launches")
        os.makedirs(self.root)

    def tearDown(self):
        self.td.cleanup()

    def launchDir(self, name, state, estimateGB, writtenGB=None, path=None):
        d = os.path.join(self.root, name)
        os.makedirs(d)
        with open(os.path.join(d, launcher.JOB_FILE), "w") as f:
            json.dump({"name": name, "disk": {"estimateGB": estimateGB, "path": path or self.td.name}}, f)
        launcher.writeStatus(d, state=state, diskWrittenGB=writtenGB)
        return d

    def free(self, gb):
        return mock.patch.object(launcher.shutil, "disk_usage", return_value=mock.Mock(free=gb * 1e9))

    def test_roomLeftAboveTheFloorPasses(self):
        with self.free(300):
            self.assertIsNone(launcher.diskCheck(self.td.name, 150, 100))

    def test_tooLittleLeftIsRefused(self):
        with self.free(200):
            self.assertIn("below the 100 GB floor", launcher.diskCheck(self.td.name, 150, 100))
        if not os.environ.get("ARMI_MIN_FREE_GB"):
            self.assertEqual(launcher.MIN_FREE_GB, 50.0, "the default floor")

    def test_aZeroEstimateIsRefusedBelowTheFloor(self):
        with self.free(80):
            self.assertIsNotNone(launcher.diskCheck(self.td.name, 0, 100))

    def test_runningLaunchesCountWhatTheyStillExpectToWrite(self):
        self.launchDir("a", "running", 70, writtenGB=20)  # 50 more
        self.launchDir("b", "running", 30, writtenGB=40)  # past its estimate: none
        self.launchDir("c", "done", 500)
        self.launchDir("d", "running", 500, path="/nonexistent-elsewhere")  # another filesystem (/)
        unset = self.launchDir("e", "running", 5)  # no disk path: it writes in its own directory
        with open(os.path.join(unset, launcher.JOB_FILE), "w") as f:
            json.dump({"name": "e", "disk": {"estimateGB": 5, "path": None}}, f)
        device = os.stat(self.td.name).st_dev
        expected = 50 + 5 + (500 if os.stat("/").st_dev == device else 0)
        self.assertEqual(launcher.stillToWrite(self.root, device), expected)
        with self.free(250 + expected - 50):
            self.assertIsNone(launcher.diskCheck(self.td.name, 100, 100, launchesRoot=self.root))
            self.assertIsNotNone(launcher.diskCheck(self.td.name, 101, 100, launchesRoot=self.root))

    def test_aRefusedLaunchDoesNotRun(self):
        d = os.path.join(self.root, "big")
        os.makedirs(d)
        marker = os.path.join(self.td.name, "ran")
        job = {
            "name": "big",
            "argv": [sys.executable, "-c", f"open({marker!r}, 'w').close()"],
            "submitted": launcher.now(),
            "disk": {"estimateGB": 1000, "path": self.td.name, "minFreeGB": 100},
        }
        with open(os.path.join(d, launcher.JOB_FILE), "w") as f:
            json.dump(job, f)
        with self.free(500):
            self.assertEqual(launcher.run(d), 1)
        status = launcher.readJson(os.path.join(d, launcher.STATUS_FILE))
        self.assertEqual(status["state"], "refused")
        self.assertIn("floor", status["reason"])
        self.assertFalse(os.path.exists(marker))

    def test_treeBytesCountsAHardLinkOnce(self):
        path = os.path.join(self.td.name, "files")
        os.makedirs(path)
        with open(os.path.join(path, "a"), "wb") as f:
            f.write(b"x" * 100_000)
        os.link(os.path.join(path, "a"), os.path.join(path, "b"))
        self.assertLess(launcher.treeBytes(path), 2 * 100_000)
