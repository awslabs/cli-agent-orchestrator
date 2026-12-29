// The views against a STRICT host.
//
// `ui/initialize` once carried `clientInfo`, where the ext-apps schema requires `appInfo`. A host
// built on the SDK answers JSON-RPC -32603 ("expected object ... path [params, appInfo]") and the
// view stays hidden (seen in MCPJam 3.31.0's Claude and Cursor panes). Our test hosts answered anything, so every test passed. These tests pin three
// things: the checker (`e2e/sdkContract.mjs`) says what the SDK would say; the host built on it
// refuses what the SDK would refuse; and the real `McpApp` passes it on every message it sends.

import { describe, expect, it } from "vitest";
import {
  checkResult,
  checkViewFrame,
  INVALID_REQUEST_ERROR_CODE,
} from "../../e2e/sdkContract.mjs";
import { McpApp } from "../shared/mcpApp";
import { HOST_PROTOCOL_VERSION, MockHost } from "./mockHost";

const INITIALIZE = {
  jsonrpc: "2.0",
  id: 1,
  method: "ui/initialize",
  params: {
    protocolVersion: "2026-01-26",
    appCapabilities: { availableDisplayModes: ["inline", "fullscreen"] },
    appInfo: { name: "cao-mcp-app", version: "0.1.0" },
  },
};

function withParams(params: Record<string, unknown>) {
  return { ...INITIALIZE, params };
}

describe("sdkContract: what the SDK schema accepts and refuses", () => {
  it("accepts the handshake the SDK's own App sends", () => {
    expect(checkViewFrame(INITIALIZE)).toEqual([]);
  });

  it("refuses the old handshake: no appInfo, an unknown clientInfo", () => {
    const { appInfo: _dropped, ...rest } = INITIALIZE.params;
    const problems = checkViewFrame(
      withParams({
        ...rest,
        clientInfo: { name: "cao-mcp-app", version: "0.1.0" },
      }),
    );
    expect(problems).toContain(
      "ui/initialize.params.appInfo: required, missing",
    );
    expect(problems.join("\n")).toMatch(/clientInfo: unknown key/);
  });

  it("refuses clientInfo even beside appInfo (the JSON Schema allows no other key)", () => {
    const problems = checkViewFrame(
      withParams({
        ...INITIALIZE.params,
        clientInfo: { name: "cao-mcp-app", version: "0.1.0" },
      }),
    );
    expect(problems).toEqual([
      "ui/initialize.params.clientInfo: unknown key (the schema allows no other keys)",
    ]);
  });

  it.each([
    [
      "no protocolVersion",
      { ...INITIALIZE.params, protocolVersion: undefined },
    ],
    [
      "no appCapabilities",
      { ...INITIALIZE.params, appCapabilities: undefined },
    ],
    [
      "appInfo without a version",
      { ...INITIALIZE.params, appInfo: { name: "x" } },
    ],
    [
      "a display mode the schema does not list",
      {
        ...INITIALIZE.params,
        appCapabilities: { availableDisplayModes: ["sideways"] },
      },
    ],
    [
      "an unknown capability",
      { ...INITIALIZE.params, appCapabilities: { teleport: {} } },
    ],
  ])("refuses a handshake with %s", (_name, params) => {
    expect(
      checkViewFrame(withParams(params as Record<string, unknown>)),
    ).not.toEqual([]);
  });

  it("checks the envelope: version, request id, notification id, unknown method", () => {
    expect(checkViewFrame({ ...INITIALIZE, jsonrpc: "1.0" })).not.toEqual([]);
    expect(checkViewFrame({ ...INITIALIZE, id: undefined })).not.toEqual([]);
    expect(
      checkViewFrame({
        jsonrpc: "2.0",
        id: 2,
        method: "ui/notifications/initialized",
        params: {},
      }),
    ).not.toEqual([]);
    expect(
      checkViewFrame({
        jsonrpc: "2.0",
        id: 2,
        method: "ui/teleport",
        params: {},
      }),
    ).not.toEqual([]);
  });

  it("accepts each other message a View may send, and refuses a malformed one", () => {
    const check = (method: string, params?: unknown, id?: number) =>
      checkViewFrame({ jsonrpc: "2.0", ...(id ? { id } : {}), method, params });
    expect(check("ui/notifications/initialized", {})).toEqual([]);
    expect(
      check("ui/notifications/size-changed", { width: 640, height: 480 }),
    ).toEqual([]);
    expect(
      check(
        "ui/update-model-context",
        { content: [{ type: "text", text: "hi" }] },
        2,
      ),
    ).toEqual([]);
    expect(check("ui/open-link", { url: "http://127.0.0.1:9889" }, 3)).toEqual(
      [],
    );
    expect(check("ui/request-display-mode", { mode: "fullscreen" }, 4)).toEqual(
      [],
    );
    expect(
      check("tools/call", { name: "render_dashboard", arguments: {} }, 5),
    ).toEqual([]);

    expect(check("ui/open-link", {}, 3)).not.toEqual([]);
    expect(check("ui/request-display-mode", { mode: "modal" }, 4)).not.toEqual(
      [],
    );
    expect(
      check("ui/notifications/size-changed", { width: "wide" }),
    ).not.toEqual([]);
    expect(
      check("ui/update-model-context", { content: [{ type: "text" }] }, 2),
    ).not.toEqual([]);
  });

  it("checks the host's ui/initialize result: it must carry protocolVersion and hostInfo", () => {
    const good = {
      protocolVersion: HOST_PROTOCOL_VERSION,
      hostInfo: { name: "h", version: "1" },
      hostCapabilities: { openLinks: {} },
      hostContext: {},
    };
    expect(checkResult("ui/initialize", good)).toEqual([]);
    expect(
      checkResult("ui/initialize", { hostContext: {}, hostCapabilities: {} }),
    ).not.toEqual([]);
    expect(
      checkResult("ui/initialize", {
        ...good,
        hostCapabilities: { openLinks: true },
      }),
    ).not.toEqual([]);
  });
});

