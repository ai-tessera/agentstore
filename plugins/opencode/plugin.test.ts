/**
 * P0 main plugin tests: chat.message capture / first-message injection / degraded robustness / prefix mapping / artifact capture / port fallback
 *
 * Strategy: stub globalThis.fetch to capture the mem0ai client's HTTP calls (URL/method/body),
 * mock OpenCode ctx (app.log + $ shell); AGENTSTORE_URL points at a test host for assertions.
 */
import { afterEach, describe, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

import AgentStorePlugin from "./opencode-mem0";
import { extractMemories, extractUserText, formatMemLine, relAgeTag, readPortFile } from "./core/entry-utils";

const HOST = "http://127.0.0.1:9988";
const originalFetch = globalThis.fetch;
const originalUrl = process.env.AGENTSTORE_URL;
const originalHome = process.env.HOME;
const originalSettings = process.env.AGENTSTORE_SETTINGS;

type Captured = { url: string; method: string; body: string };

function makeFetch(calls: Captured[], opts: { fail?: boolean } = {}) {
  return async (input: any, init: any) => {
    const url = typeof input === "string" ? input : input.toString();
    const body = init?.body ? String(init.body) : "";
    calls.push({ url, method: init?.method ?? "GET", body });
    if (opts.fail) throw new Error("ECONNREFUSED");
    const json = (data: any) =>
      new Response(JSON.stringify(data), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    if (url.includes("/v1/ping/")) return json({ status: "ok" });
    if (url.includes("/v1/memories/") || url.includes("/v3/memories/")) return json({ results: [], count: 0 });
    if (url.includes("/artifacts"))
      return json({ artifact_id: "art-test0001", type: "md", s3_path: "s3://f/test/art-test0001.md" });
    return json({ results: [] });
  };
}

function makeCtx(overrides: Record<string, unknown> = {}) {
  const shell: any = (_strings: TemplateStringsArray, ..._vals: any[]) => ({
    quiet: async () => ({ stdout: "main\n" }),
  });
  return {
    client: { app: { log: async () => {} } },
    $: shell,
    worktree: "/proj",
    directory: "/proj",
    ...overrides,
  } as any;
}

async function makePlugin(
  calls: Captured[],
  opts: { fail?: boolean; settings?: Record<string, unknown>; ctx?: Record<string, unknown> } = {},
) {
  process.env.AGENTSTORE_URL = HOST;
  const home = mkdtempSync(join(tmpdir(), "as-plugin-"));
  process.env.HOME = home;
  // Force buffer persistence into the temp home so tests never collide via ~/.mem0/
  if (!opts.settings) opts.settings = {};
  const settingsFile = join(home, "settings.json");
  writeFileSync(settingsFile, JSON.stringify(opts.settings));
  process.env.AGENTSTORE_SETTINGS = settingsFile;
  globalThis.fetch = makeFetch(calls, opts) as any;
  const plugin = (await AgentStorePlugin(makeCtx(opts.ctx), {})) as any;
  return plugin;
}

const flush = () => new Promise((r) => setTimeout(r, 30));

afterEach(async () => {
  globalThis.fetch = originalFetch;
  if (originalUrl === undefined) delete process.env.AGENTSTORE_URL;
  else process.env.AGENTSTORE_URL = originalUrl;
  if (originalHome === undefined) delete process.env.HOME;
  else process.env.HOME = originalHome;
  if (originalSettings === undefined) delete process.env.AGENTSTORE_SETTINGS;
  else process.env.AGENTSTORE_SETTINGS = originalSettings;
  // Drain any pending async POSTs before the next test to avoid cross-test leaks
  await new Promise((r) => setTimeout(r, 500));
});

describe("chat.message capture pipeline", () => {
  test("user messages accumulate into batch capture → one mem0.add carries the batch + auto_capture metadata", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    // Accumulation gate: default capture_every=10, whole batch submitted at 10 (1st..9th no longer dropped)
    const texts = Array.from({ length: 10 }, (_, i) => `第${i + 1}条足够长的用户消息`);
    for (const text of texts) {
      await hooks["chat.message"]({}, { parts: [{ type: "text", text }] });
    }
    await flush();

    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    const body = adds[0].body;
    expect(body).toContain("auto_capture");
    for (const text of texts) {
      expect(body).toContain(text);
    }
    expect(body).toContain('"infer":true');
  });

  test("capture_every=2 config takes effect → batch capture every 2 messages", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { settings: { capture_every: 2 } });
    for (const text of ["配置批第一条用户消息", "配置批第二条用户消息", "配置批第三条用户消息"]) {
      await hooks["chat.message"]({}, { parts: [{ type: "text", text }] });
    }
    await flush();

    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    expect(adds[0].body).toContain("配置批第一条用户消息");
    expect(adds[0].body).toContain("配置批第二条用户消息");
    expect(adds[0].body).not.toContain("配置批第三条用户消息");
  });

  test("no capture below threshold; residual buffer flushed before compaction", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    for (const text of ["残余缓冲里的第一条用户消息", "残余缓冲里的第二条用户消息"]) {
      await hooks["chat.message"]({}, { parts: [{ type: "text", text }] });
    }
    await flush();
    const autoAdds = () =>
      calls.filter(
        (c) => c.method === "POST" && c.url.includes("/v3/memories/add/") && c.body.includes("auto_capture"),
      );
    expect(autoAdds().length).toBe(0);

    await hooks["experimental.session.compacting"]({ sessionID: "ses_compact" }, { context: [] });
    await flush();
    expect(autoAdds().length).toBe(1);
    expect(autoAdds()[0].body).toContain("残余缓冲里的第一条用户消息");
    expect(autoAdds()[0].body).toContain("残余缓冲里的第二条用户消息");
    expect(autoAdds()[0].body).toContain("pre-compaction");
  });

  test("overly short messages not captured", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: "短" }] });
    await flush();
    const adds = calls.filter(
      (c) => c.method === "POST" && (c.url.includes("/v1/memories/") || c.url.includes("/v3/memories/")),
    );
    expect(adds.filter((c) => c.url.includes("/v3/memories/add/")).length).toBe(0);
  });

  test("messages over 4000 chars are truncated before capture (token cost cap)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { settings: { capture_every: 1 } });
    const long = "足够长的前缀" + "x".repeat(5000);
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: long }] });
    await flush();
    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    expect(adds[0].body).toContain("足够长的前缀");
    // Body must carry the truncated 4000-char text, not the full 5000-char input
    expect(adds[0].body).not.toContain("x".repeat(4001));
  });
});

