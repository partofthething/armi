"""Tests for the text tree of ``armi runs``."""

import unittest

from armi.cli import runs


class TestRender(unittest.TestCase):
    def test_aRunningLaunchShowsItsSteps(self):
        step = {
            "title": "core states",
            "done": 12,
            "total": 40,
            "detail": "rods out",
            "history": [{"title": "lattice"}],
        }
        launch = {"name": "study", "state": "running", "description": "The study", "step": step}
        group = {"name": "study", "launches": [launch], "tree": None}
        machine = {"name": "vm", "machine": {"load": 1, "cpus": 4}, "entries": [{"path": "/r", "groups": [group]}]}
        lines = runs.render({"machines": [machine]})
        stepLine = lines[lines.index(next(line for line in lines if "study  running" in line)) + 1]
        self.assertIn("✓ lattice", stepLine)
        self.assertIn("▶ core states", stepLine)
        self.assertIn("12/40  rods out", stepLine)

    def test_aFinishedLaunchDoesNotShowItsLastStep(self):
        launch = {"name": "study", "state": "done", "step": {"title": "core states", "history": []}}
        group = {"name": "study", "launches": [launch], "tree": None}
        machine = {"name": "vm", "machine": {}, "entries": [{"path": "/r", "groups": [group]}]}
        self.assertFalse(any("core states" in line for line in runs.render({"machines": [machine]})))
