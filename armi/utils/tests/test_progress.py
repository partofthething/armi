"""Tests for progress records and the scan that gathers them (armi.utils.progress)."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from armi.utils import progress


def _launch(root, name, state, cwd=None, description=None, **status):
    directory = os.path.join(root, "launches", name)
    os.makedirs(directory)
    with open(os.path.join(directory, progress.LAUNCH_JOB), "w") as f:
        json.dump({"name": name, "cwd": cwd, "description": description, "argv": ["true"], "after": []}, f)
    with open(os.path.join(directory, progress.LAUNCH_STATUS), "w") as f:
        json.dump({"state": state, "host": socket.gethostname(), "launcherPid": os.getpid(), **status}, f)
    return directory


class TestRecords(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.dir = self.scratch.name

    def tearDown(self):
        self.scratch.cleanup()

    def test_writeMerges(self):
        progress.write(self.dir, "deck", kind="code", state="waiting")
        record = progress.write(self.dir, "deck", state="running", done=3, total=10)
        self.assertEqual(record["kind"], "code")
        self.assertEqual(record["state"], "running")
        self.assertEqual(record["host"], socket.gethostname())
        with open(progress.recordPath(self.dir, "deck")) as f:
            self.assertEqual(json.load(f)["done"], 3)

    def test_writeNeverRaises(self):
        blocked = os.path.join(self.dir, "file")
        with open(blocked, "w") as f:
            f.write("not a directory")
        record = progress.write(blocked, "deck", state="running")
        self.assertEqual(record["state"], "running")

    def test_deadProcessIsLost(self):
        done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
        progress.write(self.dir, "gone", kind="code", state="running", pid=int(done.stdout))
        progress.write(self.dir, "alive", kind="code", state="running", pid=os.getpid())
        progress.write(self.dir, "finished", kind="code", state="done", pid=int(done.stdout))
        states = {r["name"]: r["state"] for r in progress._records(self.dir)}
        self.assertEqual(states, {"gone": "lost", "alive": "running", "finished": "done"})


class TestScan(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.root = self.scratch.name

    def tearDown(self):
        self.scratch.cleanup()

    def _study(self, base):
        case = os.path.join(base, "suite", "case-a")
        lattice = os.path.join(case, "lattice")
        os.makedirs(os.path.join(lattice, "deck-1.run"))
        with open(os.path.join(case, "suite-job.json"), "w") as f:
            json.dump({"title": "case-a", "task": "lattice", "settings": "case-a.yaml"}, f)
        with open(os.path.join(case, "case-a.yaml"), "w") as f:
            f.write("settings:\n  comment: The reference case\n  nCycles: 1\n")
        progress.write(case, "case", kind="case", state="running", pid=os.getpid())
        progress.write(lattice, "deck-1", kind="code", state="running", pid=os.getpid(), done=1, total=4)
        progress.write(lattice, "deck-2", kind="code", state="done", listing="deck-2.out")
        progress.write(lattice, "deck-3", kind="code", state="waiting", pid=os.getpid())
        # a code run's scratch is never looked into
        progress.write(os.path.join(lattice, "deck-1.run"), "inner", kind="code", state="running", pid=os.getpid())
        return case

    def test_treeAndRollup(self):
        self._study(self.root)
        tree = progress.scan([{"path": self.root}])["entries"][0]["tree"]
        suite = tree["children"][0]
        case = suite["children"][0]
        self.assertEqual(case["case"]["title"], "case-a")
        self.assertEqual(case["case"]["description"], "The reference case")
        lattice = case["children"][0]
        self.assertEqual(sorted(r["name"] for r in lattice["runs"]), ["deck-1", "deck-2", "deck-3"])
        self.assertEqual(tree["rollup"]["runs"], 3)
        self.assertEqual(tree["rollup"]["states"], {"running": 1, "done": 1, "waiting": 1})
        self.assertAlmostEqual(tree["rollup"]["fraction"], (0.25 + 1 + 0) / 3)
        self.assertEqual(tree["rollup"]["caseStates"], {"running": 1})
        done = next(r for r in lattice["runs"] if r["name"] == "deck-2")
        self.assertEqual(done["log"], os.path.join(lattice["path"], "deck-2.out"))

    def test_resultSaysHowACaseEnded(self):
        case = self._study(self.root)
        progress.write(case, "case", state="done")
        with open(os.path.join(case, "suite-result.json"), "w") as f:
            json.dump({"status": "failed", "wallSeconds": 12.0}, f)
        tree = progress.scan([{"path": self.root}])["entries"][0]["tree"]
        self.assertEqual(tree["children"][0]["children"][0]["case"]["state"], "failed")

    def test_emptyDirectoriesAreLeftOut(self):
        os.makedirs(os.path.join(self.root, "a", "b", "c"))
        self.assertIsNone(progress.scan([{"path": self.root}])["entries"][0]["tree"])

    def test_launchesGroupByWhereTheyWork(self):
        work = os.path.join(self.root, "launches", "pr1")
        _launch(self.root, "pr1", "done")
        _launch(self.root, "pr1-suite", "running", cwd=work, description="The suite", submitted="2026-01-02T00:00:00")
        _launch(self.root, "pr1-table", "waiting", cwd="../pr1", submitted="2026-01-03T00:00:00")
        _launch(self.root, "other", "done", submitted="2026-01-01T00:00:00")
        self._study(work)
        entry = progress.scan([{"path": self.root}])["entries"][0]
        self.assertEqual(entry["kind"], "root")
        groups = {g["name"]: g for g in entry["groups"]}
        self.assertEqual(set(groups), {"pr1", "other"})
        self.assertEqual([launch["name"] for launch in groups["pr1"]["launches"]], ["pr1", "pr1-suite", "pr1-table"])
        self.assertEqual(groups["pr1"]["launches"][1]["description"], "The suite")
        self.assertEqual(groups["pr1"]["tree"]["rollup"]["runs"], 3)
        self.assertEqual(entry["groups"][0]["name"], "pr1")  # the latest first

    def test_aLaunchFollowsWhereItsCommandWorks(self):
        """A command that works outside its launch directory still shows its code runs under the launch."""
        launch = _launch(self.root, "far", "running", submitted="2026-01-02T00:00:00")
        elsewhere = tempfile.TemporaryDirectory()
        self.addCleanup(elsewhere.cleanup)
        with (
            mock.patch.dict(os.environ, {progress.LAUNCH_ENV: launch}),
            mock.patch.object(progress, "_followed", set()),
        ):
            self._study(elsewhere.name)
        group = progress.scan([{"path": self.root}])["entries"][0]["groups"][0]
        self.assertEqual(group["launches"][0]["follows"][0], os.path.join(elsewhere.name, "suite", "case-a"))
        followed = group["tree"]["children"]
        self.assertEqual([child["name"] for child in followed], [os.path.join(elsewhere.name, "suite", "case-a")])
        self.assertEqual(group["tree"]["rollup"]["runs"], 3, "the case and its lattice runs, under one folder")

    def test_noLaunchNoFollowsOrSteps(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(progress.LAUNCH_ENV, None)
            self._study(self.root)
            self.assertIsNone(progress.step("lattice"))
        self.assertEqual(progress.scan([{"path": self.root}])["entries"][0]["tree"]["rollup"]["runs"], 3)

    def test_stepsKeepTheirHistory(self):
        launch = _launch(self.root, "steps", "running")
        with mock.patch.dict(os.environ, {progress.LAUNCH_ENV: launch}):
            progress.step("lattice", 2, 8)
            first = progress.step("lattice", 5, 8)
            progress.step("core states", 0, 40, "rods out")
        self.assertEqual(first["history"], [], "the same step moving on is not a new one")
        step = progress.scan([{"path": self.root}])["entries"][0]["groups"][0]["launches"][0]["step"]
        self.assertEqual(
            (step["title"], step["done"], step["total"], step["detail"]), ("core states", 0, 40, "rods out")
        )
        self.assertEqual([past["title"] for past in step["history"]], ["lattice"])

    def test_aShellScriptCanSayItsStep(self):
        launch = _launch(self.root, "shell", "running")
        env = {**os.environ, progress.LAUNCH_ENV: launch}
        subprocess.run([sys.executable, progress.__file__, "step", "enrichment", "3", "9"], env=env, check=True)
        with open(os.path.join(launch, progress.LAUNCH_STEP)) as f:
            self.assertEqual(json.load(f)["total"], 9)

    def test_runsStandaloneWithoutArmi(self):
        """A monitor sends the file to machines without ARMI, so it must run on its own."""
        self._study(self.root)
        with open(progress.__file__, "rb") as f:
            source = f.read()
        script = "import sys; exec(compile(sys.stdin.buffer.read(), 'progress', 'exec'))"
        args = ["scan", json.dumps([{"path": self.root}])]
        done = subprocess.run(
            [sys.executable, "-I", "-c", script, *args], input=source, capture_output=True, cwd=self.root, check=True
        )
        self.assertEqual(json.loads(done.stdout)["entries"][0]["tree"]["rollup"]["runs"], 3)

    def test_tail(self):
        path = os.path.join(self.root, "log")
        with open(path, "w") as f:
            f.write("\n".join(str(i) for i in range(100)))
        self.assertEqual(progress.tail(path, 3), "97\n98\n99")
        self.assertIn("cannot read", progress.tail(os.path.join(self.root, "missing")))
