"""Follow every run on the watch list from a terminal: ``armi runs`` (see :py:mod:`armi.cases.monitor`)."""

import json
import shutil

from armi.cli.entryPoint import EntryPoint

_MARKS = {
    "running": "▶",
    "waiting": "…",
    "building": "⚙",
    "done": "✓",
    "ok": "✓",
    "cached": "≡",
    "failed": "✗",
    "lost": "?",
    "stopped": "■",
    "timeout": "⧗",
    "skipped": "–",
    "refused": "⊘",
}


class RunsCommand(EntryPoint):
    """
    Show what runs on every machine you follow, as a tree: launches, their cases and code runs, with progress.

    ``armi runs`` shows what is going and what finished in the last day; ``armi runs watch HOST PATH`` adds a directory
    to follow (anyone's, read-only if it is someone else's), ``armi runs unwatch HOST PATH`` drops one.
    """

    name = "runs"

    def addOptions(self):
        self.parser.add_argument("action", nargs="?", default="show", choices=("show", "watch", "unwatch"))
        self.parser.add_argument("host", nargs="?", help="For watch/unwatch: a host of the hosts file, or user@host.")
        self.parser.add_argument("path", nargs="?", help="For watch/unwatch: the directory on that host.")
        self.parser.add_argument("--description", help="For watch: what the runs there are.")
        self.parser.add_argument("--owner", help="For watch: whose runs they are; someone else's are read-only.")
        self.parser.add_argument("--read-only", action="store_true", help="For watch: never stop anything there.")
        self.parser.add_argument("--all", action="store_true", help="Show groups that finished long ago too.")
        self.parser.add_argument("--runs", action="store_true", help="List every code run, not just running ones.")
        self.parser.add_argument("--json", action="store_true", help="Print the whole snapshot as JSON.")

    def invoke(self):
        from armi.cases import monitor

        if self.args.action in ("watch", "unwatch"):
            if not (self.args.host and self.args.path):
                self.parser.error(f"{self.args.action} needs a host and a path")
            if self.args.action == "watch":
                monitor.addWatch(
                    self.args.host, self.args.path, self.args.description, self.args.owner, self.args.read_only
                )
                print(f"Following {self.args.host}:{self.args.path} ({monitor.runsFile()})")
            elif not monitor.removeWatch(self.args.host, self.args.path):
                print(f"{self.args.host}:{self.args.path} was not on the watch list")
                return 1
            return 0

        snapshot = monitor.Monitor().snapshot(everything=self.args.all)
        if self.args.json:
            print(json.dumps(snapshot, indent=1))
            return 0
        width = shutil.get_terminal_size((120, 40)).columns
        for line in render(snapshot, allRuns=self.args.runs):
            print(line[:width])
        return 0


def _bar(fraction, width=16) -> str:
    if fraction is None:
        return " " * width
    full = round(max(0.0, min(1.0, fraction)) * width)
    return "█" * full + "░" * (width - full)


def _step(step: dict) -> str:
    """A launch's steps: those done, then the one going, with how far it has got if it says."""
    done = [f"✓ {past['title']}" for past in step.get("history") or []]
    text = f"▶ {step['title']}"
    if step.get("total"):
        text += f"  {_bar((step.get('done') or 0) / step['total'], 10)} {step.get('done') or 0}/{step['total']}"
    if step.get("detail"):
        text += f"  {step['detail']}"
    return "  ".join([*done[-3:], text])


def _counts(states: dict) -> str:
    order = (
        "running",
        "building",
        "waiting",
        "done",
        "ok",
        "cached",
        "failed",
        "lost",
        "stopped",
        "timeout",
        "skipped",
        "refused",
    )
    return " ".join(f"{_MARKS.get(s, s)}{states[s]}" for s in order if states.get(s))


def render(snapshot: dict, allRuns: bool = False) -> list[str]:
    """The snapshot as lines of text."""
    lines = []
    for machine in snapshot["machines"]:
        info = machine.get("machine") or {}
        head = f"■ {machine['name']}"
        if machine.get("error"):
            head += f"  unreachable: {machine['error']}"
        elif info:
            head += f"  load {info.get('load') or 0:.0f}/{info.get('cpus')}"
            if info.get("memAvailableGB") is not None:
                head += f", {info['memAvailableGB']:.0f} of {info.get('memTotalGB', 0):.0f} GB free"
        entries = [e for e in machine["entries"] if e["groups"] or e.get("error") or e.get("hidden")]
        if not entries and not machine.get("error"):
            continue
        lines.append(head)
        for entry in entries:
            label = entry["path"] + (f"  ({entry['owner']})" if entry.get("owner") else "")
            if entry.get("description"):
                label += f"  {entry['description']}"
            lines.append(f"  {label}" + (f"  — {entry['error']}" if entry.get("error") else ""))
            for group in entry["groups"]:
                lines += _group(group, "    ", allRuns)
            if entry.get("hidden"):
                lines.append(f"    ({entry['hidden']} finished more than a day ago; --all shows them)")
    return lines


def _group(group, indent, allRuns) -> list[str]:
    tree = group.get("tree")
    rollup = (tree or {}).get("rollup") or {}
    head = f"{indent}{group['name']}"
    if rollup.get("runs"):
        head += f"  {_bar(rollup.get('fraction'))} {_counts(rollup['states'])}"
    lines = [head]
    for launch in group.get("launches") or []:
        text = f"{indent}  {_MARKS.get(launch.get('state'), '·')} {launch['name']}  {launch.get('state')}"
        if launch.get("description"):
            text += f"  {launch['description']}"
        lines.append(text)
        if launch.get("state") in ("running", "waiting") and launch.get("step"):
            lines.append(f"{indent}      {_step(launch['step'])}")
    if tree:
        lines += _node(tree, indent + "  ", allRuns, top=True)
    return lines


def _node(node, indent, allRuns, top=False) -> list[str]:
    lines = []
    deeper = indent
    if not top or node.get("case") or node.get("runs"):
        rollup = node["rollup"]
        case = node.get("case")
        text = f"{indent}{node['name']}/"
        if case:
            text = (
                f"{indent}{_MARKS.get(case.get('state'), '·')} {case.get('title') or node['name']}  {case.get('state')}"
            )
            if case.get("description"):
                text += f"  {case['description']}"
        if rollup.get("runs"):
            text += f"  {_bar(rollup.get('fraction'), 12)} {_counts(rollup['states'])}"
        lines.append(text)
        deeper = indent + "  "
    for run in node.get("runs") or []:
        if not allRuns and run.get("state") != "running":
            continue
        text = f"{deeper}{_MARKS.get(run.get('state'), '·')} {run['name']}  {run.get('code', '')}"
        if run.get("total"):
            text += f"  {run.get('done') or 0}/{run['total']}"
        if run.get("detail"):
            text += f"  {run['detail']}"
        lines.append(text)
    for child in node.get("children") or []:
        lines += _node(child, deeper, allRuns)
    return lines
