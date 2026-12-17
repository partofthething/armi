.. _launching-runs:

*************************
Launching long runs
*************************

A study that runs for hours on another machine should not depend on the terminal that started it, on the code it was
started from staying as it was, or on the machine having memory to spare. ARMI launches it, follows it, and keeps it
inside the machine's memory. Three pieces do this: **hosts** say where runs go, **frozen code** fixes what they run,
and **launches** start them and keep track of them.

.. graphviz::
   :caption: What one ``armi launch`` does.
   :align: center

   digraph launch {
     rankdir=LR; nodesep=0.35; ranksep=0.7;
     node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=11, fillcolor="#f2f2f2", color="#888888"];
     edge [fontname="Helvetica", fontsize=10, color="#555555"];

     subgraph cluster_here {
       label="this machine"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       repos  [label="armi, the app,\nits plugins\n(git working trees)"];
       inputs [label="inputs directory\n(what git sees)"];
       hostsf [label="hosts.yaml", shape=note, fillcolor="#fff7d6"];
       cache  [label="frozen code\n<repo>-<commit>"];
       repos -> cache [label="freeze"];
     }

     subgraph cluster_host {
       label="the host"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       code   [label="<root>/code/\n<repo>-<commit>"];
       dir    [label="<root>/launches/<name>/\nlaunch.json · inputs", fillcolor="#e3eefc"];
       runner [label="launcher\n(detached)", fillcolor="#e3eefc"];
       cmd    [label="the command\n(and every code it starts)", fillcolor="#dff3e3"];
       status [label="launch-status.json\nlaunch.log", shape=note, fillcolor="#fff7d6"];
       dir -> runner -> cmd;
       runner -> status [style=dashed];
       code -> cmd [label="PYTHONPATH", style=dashed];
     }

     hostsf -> dir [label="ssh · setup · env"];
     cache  -> code [label="rsync, once\nper commit"];
     inputs -> dir  [label="rsync"];
   }

.. note:: **Platform support.** A host that launches run on must be POSIX (Linux or macOS): the launcher detaches with
   ``setsid`` and stops a run through its process group. Launching from a machine needs ``bash``, ``ssh``, ``rsync``
   and ``git`` there; on Windows, launch from WSL. The memory guard reads Linux's ``/proc/meminfo``, or ``psutil``
   (the ``memprof`` extra) anywhere else, and does nothing with neither. Suites and :py:class:`~armi.cases.runners.LocalRunner`
   runs work on Windows too; there, without ``psutil``, a timed-out or stopped command is ended but codes it started
   may not be.

Hosts
=====

A hosts file (``ARMI_HOSTS``, or ``~/.config/armi/hosts.yaml``) names each machine once (see
:py:mod:`armi.cases.hosts`):

.. code-block:: yaml

   big-vm:
     address: me@compute.example.org
     sshOptions: [-F, ~/.ssh/compute]
     connect: refresh-my-ssh-certificate     # run before connecting, at most every connectEvery seconds
     root: /home/me/armi-runs                # launches and frozen code go under it
     setup: source ~/env.sh                  # bash run before every command there
     env: {OMP_NUM_THREADS: "1"}
     memoryFloorGB: 20                       # the memory guard's floor there
   workstation: {}                           # no address: this machine

``Host.runner()`` gives the :py:class:`~armi.cases.runners.SuiteRunner` for a host, so a suite can go there too.

Frozen code
===========

Before a launch starts, ARMI, the application, its plugins and any other repository named are copied at their commits
(:py:mod:`armi.cases.codeSnapshots`). Uncommitted changes to tracked files are included. Each copy is made once per
commit and shared by every launch that uses it. The launch's ``launch.json`` records every commit, so a result can
always be traced to the code that produced it, and editing the working tree here never reaches a run in progress.

Launches
========

.. code-block:: bash

   armi launch big-vm study-hzp --inputs models/study -- python study.py ~/runs/study hzp
   armi launch big-vm study-cycle --inputs models/study --after study-hzp -- python study.py ~/runs/study cycle
   armi launches big-vm                       # every launch there, with its state
   armi launches big-vm study-hzp --log 40    # one launch, and the end of its log
   armi launches big-vm study-hzp --wait      # wait for it to finish
   armi launches big-vm study-hzp --stop      # stop it and everything it started

