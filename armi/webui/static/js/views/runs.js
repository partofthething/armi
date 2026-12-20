// Runs: everything going on every machine you follow, yours and your team's.
//
// The ARMI process asks each machine on the watch list what it has (armi/cases/monitor.py) and
// hands back one tree: machines, then the launches that work in one folder as a group, then the
// cases and code runs under it, each with the progress record it keeps beside itself. This draws
// that tree, a strip of squares for each folder of code runs (one square a run, filled as far as
// the run has got), and on the right whatever is picked: its record, its log, and a way to stop
// it if it is yours. It asks again every half minute while it is open.

import { api } from "../api.js";
import { h, fill } from "../dom.js";
import { checkbox, dialog, field, textInput, toast } from "../ui.js";

const POLL_MS = 30_000;

const STATES = {
  running: { label: "Running", mark: "▶" },
  waiting: { label: "Waiting", mark: "…" },
  done: { label: "Done", mark: "✓" },
  ok: { label: "Done", mark: "✓" },
  cached: { label: "From the cache", mark: "≡" },
  failed: { label: "Failed", mark: "✗" },
  lost: { label: "Lost", mark: "?", hint: "Its record says it is going, but its process is gone." },
  stopped: { label: "Stopped", mark: "■" },
  timeout: { label: "Timed out", mark: "⧗" },
  skipped: { label: "Skipped", mark: "–" },
  unknown: { label: "Unknown", mark: "·" },
};
const ORDER = ["running", "waiting", "failed", "lost", "done", "ok", "cached", "stopped", "timeout", "skipped"];
const ACTIVE = new Set(["running", "waiting"]);

// What the view remembers while you look at other views.
const memo = {
  snapshot: null,
  error: null,
  loading: false,
  everything: false,
  filter: "",
  toggled: new Map(), // key -> expanded, where you have opened or closed something
  selected: null, // key of the picked item
  items: new Map(), // key -> { kind, host, item, group } of the last drawing
  log: { key: null, text: "", error: null, loading: false },
  timer: null,
  fetchedAt: null,
  ctx: null,
};

export function runsView(ctx) {
  memo.ctx = ctx;
  memo.selected = ctx.state.selected || memo.selected;
  ctx.stage.dataset.view = "runs";
  renderShell();
  if (!memo.snapshot && !memo.loading) load(false);
  schedule();
}

// -- fetching -------------------------------------------------------------------------------------

function showing() {
  return memo.ctx && memo.ctx.stage.dataset.view === "runs" && memo.ctx.stage.isConnected;
}

function schedule() {
  clearTimeout(memo.timer);
  memo.timer = setTimeout(async () => {
    if (!showing()) return;
    await load(false);
    schedule();
  }, POLL_MS);
}

async function load(refresh) {
  memo.loading = true;
  renderBar();
  try {
    memo.snapshot = await api.runs({ refresh, all: memo.everything });
    memo.error = null;
    memo.fetchedAt = Date.now();
  } catch (error) {
    memo.error = error.message;
  }
  memo.loading = false;
  if (!showing()) return;
  renderAll();
  const picked = memo.items.get(memo.selected);
  if (picked && isActive(picked)) loadLog(picked, true);
}

async function loadLog(picked, quiet = false) {
  const path = picked.item.log;
  if (!path) return;
  const key = memo.selected;
  if (!quiet) memo.log = { key, text: memo.log.key === key ? memo.log.text : "", error: null, loading: true };
  renderLog();
  try {
    const { text } = await api.runsLog(picked.host, path, 300);
    if (memo.selected !== key) return;
    memo.log = { key, text, error: null, loading: false };
  } catch (error) {
    if (memo.selected !== key) return;
    memo.log = { key, text: "", error: error.message, loading: false };
  }
  renderLog();
}

// -- small helpers --------------------------------------------------------------------------------

const when = (stamp) => (stamp ? Date.parse(stamp) : NaN);

