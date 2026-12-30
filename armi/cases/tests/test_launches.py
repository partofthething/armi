"""Launches on this machine: detached, chained, stopped, and on frozen code."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from unittest import mock

from armi.cases import codeSnapshots, hosts, launches
from armi.utils import launcher
from armi.utils.directoryChangers import TemporaryDirectoryChanger


def _until(launch, states, seconds=30):
    deadline = time.time() + seconds
    while (status := launch.status())["state"] not in states:
        if time.time() > deadline:
            raise AssertionError(f"{launch} is still {status}")
        time.sleep(0.2)
    return status


def _pidsRunning(command):
    """The live processes whose command line is ``command``."""
    found = []
    for name in os.listdir("/proc"):
        try:
            with open(f"/proc/{name}/cmdline", "rb") as f:
                line = f.read().replace(b"\0", b" ").decode().strip()
            with open(f"/proc/{name}/stat") as f:
                stat = f.read()
        except (OSError, ValueError):
            continue
        if line == command and stat[stat.rfind(")") + 2] not in "ZX":
            found.append(int(name))
    return found


class TestLocalLaunches(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectoryChanger()
        self.tmp.__enter__()
        self.host = hosts.Host(root=os.path.join(self.tmp.destination, "runs"), env={"ARMI_LAUNCH_POLL_SECONDS": "0.2"})
        # the launcher reads its poll from its own environment, which the host's env does not reach before it starts
        patcher = mock.patch.dict(os.environ, {"ARMI_LAUNCH_POLL_SECONDS": "0.2"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.tmp.__exit__(None, None, None)

    def launch(self, name, command, **options):
        return launches.launch(self.host, name, ["bash", "-c", command], freezeCode=False, **options)

    def test_aLaunchRunsDetachedAndRecordsItsEnd(self):
        os.makedirs("inputs")
        with open(os.path.join("inputs", "x.txt"), "w") as f:
            f.write("hello\n")
        launch = self.launch("a", 'cat x.txt; echo "$ARMI_HOST"; echo "launch: $ARMI_LAUNCH"', inputs="inputs")
        status = _until(launch, ("done", "failed"))
        self.assertEqual(status["state"], "done")
        self.assertIn("hello", launch.log())
        self.assertIn("local", launch.log())
        self.assertIn(f"launch: {os.path.join(self.host.root, 'launches', 'a')}", launch.log())

    def test_aLaunchWithoutRoomForItsEstimateIsRefusedBeforeItStarts(self):
        with self.assertRaisesRegex(RuntimeError, "refused on local: disk:"):
            self.launch("huge", "touch ran", diskGB=1e9)
        self.assertFalse(os.path.exists(os.path.join(self.host.root, "launches", "huge", "ran")))

    def test_aLaunchWithRoomForItsEstimateRuns(self):
        launch = self.launch("small", "true", diskGB=0.001, minFreeGB=0)
        self.assertEqual(_until(launch, ("done", "failed", "refused"))["state"], "done")

    def test_theLauncherRunsOnTheStandardLibraryAlone(self):
        """A copy of the launcher starts a launch without importing ARMI, so the host's ARMI cannot stop it."""
        script = (
            "import runpy, sys; runpy.run_path(sys.argv[1]); "
            "print(sorted(m for m in sys.modules if m == 'armi' or m.startswith('armi.')))"
        )
        done = subprocess.run([sys.executable, "-I", "-c", script, launcher.__file__], capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), "[]", done.stderr)
        launch = self.launch("standalone", "true")
        _until(launch, ("done", "failed"))
        self.assertTrue(os.path.isfile(os.path.join(launch.directory, launches.LAUNCHER_FILE)))

    def test_detachUsesPythonSessionCreation(self):
        commands = []
        realRun = launches._Shell.run

        def record(shell, command, capture=False, check=True):
            commands.append(command)
            return realRun(shell, command, capture=capture, check=check)

        with mock.patch.object(launches._Shell, "run", record):
            launch = self.launch("detached", "true")
        _until(launch, ("done",))
        self.assertTrue(any("os.setsid()" in command for command in commands))
        self.assertFalse(any("(setsid " in command for command in commands))

    def test_inputsInAWorkingTreeLeaveIgnoredOutputsBehind(self):
        os.makedirs(os.path.join("inputs", "outputs"))
        subprocess.run(["git", "init", "-q", "inputs"], check=True)
        for name, text in (("study.py", "x"), (".gitignore", "outputs/\n"), (os.path.join("outputs", "big"), "y")):
            with open(os.path.join("inputs", name), "w") as f:
                f.write(text)
        launch = self.launch("copy", "ls -a", inputs="inputs")
        _until(launch, ("done",))
        self.assertIn("study.py", launch.log())
        self.assertNotIn("outputs", launch.log())

    def test_aChainRunsInOrderAndStopsAtAFailure(self):
        first = self.launch("first", "sleep 1; exit 3")
        second = self.launch("second", "echo ran", after=["first"])
        self.assertEqual(_until(second, ("skipped", "done"))["state"], "skipped")
        self.assertEqual(first.status()["exitCode"], 3)
        self.assertNotIn("ran", second.log())

    def test_aCommandThatCannotStartIsAFailedLaunch(self):
        launch = launches.launch(self.host, "nothing", ["no-such-command-here"], freezeCode=False)
        status = _until(launch, ("done", "failed"))
        self.assertEqual(status["state"], "failed")
        self.assertIn("no-such-command-here", status["reason"])

    def test_aStoppedLaunchStopsItsCommand(self):
        launch = self.launch("long", "sleep 60")
        _until(launch, ("running",))
        launch.stop()
        self.assertEqual(_until(launch, ("stopped",))["state"], "stopped")

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc to see a session")
    def test_aStopLeavesNothingRunningAndSaysSo(self):
        """A ``timeout`` inside the command moves its command to a process group of its own; the stop gets it too."""
        launch = self.launch("nested", "timeout 60 sleep 61.25; echo after")
        _until(launch, ("running",))
        deadline = time.time() + 10
        while not _pidsRunning("sleep 61.25") and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(_pidsRunning("sleep 61.25"))
        launch.stop()
        status = _until(launch, ("stopped",))
        self.assertEqual(status["survivors"], [])
        self.assertIn("nothing it started is still running", launch.log())
        self.assertEqual(_pidsRunning("sleep 61.25"), [])

    def test_aRunningLaunchCannotBeStartedAgain(self):
        launch = self.launch("busy", "sleep 60")
        _until(launch, ("running",))
        with self.assertRaisesRegex(RuntimeError, "already running"):
            self.launch("busy", "true")
        launch.stop()
        _until(launch, ("stopped",))

    def test_launchesListsThemAll(self):
        _until(self.launch("one", "true"), ("done",))
        self.assertEqual(launches.launches(self.host)["one"]["state"], "done")

    def _record(self, name: str, **status) -> str:
        directory = os.path.join(self.host.root, "launches", name)
        os.makedirs(directory, exist_ok=True)
        launcher.writeStatus(directory, host=socket.gethostname(), **status)
        return directory

    def test_aLaunchWhoseLauncherIsGoneIsDeadAndItsRecordIsKept(self):
        gone = subprocess.Popen(["true"])
        gone.wait()
        directory = self._record("crashed", state="waiting", launcherPid=gone.pid, submitted=launcher.now())
        status = launches.launches(self.host)["crashed"]
        self.assertEqual((status["state"], status["recordedState"]), ("dead", "waiting"))
        self.assertEqual(launches.Launch(self.host, "crashed").status()["state"], "dead")
        with open(os.path.join(directory, launcher.STATUS_FILE)) as f:
            self.assertEqual(json.load(f)["state"], "waiting")  # read, never rewritten

    def test_aLaunchWhoseHeartbeatStoppedIsStale(self):
        old = "2026-01-01T00:00:00+00:00"
        self._record("hung", state="running", launcherPid=os.getpid(), started=old, heartbeat=old)
        self._record("alive", state="running", launcherPid=os.getpid(), heartbeat=launcher.now())
        listed = launches.launches(self.host)
        self.assertEqual((listed["hung"]["state"], listed["hung"]["recordedState"]), ("stale", "running"))
        self.assertEqual(listed["alive"]["state"], "running")

    def test_aFinishedLaunchIsAsItsRecordSays(self):
        self._record("old", state="done", launcherPid=999_999_999, finished="2026-01-01T00:00:00+00:00")
        self.assertEqual(launches.launches(self.host)["old"], launches.Launch(self.host, "old").status())
        self.assertEqual(launches.launches(self.host)["old"]["state"], "done")
        self.assertEqual(launches.Launch(self.host, "never").status(), {"state": "unknown"})


