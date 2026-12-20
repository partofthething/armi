"""The launcher's portable process helpers: stopping a process tree, and the memory left."""

import subprocess
import sys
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