function duration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours} h ${String(minutes % 60).padStart(2, "0")} min`;
  return `${Math.round(hours / 24)} d`;
}

function ago(stamp) {
  const t = typeof stamp === "number" ? stamp * 1000 : when(stamp);
  return Number.isFinite(t) ? `${duration((Date.now() - t) / 1000)} ago` : "";
}

function clock(stamp) {
  const t = when(stamp);
  if (!Number.isFinite(t)) return "";
  const d = new Date(t);
  const today = new Date().toDateString() === d.toDateString();
  return d.toLocaleString([], today ? { hour: "numeric", minute: "2-digit" } : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

/** Time left, from how far something has got since it started; rough, so said roughly. */
function remaining(fraction, started) {
  const t = when(started);
  if (!fraction || fraction < 0.02 || fraction >= 1 || !Number.isFinite(t)) return "";
  const elapsed = (Date.now() - t) / 1000;
  return `~${duration((elapsed * (1 - fraction)) / fraction)} left`;
}

const stateOf = (name) => STATES[name] || STATES.unknown;

function chip(state, text) {
  const info = stateOf(state);
  return h("span.rstate", { dataset: { state: state || "unknown" }, title: info.hint || info.label },
    h("span.rstate__mark", { "aria-hidden": "true" }, info.mark), text ?? info.label);
}

function counts(states) {
  return h("span.rcounts",
    ORDER.filter((s) => states?.[s]).map((s) =>
      h("span.rcount", { dataset: { state: s }, title: `${states[s]} ${stateOf(s).label.toLowerCase()}` },
        h("span.rstate__mark", { "aria-hidden": "true" }, stateOf(s).mark), String(states[s]))));
}

function bar(fraction, { width = 140, state } = {}) {
  if (fraction == null) return h("span.rbar.rbar--none", { style: { width: `${width}px` } });
  const pct = Math.round(Math.max(0, Math.min(1, fraction)) * 1000) / 10;
  return h("span.rbar", { style: { width: `${width}px` }, dataset: { state: state || "" }, title: `${pct}% of the known work` },
    h("span.rbar__fill", { style: { width: `${pct}%` } }));
}

function isActive(picked) {
  const item = picked.item;
  if (picked.kind === "group") return picked.item.active;
  if (picked.kind === "node") return Object.keys(item.rollup?.states || {}).some((s) => ACTIVE.has(s) && item.rollup.states[s])
    || ACTIVE.has(item.case?.state);
  return ACTIVE.has(item.state);
}

function expanded(key, byDefault) {
  return memo.toggled.has(key) ? memo.toggled.get(key) : byDefault;
}

function toggle(key, byDefault) {
  memo.toggled.set(key, !expanded(key, byDefault));
  renderBody();
}

function pick(key) {
  memo.selected = key;
  memo.ctx.state.selected = key;
  history.replaceState(null, "", `${location.search}#runs/${encodeURIComponent(key)}`);
  for (const node of memo.ctx.stage.querySelectorAll("[data-key]")) {
    node.setAttribute("aria-selected", String(node.dataset.key === key));
  }
  memo.log = { key, text: "", error: null, loading: false };
  renderInspector();
  const picked = memo.items.get(key);
  if (picked) loadLog(picked);
}

function matches(group) {
  const needle = memo.filter.trim().toLowerCase();
  if (!needle) return true;
  const words = [group.name, group.path];
  for (const launch of group.launches || []) words.push(launch.name, launch.description);
  const walk = (node) => {
    if (!node) return;
    words.push(node.name, node.case?.title, node.case?.description);
    for (const run of node.runs || []) words.push(run.name);
    for (const child of node.children || []) walk(child);
  };
  walk(group.tree);
  return words.some((w) => w && String(w).toLowerCase().includes(needle));
}

// -- drawing --------------------------------------------------------------------------------------

function renderShell() {
  const ctx = memo.ctx;
  memo.el = {
    bar: h("div.stage__bar"),
    body: h("div.stage__body.runs"),
  };
  fill(ctx.stage, memo.el.bar, memo.el.body);
  renderAll();
}

function renderAll() {
  renderBar();
  renderBody();
  renderNav();
  renderInspector();
}