describe("first-message injection", () => {
  test("transform inserts Memory Context block before first user message, idempotently", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    // Trigger init (populates systemContext)
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: "这是一条足够长的用户消息内容" }] });
    await flush();

    const messages = [{ info: { role: "user" }, parts: [{ type: "text", text: "原始问题" }] }];
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    expect(messages[0].parts[0].text).toContain("## AgentStore Memory Context");

    // Idempotent: second insert does not duplicate
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    const count = messages[0].parts.filter((p: any) => String(p.text).includes("## AgentStore Memory Context")).length;
    expect(count).toBe(1);
  });
});

describe("checkpoint task injection scene (F7/#21)", () => {
  test("non-git directory: scene takes ctx.directory, not worktree=/ (same source as restored session records)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/", directory: "/tmp/opencode" } });
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: "这是一条足够长的用户消息内容" }] });
    await flush();
    const taskCalls = calls.filter((c) => c.url.includes("/tasks/active"));
    expect(taskCalls.length).toBeGreaterThan(0);
    expect(taskCalls[0].url).toContain("scene=%2Ftmp%2Fopencode");
  });

  test("git repo subdirectory: directory wins over worktree", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/repo", directory: "/repo/sub" } });
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: "这是一条足够长的用户消息内容" }] });
    await flush();
    const taskCalls = calls.filter((c) => c.url.includes("/tasks/active"));
    expect(taskCalls.length).toBeGreaterThan(0);
    expect(taskCalls[0].url).toContain("scene=%2Frepo%2Fsub");
  });
});

