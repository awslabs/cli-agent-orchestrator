// ABOUTME: Pure row builder for the robotics replay page: recorded AG-UI records plus a factory command log in, timeline rows out.
// ABOUTME: No DOM, no network, no clock. The page and the node test both load this file, so they cannot disagree.
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.RoboticsReplayRows = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // Row kinds, in the order the legend shows them.
  var KINDS = ["agent", "call", "approval", "factory"];

  // Arguments as the call was written: nested lists are flattened with ", " too, so
  // start_shipping(ship-1, 16, 2, spin, turn, run) reads cleanly. A command recorded
  // without arguments shows "()".
  function formatArgs(args) {
    return (args || [])
      .map(function (a) { return Array.isArray(a) ? formatArgs(a) : String(a); })
      .join(", ");
  }

  function meta(frame) {
    return (frame.metadata && frame.metadata.cao) || {};
  }

  // A side-log entry's after_tool_calls must be a whole number of tool calls (0 or more).
  // Anything else cannot be placed, so it is refused by name rather than dropped.
  function ordinalOf(entry, what, i) {
    var n = entry && entry.after_tool_calls;
    if (typeof n !== "number" || !isFinite(n) || n < 0 || Math.floor(n) !== n) {
      throw new Error(what + " " + i + " has no usable after_tool_calls (" + JSON.stringify(n) + ")");
    }
    return n;
  }

  // records: parsed lines of a cao-dojo-trace/1 file without the _meta line.
  // commands: the "commands" array of the side log (factory commands).
  // messages: the "messages" array of the side log (the supervisor's send_message calls,
  //   which the trace does not hold: the Dojo leak rule refuses cao.message_dispatched).
  // Returns [{kind, label, detail, seq, after}] in replay order. A side-log entry
  // follows the TOOL_CALL_START whose ordinal equals its after_tool_calls; ordinal 0
  // comes first. At one ordinal the factory commands keep their log order, and a message
  // goes in by sim time: before the first command at the same or a later sim_seconds (so
  // before the command it caused). Side-log entries are not AG-UI events, so they carry no
  // seq. An entry without a whole-number after_tool_calls throws.
  function buildRows(records, commands, messages) {
    var rows = [];
    var opened = {}; // toolCallId -> row index of its TOOL_CALL_START
    var calls = 0;
    var byAfter = {};
    var msgAfter = {};
    (messages || []).forEach(function (m, i) {
      var n = ordinalOf(m, "side-log message", i);
      (msgAfter[n] = msgAfter[n] || []).push(m);
    });
    (commands || []).forEach(function (c, i) {
      var n = ordinalOf(c, "factory command", i);
      (byAfter[n] = byAfter[n] || []).push(c);
    });
    function flushFactory(after) {
      var pending = (msgAfter[after] || []).slice();
      function pushMessages(upTo) {
        while (pending.length && (upTo === undefined || pending[0].sim_seconds <= upTo)) {
          var m = pending.shift();
          rows.push({
            kind: "call",
            label: m.from + " -> " + m.to + ": " + m.tool,
            detail: "side log, not an AG-UI event (" + m.delivery + ")",
            seq: null,
            after: after,
          });
        }
      }
      (byAfter[after] || []).forEach(function (c) {
        pushMessages(c.sim_seconds);
        rows.push({
          kind: "factory",
          label: c.actor_zone + ": " + c.operation + "(" + formatArgs(c.arguments) + ")",
          detail: c.status + (c.reason ? " (" + c.reason + ")" : "") + ", sim " + c.sim_seconds + " s",
          seq: null,
          after: after,
        });
      });
      pushMessages();
      delete msgAfter[after];
      delete byAfter[after];
    }
    flushFactory(0);
    records.forEach(function (r) {
      var f = r.frame;
      if (r.plane === "run" && r.dir === "request") {
        var resume = (r.request && r.request.resume) || [];
        resume.forEach(function (entry) {
          rows.push({
            kind: "approval",
            label: "operator resumes the run",
            detail: "approved: " + String(entry.payload && entry.payload.approved),
            seq: r.seq,
          });
        });
        return;
      }
      if (r.plane !== "stream" || !f) return;
      var cao = meta(f);
      if (f.type === "SUBAGENT_STARTED") {
        rows.push({
          kind: "agent",
          label: cao.terminalId ? "agent starts: " + cao.terminalId : "session starts",
          detail: cao.terminalId ? f.name + " (" + (cao.provider || "") + ")" : f.name,
          seq: r.seq,
        });
      } else if (f.type === "SUBAGENT_FINISHED") {
        rows.push({
          kind: "agent",
          label: cao.terminalId ? "agent ends: " + cao.terminalId : "session ends",
          detail: "endReason: " + (cao.endReason || ""),
          seq: r.seq,
        });
      } else if (f.type === "TOOL_CALL_START") {
        calls += 1;
        opened[f.toolCallId] = rows.length;
        rows.push({
          kind: "call",
          label: cao.sender + " -> " + cao.receiver + ": " + f.toolCallName,
          detail: "opened",
          seq: r.seq,
          ordinal: calls,
        });
        flushFactory(calls);
      } else if (f.type === "TOOL_CALL_END") {
        var start = rows[opened[f.toolCallId]];
        rows.push({
          kind: "call",
          label: start ? start.label : f.toolCallId,
          detail: "closed by " + (cao.closedBy || "unknown"),
          seq: r.seq,
        });
      } else if (f.type === "CUSTOM" && f.name === "cao.generative_ui" && f.value) {
        var v = f.value;
        if (v.component !== "approval_card") return;
        var p = v.props || {};
        rows.push({
          kind: "approval",
          label: "approval card" + (p.resolved ? " resolved" : " raised"),
          detail: p.resolved ? "outcome: " + p.outcome : "options: " + (p.options || []).join(", "),
          seq: r.seq,
        });
      }
    });
    // Any entry whose ordinal never appeared (a shorter trace) goes last, in order.
    Object.keys(byAfter)
      .concat(Object.keys(msgAfter).filter(function (k) { return !(k in byAfter); }))
      .map(Number)
      .sort(function (a, b) { return a - b; })
      .forEach(flushFactory);
    return rows;
  }

  // A cao-dojo-trace/1 file: one _meta line, then one record per line. Blank lines are
  // skipped. A bad line throws an error naming its 1-based line number; a file whose first
  // record is not the _meta line throws rather than reading a record as the header.
  function parseNdjson(text) {
    var parsed = [];
    String(text).split("\n").forEach(function (l, i) {
      if (l.trim() === "") return;
      try {
        parsed.push(JSON.parse(l));
      } catch (e) {
        throw new Error("trace line " + (i + 1) + ": " + e.message);
      }
    });
    if (!parsed[0] || !parsed[0]._meta) throw new Error("trace has no _meta line");
    return { meta: parsed[0]._meta, records: parsed.slice(1) };
  }

  return { KINDS: KINDS, buildRows: buildRows, parseNdjson: parseNdjson };
});