function renderBar() {
  if (!memo.el) return;
  const snapshot = memo.snapshot;
  let running = 0;
  let decks = 0;
  for (const machine of snapshot?.machines || []) {
    for (const entry of machine.entries) {
      for (const group of entry.groups) {
        if (group.active) running += 1;
        decks += group.tree?.rollup?.states?.running || 0;
      }
    }
  }
  const filter = h("input.input.runs__filter", {
    type: "search", placeholder: "Filter: name, case, description", value: memo.filter,
    oninput: (event) => { memo.filter = event.target.value; renderBody(); },
  });
  fill(memo.el.bar,
    h("span.stage__title", "Runs"),
    h("span.item__meta", snapshot ? `${running} going · ${decks} code runs running` : ""),
    h("span.spacer"),
    filter,
    h("label.runs__toggle", h("input", { type: "checkbox", checked: memo.everything,
      onchange: (event) => { memo.everything = event.target.checked; load(false); } }), "Finished long ago too"),
    h("span.item__meta", memo.loading ? "asking…" : memo.fetchedAt ? `as of ${new Date(memo.fetchedAt).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" })}` : ""),
    h("button.btn.btn--sm", { type: "button", disabled: memo.loading, onclick: () => load(true), title: "Ask every machine again now" }, "Refresh"),
    h("button.btn.btn--sm", { type: "button", onclick: watchDialog }, "Follow a folder…"),
  );
}

function renderBody() {
  if (!memo.el) return;
  const body = memo.el.body;
  const scroll = body.scrollTop;
  memo.items = new Map();
  if (!memo.snapshot) {
    fill(body, h("div.empty", { style: { marginTop: "18vh" } },
      h("strong", memo.error ? "Could not ask the machines" : "Asking every machine what it is running…"),
      memo.error || "This takes a few seconds: each machine on the watch list is scanned over ssh."));
    return;
  }
  const sections = memo.snapshot.machines.map(machineSection).filter(Boolean);
  fill(body, memo.error ? h("div.runs__error", `The last ask failed: ${memo.error}`) : null,
    sections.length ? sections : h("div.empty", { style: { marginTop: "18vh" } }, h("strong", "Nothing to show"),
      memo.filter ? "Nothing matches the filter." : "Nothing is going, and nothing finished in the last day."));
  body.scrollTop = scroll;
}

function machineSection(machine) {
  const entries = machine.entries
    .map((entry) => ({ ...entry, groups: entry.groups.filter(matches) }))
    .filter((entry) => entry.groups.length || entry.error || (!memo.filter && entry.hidden));
  if (!entries.length && !machine.error) return null;
  const info = machine.machine || {};
  return h("section.rmachine", { id: `runs-machine-${machine.name}` },
    h("header.rmachine__head",
      h("span.rmachine__name", machine.name),
      info.hostname && info.hostname !== machine.name ? h("span.item__meta", info.hostname) : null,
      machine.error ? h("span.rmachine__error", `unreachable: ${machine.error}`) : meters(info),
    ),
    entries.map((entry) => entrySection(machine, entry)),
  );
}

function meters(info) {
  const out = [];
  if (info.cpus && info.load != null) {
    const f = info.load / info.cpus;
    out.push(h("span.rmeter", { title: `Load ${info.load.toFixed(1)} on ${info.cpus} cores` },
      h("span.rmeter__label", "load"), bar(Math.min(1, f), { width: 70, state: f > 0.95 ? "hot" : "" }),
      h("span.rmeter__value", `${info.load.toFixed(0)}/${info.cpus}`)));
  }
  if (info.memTotalGB) {
    const used = 1 - info.memAvailableGB / info.memTotalGB;
    out.push(h("span.rmeter", { title: `${info.memAvailableGB} GB of ${info.memTotalGB} GB available` },
      h("span.rmeter__label", "memory"), bar(used, { width: 70, state: used > 0.85 ? "hot" : "" }),
      h("span.rmeter__value", `${info.memAvailableGB.toFixed(0)} GB free`)));
  }
  return out;
}

