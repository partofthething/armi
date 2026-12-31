"""Start runs on a host and follow them: ``armi launch`` and ``armi launches`` (see :py:mod:`armi.cases.launches`)."""

import json

from armi.cli.entryPoint import EntryPoint


class LaunchCommand(EntryPoint):
    """
    Start a command on a host as a named launch, detached, on frozen code.

    e.g. ``armi launch big-vm study-b7 --inputs models/study --after lattices -- python study.py run hzp``
    """

    name = "launch"

    def addOptions(self):
        self.parser.add_argument("host", help="A host of the hosts file (ARMI_HOSTS, or ~/.config/armi/hosts.yaml).")
        self.parser.add_argument("launchName", help="The launch's name, unique on the host.")
        self.parser.add_argument("--inputs", help="A local directory copied into the launch directory first.")
        self.parser.add_argument("--cwd", help="Where the command runs, relative to the launch directory.")
        # each repeatable option takes one value, so it never takes the host or the launch name with it
        self.parser.add_argument(
            "--after", action="append", default=[], metavar="NAME", help="A launch on the host to wait for; repeat."
        )
        self.parser.add_argument(
            "--env", action="append", default=[], metavar="NAME=VALUE", help="More environment; repeat."
        )
        self.parser.add_argument(
            "--repository",
            action="append",
            default=[],
            metavar="PATH",
            help="A git working tree to freeze with the application's; repeat.",
        )
        self.parser.add_argument("--no-freeze", action="store_true", help="Use the host's code, not frozen code.")
        self.parser.add_argument(
            "--allow-dirty",
            action="store_true",
            help="Freeze uncommitted changes rather than refuse the launch (untracked files are left out).",
        )
        self.parser.add_argument(
            "--lock",
            help="The uv.lock of the project driving the run: the third-party packages of the frozen code's venv.",
        )
        self.parser.add_argument("--description", help="What the launch is for, shown by armi runs and the GUI.")
        self.parser.add_argument(
            "--disk", type=float, metavar="GB", help="The most the launch will write; refused if the host lacks room."
        )
        self.parser.add_argument("--disk-path", help="Where it writes, on the host (the working directory by default).")
        self.parser.add_argument(
            "--min-free", type=float, metavar="GB", help="The least free disk it may leave (50 GB by default)."
        )
        # "*", not REMAINDER: REMAINDER takes every word after the name, options included, so the documented
        # "armi launch host name --inputs ... -- command" lost its options to the command.
        self.parser.add_argument("argv", nargs="*", help="The command, after --.")

    def invoke(self):
        from armi.cases import hosts, launches

        argv = self.args.argv[1:] if self.args.argv[:1] == ["--"] else self.args.argv
        if not argv:
            self.parser.error("Give the command to launch after --")
        env = dict(item.split("=", 1) for item in self.args.env)
        try:
            self._launch(hosts, launches, argv, env)
        except (launches.Refused, launches.DirtyTree) as refusal:
            print(refusal)
            return 1
        return 0

    def _launch(self, hosts, launches, argv, env):
        launches.launch(
            hosts.host(self.args.host),
            self.args.launchName,
            argv,
            inputs=self.args.inputs,
            cwd=self.args.cwd,
            after=self.args.after,
            env=env,
            freezeCode=not self.args.no_freeze,
            repositories=self.args.repository,
            description=self.args.description,
            diskGB=self.args.disk,
            diskPath=self.args.disk_path,
            minFreeGB=self.args.min_free,
            lock=self.args.lock,
            allowDirty=self.args.allow_dirty,
        )


class LaunchesCommand(EntryPoint):
    """List the launches on a host, or follow one: its status, its log, waiting for it or stopping it."""

    name = "launches"

    def addOptions(self):
        self.parser.add_argument("host", help="A host of the hosts file.")
        self.parser.add_argument("launchName", nargs="?", help="One launch; all of them if not given.")
        self.parser.add_argument("--log", type=int, metavar="LINES", help="Show the end of its log.")
        self.parser.add_argument("--wait", action="store_true", help="Wait for it to finish.")
        self.parser.add_argument("--stop", action="store_true", help="Stop it.")
        self.parser.add_argument("--json", action="store_true", help="Print the status as JSON.")

    def invoke(self):
        from armi.cases import hosts, launches

        host = hosts.host(self.args.host)
        if not self.args.launchName:
            for name, status in sorted(launches.launches(host).items()):
                print(_summary(name, status))
            return 0
        launch = launches.Launch(host, self.args.launchName)
        if self.args.stop:
            launch.stop()
        status = launch.wait() if self.args.wait else launch.status()
        print(json.dumps(status, indent=1) if self.args.json else _summary(launch.name, status))
        if self.args.log:
            print(launch.log(self.args.log))
        return 0 if status["state"] in ("done", "waiting", "building", "running") else 1


def _summary(name: str, status: dict) -> str:
    when = status.get("finished") or status.get("heartbeat") or status.get("started") or status.get("submitted", "")
    extra = ""
    if status.get("exitCode") not in (None, 0):
        extra = f" (exit {status['exitCode']})"
    if status.get("reason"):
        extra = f" ({status['reason']})"
    if status.get("survivors"):
        extra += f", {len(status['survivors'])} processes still running after the stop: " + ", ".join(
            str(p["pid"]) for p in status["survivors"]
        )
    if status.get("availableMemoryGB") is not None and status.get("state") == "running":
        extra += f", {status['availableMemoryGB']} GB free"
    if status.get("recordedState"):
        extra += f" (its record says {status['recordedState']})"
    return f"{name:32s} {status.get('state', 'unknown'):8s} {when}{extra}"