describe("the strict MockHost", () => {
  it("answers a handshake the SDK would refuse with -32603, and records it", async () => {
    const host = new MockHost();
    const replies: unknown[] = [];
    host.appWindow.addEventListener("message", (event) =>
      replies.push((event as unknown as { data: unknown }).data),
    );
    const { appInfo: _dropped, ...rest } = INITIALIZE.params;

    host.appTarget.postMessage({
      ...INITIALIZE,
      params: {
        ...rest,
        clientInfo: { name: "cao-mcp-app", version: "0.1.0" },
      },
    });
    await Promise.resolve();

    expect(replies).toHaveLength(1);
    expect((replies[0] as { error: { code: number } }).error.code).toBe(
      INVALID_REQUEST_ERROR_CODE,
    );
    expect(host.initialized).toBe(false);
    expect(host.violations).toHaveLength(1);
    expect(host.violations[0]).toContain("params.appInfo: required, missing");
    host.violations.length = 0; // expected here; setup.ts fails any test that leaves one behind
  });

  it("drops a malformed notification and records it", async () => {
    const host = new MockHost();
    host.appTarget.postMessage({
      jsonrpc: "2.0",
      method: "ui/notifications/size-changed",
      params: { width: "wide" },
    });
    await Promise.resolve();
    expect(host.violations).toHaveLength(1);
    host.violations.length = 0;
  });
});

describe("McpApp against the strict host", () => {
  function connected() {
    const host = new MockHost({
      hostCapabilities: { openLinks: {}, serverTools: {} },
      tools: {
        render_dashboard: () => ({ sessions: [] }),
        cao_fetch_history: () => ({ events: [] }),
      },
    });
    // Record every frame the View posts, then hand it to the host as usual.
    const sent: any[] = [];
    const target = {
      postMessage: (data: unknown) => {
        sent.push(data);
        host.appTarget.postMessage(data);
      },
    };
    const app = new McpApp({
      scope: host.appWindow as unknown as Window,
      target: target as unknown as Window,
    });
    return { host, app, sent };
  }

  it("completes the handshake with appInfo, and sends no clientInfo", async () => {
    const { host, app, sent } = connected();

    await app.connect();

    const seen = sent.find((frame) => frame.method === "ui/initialize");
    expect(host.initialized).toBe(true);
    expect(host.violations).toEqual([]);
    expect(seen.params.appInfo).toEqual({
      name: "cao-mcp-app",
      version: "0.1.0",
    });
    expect("clientInfo" in seen.params).toBe(false);
    expect(seen.params.protocolVersion).toBe("2026-01-26");
  });

  it("sends only messages the SDK schema accepts, through every public method", async () => {
    const { host, app } = connected();
    await app.connect();

    await app.callServerTool("render_dashboard");
    await app.fetchHistory(10, ["launch"]);
    await app.updateModelContext([{ type: "text", text: "note" }], { n: 1 });
    await app.silentlyNoteToModel("summary");
    await app.openLink("http://127.0.0.1:9889");
    await expect(app.requestDisplayMode("fullscreen")).resolves.toBe(
      "fullscreen",
    );

    expect(host.violations).toEqual([]);
    expect(host.toolCalls.map((c) => c.name)).toEqual([
      "render_dashboard",
      "cao_fetch_history",
    ]);
    expect(host.openedLinks).toEqual(["http://127.0.0.1:9889"]);
  });
});