function entrySection(machine, entry) {
  const labelled = entry.source || entry.description || entry.owner;
  return h("div.rentry",
    labelled || entry.error ? h("div.rentry__head",
      h("span.mono", entry.path),
      entry.owner ? h("span.rbadge", entry.owner) : null,
      !entry.writable ? h("span.rbadge.rbadge--quiet", { title: "Followed read-only: the monitor will not stop anything here" }, "read-only") : null,
      entry.description ? h("span.rentry__desc", entry.description) : null,
      entry.error ? h("span.rmachine__error", entry.error) : null,
      entry.warning ? h("span.item__meta", entry.warning) : null,
    ) : null,
    entry.groups.map((group) => groupCard(machine, entry, group)),
    entry.hidden && !memo.everything && !memo.filter
      ? h("button.runs__more", { type: "button", onclick: () => { memo.everything = true; load(false); } },
        `${entry.hidden} more that finished over a day ago`)
      : null,
  );
}

function groupState(group) {
  const launches = group.launches || [];
  const states = new Set(launches.map((l) => l.state));
  const rollup = group.tree?.rollup || {};
  const all = { ...rollup.states, ...rollup.caseStates };
  for (const s of ["running", "lost", "failed", "waiting"]) if (states.has(s) || all[s]) return s;
  return launches.length ? launches[launches.length - 1].state : "done";
}

function groupCard(machine, entry, group) {
  const key = `${machine.name}|group|${group.path}`;
  memo.items.set(key, { kind: "group", host: machine.name, item: group, entry });
  const open = expanded(key, group.active);
  const rollup = group.tree?.rollup;
  const state = groupState(group);
  const description = (group.launches || []).map((l) => l.description).find(Boolean) || entry.description;
  const going = (group.launches || []).filter((l) => ACTIVE.has(l.state) && l.step).pop();
  const head = h("div.rgroup__head", { dataset: { key }, "aria-selected": String(memo.selected === key),
    onclick: () => pick(key) },
    h("button.rcaret", { type: "button", "aria-expanded": String(open), title: open ? "Fold" : "Unfold",
      onclick: (event) => { event.stopPropagation(); toggle(key, group.active); } }, open ? "▾" : "▸"),
    chip(state, ""),
    h("span.rgroup__name", group.name),
    description ? h("span.rgroup__desc", description) : null,
    h("span.spacer"),
    going ? h("span.item__meta.rgroup__step", { title: "The step its launch is on" }, `▶ ${stepText(going.step)}`) : null,
    rollup?.runs ? [bar(rollup.fraction, { state }), counts(rollup.states),
      h("span.item__meta", state === "running" ? remaining(rollup.fraction, rollup.firstStarted) : "")] : null,
    h("span.item__meta.rgroup__when", group.latest ? ago(group.latest) : ""),
  );
  return h("article.rgroup", { dataset: { state } },
    head,
    group.launches?.length ? pipeline(machine, group) : null,
    open && group.tree ? h("div.rgroup__tree", treeRows(machine, group.tree, 0, true)) : null,
    !group.tree && group.followed ? h("div.rgroup__note",
      "No progress records here yet: runs started before ARMI kept them, or nothing has run.") : null,
  );
}

function shortName(name, group) {
  const prefix = `${group.name}-`;
  return name.startsWith(prefix) ? name.slice(prefix.length) : name;
}

// A launch's step, as its command says (armi.utils.progress.step): its title, then how far it has got.
function stepText(step) {
  const count = step.total ? ` ${step.done || 0}/${step.total}` : "";
  return `${step.title}${count}${step.detail ? ` — ${step.detail}` : ""}`;
}

