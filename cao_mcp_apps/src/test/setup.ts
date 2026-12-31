// Vitest setup: ensure each test starts with a clean DOM and auto-cleanup of
// rendered React trees.

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";
import { hostsInThisTest } from "./mockHost";

afterEach(() => {
  cleanup();
  // A strict host records every frame the SDK would have refused. Fail the test that sent one,
  // unless the test drained `violations` on purpose.
  const refused = hostsInThisTest.flatMap((host) => host.violations);
  hostsInThisTest.length = 0;
  if (refused.length)
    throw new Error(
      `a strict host refused ${refused.length} frame(s) from the View:\n  ${refused.join("\n  ")}`,
    );
});