class TestCodeSnapshots(unittest.TestCase):
    def test_aRepositoryIsFrozenAtItsCommitWithItsChanges(self):
        with TemporaryDirectoryChanger() as tmp:
            repo = os.path.join(tmp.destination, "repo")
            os.makedirs(os.path.join(repo, "pkg"))
            git = lambda *a: subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True)
            git("init", "-q")
            with open(os.path.join(repo, "pkg", "__init__.py"), "w") as f:
                f.write("VALUE = 1\n")
            git("add", ".")
            git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
            with open(os.path.join(repo, "pkg", "__init__.py"), "w") as f:
                f.write("VALUE = 2\n")
            frozen = codeSnapshots.freeze(os.path.join(tmp.destination, "code"), modules=[], repositories=[repo])
            self.assertTrue(frozen[0].dirty)
            copy = os.path.join(tmp.destination, "code", frozen[0].directory, "pkg", "__init__.py")
            with open(copy) as f:
                self.assertEqual(f.read(), "VALUE = 2\n")


class TestHosts(unittest.TestCase):
    def test_aHostsFileNamesTheMachines(self):
        with TemporaryDirectoryChanger():
            with open("hosts.yaml", "w") as f:
                f.write(
                    "big:\n  address: me@big\n  sshOptions: [-F, cfg]\n  memoryFloorGB: 20\n  setup: source env.sh\n"
                )
            found = hosts.loadHosts("hosts.yaml")
        self.assertTrue(found["local"].isLocal)
        big = found["big"]
        self.assertEqual(big.interpreter, "python3")
        self.assertEqual(big.environment()["ARMI_MEMORY_FLOOR_GB"], "20")
        self.assertTrue(big.shellSetup().startswith("source env.sh && export "))
        runner = big.runner(maxWorkers=4)
        self.assertEqual((runner.host, runner.sshOptions, runner.maxWorkers), ("me@big", ["-F", "cfg"], 4))

    def test_anUnknownFieldIsAnError(self):
        with TemporaryDirectoryChanger():
            with open("hosts.yaml", "w") as f:
                f.write("big:\n  adress: me@big\n")
            with self.assertRaisesRegex(ValueError, "adress"):
                hosts.loadHosts("hosts.yaml")


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True
    )


