"""Tests for following runs everywhere (armi.cases.monitor), on this machine only."""

import json
import os
import socket
import tempfile
import unittest
from unittest import mock

from armi.cases import monitor
from armi.utils import caseWorker, launcher, progress


class TestMonitor(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.top = self.scratch.name
        self.root = os.path.join(self.top, "armi-runs")
        self.hosts = os.path.join(self.top, "hosts.yaml")
        with open(self.hosts, "w") as f:
            f.write(f"local:\n  root: {self.root}\n")
        self.runs = os.path.join(self.top, "runs.yaml")
        self.monitor = monitor.Monitor(self.runs, self.hosts, maxAge=0)

        self.launch = os.path.join(self.root, "launches", "study")
        os.makedirs(self.launch)
        with open(os.path.join(self.launch, launcher.JOB_FILE), "w") as f:
            json.dump({"name": "study", "argv": ["true"], "description": "A study"}, f)
        with open(os.path.join(self.launch, launcher.STATUS_FILE), "w") as f:
            json.dump({"state": "running", "host": socket.gethostname(), "launcherPid": os.getpid()}, f)
        self.case = os.path.join(self.launch, "suite", "case-a")
        progress.write(self.case, "case", kind="case", title="case-a", state="running", pid=os.getpid())
        progress.write(os.path.join(self.case, "lattice"), "deck", kind="code", state="running", pid=os.getpid())

        self.theirs = os.path.join(self.top, "theirs")
        progress.write(os.path.join(self.theirs, "case-b"), "case", kind="case", state="done")

    def tearDown(self):
        self.scratch.cleanup()

    def _entries(self, **kwargs):
        (machine,) = self.monitor.snapshot(**kwargs)["machines"]
        self.assertIsNone(machine["error"])
        return machine["entries"]

    def test_hostRootIsFollowedWithoutListing(self):
        (entry,) = self._entries()
        self.assertEqual(entry["kind"], "root")
        (group,) = entry["groups"]
        self.assertTrue(group["active"])
        self.assertEqual(group["launches"][0]["description"], "A study")
        self.assertEqual(group["tree"]["rollup"]["states"], {"running": 1})

    def test_watchListAndInclude(self):
        team = os.path.join(self.top, "team.yaml")
        with open(team, "w") as f:
            f.write(f"watch:\n  - host: local\n    path: {self.theirs}\n    owner: alex\n")
        monitor.addWatch("local", self.theirs, "Shared runs", listPath=self.runs)
        with open(self.runs, "a") as f:
            f.write("include: [team.yaml]\n")
        watches = monitor.loadWatches(self.runs, self.hosts)
        self.assertEqual(len(watches), 2)  # the included duplicate of a listed folder is dropped
        self.assertTrue(watches[1].writable)

        monitor.removeWatch("local", self.theirs, listPath=self.runs)
        watches = monitor.loadWatches(self.runs, self.hosts)
        self.assertEqual(watches[1].owner, "alex")
        self.assertTrue(watches[1].readOnly)  # from an included list
        self.assertFalse(watches[1].writable)

        entries = self._entries()
        tree = entries[1]["groups"][0]
        self.assertTrue(tree["followed"])
        self.assertEqual(tree["tree"]["rollup"]["caseStates"], {"done": 1})

    def test_finishedGroupsAreHiddenUntilAskedFor(self):
        with open(os.path.join(self.launch, launcher.STATUS_FILE), "w") as f:
            json.dump({"state": "done", "finished": "2020-01-01T00:00:00+00:00"}, f)
        with mock.patch.object(progress, "now", return_value="2020-01-01T00:00:00+00:00"):
            progress.write(os.path.join(self.case, "lattice"), "deck", state="done")
            progress.write(self.case, "case", state="done")
        (entry,) = self._entries()
        self.assertEqual((len(entry["groups"]), entry["hidden"]), (0, 1))
        (entry,) = self._entries(everything=True)
        self.assertEqual(len(entry["groups"]), 1)

    def test_stopOnlyWhatIsYoursAndWatched(self):
        self._entries()
        self.monitor.stop("local", self.launch, "launch")
        self.assertTrue(os.path.exists(os.path.join(self.launch, launcher.STOP_FILE)))
        self.monitor.stop("local", self.case, "case")
        self.assertTrue(os.path.exists(os.path.join(self.case, caseWorker.STOP_FILE)))
        with self.assertRaises(PermissionError):
            self.monitor.stop("local", self.top, "launch")
        with self.assertRaises(ValueError):
            self.monitor.stop("local", self.case, "code")

        with open(self.runs, "w") as f:
            f.write(f"watch:\n  - host: local\n    path: {self.theirs}\n    owner: someone-else\n")
        with self.assertRaises(PermissionError):
            self.monitor.stop("local", os.path.join(self.theirs, "case-b"), "case")

    def test_tailOnlyUnderWatches(self):
        log = os.path.join(self.launch, launcher.LOG_FILE)
        with open(log, "w") as f:
            f.write("one\ntwo\n")
        self.assertEqual(self.monitor.tail("local", log, 1), "two")
        with self.assertRaises(PermissionError):
            self.monitor.tail("local", os.path.join(self.top, "hosts.yaml"))

    def test_unreachableMachine(self):
        with open(self.runs, "w") as f:
            f.write("watch:\n  - host: nowhere.invalid\n    path: /tmp\n")
        with mock.patch.object(monitor.Monitor, "_call", side_effect=RuntimeError("ssh: no route")):
            machines = self.monitor.snapshot()["machines"]
        self.assertEqual({m["name"]: m["error"] for m in machines}["nowhere.invalid"], "ssh: no route")
