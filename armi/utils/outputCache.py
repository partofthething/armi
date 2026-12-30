# Copyright 2019 TerraPower, LLC
# Copyright 2026 Nick Touran
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
The outputs of external code runs, filed under the hash of what determines them.

A run of an external code is a function of the executable, the files it reads and what is asked of it. Hash those and
the outputs can be filed under the hash and handed back the next time anything asks for the same run -- in a rerun, in
another case that needs the same calculation, or on another person's machine sharing the cache directory -- instead of
running the code again. Nothing has to be named to be shared, and nothing is shared that differs in any input.

* **Keys are content.** Every input file is hashed with SHA-256 (once per version of the file per process, so a large
  nuclear data library costs one read) together with its name in the run, the executable's contents, the outputs asked
  for and anything else the caller says the run depends on. A format version is part of the key, so an entry written
  by another version of this module is never misread.
* **A run's own name can be left out of its key.** A deck ``p24.x2m`` writing ``p24.out`` computes the same thing as
  the same deck called ``b12.x2m``. Given that ``name``, each whole-word occurrence of it is replaced by a placeholder
  in the input files named after the run, in the output names and in the text of the outputs before they are hashed or
  filed, and put back as the asking run's name when they are restored. A name of another length keeps every line of
  the outputs as wide as it was filed: the difference is taken out of, or added to, the spaces that pad the line after
  the name, the widest such padding if there are several, as a fixed-width record pads its text (a DRAGON LCM export
  holds each string in a record of declared length). A line with no padding after the name is free text and just
  takes the name. One too short to take a longer name is not restored, as a miss.
* **Safe to share.** An entry is written to a scratch directory and renamed into place with its manifest written last,
  so a reader never sees half an entry and two runs filing the same result do not corrupt each other. A damaged entry
  is removed when it is found, and the next run files a good one.
* **A new build can stand in for an old one.** A rebuilt code that gives byte-identical outputs (a faster build, a
  fix that does not touch the results) need not rerun what its predecessor filed. :py:meth:`OutputCache.equate` records
  in the cache that one executable computes the same as another, and keys then take the other's identity, so its
  entries are found. Nothing checks the claim: it is for builds whose outputs were compared, and an entry restored on
  it is only as good as that comparison. From a shell::

      python -m armi.utils.outputCache equate <cache> <new executable> <executable it computes the same as>

