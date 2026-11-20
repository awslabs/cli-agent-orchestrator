// ABOUTME: node --test suite for replay-rows.js: bad trace files fail with a named error, and odd commands render.
// ABOUTME: Run by test/examples/test_robotics_replay_trace.py; also `node --test replay-rows.test.mjs` here.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import vm from "node:vm";

const require = createRequire(import.meta.url);
const R = require("./replay-rows.js");
const TRACE = readFileSync(new URL("./trace/robotics-mock-trace.ndjson", import.meta.url), "utf8");
const LINES = TRACE.split("\n").filter((l) => l.trim() !== "");

test("the committed trace parses: the _meta line is the header, the rest are records", () => {
  const t = R.parseNdjson(TRACE);
  assert.equal(t.meta.schema, JSON.parse(LINES[0])._meta.schema);
  assert.equal(t.records.length, LINES.length - 1);
});

test("an empty trace is refused as having no _meta line", () => {
  assert.throws(() => R.parseNdjson(""), { message: "trace has no _meta line" });
  assert.throws(() => R.parseNdjson("\n \n"), { message: "trace has no _meta line" });
});

test("a trace whose first record is not _meta is refused, not read with a record as header", () => {
  const noMeta = LINES.slice(1).join("\n") + "\n";
  assert.throws(() => R.parseNdjson(noMeta), { message: "trace has no _meta line" });
});

test("a truncated last line names its line number", () => {
  const last = LINES[LINES.length - 1];
  const cut = LINES.slice(0, -1).concat(last.slice(0, Math.floor(last.length / 2))).join("\n");
  assert.throws(() => R.parseNdjson(cut), (e) => {
    assert.match(e.message, new RegExp("^trace line " + LINES.length + ": "));
    return true;
  });
});

test("a factory command without arguments renders as an empty call", () => {
  const rows = R.buildRows([], [
    { actor_zone: "west", operation: "stop", after_tool_calls: 0, status: "accepted", sim_seconds: 0 },
  ]);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].label, "west: stop()");
});

test("nested arguments are joined with a comma and a space", () => {
  const rows = R.buildRows([], [
    {
      actor_zone: "east",
      operation: "start_shipping",
      arguments: ["ship-1", 16, 2, ["spin", "turn", "run"]],
      after_tool_calls: 0,
      status: "accepted",
      sim_seconds: 0,
    },
  ]);
  assert.equal(rows[0].label, "east: start_shipping(ship-1, 16, 2, spin, turn, run)");
});

test("a side-log entry without a whole-number after_tool_calls is refused by name", () => {
  const cmd = { actor_zone: "west", operation: "stop", arguments: [], status: "accepted", sim_seconds: 0 };
  for (const bad of [undefined, null, "2", -1, 1.5, NaN]) {
    const c = Object.assign({}, cmd, { after_tool_calls: bad });
    assert.throws(() => R.buildRows([], [c]), { message: /^factory command 0 has no usable after_tool_calls/ });
  }
  assert.throws(() => R.buildRows([], [], [{ from: "supervisor", to: "west", tool: "send_message" }]), {
    message: /^side-log message 0 has no usable after_tool_calls/,
  });
});

test("a side-log message is placed by its tool call and sim time, before a command at the same time", () => {
  const start = (id) => ({
    plane: "stream",
    seq: id,
    frame: {
      type: "TOOL_CALL_START",
      toolCallId: "c" + id,
      toolCallName: "assign",
      metadata: { cao: { sender: "terminal-1", receiver: "terminal-" + (id + 1) } },
    },
  });
  const cmd = (op, sim, after) => ({ actor_zone: "west", operation: op, arguments: [], after_tool_calls: after, status: "accepted", sim_seconds: sim });
  const rows = R.buildRows(
    [start(1), start(2)],
    [cmd("start_line", 10, 1), cmd("set_pace", 28, 1), cmd("stop", 40, 2)],
    [{ after_tool_calls: 1, from: "supervisor", to: "west", tool: "send_message", delivery: "delivered", sim_seconds: 28 }],
  );
  assert.deepEqual(
    rows.map((r) => [r.kind, r.label]),
    [
      ["call", "terminal-1 -> terminal-2: assign"],
      ["factory", "west: start_line()"],
      ["call", "supervisor -> west: send_message"],
      ["factory", "west: set_pace()"],
      ["call", "terminal-1 -> terminal-3: assign"],
      ["factory", "west: stop()"],
    ],
  );
  assert.equal(rows[2].seq, null);
  assert.match(rows[2].detail, /^side log, not an AG-UI event/);
});

