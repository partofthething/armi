"""
Frozen copies of the code a run uses, so it is not changed under the run and can be named afterwards.

A long run imports its modules as it goes (a worker process, a stage started hours later), so editing the working
tree it was started from changes the code it runs partway through. :py:func:`freeze` copies each git repository the
running application comes from (ARMI, the application's package, its plugins', and any others asked for) into a
directory named for its commit. A launch installs the copies into a venv of their own
(:py:func:`armi.cases.launches.venvSpec`), so the run imports them as installed packages. A copy is made once per
commit and shared by every run of it.

A launch refuses a repository with uncommitted changes or untracked files (:py:func:`uncommitted`), before anything is
copied, unless it is told to allow them: then changes to tracked files are frozen through ``git stash create``, a
commit of the working tree that changes nothing in the repository, and recorded as ``dirty``. Untracked files are not
frozen, and such a commit is reachable from no branch, so later it may not be found again.

Packages that are not in a git working tree (installed from a package index, say) are left to the environment the
run starts in.
"""

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass

MANIFEST_FILE = "code-manifest.json"


@dataclass
class FrozenRepository:
    """One repository's frozen copy."""

    name: str
    #: Where the repository is checked out, on the machine that froze it.
    source: str
    branch: str
    commit: str
    #: Whether the commit is of uncommitted changes (``git stash create``) on top of ``branch``.
    dirty: bool
    #: The copy's directory name, under the snapshot directory.
    directory: str


def _git(directory: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", directory, *args], check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL
    ).stdout.strip()


def repositoryOf(path: str) -> str | None:
    """The top of the git working tree holding ``path``, or None."""
    try:
        return _git(path if os.path.isdir(path) else os.path.dirname(path), "rev-parse", "--show-toplevel")
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def applicationModules() -> list[str]:
    """The modules of ARMI, the configured application and every plugin it registered."""
    import armi

    modules = ["armi"]
    if armi.isConfigured():
        modules.append(type(armi.getApp()).__module__)
        for plugin in armi.getPluginManager().get_plugins():
            modules.append(plugin.__module__ if isinstance(plugin, type) else type(plugin).__module__)
    return list(dict.fromkeys(modules))


def _pathEntry(module: str) -> str | None:
    """The ``sys.path`` directory a module is imported from (its file, less the module's dotted path)."""
    import importlib.util

    spec = importlib.util.find_spec(module)
    if spec is None or not spec.origin or not os.path.isfile(spec.origin):
        return None
    levels = module.count(".") + 1 + (os.path.basename(spec.origin) == "__init__.py")
    entry = os.path.abspath(spec.origin)
    for _ in range(levels):
        entry = os.path.dirname(entry)
    return entry


def _ignored(top: str, path: str) -> bool:
    """Whether git ignores ``path`` (an environment inside the working tree, say): it is not the repository's code."""
    relative = os.path.relpath(path, top)
    if relative == ".":
        return False
    return subprocess.run(["git", "-C", top, "check-ignore", "-q", relative], stdin=subprocess.DEVNULL).returncode == 0


def repositoryTops(modules: Sequence[str] | None = None, repositories: Sequence[str] = ()) -> list[str]:
    """
    The working trees :py:func:`freeze` copies, each once: those of ``modules`` (the application's, by default)
    and of ``repositories``.
    """
    tops: list[str] = []
    for module in modules if modules is not None else applicationModules():
        entry = _pathEntry(module)
        top = repositoryOf(entry) if entry else None
        if entry and top and not _ignored(top, entry):
            tops.append(top)
    for path in repositories:
        top = repositoryOf(os.path.abspath(path))
        if top is None:
            raise ValueError(f"{path} is not in a git working tree, so it cannot be frozen")
        tops.append(top)
    return list(dict.fromkeys(tops))


def uncommitted(top: str) -> str:
    """
    What is uncommitted in a working tree (``git status --porcelain``: changes, and untracked files git does not
    ignore), or an empty string if nothing is.
    """
    return _git(top, "status", "--porcelain")


def freeze(
    destination: str, modules: Sequence[str] | None = None, repositories: Sequence[str] = ()
) -> list[FrozenRepository]:
    """
    Copy the repositories of ``modules`` (the application's, by default) and ``repositories`` into ``destination``.

    Returns what was frozen; each copy is ``destination/<repository>-<commit>``, and the snapshot's manifest is
    written beside them (:py:data:`MANIFEST_FILE`).
    """
    os.makedirs(destination, exist_ok=True)
    frozen = [_freezeOne(top, destination) for top in repositoryTops(modules, repositories)]
    with open(os.path.join(destination, MANIFEST_FILE), "w") as f:
        json.dump([asdict(r) for r in frozen], f, indent=1)
    return frozen


def _freezeOne(top: str, destination: str) -> FrozenRepository:
    stash = _git(top, "stash", "create")
    commit = stash or _git(top, "rev-parse", "HEAD")
    name = os.path.basename(top)
    repository = FrozenRepository(
        name=name,
        source=top,
        branch=_git(top, "rev-parse", "--abbrev-ref", "HEAD"),
        commit=commit,
        dirty=bool(stash),
        directory=f"{name}-{commit[:12]}",
    )
    target = os.path.join(destination, repository.directory)
    if not os.path.isdir(target):
        # unpack beside the target and rename, so a copy is either whole or absent
        scratch = tempfile.mkdtemp(prefix=f".{repository.directory}-", dir=destination)
        try:
            archive = subprocess.Popen(["git", "-C", top, "archive", commit], stdout=subprocess.PIPE)
            subprocess.run(["tar", "-x", "-C", scratch], stdin=archive.stdout, check=True)
            if archive.wait() != 0:
                raise RuntimeError(f"git archive of {top} at {commit} failed")
            os.rename(scratch, target)
        except BaseException:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
    return repository


def projectName(top: str) -> str | None:
    """The Python project a repository's ``pyproject.toml`` names, or None if it has none."""
    import tomllib

    path = os.path.join(top, "pyproject.toml")
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return tomllib.load(f).get("project", {}).get("name")