function pipeline(machine, group) {
  return h("div.rpipe",
    group.launches.map((launch, i) => {
      const key = `${machine.name}|launch|${launch.path}`;
      memo.items.set(key, { kind: "launch", host: machine.name, item: launch, group });
      return [
        i ? h("span.rpipe__link", { "aria-hidden": "true" }, "→") : null,
        h("button.rpipe__step", { type: "button", dataset: { key, state: launch.state || "unknown" },
          "aria-selected": String(memo.selected === key),
          title: `${launch.name}: ${stateOf(launch.state).label}${launch.description ? ` — ${launch.description}` : ""}` +
            (ACTIVE.has(launch.state) && launch.step ? `\nNow: ${stepText(launch.step)}` : ""),
          onclick: (event) => { event.stopPropagation(); pick(key); } },
          h("span.rstate__mark", { "aria-hidden": "true" }, stateOf(launch.state).mark), shortName(launch.name, group)),
      ];
    }));
}

function treeRows(machine, node, depth, top = false) {
  const rows = [];
  const showSelf = !top || node.case || node.runs?.length;
  const key = `${machine.name}|node|${node.path}`;
  const active = isActive({ kind: "node", item: node });
  const open = expanded(key, active || top || !!node.case);
  if (showSelf) {
    memo.items.set(key, { kind: "node", host: machine.name, item: node });
    const rollup = node.rollup || {};
    const state = node.case?.state || (active ? "running" : rollup.states?.failed ? "failed" : "done");
    const hasMore = node.runs?.length || node.children?.length;
    rows.push(h("div.rrow", { dataset: { key }, "aria-selected": String(memo.selected === key),
      style: { paddingLeft: `${10 + depth * 18}px` }, onclick: () => pick(key) },
      hasMore ? h("button.rcaret", { type: "button", "aria-expanded": String(open),
        onclick: (event) => { event.stopPropagation(); toggle(key, active || !!node.case); } }, open ? "▾" : "▸")
        : h("span.rcaret.rcaret--none"),
      node.case ? chip(node.case.state, "") : h("span.rfolder", { "aria-hidden": "true" }, "▭"),
      h("span.rrow__name", node.case?.title || node.name),
      node.case?.description ? h("span.rrow__desc", node.case.description) : null,
      h("span.spacer"),
      rollup.runs ? [bar(rollup.fraction, { width: 120, state }), counts(rollup.states),
        h("span.item__meta.rrow__eta", active ? remaining(rollup.fraction, rollup.firstStarted) : "")] : null,
    ));
  }
  if (!showSelf || open) {
    if (node.runs?.length) rows.push(deckStrip(machine, node, depth + (showSelf ? 1 : 0)));
    for (const child of node.children || []) rows.push(...treeRows(machine, child, depth + (showSelf ? 1 : 0)));
  }
  return rows;
}

function runFraction(run) {
  if (["done", "cached", "failed", "ok"].includes(run.state)) return 1;
  if (run.state === "running" && run.total) return Math.min(1, (run.done || 0) / run.total);
  return 0;
}

function deckStrip(machine, node, depth) {
  const runs = [...node.runs].sort((a, b) =>
    (ORDER.indexOf(a.state) - ORDER.indexOf(b.state)) || a.name.localeCompare(b.name));
  const cells = runs.map((run) => {
    const key = `${machine.name}|run|${node.path}/${run.name}`;
    memo.items.set(key, { kind: "run", host: machine.name, item: run, node });
    const pct = Math.round(runFraction(run) * 100);
    const tip = [`${run.name} — ${stateOf(run.state).label}`,
      run.total ? `${run.done || 0} of ${run.total} steps` : null, run.detail,
      run.started && ACTIVE.has(run.state) ? `started ${ago(run.started)}` : null,
      run.wallSeconds ? `took ${duration(run.wallSeconds)}` : null].filter(Boolean).join("\n");
    return h("button.rdeck", { type: "button", dataset: { key, state: run.state || "unknown" },
      "aria-selected": String(memo.selected === key), "aria-label": tip, title: tip,
      style: run.state === "running" ? { "--fill": `${pct}%` } : null,
      onclick: (event) => { event.stopPropagation(); pick(key); } });
  });
  const going = runs.filter((run) => run.state === "running");
  return h("div.rdecks", { style: { paddingLeft: `${38 + depth * 18}px` } },
    h("div.rdecks__strip", cells),
    going.map((run) => {
      const key = `${machine.name}|run|${node.path}/${run.name}`;
      return h("div.rdecks__going", { dataset: { key }, "aria-selected": String(memo.selected === key), onclick: () => pick(key) },
        h("span.rstate__mark.rdecks__mark", { "aria-hidden": "true" }, "▶"),
        h("span.mono.rdecks__name", run.name),
        bar(run.total ? runFraction(run) : null, { width: 100, state: "running" }),
        h("span.item__meta", run.total ? `${run.done || 0}/${run.total}` : ""),
        h("span.item__meta.rdecks__detail", run.detail || ""),
        h("span.spacer"),
        h("span.item__meta", run.total ? remaining(runFraction(run), run.started) : run.started ? `${duration((Date.now() - when(run.started)) / 1000)} so far` : ""),
      );
    }),
  );
}