def _package(repo, value):
    """A one-module project ``tinypkg`` in ``repo``, its ``VALUE`` committed."""
    os.makedirs(os.path.join(repo, "tinypkg"), exist_ok=True)
    with open(os.path.join(repo, "pyproject.toml"), "w") as f:
        f.write('[project]\nname = "tinypkg"\nversion = "0.1"\n[tool.setuptools]\npackages = ["tinypkg"]\n')
    with open(os.path.join(repo, "tinypkg", "__init__.py"), "w") as f:
        f.write(f"VALUE = {value}\n")
    if not os.path.isdir(os.path.join(repo, ".git")):
        _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", f"value {value}")


def _lockedDriver(directory):
    """A project with nothing to install but itself, and its ``uv.lock``."""
    os.makedirs(directory)
    with open(os.path.join(directory, "pyproject.toml"), "w") as f:
        f.write('[project]\nname = "driver"\nversion = "0.1"\ndependencies = []\n')
    subprocess.run(["uv", "lock", "--offline", "--quiet"], cwd=directory, check=True, capture_output=True)
    return os.path.join(directory, "uv.lock")


@unittest.skipIf(not shutil.which("uv"), "needs uv")
class TestLaunchVenvs(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectoryChanger()
        self.tmp.__enter__()
        self.addCleanup(self.tmp.__exit__, None, None, None)
        self.host = hosts.Host(root=os.path.join(self.tmp.destination, "runs"))
        patcher = mock.patch.dict(os.environ, {"ARMI_LAUNCH_POLL_SECONDS": "0.2", "PYTHONPATH": "/leaked"})
        patcher.start()
        self.addCleanup(patcher.stop)
        # the application's own repositories (ARMI here) are frozen like any other; the test freezes only its own
        modules = mock.patch.object(codeSnapshots, "applicationModules", return_value=[])
        modules.start()
        self.addCleanup(modules.stop)
        self.repo = os.path.join(self.tmp.destination, "repo")
        _package(self.repo, 1)
        self.lock = _lockedDriver(os.path.join(self.tmp.destination, "driver"))
        self.cache = mock.patch.object(launches, "CODE_CACHE", os.path.join(self.tmp.destination, "code-cache"))
        self.cache.start()
        self.addCleanup(self.cache.stop)

    def launch(self, name):
        return launches.launch(
            self.host,
            name,
            [
                "python",
                "-c",
                "import os, tinypkg; print(tinypkg.VALUE, tinypkg.__file__, os.environ.get('PYTHONPATH'))",
            ],
            repositories=[self.repo],
            lock=self.lock,
        )

    def test_theRunImportsTheFrozenCopyInstalledInItsVenv(self):
        launch = self.launch("first")
        _package(self.repo, 2)  # the live tree moves on; the launch has its copy
        status = _until(launch, ("done", "failed"), seconds=120)
        self.assertEqual(status["state"], "done", launch.log())
        value, where, pythonPath = launch.log().strip().splitlines()[-1].split()
        self.assertEqual(value, "1")
        self.assertTrue(where.startswith(os.path.join(self.host.root, "venvs")), where)
        self.assertNotIn(self.repo, where)
        self.assertEqual(pythonPath, "None", "nothing reaches the run through PYTHONPATH")
        record = launcher.readJson(os.path.join(launch.directory, launcher.VENV_RECORD_FILE))
        self.assertTrue(any(line.startswith("tinypkg") for line in record["freeze"]))
        self.assertFalse(os.access(os.path.dirname(where), os.W_OK), "a built venv is read-only")

        again = self.launch("again")  # the live tree's new commit: a new venv
        self.assertEqual(_until(again, ("done", "failed"), seconds=120)["state"], "done")
        self.assertEqual(again.log().strip().splitlines()[-1].split()[0], "2")
        self.assertNotEqual(launcher.readJson(os.path.join(again.directory, launcher.VENV_RECORD_FILE))["key"],
                            record["key"])  # fmt: skip

        same = self.launch("same")  # same commits, lock and Python: the venv is reused, not rebuilt
        self.assertEqual(_until(same, ("done", "failed"), seconds=120)["state"], "done")
        self.assertNotIn("building venv", same.log())

    def test_aDirtyTreeIsRefusedBeforeAnythingIsSent(self):
        for name, change in (("edited", "tinypkg/__init__.py"), ("untracked", "tinypkg/new.py")):
            with open(os.path.join(self.repo, change), "a") as f:
                f.write("EXTRA = 1\n")
            with self.assertRaisesRegex(launches.DirtyTree, change):
                self.launch(name)
            self.assertFalse(os.path.exists(self.host.root), "nothing reaches the host")
            self.assertFalse(os.path.exists(os.path.join(self.tmp.destination, "code-cache")), "nothing is frozen")
            _git(self.repo, "checkout", "--", ".")
            _git(self.repo, "clean", "-qfd")

    def test_aDirtyLaunchFreezesTheChangesWhenAllowed(self):
        with open(os.path.join(self.repo, "tinypkg", "__init__.py"), "w") as f:
            f.write("VALUE = 3\n")
        launch = launches.launch(
            self.host, "dirty", ["python", "-c", "import tinypkg; print(tinypkg.VALUE)"],
            repositories=[self.repo], lock=self.lock, allowDirty=True,
        )  # fmt: skip
        self.assertEqual(_until(launch, ("done", "failed"), seconds=120)["state"], "done", launch.log())
        self.assertEqual(launch.log().strip().splitlines()[-1], "3")
        self.assertTrue(launch.job()["code"][0]["dirty"])

    def test_aFrozenLaunchNeedsALock(self):
        with self.assertRaisesRegex(ValueError, "uv.lock"):
            launches.launch(self.host, "nolock", ["true"], repositories=[self.repo])

    def test_theRequirementsLeaveOutTheFrozenProjectsAndTheHostsPackages(self):
        driver = os.path.dirname(self.lock)
        with open(os.path.join(driver, "pyproject.toml"), "a") as f:
            f.write("")
        frozen = codeSnapshots.freeze(
            os.path.join(self.tmp.destination, "frozen"), modules=[], repositories=[self.repo]
        )
        host = hosts.Host(root="/r", venvPackages={"openmc": "/opt/openmc"})
        spec = launches.venvSpec(host, "/r", "/r/code", frozen, self.lock, self.tmp.destination)
        self.assertEqual(spec["trees"], [f"/r/code/{frozen[0].directory}"])
        self.assertEqual(spec["packages"], ["/opt/openmc"])
        self.assertEqual(spec["path"], f"/r/venvs/{spec['key']}")
        other = launches.venvSpec(hosts.Host(root="/r"), "/r", "/r/code", frozen, self.lock, self.tmp.destination)
        self.assertNotEqual(other["key"], spec["key"], "the host's packages are part of the key")