* **Bounded.** Filing an entry first makes room for it, removing (evicting) the entries used least recently, so that
  the cache stays within its cap (``outputCacheMaxGB``, else ``ARMI_OUTPUT_CACHE_MAX_GB``, else
  :py:data:`DEFAULT_MAX_GB`) and the filesystem keeps a floor of free space (``outputCacheMinFreeGB``, else
  ``ARMI_OUTPUT_CACHE_MIN_FREE_GB``, else :py:data:`DEFAULT_MIN_FREE_GB`, 50 GB, independent of the launch disk
  guard's floor); zero turns either off. If evicting cannot make the room, nothing is evicted and the entry is not
  filed: the run keeps its outputs, and only the cache misses them. Restoring an entry counts as using it. Sizes are
  counted once per inode, in the blocks the files take on disk, so an entry whose outputs are also hard-linked into
  run directories counts in full against the cap but frees only what has no other link; the floor counts only what
  an eviction really frees.
  An entry being restored (here or by a process reading this cache as a seed) is never evicted, nor is an entry still
  being filed, and a cache only ever evicts from its own directory, never from its seeds. Every eviction is logged,
  with the entry's size and last use, in the cache's :py:data:`EVICTION_LOG_NAME`. The locks that keep in-use entries
  are ``flock`` locks, which hold between the processes of one machine (and on file systems that pass them on);
  without ``fcntl`` (on Windows) only this process's own restores are known. :py:meth:`OutputCache.prune` evicts down
  to a size on demand. From a shell::

      python -m armi.utils.outputCache prune <cache> <gigabytes>
      python -m armi.utils.outputCache size <cache>

* **Seeds are read, never written.** A cache can be given read-only seed caches (another run's, a frozen study's):
  an entry not in the cache itself is looked for in them, in order, and restored from there; what the cache files goes
  into its own directory only. A damaged entry in a seed is a miss, and is left alone. The setting
  ``outputCacheLocation`` (or ``ARMI_OUTPUT_CACHE``) names them after the cache's own directory, separated by
  ``os.pathsep``: ``own:seed:seed``. So a run starts from a shared cache without copying it.
* **Restoring is linking where it can be.** The outputs are filed read-only. An output restored unchanged (one whose
  text does not hold the run's name, or a binary one) is hard-linked from the entry rather than copied, on the same
  filesystem, so a restored lattice costs no disk. Being read-only, a link cannot be written through to the entry: a
  code that writes into an output it restored fails rather than changing the cache. Entries filed before outputs were
  read-only are copied, as before; ``seal`` makes a cache's entries read-only so they are linked too::

      python -m armi.utils.outputCache seal <cache>

* **One run per key at a time, in a process.** Hold :py:meth:`OutputCache.making` while making a run, and an identical
  run started alongside it waits for it and restores its outputs instead of running the code again.

Use::

    cache = outputCache.fromSettings(cs)  # outputCacheLocation, else ARMI_OUTPUT_CACHE, else None
    key = cache.key(executable, {"deck.inp": deckPath, "library": libraryPath}, outputs=["deck.out"], name="deck")
    if cache.retrieve(key, workDir, name="deck") is None:
        run(...)
        cache.store(key, [os.path.join(workDir, "deck.out")], name="deck")
"""

import contextlib
import dataclasses
import functools
import hashlib
import json
import os
import re
import shutil
import stat as statModule
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from armi import runLog

try:
    import fcntl
except ImportError:  # not POSIX: no locks between processes
    fcntl = None

PathLike = str | Path

#: The manifest of an entry: the outputs and their hashes. Written last, so an entry without one is not an entry.
MANIFEST_NAME = "manifest.json"

#: Bump when the key or the layout changes, so entries of another version are never misread.
VERSION = 2

#: Stands in for a run's own name in everything the cache keeps.
NAME = "{RUN-NAME}"

#: The record, in a cache's root, of executables declared to compute the same as others: ``{digest: digest}``.
EQUIVALENTS_NAME = "equivalent-executables.json"

#: The environment variable naming a machine's shared cache, for cases that do not set ``outputCacheLocation``.
ENVIRONMENT_VARIABLE = "ARMI_OUTPUT_CACHE"

#: The permissions of a filed output: read-only, so a hard link restored from it cannot be written through.
READ_ONLY = 0o444

#: The most a cache holds, in GB, when neither its settings nor :py:data:`MAX_GB_VARIABLE` say.
DEFAULT_MAX_GB = 150.0

#: The environment variable setting a cache's cap in GB, for cases that do not set ``outputCacheMaxGB``; 0 is none.
MAX_GB_VARIABLE = "ARMI_OUTPUT_CACHE_MAX_GB"

#: The environment variable setting the free space, in GB, that filing an entry must leave, for cases that do not set
#: ``outputCacheMinFreeGB``; without it :py:data:`DEFAULT_MIN_FREE_GB`. 0 is none.
MIN_FREE_GB_VARIABLE = "ARMI_OUTPUT_CACHE_MIN_FREE_GB"

#: The free space, in GB, filing an entry leaves when neither its settings nor :py:data:`MIN_FREE_GB_VARIABLE` say.
#: The same as the launch disk guard's default floor (``ARMI_MIN_FREE_GB``) but set apart from it, so that changing
#: the floor launches must leave does not change what a running run's cache keeps.
DEFAULT_MIN_FREE_GB = 50.0

#: The log, in a cache's root, of every entry evicted from it and every entry it could not make room for.
EVICTION_LOG_NAME = "evictions.log"

#: The lock file, in a cache's root, held while room is made, so two processes do not evict for one space.
LOCK_NAME = ".lock"

#: Seconds a cache's measured size, plus what this process has filed since, is taken for its size before the cache is
#: measured again. Measuring walks every entry; a cache close to its cap is measured afresh before anything is evicted.
SIZE_TRUSTED_SECONDS = 30.0

# One lock per (cache root, key) for the runs being made in this process; see OutputCache.making.
_making: dict[tuple[str, str], threading.Lock] = {}
_makingGuard = threading.Lock()

# The threads of this process making room in a cache take turns (flock locks are per open file, so they would too, but
# this keeps them from each opening the lock file at once).
_roomGuard = threading.Lock()


#: Where a machine keeps the digests it has computed, so that each version of a file is hashed once per machine
#: rather than once per process (``ARMI_DIGEST_CACHE`` moves it; empty turns it off). Each record is a small file
#: named for the path, holding the version it was taken of (device, inode, size, mtime) and the digest.
DIGEST_CACHE_VARIABLE = "ARMI_DIGEST_CACHE"


def _digestCache() -> str:
    default = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.join(os.path.expanduser("~"), ".cache")), "armi")
    return os.environ.get(DIGEST_CACHE_VARIABLE, os.path.join(default, "digests"))


def _hostDigest(path: str, version: str) -> tuple[str, str | None]:
    """The record file of ``path`` in the machine's digest cache, and the digest it holds for ``version``, if any."""
    root = _digestCache()
    if not root:
        return "", None
    name = hashlib.sha256(path.encode()).hexdigest()
    record = os.path.join(root, name[:2], name)
    try:
        with open(record) as f:
            heldVersion, digest = f.read().split()
    except (OSError, ValueError):
        return record, None
    return record, digest if heldVersion == version else None


@functools.cache
def _digest(path: str, size: int, mtime_ns: int) -> str:
    """
    SHA-256 of a file's contents, once per version of the file (its size and mtime) per process, and once per machine
    through its digest cache (:py:func:`_hostDigest`): a version is the file's device, inode, size and mtime, so a file
    rewritten in place, replaced or moved is hashed again.
    """
    stat = os.stat(path)
    version = f"{stat.st_dev}:{stat.st_ino}:{size}:{mtime_ns}"
    record, held = _hostDigest(path, version)
    if held is not None:
        return held
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    value = digest.hexdigest()
    if record:
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(record), exist_ok=True)
            temporary = f"{record}.{os.getpid()}.{threading.get_ident()}"
            with open(temporary, "w") as f:
                f.write(f"{version} {value}")
            os.replace(temporary, record)
    return value


@functools.cache
def _readEquivalents(path: str, size: int, mtime_ns: int) -> dict[str, str]:
    """A cache's record of equivalent executables, once per version of the file per process."""
    with open(path) as f:
        return json.load(f)


def fileDigest(path: PathLike) -> str:
    """SHA-256 of what ``path`` holds, following symlinks."""
    real = os.path.realpath(path)
    stat = os.stat(real)
    return _digest(real, stat.st_size, stat.st_mtime_ns)


def _pattern(name: str) -> re.Pattern:
    """``name`` as a whole word: not part of a longer name, such as ``reflector`` for ``refl``."""
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")


def normalize(text: str, name: str | None) -> str:
    """``text`` with the run's name replaced by :py:data:`NAME`; unchanged without a name."""
    # A big output (a flux) rarely holds the name at all, and finding it is far quicker than the pattern.
    return _pattern(name).sub(NAME, text) if name and name in text else text


#: The spaces padding a line after a name: a run of two or more, or those ending the line.
_PADDING = re.compile(r" {2,}| +(?=\r?\n|$)")


class NoRoom(ValueError):
    """A line's padding is too short to take a longer name."""


def denormalize(text: str, name: str | None, filedLength: int | None = None) -> str:
    """
    ``text`` with :py:data:`NAME` replaced by the run's name; unchanged without a name.

    With ``filedLength``, the length of the name the text was filed under, each line holding the name keeps its
    width: the widest padding after the name gives up or takes the difference, keeping one space between fields.

    Raises
    ------
    NoRoom
        If a line's padding is too short for a longer name.
    """
    if not name:
        return text
    if filedLength is None or filedLength == len(name):
        return text.replace(NAME, name)
    return "".join(_refit(line, name, len(name) - filedLength) for line in text.splitlines(keepends=True))


def _refit(line: str, name: str, extra: int) -> str:
    """One line with each :py:data:`NAME` replaced by ``name``, ``extra`` characters longer than the filed name."""
    out, rest = [], line
    while NAME in rest:
        before, rest = rest.split(NAME, 1)
        out.append(before + name)
        # the line's widest padding: a record's, or the gap before a listing's line-number column
        padding = max(_PADDING.finditer(rest), key=lambda m: m.end() - m.start(), default=None)
        if padding is None:
            continue
        start, end = padding.span()
        atEnd = not rest[end:].strip("\r\n")
        width = (end - start) - extra
        if width < (0 if atEnd else 1):
            raise NoRoom(f"No room for {name} in {line.rstrip()!r}")
        rest = rest[:start] + " " * width + rest[end:]
    return "".join(out) + rest


def _text(path: PathLike) -> str | None:
    """A file's contents if it is UTF-8 text, else None."""
    with open(path, "rb") as f:
        data = f.read()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _gigabytes(variable: str, default: float) -> float:
    """An environment variable's number of GB, or ``default`` when it is unset or empty."""
    value = os.environ.get(variable)
    return float(value) if value else default


def defaultMaxBytes() -> float:
    """A cache's cap in bytes when its case sets none: :py:data:`MAX_GB_VARIABLE`, else :py:data:`DEFAULT_MAX_GB`."""
    return _gigabytes(MAX_GB_VARIABLE, DEFAULT_MAX_GB) * 1e9


def defaultMinFreeBytes() -> float:
    """
    The free space filing must leave when the case does not say: :py:data:`MIN_FREE_GB_VARIABLE`, else
    :py:data:`DEFAULT_MIN_FREE_GB`.
    """
    return _gigabytes(MIN_FREE_GB_VARIABLE, DEFAULT_MIN_FREE_GB) * 1e9


def _allocated(stat: os.stat_result) -> int:
    """The bytes a file takes on disk: its blocks where the platform reports them, else its length."""
    blocks = getattr(stat, "st_blocks", None)
    return stat.st_size if blocks is None else blocks * 512


def _footprint(paths: Sequence[str]) -> tuple[int, int]:
    """
    What files take on disk, counting each inode once, and what removing them all would free: the inodes that have no
    link but these.
    """
    links: dict[tuple[int, int], list] = {}
    for path in paths:
        try:
            stat = os.lstat(path)
        except OSError:
            continue
        if statModule.S_ISREG(stat.st_mode):
            links.setdefault((stat.st_dev, stat.st_ino), [stat, 0])[1] += 1
    size = sum(_allocated(stat) for stat, _ in links.values())
    freed = sum(_allocated(stat) for stat, seen in links.values() if stat.st_nlink <= seen)
    return size, freed


@dataclasses.dataclass
class _Entry:
    """A complete entry of a cache's own directory, as room is made."""

    path: str
    used: float  # when it was last filed or restored (its manifest's mtime)
    size: int  # bytes on disk, once per inode
    freed: int  # bytes that removing it would free: its inodes with no link outside it
    files: list[str]


@contextlib.contextmanager
def _lockedEntry(entry: str, exclusive: bool) -> Iterator[int | None]:
    """
    Lock an entry through its manifest: shared while it is restored, exclusive to evict it.

    Yields the open manifest's descriptor, or None if the entry is gone (renamed away or removed) or, for an exclusive
    lock, held by another restore. A shared lock waits for an eviction under way, then finds the entry gone.
    """
    manifest = os.path.join(entry, MANIFEST_NAME)
    try:
        fd = os.open(manifest, os.O_RDONLY)
    except OSError:
        yield None
        return
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH)
            except OSError:
                yield None
                return
        try:
            same = os.path.samestat(os.fstat(fd), os.stat(manifest))
        except OSError:
            same = False
        yield fd if same else None
    finally:
        os.close(fd)


