"""Launches on this machine: detached, chained, stopped, and on frozen code."""

import os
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
