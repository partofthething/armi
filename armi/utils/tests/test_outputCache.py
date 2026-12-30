# Copyright 2022 TerraPower, LLC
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
"""Tests of the cache of external code runs."""

import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from armi import settings
from armi.utils import outputCache
from armi.utils.directoryChangers import TemporaryDirectoryChanger
from armi.utils.outputCache import NAME, OutputCache, denormalize, normalize


def write(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    return os.path.abspath(path)


class TestHostDigests(unittest.TestCase):
    """A file's digest is taken once per machine: a later process reads it from the machine's record."""

    def setUp(self):
        self.td = TemporaryDirectoryChanger()
        self.td.__enter__()
        self.addCleanup(self.td.__exit__, None, None, None)
        environment = mock.patch.dict(os.environ, {outputCache.DIGEST_CACHE_VARIABLE: os.path.abspath("digests")})
        environment.start()
        self.addCleanup(environment.stop)
        outputCache._digest.cache_clear()
        self.addCleanup(outputCache._digest.cache_clear)

    def test_aSecondProcessReadsTheDigestAndARewriteHashesAgain(self):
        path = write("big.out", "a large output")
        first = outputCache.fileDigest(path)
        outputCache._digest.cache_clear()  # another process, in effect
        with mock.patch.object(outputCache.hashlib, "sha256", wraps=outputCache.hashlib.sha256) as sha:
            self.assertEqual(outputCache.fileDigest(path), first)
            self.assertFalse([c for c in sha.call_args_list if c.args == ()])  # no file hashed
        os.remove(path)
        write(path, "another output")  # a new file at the same path
        outputCache._digest.cache_clear()
        self.assertNotEqual(outputCache.fileDigest(path), first)

    def test_offWithAnEmptyCache(self):
        with mock.patch.dict(os.environ, {outputCache.DIGEST_CACHE_VARIABLE: ""}):
            outputCache.fileDigest(write("small.out", "x"))
        self.assertFalse(os.path.exists("digests"))


class TestOutputCache(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectoryChanger()
        self.td.__enter__()
        # these tests are not about the free-space floor, which a small test disk would be under
        self.environment = mock.patch.dict(
            os.environ,
            {outputCache.MIN_FREE_GB_VARIABLE: "0", outputCache.DIGEST_CACHE_VARIABLE: os.path.abspath("digests")},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.cache = OutputCache("cache")
        self.code = write("code.exe", "a stand-in executable")
        self.library = write("library.dat", "cross sections")

    def test_aSecondRestoreKeepsTheLinksTheFirstMade(self):
        out = write("run/deck.out", "binary-like output without the name")
        key = self.cache.key(self.code, {"library": self.library}, outputs=["deck.out"])
        self.cache.store(key, [out])
        first = self.cache.retrieve(key, "again")
        stat = os.stat(first[0])
        with mock.patch.object(outputCache, "_copy", side_effect=AssertionError("copied again")):
            second = self.cache.retrieve(key, "again")
        self.assertEqual(second, first)
        self.assertEqual(os.stat(second[0]).st_ino, stat.st_ino)

    def tearDown(self):
        self.td.__exit__(None, None, None)

    def run_(self, directory, name, deck="lattice\n", produce=True):
        """A run of ``name`` in ``directory``: key it, restore it, or 'run' it (write its output) and file it."""
        deckPath = write(f"{directory}/{name}.inp", f"* {name}\n{deck}FILE './{name}.out'\n")
        inputs = {f"{name}.inp": deckPath, "library": self.library}
        key = self.cache.key(self.code, inputs, outputs=[f"{name}.out"], name=name)
        restored = self.cache.retrieve(key, directory, name=name)
        if restored is not None:
            return key, "restored"
        if produce:
            output = write(f"{directory}/{name}.out", f"results of {name}\n")
            self.cache.store(key, [output, f"{directory}/never-made.txt"], name=name)
        return key, "ran"

    def test_aRunIsRestoredTheSecondTime(self):
        key, first = self.run_("a", "p24")
        _, second = self.run_("b", "p24")
        self.assertEqual((first, second), ("ran", "restored"))
        with open("b/p24.out") as f:
            self.assertEqual(f.read(), "results of p24\n")
        self.assertEqual(list(self.cache.manifest(key)["outputs"]), [f"{NAME}.out"])

    def test_theSameRunUnderAnotherNameIsTheSameEntry(self):
        self.run_("a", "e450-b24x2-r")
        _, how = self.run_("b", "e450-b16x2-r")
        self.assertEqual(how, "restored")
        with open("b/e450-b16x2-r.out") as f:
            self.assertEqual(f.read(), "results of e450-b16x2-r\n")

    def test_aNameOfAnotherLengthIsTheSameEntry(self):
        first, _ = self.run_("a", "p24")
        second, how = self.run_("b", "e450-b24x2-r")
        self.assertEqual(first, second)
        self.assertEqual(how, "restored")
        with open("b/e450-b24x2-r.out") as f:
            self.assertEqual(f.read(), "results of e450-b24x2-r\n")

    def test_aFixedWidthRecordKeepsItsWidthUnderALongerName(self):
        # the record pads the name out to its declared width, here 32 characters; another name
        # takes the difference out of the padding, and a line's later fields stay in their columns
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        record = f"{'lattice p24':<32}\n{'FILE p24.out':<40}0032\n"
        self.cache.store(key, [write("a/p24.res", record)], name="p24")
        (restored,) = self.cache.retrieve(key, "b", name="e450-b24x2-r")
        with open(restored) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], f"{'lattice e450-b24x2-r':<32}")
        self.assertEqual(lines[1], f"{'FILE e450-b24x2-r.out':<40}0032")
        (back,) = self.cache.retrieve(key, "c", name="p1")
        with open(back) as f:
            self.assertEqual(f.read().splitlines()[0], f"{'lattice p1':<32}")

    def test_theWidestPaddingTakesTheDifference(self):
        # a listing echoes a deck line, its line number in a column of its own past a wide gap
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        line = f"{'ECHO @@@ p24 REF 1  0.0':<60}0601\n"
        self.cache.store(key, [write("a/p24.res", line)], name="p24")
        (restored,) = self.cache.retrieve(key, "b", name="e450-b24x2-r")
        with open(restored) as f:
            self.assertEqual(f.read(), f"{'ECHO @@@ e450-b24x2-r REF 1  0.0':<60}0601\n")

    def test_aRecordTooShortForTheNameIsAMiss(self):
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        self.cache.store(key, [write("a/p24.res", "lattice p24   \n")], name="p24")
        self.assertIsNone(self.cache.retrieve(key, "b", name="e450-b24x2-r"))
        self.assertFalse(os.path.exists("b/e450-b24x2-r.res"))
        self.assertIsNotNone(self.cache.manifest(key), "the entry is good, only too narrow for this name")

    def test_anEntryFiledBeforeManifestsRecordedTheLengthUsesItsInput(self):
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        self.cache.store(key, [write("a/p24.res", f"{'lattice p24':<32}\n")], name="p24", metadata={"input": "p24.inp"})
        path = os.path.join(self.cache.entry(key), outputCache.MANIFEST_NAME)
        with open(path) as f:
            manifest = json.load(f)
        del manifest["nameLength"]
        with open(path, "w") as f:
            json.dump(manifest, f)
        (restored,) = self.cache.retrieve(key, "b", name="e450-b24x2-r")
        with open(restored) as f:
            self.assertEqual(f.read(), f"{'lattice e450-b24x2-r':<32}\n")

    def test_anyInputChangeIsANewEntry(self):
        first, _ = self.run_("a", "p24")
        second, how = self.run_("b", "p24", deck="another lattice\n")
        self.assertNotEqual(first, second)
        self.assertEqual(how, "ran")
        write("library.dat", "other cross sections")
        third, _ = self.run_("c", "p24")
        self.assertNotIn(third, (first, second))

    def test_aRebuiltCodeIsANewEntry(self):
        self.run_("a", "p24")
        self.code = write("rebuilt.exe", "a faster stand-in executable")
        _, how = self.run_("b", "p24")
        self.assertEqual(how, "ran")

    def test_aCodeDeclaredTheSameFindsTheOldEntries(self):
        old = self.code
        first, _ = self.run_("a", "p24")
        self.code = write("rebuilt.exe", "a faster stand-in executable")
        self.cache.equate(self.code, old)
        second, how = self.run_("b", "p24")
        self.assertEqual((second, how), (first, "restored"))
        # Every user of the cache shares the declaration.
        self.assertEqual(OutputCache("cache").codeDigest(self.code), OutputCache("cache").codeDigest(old))

    def test_equivalentCodesChain(self):
        first = self.code
        key, _ = self.run_("a", "p24")
        self.code = write("second.exe", "a second build")
        self.cache.equate(self.code, first)
        self.code = write("third.exe", "a third build")
        self.cache.equate(self.code, "second.exe")
        self.assertEqual(self.run_("b", "p24"), (key, "restored"))

    def test_aCodeOthersFollowTakesItsNewIdentity(self):
        oldest = self.code
        key, _ = self.run_("a", "p24")
        write("second.exe", "a second build")
        write("third.exe", "a third build")
        self.cache.equate("third.exe", "second.exe")
        self.cache.equate("second.exe", oldest)
        self.code = "third.exe"
        self.assertEqual(self.run_("b", "p24"), (key, "restored"))

    def test_equateFromTheCommandLine(self):
        old = self.code
        key, _ = self.run_("a", "p24")
        self.code = write("rebuilt.exe", "a faster stand-in executable")
        with mock.patch("builtins.print"):
            outputCache.main(["equate", "cache", self.code, old])
        self.assertEqual(self.run_("b", "p24"), (key, "restored"))

    def test_pruneKeepsWhatWasUsedLast(self):
        keys = [self.run_("a", f"p{k}", deck=f"deck {k}\n")[0] for k in range(3)]
        for age, key in zip((300, 200, 100), keys):
            manifest = os.path.join(self.cache.entry(key), outputCache.MANIFEST_NAME)
            os.utime(manifest, (os.path.getmtime(manifest) - age,) * 2)
        self.assertEqual(self.run_("b", "p0", deck="deck 0\n")[1], "restored", "a restore is a use")
        sizes = {path: size for path, _, size in self.cache.entries()}
        self.assertEqual(len(sizes), 3)
        removed = self.cache.prune(sum(sizes.values()) - 1)
        self.assertEqual(removed, sizes[self.cache.entry(keys[1])])
        self.assertEqual([self.cache.manifest(k) is not None for k in keys], [True, False, True])
        with mock.patch("builtins.print"):
            outputCache.main(["prune", "cache", "0"])
        self.assertEqual(self.cache.entries(), [])
        self.assertEqual(OutputCache("nowhere").prune(0), 0)

    def test_aDamagedEntryIsRemoved(self):
        key, _ = self.run_("a", "p24")
        stored = os.path.join(self.cache.entry(key), f"{NAME}.out")
        os.chmod(stored, 0o644)
        write(stored, "tampered")
        self.assertIsNone(self.cache.retrieve(key, "b", name="p24"))
        self.assertFalse(os.path.exists(self.cache.entry(key)))

    def test_aFailedRestoreKeepsTheEntryAndCleansUp(self):
        # a copy that fails part-way through the write (a full disk, a shared-cache peer removing
        # the entry) must not raise into the run, must not delete the still-good entry, and must
        # not leave the truncated file it was writing behind
        key, _ = self.run_("a", "p24")
        entry = self.cache.entry(key)

        def failingCopy(source, destination, transform, link=False):
            with open(destination, "w") as f:
                f.write("trunc")
            raise OSError("disk full")

        with mock.patch.object(outputCache, "_copy", side_effect=failingCopy):
            self.assertIsNone(self.cache.retrieve(key, "b", name="p24"))
        self.assertTrue(os.path.exists(entry), "a failed restore is not entry damage: keep the entry")
        self.assertFalse(os.path.exists("b/p24.out"), "the partial copy must be cleaned up")

    def test_anEntryWithoutAManifestIsNotAnEntry(self):
        key, _ = self.run_("a", "p24", produce=False)
        os.makedirs(self.cache.entry(key))
        self.assertIsNone(self.cache.manifest(key))
        _, how = self.run_("b", "p24")
        self.assertEqual(how, "ran")
        self.assertIsNotNone(self.cache.manifest(key))

    def test_binaryOutputsAreCopiedAsTheyAre(self):
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        blob = os.path.abspath("a/p24.bin")
        with open(blob, "wb") as f:
            f.write(b"\xff\xfe p24 \x00")
        self.cache.store(key, [blob], name="p24")
        (restored,) = self.cache.retrieve(key, ".", name="b12")
        self.assertEqual(os.path.basename(restored), "b12.bin")
        with open(restored, "rb") as f:
            self.assertEqual(f.read(), b"\xff\xfe p24 \x00")

    def test_theNameIsAWholeWord(self):
        text = "refl reflector ./refl.out refl-2 REFL"
        self.assertEqual(normalize(text, "refl"), f"{NAME} reflector ./{NAME}.out refl-2 REFL")
        self.assertEqual(denormalize(normalize(text, "refl"), "r1"), "r1 reflector ./r1.out refl-2 REFL")
        self.assertEqual(normalize(text, None), text)

    def test_filedOutputsAreReadOnly(self):
        key, _ = self.run_("a", "p24")
        stored = os.path.join(self.cache.entry(key), f"{NAME}.out")
        self.assertFalse(os.stat(stored).st_mode & 0o222)

    def test_anUnchangedOutputIsRestoredAsALink(self):
        deck = write("a/p24.inp", "deck")
        key = self.cache.key(self.code, [deck], name="p24")
        flux = write("a/flux.txt", "no name in here\n")
        named = write("a/p24.out", "results of p24\n")
        self.cache.store(key, [flux, named], name="p24")
        restored = {os.path.basename(p): p for p in self.cache.retrieve(key, "b", name="b12")}
        stored = os.path.join(self.cache.entry(key), "flux.txt")
        self.assertTrue(os.path.samefile(restored["flux.txt"], stored), "unchanged: a link to the entry")
        self.assertFalse(os.path.samefile(restored["b12.out"], os.path.join(self.cache.entry(key), f"{NAME}.out")))
        with open(restored["b12.out"]) as f:
            self.assertEqual(f.read(), "results of b12\n")
        with self.assertRaises(PermissionError):
            write(restored["flux.txt"], "written through")

    def test_aRestoreReplacesAReadOnlyLinkLeftByAnEarlierOne(self):
        # a state solved again in the same directory (a second pass of an iteration) restores over the links the
        # first restore left; writing into them fails, and a failed restore would remove them
        first = self.cache.key(self.code, [write("a/p24.inp", "deck 1")], name="p24")
        self.cache.store(first, [write("a/flux.txt", "pass 1\n")], name="p24")
        second = self.cache.key(self.code, [write("a/p24.inp", "deck 2")], name="p24")
        self.cache.store(second, [write("a/flux.txt", "pass 2\n")], name="p24")
        self.cache.retrieve(first, "b", name="p24")
        (restored,) = self.cache.retrieve(second, "b", name="p24")
        with open(restored) as f:
            self.assertEqual(f.read(), "pass 2\n")
        self.assertTrue(os.path.samefile(restored, os.path.join(self.cache.entry(second), "flux.txt")))

    def test_aWritableEntryIsCopiedNotLinked(self):
        key = self.cache.key(self.code, [write("a/p24.inp", "deck")], name="p24")
        self.cache.store(key, [write("a/flux.txt", "no name in here\n")], name="p24")
        stored = os.path.join(self.cache.entry(key), "flux.txt")
        os.chmod(stored, 0o644)  # as entries were filed before outputs were read-only
        (restored,) = self.cache.retrieve(key, "b", name="p24")
        self.assertFalse(os.path.samefile(restored, stored))
        self.assertEqual(outputCache.seal(self.cache.root), 1)
        (restored,) = self.cache.retrieve(key, "c", name="p24")
        self.assertTrue(os.path.samefile(restored, stored))

    def test_aSeedIsReadAndNeverWritten(self):
        key, _ = self.run_("a", "p24")
        seeded = OutputCache("own", seeds=[self.cache.root])
        self.assertIsNotNone(seeded.manifest(key))
        self.assertIsNotNone(seeded.retrieve(key, "b", name="p24"))
        seeded.store(key, [write("b/p24.out", "again")], name="p24")
        self.assertFalse(os.path.exists(seeded.entry(key)), "already in a seed: not filed again")
        other = seeded.key(self.code, [write("b/b12.inp", "other")], name="b12")
        seeded.store(other, [write("b/b12.out", "new")], name="b12")
        self.assertTrue(os.path.exists(seeded.entry(other)))
        self.assertFalse(os.path.exists(self.cache.entry(other)), "new entries go to the cache's own directory")

    def test_aDamagedSeedEntryIsAMissAndKept(self):
        key, _ = self.run_("a", "p24")
        stored = os.path.join(self.cache.entry(key), f"{NAME}.out")
        os.chmod(stored, 0o644)
        write(stored, "tampered")
        seeded = OutputCache("own", seeds=[self.cache.root])
        self.assertIsNone(seeded.retrieve(key, "b", name="p24"))
        self.assertTrue(os.path.exists(self.cache.entry(key)))

    def test_fromLocationNamesSeedsAfterTheCache(self):
        cache = outputCache.fromLocation(os.pathsep.join(["/run/cache", "/seed/one", "/seed/two"]))
        self.assertEqual((cache.root, cache.seeds), ("/run/cache", ["/seed/one", "/seed/two"]))
        self.assertIsNone(outputCache.fromLocation(""))

    def test_fromSettings(self):
        cs = settings.Settings()
        with mock.patch.dict(os.environ, {outputCache.ENVIRONMENT_VARIABLE: ""}):
            self.assertIsNone(outputCache.fromSettings(cs))
        with mock.patch.dict(os.environ, {outputCache.ENVIRONMENT_VARIABLE: "/machine/cache"}):
            self.assertEqual(outputCache.fromSettings(cs).root, "/machine/cache")
            here = cs.modified(newSettings={"outputCacheLocation": "/case/cache"})
            self.assertEqual(outputCache.fromSettings(here).root, "/case/cache")

    def test_fromSettingsSetsTheCapAndTheFloor(self):
        cs = settings.Settings().modified(newSettings={"outputCacheLocation": "/case/cache"})
        with mock.patch.dict(os.environ, {outputCache.MAX_GB_VARIABLE: "", outputCache.MIN_FREE_GB_VARIABLE: ""}):
            cache = outputCache.fromSettings(cs)
            self.assertEqual(cache.maxBytes, outputCache.DEFAULT_MAX_GB * 1e9)
            self.assertEqual(cache.minFreeBytes, outputCache.DEFAULT_MIN_FREE_GB * 1e9)
            self.assertEqual(outputCache.DEFAULT_MIN_FREE_GB, 50.0)
        with mock.patch.dict(os.environ, {outputCache.MIN_FREE_GB_VARIABLE: "", "ARMI_MIN_FREE_GB": "300"}):
            cache = outputCache.fromSettings(cs)
            self.assertEqual(cache.minFreeBytes, 50e9, "not the launch disk guard's floor")
        with mock.patch.dict(os.environ, {outputCache.MAX_GB_VARIABLE: "20", outputCache.MIN_FREE_GB_VARIABLE: "5"}):
            cache = outputCache.fromSettings(cs)
            self.assertEqual((cache.maxBytes, cache.minFreeBytes), (20e9, 5e9))
            capped = cs.modified(newSettings={"outputCacheMaxGB": 1.5, "outputCacheMinFreeGB": 0.0})
            cache = outputCache.fromSettings(capped)
            self.assertEqual((cache.maxBytes, cache.minFreeBytes), (1.5e9, 0.0), "the case's settings come first")


class TestCacheBounds(unittest.TestCase):
    """The cap, the free-space floor and what eviction leaves alone."""

    def setUp(self):
        self.td = TemporaryDirectoryChanger()
        self.td.__enter__()
        self.addCleanup(self.td.__exit__, None, None, None)
        self.code = write("code.exe", "a stand-in executable")
        self.block = os.statvfs(".").f_frsize if hasattr(os, "statvfs") else 4096

    def file(self, cache, label, size=None):
        """File an entry of one binary output of ``size`` bytes (a block by default) for ``label``; return its key."""
        key = cache.key(self.code, [write(f"runs/{label}.inp", label)])
        output = os.path.abspath(f"runs/{label}.bin")
        with open(output, "wb") as f:
            f.write(b"\xff" * (size or self.block))
        cache.store(key, [output])
        return key

    def age(self, cache, key, seconds):
        """Make an entry look last used ``seconds`` earlier than it was."""
        manifest = os.path.join(cache.entry(key), outputCache.MANIFEST_NAME)
        os.utime(manifest, (os.path.getmtime(manifest) - seconds,) * 2)

    def filed(self, cache, keys):
        return [cache.manifest(key) is not None for key in keys]

    def evictions(self, cache):
        path = os.path.join(cache.root, outputCache.EVICTION_LOG_NAME)
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def test_theCapEvictsTheLeastRecentlyUsed(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        keys = [self.file(cache, f"p{k}") for k in range(3)]
        entrySize = cache.entries()[0][2]
        for key, seconds in zip(keys, (300, 200, 100)):
            self.age(cache, key, seconds)
        self.assertIsNotNone(cache.retrieve(keys[0], "restored"), "a restore is a use")

        capped = OutputCache("cache", maxBytes=3 * entrySize, minFreeBytes=0)
        new = self.file(capped, "p3")
        self.assertEqual(self.filed(capped, [*keys, new]), [True, False, True, True], "p1 was used least recently")
        (line,) = self.evictions(capped)
        self.assertIn(f"evicted {keys[1][:2]}/{keys[1]} size {entrySize} B", line)
        self.assertIn("last used", line)
        self.assertIn("cap", line)
        self.assertLessEqual(capped.size()[0], 3 * entrySize)

        self.file(capped, "big", size=4 * entrySize)
        self.assertEqual(len(capped.entries()), 3, "bigger than the cap: refused, and nothing evicted for it")
        self.assertIn("not filed", self.evictions(capped)[-1])

    def test_theFloorEvictsAndRefusesOnlyWhenEvictionCannotMakeRoom(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        keys = [self.file(cache, f"p{k}") for k in range(3)]
        for key, seconds in zip(keys, (300, 200, 100)):
            self.age(cache, key, seconds)
        entrySize = cache.entries()[0][2]
        floor = 10 * entrySize
        floored = OutputCache("cache", maxBytes=0, minFreeBytes=floor)

        def disk(free):
            return mock.patch.object(
                outputCache.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(0, 0, free)
            )

        # filing one more block would leave one block under the floor: the oldest entry goes, and the new one is filed
        with disk(floor):
            new = self.file(floored, "p3", size=entrySize)
        self.assertEqual(self.filed(floored, [*keys, new]), [False, True, True, True])
        self.assertIn("floor", self.evictions(floored)[-1])
        # with more to free than the cache holds, nothing is evicted and nothing filed
        with disk(floor - 10 * entrySize):
            refused = self.file(floored, "p4", size=entrySize)
        self.assertEqual(self.filed(floored, [*keys, new, refused]), [False, True, True, True, False])
        self.assertIn("not filed", self.evictions(floored)[-1])

    @unittest.skipIf(outputCache.fcntl is None, "in-use entries are known by flock locks")
    def test_anEntryInUseIsNotEvicted(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        keys = [self.file(cache, f"p{k}") for k in range(2)]
        for key, seconds in zip(keys, (200, 100)):
            self.age(cache, key, seconds)

        # another process restoring the oldest entry: its own lock on the entry, held as the cache is pruned
        with outputCache._lockedEntry(cache.entry(keys[0]), exclusive=False) as held:
            self.assertIsNotNone(held)
            cache.prune(0)
            self.assertEqual(self.filed(cache, keys), [True, False], "in use: kept, the other evicted instead")
        cache.prune(0)
        self.assertEqual(self.filed(cache, keys), [False, False], "evicted once nothing reads it")

        # an entry still being filed is not an entry yet, and not counted or evicted
        scratch = os.path.join(cache.root, "ab", ".incoming-x")
        os.makedirs(scratch)
        write(os.path.join(scratch, outputCache.MANIFEST_NAME), "{}")
        self.assertEqual(cache.entries(), [])
        cache.prune(0)
        self.assertTrue(os.path.exists(scratch))

    @unittest.skipIf(outputCache.fcntl is None, "in-use entries are known by flock locks")
    def test_anotherProcessRestoringHoldsItsEntry(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        key = self.file(cache, "p0")
        manifest = os.path.join(cache.entry(key), outputCache.MANIFEST_NAME)
        hold = "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDONLY); fcntl.flock(fd, fcntl.LOCK_SH); "
        hold += "print('held', flush=True); sys.stdin.read()"
        holder = subprocess.Popen([sys.executable, "-c", hold, manifest], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline().strip(), b"held")
            self.assertEqual(cache.prune(0), 0, "held by another process")
        finally:
            holder.stdin.close()
            holder.wait(timeout=60)
            holder.stdout.close()
        self.assertGreater(cache.prune(0), 0)

    @unittest.skipIf(outputCache.fcntl is None, "in-use entries are known by flock locks")
    def test_aRestoreHoldsItsEntryAgainstEviction(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        key = self.file(cache, "p0")
        copy = outputCache._copy

        def pruneWhileCopying(*args, **kwargs):
            self.assertEqual(cache.prune(0), 0, "the entry being restored is in use")
            return copy(*args, **kwargs)

        with mock.patch.object(outputCache, "_copy", side_effect=pruneWhileCopying):
            self.assertIsNotNone(cache.retrieve(key, "b"))
        self.assertIsNotNone(cache.manifest(key))

    def test_sizesCountEachInodeOnceAndFreedOnlyWhatHasNoOtherLink(self):
        cache = OutputCache("cache", maxBytes=0, minFreeBytes=0)
        linked, unlinked = self.file(cache, "p0"), self.file(cache, "p1")
        (restored,) = cache.retrieve(linked, "run")
        self.age(cache, linked, 200)
        self.age(cache, unlinked, 100)
        self.assertTrue(os.path.samefile(restored, os.path.join(cache.entry(linked), "p0.bin")))
        sizes = {path: size for path, _, size in cache.entries()}
        entrySize = sizes[cache.entry(unlinked)]
        output = outputCache._footprint([restored])[0]
        self.assertEqual(sizes[cache.entry(linked)], entrySize, "the cache holds a linked entry in full")
        self.assertEqual(cache.size(), (2 * entrySize, 2 * entrySize - output), "but removing it frees the rest only")

        # two links to one file count once
        data = write("data/a", "x" * self.block)
        os.link(data, "data/b")
        self.assertEqual(outputCache._footprint([data, "data/b"])[0], outputCache._footprint([data])[0])

        # the floor counts what evicting frees: the older, linked entry frees too little, so the next goes as well
        # (counting sizes, the linked entry alone would have seemed enough)
        floored = OutputCache("cache", maxBytes=0, minFreeBytes=entrySize)
        usage = shutil._ntuple_diskusage(0, 0, entrySize)
        with mock.patch.object(outputCache.shutil, "disk_usage", return_value=usage):
            new = self.file(floored, "p2", size=entrySize)
        self.assertEqual(self.filed(floored, [linked, unlinked, new]), [False, False, True])
        first, second = self.evictions(floored)
        self.assertIn(f"size {entrySize} B freed {entrySize - output} B", first)
        self.assertIn(f"size {entrySize} B freed {entrySize} B", second)
        with open(restored, "rb") as f:
            self.assertEqual(f.read(), b"\xff" * self.block, "the run's linked copy outlives the entry")

    def test_seedsAreNeverEvicted(self):
        seed = OutputCache("seed", maxBytes=0, minFreeBytes=0)
        seedKeys = [self.file(seed, f"s{k}") for k in range(2)]
        entrySize = seed.entries()[0][2]
        reader = OutputCache("own", seeds=[seed.root], maxBytes=entrySize, minFreeBytes=0)
        self.assertIsNotNone(reader.retrieve(seedKeys[0], "b"))
        own = [self.file(reader, f"p{k}") for k in range(3)]
        self.assertEqual(self.filed(seed, seedKeys), [True, True], "a run reading a seed never evicts from it")
        self.assertEqual(sum(self.filed(reader, own)), 1, "it evicts from its own directory")
        reader.prune(0)
        self.assertEqual(self.filed(seed, seedKeys), [True, True])
        self.assertEqual(self.evictions(seed), [])

    @unittest.skipIf(outputCache.fcntl is None, "in-use entries are known by flock locks")
    def test_aSeedsOwnerKeepsTheEntryAReaderRestores(self):
        seed = OutputCache("seed", maxBytes=0, minFreeBytes=0)
        seedKeys = [self.file(seed, f"s{k}") for k in range(2)]
        reader = OutputCache("own", seeds=[seed.root], maxBytes=0, minFreeBytes=0)
        copy = outputCache._copy

        def ownerPrunes(*args, **kwargs):
            seed.prune(0)
            return copy(*args, **kwargs)

        with mock.patch.object(outputCache, "_copy", side_effect=ownerPrunes):
            self.assertIsNotNone(reader.retrieve(seedKeys[1], "c"))
        self.assertEqual(self.filed(seed, seedKeys), [False, True])
