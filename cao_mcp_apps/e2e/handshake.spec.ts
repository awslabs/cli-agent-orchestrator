// E2E tier: the handshake against a STRICT host.
//
// `e2e/host.js` refuses, like a host built on the ext-apps SDK, any frame from a View that breaks
// the SDK's schema (`e2e/sdkContract.mjs`). A View that fails the handshake there never sends
// `ui/notifications/initialized`, and a real host would never reveal it. This spec loads every
// built view and asserts that each one initializes and that the host refused nothing.

import { expect, test } from "@playwright/test";

type HostWindow = {
  __host: {
    settled(): Promise<unknown>;
    violations(): string[];
    initializedViews(): string[];
  };
};

for (const [view, expected] of [
  ["dashboard", ["dashboard"]],
  ["agent", ["agent"]],
  ["event-stream", ["event-stream"]],
  ["graph", ["graph"]],
  ["combo", ["agent", "event-stream"]],
] as const) {
  test(`a strict host accepts the ${view} view's handshake and everything it sends next`, async ({
    page,
  }) => {
    await page.goto(`/host.html?view=${view}`);
    await page.evaluate(() =>
      (window as unknown as HostWindow).__host.settled(),
    );
    // Give the first poll, model-context note and tool calls time to cross the wire.
    await page.waitForTimeout(500);

    const violations = await page.evaluate(() =>
      (window as unknown as HostWindow).__host.violations(),
    );
    const initialized = await page.evaluate(() =>
      (window as unknown as HostWindow).__host.initializedViews(),
    );
    expect(violations).toEqual([]);
    expect(initialized.sort()).toEqual([...expected].sort());
  });
}
