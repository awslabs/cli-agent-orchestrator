// @vitest-environment node
// The demo recorder must never default to, or record beside, a live cao-server.
// No test here touches port 9889: a local listener stands in for the server and
// `caoPort` points the guard at it.

import net from "node:net";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CAO_SERVER_PORT,
  pickFreePort,
  portAnswers,
  resolveDemoPort,
} from "../../scripts/demo-port.mjs";

const open: net.Server[] = [];

function listen(): Promise<number> {
  return new Promise((resolve) => {
    const server = net.createServer();
    open.push(server);
    server.listen(0, "127.0.0.1", () =>
      resolve((server.address() as net.AddressInfo).port),
    );
  });
}

afterEach(async () => {
  await Promise.all(
    open.splice(0).map((s) => new Promise((r) => s.close(() => r(null)))),
  );
});

describe("demo port selection", () => {
  it("knows the cao-server port is 9889", () => {
    expect(CAO_SERVER_PORT).toBe(9889);
  });

  it("picks a free port that is not 9889 by default", async () => {
    const idle = await pickFreePort();
    const port = await resolveDemoPort({}, idle);
    expect(port).not.toBe(9889);
    expect(port).not.toBe(idle);
    expect(port).toBeGreaterThan(0);
  });

  it("asks the port source again when it hands out the port to avoid", async () => {
    const handed = [9889, 9889, 40001];
    const source = vi.fn(async () => handed.shift() as number);
    expect(await pickFreePort(9889, source)).toBe(40001);
    expect(source).toHaveBeenCalledTimes(3);
  });

  it("gives up when the port source only ever returns the port to avoid", async () => {
    const source = vi.fn(async () => 9889);
    await expect(pickFreePort(9889, source)).rejects.toThrow(
      /could not find a free loopback port/,
    );
    expect(source).toHaveBeenCalledTimes(10);
  });

  it("honours an explicit DEMO_PORT that is not the cao-server port", async () => {
    const idle = await pickFreePort();
    const wanted = await pickFreePort(idle);
    expect(await resolveDemoPort({ DEMO_PORT: String(wanted) }, idle)).toBe(
      wanted,
    );
  });

  it("refuses DEMO_PORT set to the cao-server port", async () => {
    const idle = await pickFreePort();
    await expect(
      resolveDemoPort({ DEMO_PORT: String(idle) }, idle),
    ).rejects.toThrow(/refusing to record on port/);
  });

  it("refuses to start while something answers on the cao-server port", async () => {
    const standIn = await listen();
    expect(await portAnswers(standIn)).toBe(true);
    await expect(resolveDemoPort({}, standIn)).rejects.toThrow(
      /something is listening/,
    );
    const other = await pickFreePort(standIn);
    await expect(
      resolveDemoPort({ DEMO_PORT: String(other) }, standIn),
    ).rejects.toThrow(/something is listening/);
  });

  it("rejects a DEMO_PORT that is not a port number", async () => {
    const idle = await pickFreePort();
    await expect(
      resolveDemoPort({ DEMO_PORT: "http://x" }, idle),
    ).rejects.toThrow(/must be a port number/);
  });
});