describe("degraded robustness", () => {
  test("hooks degrade silently without throwing when service unreachable", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { fail: true });
    // Must not throw (all fetches fail)
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: "这是一条足够长的用户消息内容" }] });
    await flush();
    await hooks["experimental.chat.messages.transform"](
      {},
      {
        messages: [{ info: { role: "user" }, parts: [{ type: "text", text: "问题" }] }],
      },
    );
  });
});

describe("tool hooks", () => {
  test("writing MEMORY.md is intercepted by the before hook", async () => {
    const hooks = await makePlugin([]);
    let threw = false;
    try {
      await hooks["tool.execute.before"]({ tool: "Write" }, { args: { file_path: "/proj/MEMORY.md" } });
    } catch {
      threw = true;
    }
    expect(threw).toBe(true);
    // Normal paths pass through
    await hooks["tool.execute.before"]({ tool: "Write" }, { args: { file_path: "/proj/src/index.ts" } });
  });

  test("in-project file write → artifact_event (infer=false)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: "/proj/docs/report.md" } },
      { title: "周报", output: "ok" },
    );
    await flush();
    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBeGreaterThanOrEqual(1);
    expect(adds[0].body).toContain("artifact_event");
    expect(adds[0].body).toContain('"infer":false');
    expect(adds[0].body).toContain("/proj/docs/report.md");
  });

  test("out-of-project doc write → POST /artifacts full save (F8)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/proj", directory: "/proj" } });
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: "/tmp/out.md", content: "工程外测试内容" },
        sessionID: "ses_f8test",
      },
      {},
    );
    await flush();
    const artCalls = calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts"));
    expect(artCalls.length).toBe(1);
    expect(artCalls[0].body).toContain("工程外测试内容");
    expect(artCalls[0].body).toContain("auto-captured");
    expect(artCalls[0].body).toContain("/tmp/out.md");
    const inProject = calls.filter((c) => c.url.includes("/v3/memories/add/") && c.body.includes("artifact_event"));
    expect(inProject.length).toBe(0);
  });
});

