// A small, dependency-free check of the MCP Apps wire messages, for our own test hosts.
//
// WHY THIS EXISTS. The views once sent `clientInfo` in `ui/initialize`. The SDK's
// `McpUiInitializeRequestSchema` names that field `appInfo` and requires it, so a host built on
// the SDK refuses the handshake. MCPJam 3.31.0 does: its Claude and Cursor panes answer JSON-RPC
// -32603, "expected object ... path [params, appInfo]", and leave the view hidden. Our two test hosts (`src/test/mockHost.ts`
// and `e2e/host.js`) answered whatever they were sent, so nothing noticed. Both now run every frame
// from the View through `checkViewFrame` and refuse what the SDK would refuse.
//
// SOURCE OF TRUTH. `@modelcontextprotocol/ext-apps` (checked against 1.7.5), file
// `src/generated/schema.json`, the `McpUi*Request`, `*Notification`, `*Result` definitions. That
// schema sets `additionalProperties: false` on the params of every message below, so unknown keys
// are refused here too. (The SDK's own zod parsers strip unknown keys instead, so an extra key is
// harmless to an SDK host but not to a host that validates with the JSON Schema.)
//
// WHY `appInfo` ALONE. No ext-apps release has ever read `clientInfo`: `appInfo` is in the
// `ui/initialize` types of all 43 tags from v0.0.2 to v2.2.0 and `clientInfo` is in none of them.
// The stable spec's one `clientInfo` example is for the generic `initialize` request, not `ui/initialize`.
//
// WHY NOT THE SDK ITSELF. Importing it needs `@modelcontextprotocol/ext-apps` plus its peers
// `@modelcontextprotocol/sdk` and `zod` in `cao_mcp_apps/package.json` and the lockfile (the package
// has none of the three today). That is a new dependency tree for test code only, and the
// dependency gate (`test:dependencies`) would have to review it. This file is the small
// alternative: a few hundred lines, mostly shapes, and a reviewer can read them against the schema.
//
// WHAT IT DOES NOT CHECK: `tools/call` results (core MCP, not in the ext-apps schema), and the
// `_meta` and capability details inside a host's reply beyond their names.

// ---- shapes ---------------------------------------------------------------------------------

const str = { t: "string" };
const num = { t: "number" };
const bool = { t: "boolean" };
const any = { t: "any" };
const enumOf = (...values) => ({ t: "enum", values });
const arrayOf = (item) => ({ t: "array", item });
const anyOf = (...shapes) => ({ t: "anyOf", shapes });
/** An object. `extra: false` refuses keys that are not listed (the SDK schema's rule). */
const object = (props, required = [], extra = false) => ({
  t: "object",
  props,
  required,
  extra,
});
const record = (value) => ({ t: "record", value });

const DISPLAY_MODE = enumOf("inline", "fullscreen", "pip");

const IMPLEMENTATION = object(
  {
    name: str,
    title: str,
    version: str,
    description: str,
    websiteUrl: str,
    icons: arrayOf(
      object(
        {
          src: str,
          mimeType: str,
          sizes: arrayOf(str),
          theme: enumOf("light", "dark"),
        },
        ["src"],
      ),
    ),
  },
  ["name", "version"],
);

const APP_CAPABILITIES = object({
  experimental: record(record(any)),
  tools: object({ listChanged: bool }),
  availableDisplayModes: arrayOf(DISPLAY_MODE),
});

const CONTENT_BLOCK = anyOf(
  object({ type: enumOf("text"), text: str, annotations: any, _meta: any }, [
    "type",
    "text",
  ]),
  object(
    {
      type: enumOf("image"),
      data: str,
      mimeType: str,
      annotations: any,
      _meta: any,
    },
    ["type", "data", "mimeType"],
  ),
  object(
    {
      type: enumOf("audio"),
      data: str,
      mimeType: str,
      annotations: any,
      _meta: any,
    },
    ["type", "data", "mimeType"],
  ),
  object(
    {
      type: enumOf("resource_link"),
      name: str,
      title: str,
      uri: str,
      description: str,
      mimeType: str,
      annotations: any,
      icons: any,
      _meta: any,
    },
    ["type", "name", "uri"],
  ),
  object(
    { type: enumOf("resource"), resource: any, annotations: any, _meta: any },
    ["type", "resource"],
  ),
);

