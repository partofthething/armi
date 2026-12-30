"""
The machines runs go to, described once.

Every script that started runs on another machine used to begin with the same lines: how to reach it, what
environment to set up there, how many cores and how much memory it has. A :py:class:`Host` holds those, and a hosts
file names them (:py:func:`loadHosts`), so a run is sent to a machine by name::

    big-vm:
      address: me@compute.example.org
      sshOptions: [-F, ~/.ssh/big-vm]
      connect: refresh-my-ssh-certificate compute # run only when ssh to it fails (checked every connectEvery s)
      root: /home/me/armi-runs                       # launches and frozen code go under it
      python: python3                                # the interpreter there
      setup: source ~/env.sh                         # bash run before every command there
      env: {OMP_NUM_THREADS: "1"}
      memoryFloorGB: 20                              # the memory guard's floor for runs there
      sharedPaths: [/data/nuclear]                   # there at the same paths as here
      venvPackages: {mpi4py: /opt/mpi4py-wheel.whl}  # built for this host: installed in place of the lock's
    workstation: {}                                  # this machine

The file is ``ARMI_HOSTS``, or ``~/.config/armi/hosts.yaml``. A host without an address is this machine.

Several hosts can share out the commands of one stage (:py:func:`pool`): ``pool(["local:32", "big-vm:8"])`` runs up to
32 at once here and 8 on ``big-vm``.
"""

import os
import shlex
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, fields

from ruamel.yaml import YAML

DEFAULT_HOSTS_FILE = os.path.join("~", ".config", "armi", "hosts.yaml")


@dataclass
class Host:
    """A machine runs can go to, and how to run things there."""

    name: str = "local"
    #: ``[user@]host`` as ``ssh`` takes it; None for this machine.
    address: str | None = None
    sshOptions: list[str] = field(default_factory=list)
    #: A local shell command that makes ``ssh`` to the host work (see :py:class:`~armi.cases.runners.SshRunner`).
    connect: str | None = None
    connectEvery: float = 1800.0
    #: The directory on the host that launches and frozen code go under.
    root: str = os.path.join("~", "armi-runs")
    #: The interpreter there; this one for this machine, ``python3`` elsewhere, when not given.
    python: str | None = None
    #: Bash commands run on the host before every command.
    setup: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    #: The memory guard's floor for runs on the host (:py:class:`~armi.cases.runners.MemoryGuard`); 0 for none.
    memoryFloorGB: float = 0.0
    #: Cores runs there may use; all of them when not given.
    cores: int | None = None
    #: Directories the host has at the same paths as here; a link in a command's directory to anywhere else goes there
    #: as a copy (:py:class:`~armi.cases.runners.SshRunner`). None: the host has every path a link points to.
    sharedPaths: list[str] | None = None
    #: Packages a launch's venv takes from the host rather than from its lock, ``{name: wheel, directory or
    #: requirement}``: compiled pieces that must match something built there. Keep it to what cannot come from the lock.
    venvPackages: dict[str, str] = field(default_factory=dict)

    @property
    def isLocal(self) -> bool:
        return not self.address

    @property
    def interpreter(self) -> str:
        return self.python or (sys.executable if self.isLocal else "python3")

    def runner(self, **options):
        """A :py:class:`~armi.cases.runners.SuiteRunner` that runs commands on this host."""
        from armi.cases import runners

        if self.isLocal:
            return runners.LocalRunner(env=self.environment(), **options)
        return runners.SshRunner(
            self.address,
            self.root,
            python=self.interpreter,
            setup=self.shellSetup(),
            sshOptions=self.sshOptions,
            connect=self.connect,
            connectEvery=self.connectEvery,
            sharedPaths=self.sharedPaths,
            **options,
        )

    def environment(self) -> dict[str, str]:
        """The variables every run on the host gets: its own, and the memory guard's floor."""
        env = {k: str(v) for k, v in self.env.items()}
        if self.memoryFloorGB:
            env["ARMI_MEMORY_FLOOR_GB"] = str(self.memoryFloorGB)
        env["ARMI_HOST"] = self.name
        return env

    def shellSetup(self) -> str:
        """Bash that prepares a command on the host: its setup, then its environment."""
        steps = [self.setup] if self.setup else []
        steps += [f"export {k}={shlex.quote(v)}" for k, v in self.environment().items()]
        return " && ".join(steps)


def loadHosts(path: str | None = None) -> dict[str, Host]:
    """The hosts in a hosts file, by name, plus ``local`` (this machine) unless the file names it."""
    path = os.path.expanduser(path or os.environ.get("ARMI_HOSTS") or DEFAULT_HOSTS_FILE)
    hosts = {"local": Host()}
    if not os.path.exists(path):
        return hosts
    with open(path) as f:
        entries = YAML(typ="safe").load(f) or {}
    known = {f.name for f in fields(Host)}
    for name, values in entries.items():
        unknown = set(values or {}) - known
        if unknown:
            raise ValueError(f"Host {name} in {path} has unknown fields: {', '.join(sorted(unknown))}")
        hosts[name] = Host(name=name, **(values or {}))
    return hosts


def host(name: str, path: str | None = None) -> Host:
    hosts = loadHosts(path)
    if name not in hosts:
        raise KeyError(f"No host {name}; the hosts file names {', '.join(sorted(hosts))}")
    return hosts[name]


def pool(spec: Sequence[str], path: str | None = None, timeout: float | None = None):
    """
    A :py:class:`~armi.cases.runners.HostPool` over hosts of the hosts file, from ``"name"`` or ``"name:places"``
    entries: each takes up to ``places`` commands at once (its ``cores`` when not given; this machine's processors
    for ``local``), and they fill in the order given. Remote hosts keep nothing of a command once it is copied back.
    """
    from armi.cases import runners

    hosts = loadHosts(path)
    members = []
    for entry in spec:
        name, _, places = str(entry).strip().partition(":")
        if name not in hosts:
            raise KeyError(f"No host {name}; the hosts file names {', '.join(sorted(hosts))}")
        each = hosts[name]
        count = int(places) if places else each.cores or (os.cpu_count() if each.isLocal else None)
        if not count:
            raise ValueError(f"Say how many commands {name} takes at once ({name}:n), or give it cores")
        options = {} if each.isLocal else {"keepRemote": False}
        members.append((each.runner(**options), count))
    return runners.HostPool(members, timeout=timeout)