// Every row the page shows for the committed files, as (source, kind, label, detail).
// "log" rows come from the side log and carry no seq; "stream" rows are AG-UI records. Seq
// numbers are not pinned (a re-record shifts them); their order is checked instead.
const EXPECTED_ROWS = [
  ["stream", "agent", "session starts", "cao-factory-floor"],
  ["stream", "agent", "agent starts: terminal-1", "mock-factory-agent (mock_cli)"],
  ["stream", "approval", "approval card raised", "options: approve, deny"],
  ["stream", "approval", "operator resumes the run", "approved: true"],
  ["stream", "approval", "approval card resolved", "outcome: expired"],
  ["stream", "approval", "approval card resolved", "outcome: approve"],
  ["stream", "agent", "agent starts: terminal-2", "mock-factory-agent (mock_cli)"],
  ["stream", "call", "terminal-1 -> terminal-2: assign", "opened"],
  ["log", "factory", "east: form_team(form-1, diamond)", "accepted, sim 0 s"],
  ["stream", "agent", "agent starts: terminal-3", "mock-factory-agent (mock_cli)"],
  ["stream", "call", "terminal-1 -> terminal-3: assign", "opened"],
  ["log", "factory", "middle: form_team(form-1, columns)", "accepted, sim 0 s"],
  ["stream", "agent", "agent starts: terminal-4", "mock-factory-agent (mock_cli)"],
  ["stream", "call", "terminal-1 -> terminal-4: assign", "opened"],
  ["log", "factory", "west: form_team(form-1, queue)", "accepted, sim 0 s"],
  ["log", "factory", "east: start_shipping(ship-1, 16, 2, spin, turn, run)", "running, sim 10 s"],
  ["log", "factory", "middle: start_line(line-1, 16, 8)", "running, sim 10 s"],
  ["log", "factory", "west: start_line(line-1, 16, 2)", "running, sim 10 s"],
  ["log", "call", "supervisor -> west: send_message", "side log, not an AG-UI event (delivered)"],
  ["log", "factory", "west: set_pace(pace-1, 8)", "finished, sim 28 s"],
  ["stream", "call", "terminal-1 -> terminal-2: assign", "closed by completion"],
  ["stream", "call", "terminal-1 -> terminal-3: assign", "closed by completion"],
  ["stream", "call", "terminal-1 -> terminal-4: assign", "closed by completion"],
  ["stream", "agent", "agent ends: terminal-1", "endReason: killed"],
  ["stream", "agent", "agent ends: terminal-2", "endReason: killed"],
  ["stream", "agent", "agent ends: terminal-3", "endReason: killed"],
  ["stream", "agent", "agent ends: terminal-4", "endReason: killed"],
  ["stream", "agent", "session ends", "endReason: killed"],
];
const LOG_TEXT = readFileSync(new URL("./trace/factory-command-log.json", import.meta.url), "utf8");
const PAGE = readFileSync(new URL("./replay.html", import.meta.url), "utf8");