const HOST_CAPABILITIES = object({
  experimental: record(record(any)),
  openLinks: object({}),
  downloadFile: object({}),
  serverTools: object({ listChanged: bool }),
  serverResources: object({ listChanged: bool }),
  logging: object({}),
  sandbox: object({ permissions: any, csp: any }),
  updateModelContext: any,
  message: any,
  sampling: any,
});

// What a View may send, by method: [kind, params shape, params required].
const VIEW_TO_HOST = {
  "ui/initialize": [
    "request",
    object(
      {
        appInfo: IMPLEMENTATION,
        appCapabilities: APP_CAPABILITIES,
        protocolVersion: str,
      },
      ["appInfo", "appCapabilities", "protocolVersion"],
    ),
    true,
  ],
  "ui/notifications/initialized": ["notification", object({}), false],
  "ui/notifications/size-changed": [
    "notification",
    object({ width: num, height: num }),
    true,
  ],
  "ui/notifications/request-teardown": ["notification", object({}), false],
  "ui/update-model-context": [
    "request",
    object({ content: arrayOf(CONTENT_BLOCK), structuredContent: record(any) }),
    true,
  ],
  "ui/message": [
    "request",
    object({ role: enumOf("user"), content: arrayOf(CONTENT_BLOCK) }, [
      "role",
      "content",
    ]),
    true,
  ],
  "ui/open-link": ["request", object({ url: str }, ["url"]), true],
  "ui/request-display-mode": [
    "request",
    object({ mode: DISPLAY_MODE }, ["mode"]),
    true,
  ],
  // Plain MCP requests a View may forward through the host.
  "tools/call": [
    "request",
    object(
      { name: str, arguments: record(any), _meta: any, task: any },
      ["name"],
      true,
    ),
    true,
  ],
  "tools/list": ["request", object({ cursor: str, _meta: any }), false],
  "resources/list": ["request", object({ cursor: str, _meta: any }), false],
  "resources/read": [
    "request",
    object({ uri: str, _meta: any }, ["uri"]),
    true,
  ],
  ping: ["request", object({}, [], true), false],
  "notifications/message": [
    "notification",
    object({ level: str, data: any, logger: str }, ["level", "data"]),
    true,
  ],
};

// The result a Host owes the View, by request method.
const RESULTS = {
  "ui/initialize": object(
    {
      protocolVersion: str,
      hostInfo: IMPLEMENTATION,
      hostCapabilities: HOST_CAPABILITIES,
      hostContext: object({}, [], true),
    },
    ["protocolVersion", "hostInfo", "hostCapabilities", "hostContext"],
    true,
  ),
  "ui/update-model-context": object({}, [], true),
  "ui/message": object({ isError: bool }, [], true),
  "ui/open-link": object({ isError: bool }, [], true),
  "ui/request-display-mode": object({ mode: DISPLAY_MODE }, ["mode"], true),
};

// ---- the checker -----------------------------------------------------------------------------

function typeName(value) {
  if (value === null) return "null";
  if (Array.isArray(value)) return "array";
  return typeof value;
}

