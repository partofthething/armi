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


class TestOutputCache(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectoryChanger()
        self.td.__enter__()
        self.cache = OutputCache("cache")
        self.code = write("code.exe", "a stand-in executable")
        self.library = write("library.dat", "cross sections")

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