Each launch keeps its state in a status file on the host, with a heartbeat and the memory left while it runs:

.. graphviz::
   :caption: The states of a launch.
   :align: center

   digraph states {
     rankdir=LR; nodesep=0.3;
     node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=11, color="#888888"];
     edge [fontname="Helvetica", fontsize=10, color="#555555"];
     waiting [fillcolor="#f2f2f2"];
     running [fillcolor="#e3eefc"];
     done    [fillcolor="#dff3e3"];
     failed  [fillcolor="#fbe0dc"];
     stopped [fillcolor="#eeeeee"];
     skipped [fillcolor="#eeeeee"];
     waiting -> running [label="every launch\nit is after is done"];
     waiting -> skipped [label="one of them\nfailed or stopped"];
     running -> done    [label="exit 0"];
     running -> failed  [label="exit ≠ 0"];
     running -> stopped [label="--stop"];
     waiting -> stopped [label="--stop"];
   }

``--after`` turns launches into chains and queues. A failure stops everything downstream of it and nothing else:

.. graphviz::
   :caption: A batch as launches: each design's case after the one before (so their memory never adds up), its
             reductions after its own cases, and the table last.
   :align: center

   digraph chain {
     rankdir=LR; nodesep=0.25; ranksep=0.5;
     node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=10, fillcolor="#dff3e3", color="#888888"];
     edge [color="#555555"];
     batch [label="batch\n(inputs)"];
     a1 [label="design A\ncase"]; a2 [label="design A\nrods out"]; a3 [label="design A\nreductions"];
     b1 [label="design B\ncase", fillcolor="#fbe0dc"]; b2 [label="design B\nrods out", fillcolor="#eeeeee"];
     b3 [label="design B\nreductions", fillcolor="#eeeeee"];
     table [label="table", fillcolor="#eeeeee"];
     batch -> a1 -> a2 -> a3; a1 -> a3;
     a1 -> b1 -> b2 -> b3; b1 -> b3;
     a3 -> table; b3 -> table;
   }

In the batch above, design B's case failed (red), so its rods-out case, its reductions and the table were skipped
(gray). Design A finished.

An ``inputs`` directory is copied into the launch's own directory, where the command runs by default, so later edits
here do not reach it. In a git working tree only what git sees is copied: the inputs and scripts, not the outputs of
runs made beside them. Environment values starting ``~/`` are under the home directory of the host.

The memory guard
================

Codes whose memory grows as they run (a depletion, say) can together outgrow a machine that held them all at the
start, and the kernel's out-of-memory killer then picks a victim, often the whole run. With a floor (the host's
``memoryFloorGB``, which reaches its launches as ``ARMI_MEMORY_FLOOR_GB``), every command a
:py:class:`~armi.cases.runners.LocalRunner` starts is watched instead:

.. graphviz::
   :caption: Below the floor, the youngest command (the one that loses least by starting over) stops and waits.
   :align: center

   digraph guard {
     rankdir=LR; nodesep=0.3;
     node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=11, color="#888888", fillcolor="#f2f2f2"];
     edge [fontname="Helvetica", fontsize=10, color="#555555"];
     queued  [label="queued"];
     running [label="running", fillcolor="#e3eefc"];
     evicted [label="stopped\n(with all it started)", fillcolor="#fff0d0"];
     finished [label="exit code", fillcolor="#dff3e3"];
     oom [label="OUT_OF_MEMORY", fillcolor="#fbe0dc"];
     queued -> running [label="available ≥ floor"];
     running -> finished;
     running -> evicted [label="available < floor\nand it is the youngest"];
     evicted -> running [label="available ≥ floor +\nwhat stopping it freed"];
     evicted -> oom [label="stopped too often"];
   }

The guard runs in every process with a floor, so it covers a study's lattice and core runs as well as the cases of a
suite. Without a floor it does nothing.
