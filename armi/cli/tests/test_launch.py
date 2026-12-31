"""Tests for the ``armi launch`` command line."""

import unittest

from armi.cli.launch import LaunchCommand


class TestLaunchOptions(unittest.TestCase):
    def parse(self, argv):
        command = LaunchCommand()
        command.addOptions()
        command.parse_args(argv)
        return command.args

    def test_repeatedOptionsTakeOneValueEachAndLeaveTheHostAndName(self):
        args = self.parse(
            ["--env", "A=1", "--env", "B=2", "--after", "first", "--repository", "/code/a", "--repository",
             "/code/b", "big-vm", "second", "--", "python", "run.py"]
        )  # fmt: skip
        self.assertEqual(args.env, ["A=1", "B=2"])
        self.assertEqual(args.after, ["first"])
        self.assertEqual(args.repository, ["/code/a", "/code/b"])
        self.assertEqual((args.host, args.launchName), ("big-vm", "second"))
        self.assertEqual([a for a in args.argv if a != "--"], ["python", "run.py"])

    def test_noRepeatedOptionMeansNone(self):
        args = self.parse(["big-vm", "only", "--", "true"])
        self.assertEqual((args.env, args.after, args.repository), ([], [], []))
        self.assertFalse(args.allow_dirty, "a dirty tree is refused unless allowed")

    def test_optionsAfterTheHostAndNameAreTheLaunchsNotTheCommands(self):
        """The documented order: host, name, options, then the command after --, its own options its."""
        args = self.parse(
            ["big-vm", "study-b7", "--inputs", "models/study", "--lock", "uv.lock", "--description", "why",
             "--", "python", "study.py", "--only", "a", "--workers", "2"]
        )  # fmt: skip
        self.assertEqual((args.host, args.launchName), ("big-vm", "study-b7"))
        self.assertEqual((args.inputs, args.lock, args.description), ("models/study", "uv.lock", "why"))
        self.assertEqual([a for a in args.argv if a != "--"], ["python", "study.py", "--only", "a", "--workers", "2"])
