"""The launcher's portable process helpers: stopping a process tree, and the memory left."""

import json
import os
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
        device = os.stat(self.td.name).st_dev
        expected = 50 + (500 if os.stat("/").st_dev == device else 0)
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