describe("pure functions", () => {
  test("formatMemLine prefix mapping", () => {
    expect(formatMemLine({ memory: "x" })).toBe("- x");
    expect(formatMemLine({ memory: "x", type: "knowledge" })).toBe("- [Knowledge] x");
    expect(formatMemLine({ memory: "x", type: "episode" })).toBe("- [Episode] x");
    expect(formatMemLine({ memory: "x", type: "rule" })).toBe("- [Rule] x");
    expect(formatMemLine({ memory: "x", type: "rule", polarity: "warning" })).toBe("- [Pitfall Rule] x");
    expect(formatMemLine({ memory: "x", type: "rule", polarity: "recovery" })).toBe("- [Troubleshooting Rule] x");
  });

  test("relAgeTag granularity boundaries (floor semantics, 30d/365d approximations)", () => {
    const NOW = Date.parse("2026-12-20T12:00:00Z");
    expect(relAgeTag(undefined, NOW)).toBeNull();
    expect(relAgeTag("garbage", NOW)).toBeNull();
    expect(relAgeTag("2026-12-20T11:59:30Z", NOW)).toBe("(0min ago)");
    expect(relAgeTag("2026-12-20T11:01:00Z", NOW)).toBe("(59min ago)");
    expect(relAgeTag("2026-12-20T11:00:00Z", NOW)).toBe("(1h ago)");
    expect(relAgeTag("2026-12-19T13:00:00Z", NOW)).toBe("(23h ago)");
    expect(relAgeTag("2026-12-19T12:00:00Z", NOW)).toBe("(1d ago)");
    expect(relAgeTag("2026-11-21T12:00:00Z", NOW)).toBe("(29d ago)");
    expect(relAgeTag("2026-11-20T12:00:00Z", NOW)).toBe("(1mo ago)");
    expect(relAgeTag("2025-12-22T12:00:00Z", NOW)).toBe("(12mo ago)");
    expect(relAgeTag("2025-12-20T12:00:00Z", NOW)).toBe("(1y ago)");
    expect(relAgeTag("2024-08-20T12:00:00Z", NOW)).toBe("(2y ago)");
    // Clock skew (future timestamp) clamps to zero rather than going negative
    expect(relAgeTag("2026-12-20T13:00:00Z", NOW)).toBe("(0min ago)");
  });

  test("formatMemLine relative-age tag (2026-12-17 todo F)", () => {
    const NOW = Date.parse("2026-12-20T12:00:00Z");
    const realNow = Date.now;
    Date.now = () => NOW;
    try {
      // Missing created_at -> no age tag (output unchanged vs pre-F)
      expect(formatMemLine({ memory: "x" })).toBe("- x");
      expect(formatMemLine({ memory: "x", created_at: "2026-11-20T12:00:00Z" })).toBe("- (1mo ago) x");
      // Age tag sits after the source tag, before the text
      expect(formatMemLine({ memory: "x", type: "rule", created_at: "2026-09-20T12:00:00Z" })).toBe(
        "- [Rule] (3mo ago) x",
      );
      // Production call pattern: bare Array.map must not corrupt the age tag --
      // the map callback's extra (index, array) arguments would silently land in
      // a second parameter (the map(parseInt) trap); formatMemLine stays
      // single-parameter so this keeps working.
      const lines = [
        { memory: "a", created_at: "2026-11-20T12:00:00Z" },
        { memory: "b", created_at: "2026-12-19T12:00:00Z" },
      ].map(formatMemLine);
      expect(lines).toEqual(["- (1mo ago) a", "- (1d ago) b"]);
    } finally {
      Date.now = realNow;
    }
  });

  test("extractMemories carries created_at (top-level or hybrid-nested metadata)", () => {
    const [a, b, c] = extractMemories({
      results: [
        { id: "1", memory: "x", created_at: "2026-01-01T00:00:00Z" },
        { id: "2", memory: "y", metadata: { created_at: "2026-02-02T00:00:00Z" } },
        { id: "3", memory: "z" },
      ],
    });
    expect(a.created_at).toBe("2026-01-01T00:00:00Z");
    expect(b.created_at).toBe("2026-02-02T00:00:00Z"); // hybrid-search path nests payload under metadata
    expect(c.created_at).toBeUndefined();
  });

  test("extractUserText：parts 文本拼接 / synthetic 过滤 / message 兜底", () => {
    expect(
      extractUserText(
        {},
        {
          parts: [
            { type: "text", text: "a" },
            { type: "text", text: "b", synthetic: true },
          ],
        },
      ),
    ).toBe("a");
    expect(extractUserText({ message: { content: "hello" } }, {})).toBe("hello");
    expect(extractUserText({}, {})).toBe("");
  });

  test("extractMemories 兼容 results 包装与裸数组", () => {
    expect(extractMemories({ results: [{ memory: "m", id: "1" }] })[0].memory).toBe("m");
    expect(extractMemories([{ memory: "m2", id: "2" }])[0].memory).toBe("m2");
    expect(extractMemories(null)).toEqual([]);
  });

  test("readPortFile：端口文件存在读端口，缺失回退 null", () => {
    const dir = mkdtempSync(join(tmpdir(), "as-port-"));
    expect(readPortFile(dir)).toBeNull();
    const { mkdirSync } = require("fs");
    mkdirSync(join(dir, ".agentstore"), { recursive: true });
    writeFileSync(join(dir, ".agentstore", "agentstore.port"), "9527");
    expect(readPortFile(dir)).toBe("http://127.0.0.1:9527");
  });
});
