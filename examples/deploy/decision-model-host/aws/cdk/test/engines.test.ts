import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

const here = join(__dirname, "..");
const read = (path: string) => JSON.parse(readFileSync(join(here, path), "utf8"));

test("the engines floor covers the aws-cdk CLI floor", () => {
  const manifest = read("package.json");
  const lock = read("package-lock.json");
  assert.equal(lock.packages["node_modules/aws-cdk"].engines.node, ">= 22.0.0");
  assert.equal(manifest.engines.node, ">=22.0.0");
  assert.equal(lock.packages[""].engines.node, manifest.engines.node);
});