def _sameFile(source: str, target: str) -> bool:
    """Whether ``target`` is ``source`` itself, a hard link an earlier restore made (read-only, so never written)."""
    try:
        return os.path.samefile(source, target) and not os.stat(source).st_mode & 0o222
    except OSError:
        return False


def _copy(source: PathLike, destination: PathLike, transform: Callable[[str], str], link: bool = False) -> None:
    """
    Copy a file, passing its text through ``transform`` if it is text; anything else is copied as it is.

    With ``link``, a file that ``transform`` leaves as it is (a binary one, or text it does not change) is hard-linked
    instead where it can be (the same filesystem, and the source read-only, so the link cannot be written through).
    """
    # a file already there (an earlier restore's, perhaps a read-only link) is replaced, not written into: writing
    # into a read-only link fails, and the failed restore would then remove the file the earlier one left
    if os.path.lexists(destination):
        os.remove(destination)
    text = _text(source)
    if text is not None:
        new = transform(text)
        if new != text or not link:
            with open(destination, "w", encoding="utf-8", newline="") as f:
                f.write(new)
            return
    if link and not os.stat(source).st_mode & 0o222:
        with contextlib.suppress(OSError):
            os.link(source, destination)
            return
    shutil.copyfile(source, destination)


class OutputCache:
    """
    Code runs filed under the hash of their inputs, in a directory that may be shared.

    Each entry is a directory named by its key, under a subdirectory of the key's first two characters, holding the
    output files (with the run's name taken out of their names and their text) and the manifest. ``seeds`` are caches
    read when an entry is not in this one, and never written.

    Parameters
    ----------
    root : path
        The cache's own directory, where it files and evicts.
    seeds : sequence of paths
        Caches read, in order, when an entry is not in ``root``; never written or evicted from.
    maxBytes : float, optional
        The most the cache holds, in bytes on disk; 0 for no cap. :py:func:`defaultMaxBytes` if not given.
    minFreeBytes : float, optional
        The free space, in bytes, that filing an entry must leave on the cache's filesystem; 0 for no floor.
        :py:func:`defaultMinFreeBytes` if not given.
    """

    def __init__(
        self,
        root: PathLike,
        seeds: Sequence[PathLike] = (),
        maxBytes: float | None = None,
        minFreeBytes: float | None = None,
    ):
        self.root = os.path.abspath(root)
        self.seeds = [os.path.abspath(s) for s in seeds if os.path.abspath(s) != os.path.abspath(root)]
        self.maxBytes = defaultMaxBytes() if maxBytes is None else float(maxBytes)
        self.minFreeBytes = defaultMinFreeBytes() if minFreeBytes is None else float(minFreeBytes)
        self._measured: tuple[float, float] | None = None  # (when, bytes): the last measured size, with filings since

    def __repr__(self):
        return f"<OutputCache {self.root}" + (f" seeded from {', '.join(self.seeds)}>" if self.seeds else ">")

    def _equivalents(self) -> dict[str, str]:
        """The executables declared to compute the same as others, by digest; see :py:meth:`equate`."""
        path = os.path.join(self.root, EQUIVALENTS_NAME)
        try:
            stat = os.stat(path)
        except FileNotFoundError:
            return {}
        return _readEquivalents(path, stat.st_size, stat.st_mtime_ns)

    def codeDigest(self, executable: PathLike) -> str:
        """The identity of ``executable`` in keys: its digest, or that of the code it was declared the same as."""
        digest = fileDigest(executable)
        return self._equivalents().get(digest, digest)

    def equate(self, executable: PathLike, sameAs: PathLike) -> str:
        """
        Declare that ``executable`` computes the same outputs as ``sameAs``, so it finds the entries ``sameAs`` filed.

        For a rebuild whose outputs were compared and found byte-identical; nothing here checks that. The record is kept
        in the cache, so every user of the cache shares it. Chains resolve: a build declared the same as one that was
        itself declared the same as a third takes the third's identity. Entries filed under this build's own identity
        are no longer found by it. Returns the identity it takes.
        """
        identity = self.codeDigest(sameAs)
        new = fileDigest(executable)
        if new == identity:
            return identity
        # Builds already declared the same as this one follow it to its new identity.
        equivalents = {e: identity if other == new else other for e, other in self._equivalents().items()}
        equivalents[new] = identity
        os.makedirs(self.root, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=self.root, delete=False, suffix=".tmp") as scratch:
            json.dump(equivalents, scratch, indent=1, sort_keys=True)
        os.replace(scratch.name, os.path.join(self.root, EQUIVALENTS_NAME))
        runLog.info(f"{self}: {executable} now computes the same as {sameAs}")
        return identity

    def key(
        self,
        executable: PathLike,
        inputs: Sequence[PathLike] | Mapping[str, PathLike],
        outputs: Sequence = (),
        name: str | None = None,
        extra: dict | None = None,
    ) -> str:
        """
        The hash of everything that determines what a run would produce.

        Parameters
        ----------
        executable : path
            The code. Its contents are hashed, so the same binary anywhere is the same code.
        inputs : sequence or mapping
            The files the run reads: paths, named by their base names, or ``{name in the run: path}``.
        outputs : sequence
            What is asked of the run: output names, or anything JSON-serializable that describes them.
        name : str, optional
            The run's own name, left out of the key: out of every name in it, and out of the text of the input files
            whose name holds it as a whole word (the run's deck, not a library it reads).
        extra : dict, optional
            Anything else the outputs depend on that is not in a file. JSON-serializable.
        """
        if not isinstance(inputs, Mapping):
            inputs = {os.path.basename(path): path for path in inputs}
        files = {}
        for runName, path in sorted(inputs.items()):
            text = _text(path) if name and _pattern(name).search(runName) else None
            if text is not None:
                files[normalize(runName, name)] = hashlib.sha256(normalize(text, name).encode()).hexdigest()
            else:
                files[normalize(runName, name)] = fileDigest(path)
        parts = {
            "version": VERSION,
            "executable": self.codeDigest(executable),
            "inputs": files,
            "outputs": json.loads(normalize(json.dumps(list(outputs)), name)),
            "extra": extra or {},
        }
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def making(self, key: str) -> threading.Lock:
        """
        The lock to hold while checking for, making and filing the run under ``key``.

        Identical runs started side by side would all miss the cache and all run. Holding this lock from the check to
        the filing makes the later ones wait for the first and restore what it filed. Runs with different keys do not
        wait on each other. It covers the threads of this process, not other processes sharing the cache directory.
        """
        with _makingGuard:
            return _making.setdefault((self.root, key), threading.Lock())

    def entry(self, key: str) -> str:
        """The directory of the entry filed under ``key`` in this cache (not a seed's)."""
        return os.path.join(self.root, key[:2], key)

    def _found(self, key: str) -> tuple[str, dict] | None:
        """The directory and manifest of the complete entry under ``key``: this cache's, else the first seed's."""
        for root in (self.root, *self.seeds):
            entry = os.path.join(root, key[:2], key)
            path = os.path.join(entry, MANIFEST_NAME)
            if not os.path.exists(path):
                continue
            try:
                with open(path) as f:
                    return entry, json.load(f)
            except (OSError, ValueError):
                continue
        return None

    def manifest(self, key: str) -> dict | None:
        """The manifest of the entry under ``key`` (here or in a seed), or None if there is no complete entry."""
        found = self._found(key)
        return None if found is None else found[1]

    def retrieve(self, key: str, destination: PathLike, name: str | None = None) -> list | None:
        """
        Copy the outputs filed under ``key`` into ``destination``, named for the asking run, and return their paths.

        None if there is no such entry, or if it is damaged (an output missing or not matching the manifest), in which
        case it is removed so that the next run files a good one. Also None if restoring it into ``destination`` fails
        -- an unwritable destination, or another process sharing the cache removing the entry mid-copy -- in which case
        the partial copies are undone and the entry is left intact for another run.
        """
        found = self._found(key)
        if found is None:
            return None
        entry, manifest = found
        seeded = not entry.startswith(self.root + os.sep)

        # held shared from the check to the last copy, so no eviction (here, or by the seed's owner) takes it meanwhile
        with _lockedEntry(entry, exclusive=False) as held:
            if held is None:  # evicted since it was found
                return None
            return self._restore(entry, manifest, seeded, destination, name)

    def _restore(
        self, entry: str, manifest: dict, seeded: bool, destination: PathLike, name: str | None
    ) -> list | None:
        """:py:meth:`retrieve`'s check and copy of an entry it holds locked."""
        # check every stored output before touching the destination: only a problem with the entry
        # itself (a file missing or not matching its digest) means it is damaged and should be removed
        try:
            for stored, digest in manifest["outputs"].items():
                if fileDigest(os.path.join(entry, stored)) != digest:
                    raise ValueError(f"{stored} does not match the manifest")
        except (OSError, ValueError) as error:
            if seeded:  # a seed is read, never written: a miss here
                runLog.warning(f"Not using the damaged seed cache entry {entry}: {error}")
                return None
            runLog.warning(f"Removing the damaged cache entry {entry}: {error}")
            shutil.rmtree(entry, ignore_errors=True)
            return None

        # the entry is good, so restore it into the destination (creating it if needed). A failure here is not
        # the cache's fault, so undo the partial copies and report no result rather than raising; the entry itself
        # is left for another run (a concurrent removal has already taken it, and an unwritable destination says
        # nothing about the entry's health).
        filedLength = _filedLength(manifest)
        restored, kept, ordered = [], [], []
        try:
            os.makedirs(destination, exist_ok=True)
            for stored in manifest["outputs"]:
                target = os.path.join(destination, denormalize(stored, name))
                source = os.path.join(entry, stored)
                ordered.append(target)
                if _sameFile(source, target):  # an earlier restore's link to this very output: nothing to copy
                    kept.append(target)
                    continue
                # record the target before copying, so a failure part-way through the write (disk
                # full, say) still removes the truncated file it left behind
                restored.append(target)
                _copy(os.path.join(entry, stored), target, lambda text: denormalize(text, name, filedLength), link=True)
        except NoRoom as error:
            runLog.info(f"Not restoring cache entry {entry} as {name}: {error}")
            for target in restored:
                with contextlib.suppress(OSError):
                    os.remove(target)
            return None
        except OSError as error:
            runLog.warning(f"Could not restore cache entry {entry} into {destination}: {error}")
            for target in restored:
                with contextlib.suppress(OSError):
                    os.remove(target)
            return None
        # the manifest's time is when the entry was last used, for prune (a seed is not written)
        if not seeded:
            with contextlib.suppress(OSError):
                os.utime(os.path.join(entry, MANIFEST_NAME))
        runLog.info(
            f"Restored {len(restored)} outputs from {entry}" + (f" ({len(kept)} already linked)" if kept else "")
        )
        return ordered

    def store(
        self, key: str, outputs: Sequence[PathLike], name: str | None = None, metadata: dict | None = None
    ) -> None:
        """
        File a run's ``outputs`` under ``key``. Outputs that do not exist are skipped, so the list may be greedy.

        An entry already there is kept: whoever filed it ran the same calculation. Room is made first
        (:py:meth:`makeRoom`); if there cannot be, the outputs are not filed.
        """
        if self.manifest(key) is not None:
            return
        entry = self.entry(key)
        incoming, _ = _footprint([str(p) for p in outputs])
        if not self.makeRoom(incoming, f"{key[:2]}/{key}"):
            return
        os.makedirs(os.path.dirname(entry), exist_ok=True)
        scratch = tempfile.mkdtemp(prefix=".incoming-", dir=os.path.dirname(entry))
        try:
            digests = {}
            for path in outputs:
                if not os.path.exists(path):
                    continue
                stored = normalize(os.path.basename(path), name)
                _copy(path, os.path.join(scratch, stored), lambda text: normalize(text, name))
                os.chmod(os.path.join(scratch, stored), READ_ONLY)
                digests[stored] = fileDigest(os.path.join(scratch, stored))
            manifest = {"outputs": digests, "stored": time.strftime("%Y-%m-%d %H:%M:%S"), **(metadata or {})}
            if name:
                manifest["nameLength"] = len(name)
            with open(os.path.join(scratch, MANIFEST_NAME), "w") as f:
                json.dump(manifest, f, indent=1)
            if os.path.isdir(entry):
                # What a writer that died before its manifest left behind; this replaces it.
                shutil.rmtree(entry, ignore_errors=True)
            os.rename(scratch, entry)
            runLog.info(f"Filed {len(digests)} outputs in {entry}")
        except OSError:
            # Another process filed the same run first; theirs is as good as this one.
            shutil.rmtree(scratch, ignore_errors=True)

    def _scan(self) -> list[_Entry]:
        """The complete entries of the cache's own directory, used least recently first."""
        found = []
        if not os.path.isdir(self.root):
            return found
        for shard in os.scandir(self.root):
            if not shard.is_dir() or shard.name.startswith("."):
                continue
            for entry in os.scandir(shard.path):
                # an entry still being filed (.incoming-) or being evicted (.evicting-) is not one
                if entry.name.startswith("."):
                    continue
                try:
                    used = os.stat(os.path.join(entry.path, MANIFEST_NAME)).st_mtime
                    files = [f.path for f in os.scandir(entry.path)]
                except OSError:  # not an entry, or one being filed or removed
                    continue
                found.append(_Entry(entry.path, used, *_footprint(files), files))
        return sorted(found, key=lambda e: e.used)

    def entries(self) -> list[tuple[str, float, int]]:
        """
        Every complete entry of the cache's own directory: its directory, when it was last filed or restored, and its
        size in bytes on disk, counting each inode once.
        """
        return [(e.path, e.used, e.size) for e in self._scan()]

    def size(self) -> tuple[int, int]:
        """
        The bytes on disk the cache's own entries take, each inode counted once, and the part of that removing them all
        would free (the rest is hard-linked from elsewhere, restored into run directories).
        """
        return _footprint([path for entry in self._scan() for path in entry.files])

    def _size(self, fresh: bool) -> float:
        """The cache's size on disk: measured now if ``fresh`` or not lately, else as measured plus filings since."""
        if fresh or self._measured is None or time.monotonic() - self._measured[0] > SIZE_TRUSTED_SECONDS:
            self._measured = (time.monotonic(), float(self.size()[0]))
        return self._measured[1]

    @contextlib.contextmanager
    def _roomLock(self) -> Iterator[None]:
        """Held while room is made: one process at a time decides what to evict, in this cache and on others."""
        os.makedirs(self.root, exist_ok=True)
        with _roomGuard:
            fd = os.open(os.path.join(self.root, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o666)
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _log(self, line: str) -> None:
        """Append a line to the cache's eviction log."""
        with contextlib.suppress(OSError), open(os.path.join(self.root, EVICTION_LOG_NAME), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {line}\n")

    def _evict(self, entry: _Entry, why: str) -> None:
        """
        Remove an entry, which the caller holds locked exclusively, and log it. It is renamed out of its place first,
        so a restore waiting for it, or starting, finds it gone, never half removed.
        """
        trash = os.path.join(os.path.dirname(entry.path), f".evicting-{os.path.basename(entry.path)}-{os.getpid()}")
        try:
            os.rename(entry.path, trash)
        except OSError:  # gone already
            return
        shutil.rmtree(trash, ignore_errors=True)
        relative = os.path.relpath(entry.path, self.root)
        used = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(entry.used))
        self._log(f"evicted {relative} size {entry.size} B freed {entry.freed} B last used {used} ({why})")
        runLog.extra(f"{self}: evicted {relative} ({entry.size / 1e6:.0f} MB, last used {used}; {why})")

    def makeRoom(self, incoming: int, label: str = "an entry") -> bool:
        """
        Make room to file ``incoming`` bytes: evict the entries used least recently, as needed, so that the cache with
        them stays within :py:attr:`maxBytes` and the filesystem keeps :py:attr:`minFreeBytes` free. Entries in use
        are passed over. Returns whether there is room; if there is not, nothing is evicted and the refusal is logged.

        The cap counts an entry's size on disk; the floor only what evicting it frees (not what is also linked from a
        run directory). Two entries filed at once from different processes may each see the same room, so the cap can
        be passed by what is filed in the meantime.
        """
        if not self.maxBytes and not self.minFreeBytes:
            return True
        with self._roomLock():
            over = self._size(fresh=False) + incoming - self.maxBytes if self.maxBytes else 0.0
            if over > 0:
                over = self._size(fresh=True) + incoming - self.maxBytes
            short = self.minFreeBytes + incoming - shutil.disk_usage(self.root).free if self.minFreeBytes else 0.0
            if over <= 0 and short <= 0:
                self._measured = (self._measured[0], self._measured[1] + incoming) if self._measured else None
                return True
            reasons = [
                f"cap {self.maxBytes / 1e9:g} GB" if over > 0 else "",
                f"floor {self.minFreeBytes / 1e9:g} GB free" if short > 0 else "",
            ]
            why = f"room for {label}, {incoming} B, under the " + " and the ".join(r for r in reasons if r)
            refusal = (
                f"not filed {label}, {incoming} B: no room under the cap {self.maxBytes / 1e9:g} GB and the floor "
                f"{self.minFreeBytes / 1e9:g} GB free ({max(over, 0) / 1e9:.2f} GB over the cap, "
                f"{max(short, 0) / 1e9:.2f} GB short of the floor before evicting the entries not in use)"
            )
            if not (self.maxBytes and incoming > self.maxBytes):
                with contextlib.ExitStack() as held:
                    chosen = []
                    for entry in self._scan():
                        if over <= 0 and short <= 0:
                            break
                        if not ((over > 0 and entry.size) or (short > 0 and entry.freed)):
                            continue  # evicting it would not help
                        if held.enter_context(_lockedEntry(entry.path, exclusive=True)) is None:
                            continue  # being restored, or gone
                        chosen.append(entry)
                        over -= entry.size
                        short -= entry.freed
                    if over <= 0 and short <= 0:
                        for entry in chosen:
                            self._evict(entry, why)
                        self._measured = None
                        return True
            self._log(refusal)
            runLog.warning(f"{self}: {refusal}")
            return False

    def prune(self, maxBytes: float) -> int:
        """
        Evict the entries used least recently until the cache holds at most ``maxBytes`` on disk; return the bytes
        evicted. Entries in use are kept, so the cache may stay above ``maxBytes``.
        """
        with self._roomLock():
            total = self.size()[0]
            removed = 0
            for entry in self._scan():
                if total - removed <= maxBytes:
                    break
                with _lockedEntry(entry.path, exclusive=True) as fd:
                    if fd is None:
                        continue
                    self._evict(entry, f"prune to {maxBytes / 1e9:g} GB")
                    removed += entry.size
            self._measured = None
        if removed:
            runLog.info(f"{self}: removed {removed / 1e6:.0f} MB of the entries used least recently")
        return removed


def _filedLength(manifest: dict) -> int | None:
    """
    The length of the name an entry was filed under: as its manifest records it, or, for an entry filed before
    manifests did, as its input was named (a code run's deck is named after the run).
    """
    if "nameLength" in manifest:
        return manifest["nameLength"]
    if "input" in manifest:
        return len(os.path.splitext(manifest["input"])[0])
    return None


def seal(root: PathLike) -> int:
    """Make the outputs of every entry in a cache read-only, so restores link them; return how many were changed."""
    changed = 0
    for shard in os.scandir(root):
        if not shard.is_dir() or shard.name.startswith("."):
            continue
        for entry in os.scandir(shard.path):
            if not os.path.exists(os.path.join(entry.path, MANIFEST_NAME)):
                continue
            for f in os.scandir(entry.path):
                if f.is_file(follow_symlinks=False) and f.name != MANIFEST_NAME and f.stat().st_mode & 0o222:
                    os.chmod(f.path, READ_ONLY)
                    changed += 1
    return changed


def fromLocation(location: str, maxGB: float | None = None, minFreeGB: float | None = None) -> OutputCache | None:
    """
    The cache of a location: its own directory, then read-only seeds, separated by ``os.pathsep``; or none. ``maxGB``
    and ``minFreeGB`` are its cap and floor (:py:class:`OutputCache`), the defaults if not given.
    """
    roots = [r for r in location.split(os.pathsep) if r]
    if not roots:
        return None
    return OutputCache(
        roots[0],
        seeds=roots[1:],
        maxBytes=None if maxGB is None else maxGB * 1e9,
        minFreeBytes=None if minFreeGB is None else minFreeGB * 1e9,
    )


def fromSettings(cs) -> OutputCache | None:
    """
    The cache a case uses: its ``outputCacheLocation``, else ``ARMI_OUTPUT_CACHE``, else none; with the cap
    ``outputCacheMaxGB`` and the floor ``outputCacheMinFreeGB`` where the case sets them.
    """
    return fromLocation(
        cs["outputCacheLocation"] or os.environ.get(ENVIRONMENT_VARIABLE, ""),
        maxGB=cs["outputCacheMaxGB"],
        minFreeGB=cs["outputCacheMinFreeGB"],
    )


def main(argv: Sequence[str] | None = None):
    """
    ``python -m armi.utils.outputCache equate <cache> <executable> <same as>``, ``prune <cache> <gigabytes>``,
    ``size <cache>`` or ``seal <cache>``.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="python -m armi.utils.outputCache", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    equate = commands.add_parser("equate", help="declare that a new executable computes the same as an old one")
    equate.add_argument("cache", help="the cache directory")
    equate.add_argument("executable", help="the new executable")
    equate.add_argument("sameAs", help="the executable whose entries it may use")
    prune = commands.add_parser("prune", help="remove the entries used least recently until the cache fits a size")
    prune.add_argument("cache", help="the cache directory")
    prune.add_argument("gigabytes", type=float, help="the most the cache may hold")
    sizing = commands.add_parser("size", help="the bytes on disk a cache takes, once per inode, and what it would free")
    sizing.add_argument("cache", help="the cache directory")
    sealing = commands.add_parser("seal", help="make every entry's outputs read-only, so restores link them")
    sealing.add_argument("cache", help="the cache directory")
    args = parser.parse_args(argv)
    if args.command == "seal":
        print(f"{seal(args.cache)} outputs made read-only in {args.cache}")
        return
    if args.command == "size":
        size, freed = OutputCache(args.cache).size()
        print(f"{args.cache}: {size / 1e9:.2f} GB on disk, {freed / 1e9:.2f} GB not linked from elsewhere")
        return
    if args.command == "prune":
        removed = OutputCache(args.cache).prune(args.gigabytes * 1e9)
        print(f"Removed {removed / 1e6:.0f} MB from {args.cache}")
        return
    identity = OutputCache(args.cache).equate(args.executable, args.sameAs)
    print(f"{args.executable} uses the entries of code {identity[:12]}")


if __name__ == "__main__":
    main()
