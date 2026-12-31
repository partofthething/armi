.. _launching-runs:

*****************************
Running on other machines
*****************************

ARMI can send work off this machine in two different ways, and they combine:

* **A runner sends jobs, and this process waits for them.** A :py:class:`~armi.cases.runners.SuiteRunner` runs each
  case of a suite, or each code input of a calculation, wherever its backend runs things, and returns when they are
  done. :py:class:`~armi.cases.runners.LocalRunner` runs them here; :py:class:`~armi.cases.runners.SshRunner` copies
  each job's directory to another machine, runs it and copies it back; :py:class:`~armi.cases.runners.SlurmRunner`
  submits each job to a cluster's batch scheduler, whose compute nodes share this file system. The input editor's
  **Run…** targets are these three (:ref:`the input editor <armi-ui>`).
* **A launch sends the driver itself, and nothing here waits.** ``armi launch`` starts a whole study (a script, a
  suite, a run) on a host, detached, on frozen code, and it carries on with nobody connected. Its own runner then runs
  its jobs where it is.

.. list-table::
   :header-rows: 1
   :widths: 16 28 28 28

   * -
     - :py:class:`~armi.cases.runners.SshRunner`
     - :py:class:`~armi.cases.runners.SlurmRunner`
     - ``armi launch``
   * - What goes
     - each job's directory
     - each job, as a batch job (a job array for many)
     - the driver: the whole study
   * - Who waits
     - this process, connected throughout
     - this process (``sbatch --wait``), on the cluster
     - nobody: follow it by name with ``armi launches``
   * - Queueing and resources
     - ``maxWorkers`` at once
     - the scheduler's: cores, memory, wall time, priority
     - ``--after`` chains; the host's memory guard
   * - Code it runs
     - what the host imports
     - what the nodes import
     - frozen copies, recorded with the results
   * - Suits
     - a few jobs to one machine from a session you keep open
     - many jobs on a cluster
     - hours-long studies on a machine without a scheduler, or a driver for a cluster

A batch scheduler already queues work, detaches it and enforces its resources, so on a cluster Slurm does for the jobs
what a launch does for a plain machine. The two meet at the driver: launch it onto the cluster's login node, and give
its suites a :py:class:`~armi.cases.runners.SlurmRunner`, so the driver is detached and frozen and its jobs go through
the queue. (Where a cluster frowns on long processes on its login nodes, submit the driver as a batch job of its own
instead.)

.. graphviz::
   :caption: Runners send jobs; a launch sends the driver that sends them.
   :align: center

   digraph routes {
     rankdir=LR; nodesep=0.3; ranksep=0.6; compound=true;
     node [shape=box, style="rounded,filled", fontname="Helvetica", fontsize=10, fillcolor="#f2f2f2", color="#888888"];
     edge [fontname="Helvetica", fontsize=9, color="#555555"];
     subgraph cluster_here {
       label="this machine"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       you [label="a session\n(script, input editor)", fillcolor="#e3eefc"];
       local [label="LocalRunner\njobs"];
     }
     subgraph cluster_ssh {
       label="a machine over ssh"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       sshjobs [label="SshRunner\njobs"];
     }
     subgraph cluster_hpc {
       label="a cluster"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       slurmjobs [label="SlurmRunner\njobs (compute nodes)"];
     }
     subgraph cluster_host {
       label="a launch host"; fontname="Helvetica"; color="#bbbbbb"; style=rounded;
       driver [label="the driver\n(detached, frozen)", fillcolor="#dff3e3"];
       hostjobs [label="LocalRunner jobs\nunder the memory guard"];
       driver -> hostjobs;
     }
     you -> local [label="waits"];
     you -> sshjobs [label="waits"];
     you -> slurmjobs [label="waits"];
     you -> driver [label="armi launch,\nthen leaves", style=bold];
     driver -> slurmjobs [label="on a login node", style=dashed];
   }

The rest of this page is about launches. Three pieces do it: **hosts** say where runs go, **frozen code** fixes what
they run, and **launches** start them and keep track of them.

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

.. note:: **Platform support.** A host that launches run on must be POSIX (Linux or macOS): the launcher starts a new
   session with Python's ``os.setsid()`` and stops a run through its process group. Launching from a machine needs
   ``bash``, ``nohup``, ``ssh``, ``rsync`` and ``git`` there; on Windows, launch from WSL. The memory guard reads
   Linux's ``/proc/meminfo``, or ``psutil``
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
(:py:mod:`armi.cases.codeSnapshots`). A launch from a working tree with uncommitted changes or untracked files is
refused before anything is copied, with what is uncommitted listed: commit first. ``--allow-dirty`` freezes the
changes to tracked files instead, as a commit that no branch holds (untracked files are left out). Each copy is made
once per commit and shared by every launch that uses it. The launch's ``launch.json`` records every commit, so a result can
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

A stop ends the launch's whole process tree: its command, everything descended from it, and every session one of
them started (a case worker runs each task in a session of its own, so the DRAGON or OpenMC a task starts is in
one), with TERM and then, after a grace period, KILL. A process is only signalled for being in that tree, so
nothing else on the host is touched.

``armi launches`` reads each record against its host: a launch still ``waiting``, ``building`` or ``running`` by
its record shows as ``dead`` when its launcher's process is gone from the host it ran on (a launcher that crashed,
or a host that rebooted), and as ``stale`` when its last heartbeat is older than 30 minutes (set
``ARMI_LAUNCH_STALE_SECONDS``). The record itself is never rewritten; the listing names the state it says. A
``--wait`` ends on a dead launch.

``--after`` turns launches into chains and queues; repeat it to wait for several (``--after a --after b``), as ``--env NAME=VALUE`` and ``--repository PATH`` are repeated. A failure stops everything downstream of it and nothing else:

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

Threads shared by case workers
==============================

A launch's code runs start as their threads fit in the host's thread budget
(:py:mod:`armi.cases.threadBudget`); ``ARMI_MAX_THREADS`` caps it and ``ARMI_THREAD_BUDGET=fixed`` holds it at the
cap whatever the other users' load. A :py:class:`~armi.cases.runners.LocalRunner` with several case workers splits a
fixed budget among them. Each case worker builds its own budget, so ``N`` workers would otherwise each take the whole
cap, ``N`` times what the launch was given. Each worker gets ``ARMI_MAX_THREADS`` = the cap // ``N`` instead (at least
1), ``N`` being ``maxWorkers`` or the number of cases to run, whichever is smaller. For example, 11 workers under a
cap of 88 get 8 threads each. The shares are set when the suite starts, so a worker does not take the threads of
others that finish before it. An adaptive budget is not split: each worker counts its siblings' load among the
others' and leaves it to them.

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

The guards on a machine see the same memory, so they work together through a register they share (a directory under
the temporary directory, one per user). Each lists what it watches there, and:

- only the youngest command on the whole machine is stopped, by the guard watching it, whichever suite or launch it
  belongs to;
- one command is stopped at a time, and the next only after what that freed has been seen;
- a case of a suite, which runs its code runs under a guard of its own, is passed over while any single code run on
  the machine could be stopped instead, and is stopped only once memory has stayed short for five minutes. Stopping
  the case loses every run it has going; stopping one of them loses only that one.

Where file locks are not available (Windows), each guard decides alone.