// -- the left: machines and the watch list ---------------------------------------------------------

function renderNav() {
  const ctx = memo.ctx;
  const machines = memo.snapshot?.machines || [];
  fill(ctx.nav,
    h("div.panel__head", h("span.panel__title", "Machines"), h("span.panel__count", String(machines.length))),
    h("div.panel__body",
      machines.map((machine) => {
        const info = machine.machine || {};
        let going = 0;
        for (const entry of machine.entries) for (const group of entry.groups) if (group.active) going += 1;
        return h("button.item.rnav", { type: "button",
          onclick: () => document.getElementById(`runs-machine-${machine.name}`)?.scrollIntoView({ behavior: "smooth" }) },
          h("span.rnav__dot", { dataset: { state: machine.error ? "failed" : going ? "running" : "done" }, "aria-hidden": "true" }),
          h("span.item__name", machine.name),
          h("span.item__meta", machine.error ? "unreachable" : going ? `${going} going` : "idle"),
          !machine.error && info.cpus ? h("span.rnav__sub",
            `load ${info.load?.toFixed(0)}/${info.cpus} · ${info.memAvailableGB?.toFixed(0)} GB free`) : null);
      }),
      watchList(machines),
    ),
  );
}

function watchList(machines) {
  const followed = [];
  for (const machine of machines) {
    for (const entry of machine.entries) if (entry.source) followed.push({ machine, entry });
  }
  return h("section.group",
    h("div.rnav__title", "Followed folders"),
    followed.length ? followed.map(({ machine, entry }) => h("div.rwatch",
      h("div.rwatch__where", h("span.mono", `${machine.name}:${entry.given}`)),
      h("div.rwatch__meta",
        entry.owner ? h("span.rbadge", entry.owner) : null,
        !entry.writable ? h("span.rbadge.rbadge--quiet", "read-only") : null,
        entry.description ? h("span", entry.description) : null),
      h("button.btn.btn--sm.btn--quiet", { type: "button", title: "Stop following this folder",
        onclick: () => unwatch(machine.name, entry.given) }, "Unfollow"),
    )) : h("div.field__hint",
      "Each host's own launches are always here. Follow any other folder of runs, a colleague's too, " +
      "with Follow a folder… or armi runs watch HOST PATH."),
  );
}

async function watchDialog() {
  const values = { host: "", path: "", description: "", owner: "", readOnly: false };
  const hosts = (memo.snapshot?.machines || []).map((m) => m.name);
  const body = h("div",
    field("Host", textInput({ value: "", placeholder: hosts.join(", ") || "a host of hosts.yaml, or user@host",
      onChange: (v) => { values.host = v; } }), { hint: "A host of the hosts file, or anything ssh takes." }),
    field("Folder", textInput({ value: "", mono: true, placeholder: "~/runs/study or /home/someone/armi-runs",
      onChange: (v) => { values.path = v; } }), { hint: "A folder of runs, or someone's ARMI root to see all of their launches." }),
    field("What it is", textInput({ value: "", placeholder: "optional", onChange: (v) => { values.description = v; } })),
    field("Whose", textInput({ value: "", placeholder: "yours if left empty", onChange: (v) => { values.owner = v; } }),
      { hint: "Someone else's runs are only ever read, never stopped." }),
    checkbox({ label: "Read-only even if mine", checked: false, onChange: (v) => { values.readOnly = v; } }),
  );
  const answer = await dialog({ title: "Follow a folder of runs", body, actions: [["Follow", "primary"]] });
  if (answer !== "Follow") return;
  try {
    await api.runsWatch(values);
    toast(`Following ${values.host}:${values.path}`, { kind: "ok" });
    load(true);
  } catch (error) {
    toast("Could not follow that folder", { kind: "error", detail: error.message });
  }
}

