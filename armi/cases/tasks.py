"""
Tasks: what a case does when a :py:class:`~armi.cases.runners.SuiteRunner` runs it.

A task is a module-level function named ``"module:function"`` so a worker process (local, over SSH, or on a batch
system) can import it. It receives the case, loaded from its directory with the working directory set there, and the
directories of the cases it depends on::

    def summarize(case, dependencies: dict[str, str]) -> dict:
        ...
        return {"keff": 1.0012}

and returns a JSON-serializable dict of results. Scalars there land in
:py:meth:`~armi.cases.suite.CaseSuite.resultsTable`.

A task whose calculation failed raises; a task that has results to keep all the same (what the program it ran
printed before it stopped, say) raises :py:class:`TaskFailed` with them. Either way the case is recorded as failed,
is never served from the cache, and runs again next time.

A task need not run the whole operator loop. Screening sweeps usually want one cheap calculation per case (a single
state at zero burnup, say), and a task can do exactly that while reusing the case's settings and blueprints.
"""

import importlib
from collections.abc import Callable
from typing import Any

#: The task of a case with no task of its own: the full ARMI operator loop.
DEFAULT_TASK = "armi.cases.tasks:runOperator"


class TaskFailed(RuntimeError):
    """A task's calculation failed, with the results it has nonetheless: the case is recorded failed, with them."""

    def __init__(self, message: str, results: dict | None = None):
        super().__init__(message)
        self.results = results or {}


def runOperator(case, dependencies: dict[str, str]) -> dict:
    """Run the case's operator loop, as ``armi run`` would."""
    case.run()
    return {}


def resolve(spec: str) -> Callable:
    """The function a ``"module:function"`` spec names."""
    moduleName, _, functionName = spec.partition(":")
    if not functionName:
        raise ValueError(f"A task is named as 'module:function', not {spec!r}")
    target: Any = importlib.import_module(moduleName)
    for part in functionName.split("."):
        target = getattr(target, part)
    return target