function walk(value, shape, path, problems) {
  switch (shape.t) {
    case "any":
      return;
    case "string":
    case "number":
    case "boolean":
      if (typeof value !== shape.t)
        problems.push(`${path}: expected ${shape.t}, got ${typeName(value)}`);
      return;
    case "enum":
      if (!shape.values.includes(value))
        problems.push(
          `${path}: expected one of ${shape.values.join("|")}, got ${JSON.stringify(value)}`,
        );
      return;
    case "array":
      if (!Array.isArray(value)) {
        problems.push(`${path}: expected array, got ${typeName(value)}`);
        return;
      }
      value.forEach((item, i) =>
        walk(item, shape.item, `${path}[${i}]`, problems),
      );
      return;
    case "anyOf": {
      const attempts = shape.shapes.map((s) => {
        const found = [];
        walk(value, s, path, found);
        return found;
      });
      if (!attempts.some((found) => found.length === 0))
        problems.push(
          `${path}: matches none of the allowed shapes (${attempts[0][0] ?? "?"}; ...)`,
        );
      return;
    }
    case "record":
      if (value === null || typeof value !== "object" || Array.isArray(value)) {
        problems.push(`${path}: expected object, got ${typeName(value)}`);
        return;
      }
      for (const [key, inner] of Object.entries(value))
        walk(inner, shape.value, `${path}.${key}`, problems);
      return;
    case "object": {
      if (value === null || typeof value !== "object" || Array.isArray(value)) {
        problems.push(`${path}: expected object, got ${typeName(value)}`);
        return;
      }
      for (const key of shape.required)
        if (!(key in value) || value[key] === undefined)
          problems.push(`${path}.${key}: required, missing`);
      for (const [key, inner] of Object.entries(value)) {
        if (inner === undefined) continue;
        if (key in shape.props)
          walk(inner, shape.props[key], `${path}.${key}`, problems);
        else if (!shape.extra)
          problems.push(
            `${path}.${key}: unknown key (the schema allows no other keys)`,
          );
      }
      return;
    }
    default:
      problems.push(`${path}: bad shape`);
  }
}

/** Problems with `value` against `shape`; an empty list means it passes. */
function problemsOf(value, shape, path) {
  const problems = [];
  walk(value, shape, path, problems);
  return problems;
}

/**
 * Problems with one frame the View sent to the Host. Empty means a strict SDK host would take it.
 * The envelope is JSON-RPC 2.0: a request has an `id`, a notification has none, and a response to a
 * Host request (`id` plus `result` or `error`, no `method`) is not checked here.
 */
export function checkViewFrame(frame) {
  if (frame === null || typeof frame !== "object")
    return ["frame: not an object"];
  if (frame.jsonrpc !== "2.0")
    return [`jsonrpc: expected "2.0", got ${JSON.stringify(frame.jsonrpc)}`];
  if (frame.method === undefined) return []; // a response to a Host request
  if (typeof frame.method !== "string") return ["method: expected string"];
  const entry = VIEW_TO_HOST[frame.method];
  if (!entry)
    return [
      `method: ${JSON.stringify(frame.method)} is not a message a View sends`,
    ];
  const [kind, shape, paramsRequired] = entry;
  const problems = [];
  const hasId = frame.id !== undefined && frame.id !== null;
  if (
    kind === "request" &&
    !(typeof frame.id === "number" || typeof frame.id === "string")
  )
    problems.push(`${frame.method}: a request needs a numeric or string id`);
  if (kind === "notification" && hasId)
    problems.push(`${frame.method}: a notification has no id`);
  const keys = Object.keys(frame).filter(
    (k) => !["jsonrpc", "id", "method", "params"].includes(k),
  );
  if (keys.length) problems.push(`frame: unknown keys ${keys.join(", ")}`);
  if (frame.params === undefined) {
    if (paramsRequired)
      problems.push(`${frame.method}.params: required, missing`);
  } else {
    problems.push(...problemsOf(frame.params, shape, `${frame.method}.params`));
  }
  return problems;
}

/** Problems with the `result` a Host returns for `method` (empty: valid, or no shape known). */
export function checkResult(method, result) {
  const shape = RESULTS[method];
  return shape ? problemsOf(result, shape, `${method}.result`) : [];
}

/** True for a View-to-Host request method (one that expects a reply). */
export function isViewRequest(method) {
  const entry = VIEW_TO_HOST[method];
  return Boolean(entry) && entry[0] === "request";
}

/** The JSON-RPC error a strict host answers an invalid request with (what MCPJam does). */
export const INVALID_REQUEST_ERROR_CODE = -32603;

/** One line for an error reply or a log: the first few problems, joined. */
export function describeProblems(problems) {
  return problems.slice(0, 4).join("; ");
}