async function unwatch(host, path) {
  try {
    await api.runsWatch({ host, path, remove: true });
    toast(`No longer following ${host}:${path}`, { kind: "ok" });
    load(false);
  } catch (error) {
    toast("Could not unfollow it", { kind: "error", detail: error.message });
  }
}

// -- the right: what is picked --------------------------------------------------------------------

function row(label, value) {
  if (value == null || value === "") return null;
  return h("div.rkv", h("span.rkv__k", label), h("span.rkv__v", value));
}

function renderInspector() {
  const ctx = memo.ctx;
  const picked = memo.items.get(memo.selected);
  if (!picked) {
    fill(ctx.inspector,
      h("div.panel__head", h("span.panel__title", "Details")),
      h("div.panel__body", h("div.empty", h("strong", "Pick something"),
        "A group, a launch in its pipeline, a case, a folder or one square of a strip of code runs.")));
    return;
  }
  const { kind, host, item } = picked;
  const writable = picked.entry?.writable ?? findEntry(host, item.path)?.writable;
  const fields = [];
  let title = item.name;
  let state = item.state;
  let stoppable = null;
  if (kind === "group") {
    state = groupState(item);
    fields.push(row("Folder", h("span.mono", item.path)), row("Launches", String(item.launches?.length || 0)),
      row("Last news", item.latest ? ago(item.latest) : ""));
  } else if (kind === "launch") {
    stoppable = ACTIVE.has(item.state) ? { kind: "launch", path: item.path } : null;
    const steps = item.step ? [...(item.step.history || []).map((past) => `✓ ${past.title}`),
      `${ACTIVE.has(item.state) ? "▶" : "·"} ${stepText(item.step)}`] : [];
    fields.push(row("Description", item.description),
      row("Step", steps.length ? h("span", steps.map((text) => h("div", text))) : ""),
      row("Command", h("span.mono", (item.argv || []).join(" "))),
      row("After", (item.after || []).join(", ")), row("Submitted", clock(item.submitted)),
      row("Started", clock(item.started)), row("Finished", clock(item.finished)),
      row("Took", item.wallSeconds ? duration(item.wallSeconds) : ""),
      row("Heartbeat", ACTIVE.has(item.state) ? ago(item.heartbeat) : ""),
      row("Exit code", item.exitCode != null ? String(item.exitCode) : ""), row("Why", item.reason),
      row("Free memory", item.availableMemoryGB != null ? `${item.availableMemoryGB} GB` : ""),
      row("From", item.submittedFrom), row("Folder", h("span.mono", item.path)));
  } else if (kind === "node") {
    const c = item.case;
    title = c?.title || item.name;
    state = c?.state || (isActive(picked) ? "running" : "done");
    stoppable = c && ACTIVE.has(c.state) && c.state === "running" ? { kind: "case", path: item.path } : null;
    fields.push(row("Description", c?.description), row("Task", c?.task),
      row("Started", clock(c?.started)), row("Finished", clock(c?.finished)),
      row("Took", c?.wallSeconds ? duration(c.wallSeconds) : ""),
      row("Code runs", item.rollup?.runs ? String(item.rollup.runs) : ""),
      row("Done", item.rollup?.fraction != null ? `${Math.round(item.rollup.fraction * 100)}% of the known work` : ""),
      row("Left", isActive(picked) ? remaining(item.rollup?.fraction, item.rollup?.firstStarted) : ""),
      row("Folder", h("span.mono", item.path)));
    item.log = c?.log;
  } else {
    fields.push(row("Code", item.code), row("Progress", item.total ? `${item.done || 0} of ${item.total} steps` : ""),
      row("Where", item.detail), row("Threads", item.threads ? String(item.threads) : ""),
      row("Attempt", item.attempt > 1 ? String(item.attempt) : ""),
      row("Queued", clock(item.queued)), row("Started", clock(item.started)), row("Finished", clock(item.finished)),
      row("Took", item.wallSeconds ? duration(item.wallSeconds) : item.started && ACTIVE.has(item.state) ? `${duration((Date.now() - when(item.started)) / 1000)} so far` : ""),
      row("Left", item.total && item.state === "running" ? remaining(runFraction(item), item.started) : ""),
      row("Heartbeat", ACTIVE.has(item.state) ? ago(item.heartbeat) : ""),
      row("Process", item.pid ? `${item.pid} on ${item.host}` : ""),
      row("Input", h("span.mono", item.input)), row("Run folder", ACTIVE.has(item.state) ? h("span.mono", item.runDir) : ""));
  }
  memo.el.log = h("pre.rlog.mono");
  memo.el.logHead = h("div.rlog__head");
  fill(ctx.inspector,
    h("div.panel__head", h("span.panel__title", { kind: "Group", launch: "Launch", node: "Case or folder", run: "Code run" }[kind])),
    h("div.panel__body.rinspect",
      h("section.group",
        h("div.rinspect__title", chip(state, ""), h("span", title)),
        h("div.rinspect__host", host),
        fields,
        h("div.rinspect__actions",
          stoppable && writable ? h("button.btn.btn--sm.btn--danger", { type: "button", onclick: () => stop(host, stoppable, title) }, "Stop…") : null,
          stoppable && !writable ? h("span.field__hint", "Read-only here: not yours to stop.") : null,
          item.path ? h("button.btn.btn--sm", { type: "button", onclick: () => copy(item.path) }, "Copy folder") : null,
        ),
      ),
      item.log ? h("section.group.rlog__group", memo.el.logHead, memo.el.log) : null,
    ),
  );
  renderLog();
}