function assertStreamSeqsRise(cells) {
  let last = -1;
  for (const c of cells) {
    assert.match(c, /^#\d+$/);
    const n = Number(c.slice(1));
    assert.ok(n > last, "stream seq " + c + " does not rise");
    last = n;
  }
}

test("the committed trace and side log build exactly the 28 expected rows", () => {
  const t = R.parseNdjson(TRACE);
  const log = JSON.parse(LOG_TEXT);
  const rows = R.buildRows(t.records, log.commands, log.messages);
  assert.deepEqual(
    rows.map((r) => [r.seq === null ? "log" : "stream", r.kind, r.label, r.detail]),
    EXPECTED_ROWS,
  );
  assertStreamSeqsRise(rows.filter((r) => r.seq !== null).map((r) => "#" + r.seq));
});

// A fake DOM with only what the page may use: getElementById, createElement("span"|"li"),
// setAttribute("data-kind", ...), appendChild, addEventListener, and writes to className,
// textContent and disabled. Anything else throws or is undefined, so a markup sink fails.
function fakeElement(tag) {
  const state = { tag, className: "", text: "", disabled: false, attrs: {}, children: [], handlers: {} };
  const api = {
    get children() { return state.children; },
    get className() { return state.className; },
    get disabled() { return state.disabled; },
    get textContent() { return state.children.length ? state.children.map((c) => c.textContent).join("") : state.text; },
    getAttribute(name) { return state.attrs[name]; },
    setAttribute(name, value) {
      if (name !== "data-kind") throw new Error("setAttribute(" + name + ") is not allowed");
      state.attrs[name] = String(value);
    },
    appendChild(child) { state.children.push(child); return child; },
    addEventListener(type, fn) { state.handlers[type] = fn; },
    click() { state.handlers.click(); },
  };
  return new Proxy(api, {
    set(_, prop, value) {
      if (prop === "className") state.className = String(value);
      else if (prop === "disabled") state.disabled = Boolean(value);
      else if (prop === "textContent") { state.text = String(value); state.children = []; }
      else throw new Error("write to ." + String(prop) + " is not allowed");
      return true;
    },
  });
}

async function runPage(logText) {
  const ids = ["meta", "summary", "error", "rows", "play", "step", "all", "reset"];
  const els = Object.fromEntries(ids.map((id) => [id, fakeElement(id === "rows" ? "ol" : "p")]));
  const files = { "trace/robotics-mock-trace.ndjson": TRACE, "trace/factory-command-log.json": logText };
  const document = {
    getElementById(id) { return els[id]; },
    createElement(tag) {
      if (tag !== "span" && tag !== "li") throw new Error("createElement(" + tag + ") is not allowed");
      return fakeElement(tag);
    },
  };
  function fetch(path, opts) {
    assert.deepEqual(Object.keys(opts), ["credentials"]);
    assert.equal(opts.credentials, "omit");
    assert.ok(path in files, "unexpected fetch " + path);
    return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve(files[path]) });
  }
  const scripts = PAGE.split("<script>").slice(1).map((part) => part.split("</script>")[0]);
  assert.equal(scripts.length, 1, "one inline script");
  const context = vm.createContext({
    document, fetch, setInterval, clearInterval, RoboticsReplayRows: R,
  });
  vm.runInContext(scripts[0], context);
  for (let i = 0; i < 5; i += 1) await new Promise((r) => setImmediate(r));
  return els;
}

function shownRows(els) {
  return els.rows.children.map((li) => {
    const [seq, kind, label, detail] = li.children.map((c) => c.textContent);
    assert.equal(li.getAttribute("data-kind"), kind);
    return [seq === "log" ? "log" : "stream", kind, label, detail, seq];
  });
}

test("the page renders the 28 expected rows through textContent and reads both files without credentials", async () => {
  const els = await runPage(LOG_TEXT);
  assert.equal(els.error.textContent, "");
  assert.equal(els.summary.textContent, "0 of 28 rows");
  assert.match(els.meta.textContent, /Final team status: west done, middle done, east done\.$/);
  els.all.click();
  assert.equal(els.summary.textContent, "28 of 28 rows");
  const shown = shownRows(els);
  assert.deepEqual(shown.map((r) => r.slice(0, 4)), EXPECTED_ROWS);
  assertStreamSeqsRise(shown.filter((r) => r[0] === "stream").map((r) => r[4]));
  assert.equal(els.step.disabled, true);
  assert.equal(els.play.disabled, true);
});

test("a side log without final_team_status leaves the page empty, with the error shown", async () => {
  const log = JSON.parse(LOG_TEXT);
  delete log.final_team_status;
  const els = await runPage(JSON.stringify(log));
  assert.equal(els.error.textContent, "side log has no final_team_status");
  els.step.click();
  els.all.click();
  assert.equal(els.rows.children.length, 0);
  assert.equal(els.summary.textContent, "0 of 0 rows");
  assert.equal(els.step.disabled, true);
  assert.equal(els.play.disabled, true);
});
