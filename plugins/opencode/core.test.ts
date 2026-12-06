/** Basic tests for core/ helper modules */
import { describe, expect, test } from "bun:test";

import { formatMemoryList, truncateOutput } from "./core/formatting";
import { entityAddParams, entitySearchFilters, parseProjectFromRemote } from "./core/identity";
import { redactSecrets } from "./core/lifecycle";

describe("core/formatting", () => {
  test("truncateOutput truncates overlong output", () => {
    const long = Array.from({ length: 300 }, (_, i) => `line${i}`).join("\n");
    const out = truncateOutput(long, 50_000, 200);
    expect(out.split("\n").length).toBeLessThanOrEqual(202); // 200 lines + truncation notice (1-2 lines)
    expect(out).toContain("line0");
  });

  test("formatMemoryList compact output", () => {
    const out = formatMemoryList([{ memory: "记住这个决定" }]);
    expect(out).toContain("记住这个决定");
  });
});

describe("core/identity", () => {
  test("parseProjectFromRemote: git@/https/trailing-.git normalization", () => {
    expect(parseProjectFromRemote("git@github.com:ai-tessera/agentstore.git")).toBe("ai-tessera-agentstore");
    expect(parseProjectFromRemote("https://github.com/a/b.git")).toBe("a-b");
    expect(parseProjectFromRemote("not-a-remote")).toBeNull();
  });

  test("entityAddParams/entitySearchFilters generate correctly", () => {
    const add = entityAddParams({ userId: "u", agentId: "a", runId: "r" } as any, "default");
    expect(add.userId).toBe("u");
    expect(add.agentId).toBe("a");
    const search = entitySearchFilters({ userId: "u" } as any);
    expect(search).toBeTruthy();
  });
});

describe("core/lifecycle", () => {
  test("redactSecrets redacts common secret shapes", () => {
    const redacted = redactSecrets("token=sk-abcdef1234567890abcdef");
    expect(redacted).not.toContain("sk-abcdef1234567890abcdef");
  });
});