function findEntry(host, path) {
  for (const machine of memo.snapshot?.machines || []) {
    if (machine.name !== host) continue;
    for (const entry of machine.entries) if (path?.startsWith(entry.path)) return entry;
    return machine.entries[0];
  }
  return null;
}

function renderLog() {
  const picked = memo.items.get(memo.selected);
  if (!memo.el?.log || !picked?.item.log) return;
  const pre = memo.el.log;
  const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
  fill(memo.el.logHead,
    h("span.rnav__title", picked.kind === "run" ? "Listing" : "Log"),
    h("span.item__meta.mono", picked.item.log.split("/").pop()),
    h("span.spacer"),
    h("button.btn.btn--sm", { type: "button", onclick: () => loadLog(picked) }, memo.log.loading ? "Reading…" : "Reload"));
  pre.textContent = memo.log.error ? `(${memo.log.error})` : memo.log.text || (memo.log.loading ? "Reading…" : "");
  if (atBottom || !memo.log.text) pre.scrollTop = pre.scrollHeight;
}

async function stop(host, { kind, path }, title) {
  const answer = await dialog({
    title: `Stop ${title}?`,
    body: h("p", kind === "launch"
      ? "The launch stops its command and everything that command started. Launches waiting on it will be skipped."
      : "The case's worker kills its task and everything the task started; the case records \"stopped\"."),
    actions: [["Stop it", "danger"]],
  });
  if (answer !== "Stop it") return;
  try {
    await api.runsStop(host, path, kind);
    toast(`Asked ${title} to stop`, { kind: "ok", detail: "It stops within a minute or so." });
    setTimeout(() => load(true), 3000);
  } catch (error) {
    toast("Could not ask it to stop", { kind: "error", detail: error.message });
  }
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("Copied", { kind: "ok" });
  } catch {
    toast("The browser would not allow copying", { kind: "error" });
  }
}
