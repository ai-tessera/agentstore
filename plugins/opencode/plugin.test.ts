/**
 * P0 main plugin tests: chat.message capture / first-message injection / degraded robustness / prefix mapping / artifact capture / port fallback
 *
 * Strategy: stub globalThis.fetch to capture the mem0ai client's HTTP calls (URL/method/body),
 * mock OpenCode ctx (app.log + $ shell); AGENTSTORE_URL points at a test host for assertions.
 */
import { afterEach, describe, expect, test } from "bun:test";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";

import AgentStorePlugin from "./opencode-mem0";
import { extractMemories, extractUserText, formatMemLine, relAgeTag, readPortFile } from "./core/entry-utils";
import {
  ZH_BATCH_MESSAGE,
  ZH_CONFIG_BATCH,
  ZH_IDLE_BATCH,
  ZH_LONG_MESSAGE,
  ZH_LONG_PREFIX,
  ZH_ORIGINAL_QUESTION,
  ZH_OUT_OF_PROJECT_CONTENT,
  ZH_PREFERENCE_MESSAGE,
  ZH_QUESTION,
  ZH_RECALL_MEMORY,
  ZH_RECALL_QUERY,
  ZH_REMEMBER_MESSAGE,
  ZH_REPORT_TITLE,
  ZH_RESIDUAL_BATCH,
  ZH_SHORT_MESSAGE,
} from "./fixtures.zh";

const HOST = "http://127.0.0.1:9988";
const originalFetch = globalThis.fetch;
const originalUrl = process.env.AGENTSTORE_URL;
const originalHome = process.env.HOME;
const originalSettings = process.env.AGENTSTORE_SETTINGS;
const originalConfig = process.env.AGENTSTORE_CONFIG;
const originalAppId = process.env.MEM0_APP_ID;

type Captured = { url: string; method: string; body: string };

function makeFetch(calls: Captured[], opts: { fail?: boolean; getAllCount?: number; searchResults?: any[] } = {}) {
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
    if (url.includes("/v3/memories/search/")) return json({ results: opts.searchResults ?? [] });
    if (url.includes("/v3/memories/add/")) return json({ results: [] });
    if (url.includes("/v1/memories/") || url.includes("/v3/memories/")) {
      return json({ results: [], count: opts.getAllCount ?? 0 });
    }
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
  opts: {
    fail?: boolean;
    getAllCount?: number;
    searchResults?: any[];
    settings?: Record<string, unknown>;
    ctx?: Record<string, unknown>;
    pluginOptions?: Record<string, unknown>;
    configYaml?: string;
  } = {},
) {
  process.env.AGENTSTORE_URL = HOST;
  const home = mkdtempSync(join(tmpdir(), "as-plugin-"));
  process.env.HOME = home;
  // Force buffer persistence into the temp home so tests never collide via ~/.agentstore/.mem0/
  if (!opts.settings) opts.settings = {};
  const settingsFile = join(home, "settings.json");
  writeFileSync(settingsFile, JSON.stringify(opts.settings));
  process.env.AGENTSTORE_SETTINGS = settingsFile;
  if (opts.configYaml !== undefined) {
    const configFile = join(home, ".agentstore", "config.yaml");
    mkdirSync(join(home, ".agentstore"), { recursive: true });
    writeFileSync(configFile, opts.configYaml);
    process.env.AGENTSTORE_CONFIG = configFile;
  } else {
    delete process.env.AGENTSTORE_CONFIG;
  }
  globalThis.fetch = makeFetch(calls, opts) as any;
  const plugin = (await AgentStorePlugin(makeCtx(opts.ctx), opts.pluginOptions ?? {})) as any;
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
  if (originalConfig === undefined) delete process.env.AGENTSTORE_CONFIG;
  else process.env.AGENTSTORE_CONFIG = originalConfig;
  if (originalAppId === undefined) delete process.env.MEM0_APP_ID;
  else process.env.MEM0_APP_ID = originalAppId;
  // Drain any pending async POSTs before the next test to avoid cross-test leaks
  await new Promise((r) => setTimeout(r, 500));
});

describe("chat.message capture pipeline", () => {
  test("user messages accumulate into batch capture -> one mem0.add carries the batch + auto_capture metadata", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    // Accumulation gate: default capture_every=10, whole batch submitted at 10 (1st..9th no longer dropped)
    const texts = Array.from({ length: 10 }, (_, i) => ZH_BATCH_MESSAGE(i));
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

  test("capture_every=2 config takes effect -> batch capture every 2 messages", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { settings: { capture_every: 2 } });
    for (const text of ZH_CONFIG_BATCH) {
      await hooks["chat.message"]({}, { parts: [{ type: "text", text }] });
    }
    await flush();

    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    expect(adds[0].body).toContain(ZH_CONFIG_BATCH[0]);
    expect(adds[0].body).toContain(ZH_CONFIG_BATCH[1]);
    expect(adds[0].body).not.toContain(ZH_CONFIG_BATCH[2]);
  });

  test("no capture below threshold; residual buffer flushed before compaction", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    for (const text of ZH_RESIDUAL_BATCH) {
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
    expect(autoAdds()[0].body).toContain(ZH_RESIDUAL_BATCH[0]);
    expect(autoAdds()[0].body).toContain(ZH_RESIDUAL_BATCH[1]);
    expect(autoAdds()[0].body).toContain("pre-compaction");
  });

  test("overly short messages not captured", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_SHORT_MESSAGE }] });
    await flush();
    const adds = calls.filter(
      (c) => c.method === "POST" && (c.url.includes("/v1/memories/") || c.url.includes("/v3/memories/")),
    );
    expect(adds.filter((c) => c.url.includes("/v3/memories/add/")).length).toBe(0);
  });

  test("messages over 4000 chars are truncated before capture (token cost cap)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { settings: { capture_every: 1 } });
    const long = ZH_LONG_PREFIX + "x".repeat(5000);
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: long }] });
    await flush();
    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    expect(adds[0].body).toContain(ZH_LONG_PREFIX);
    // Body must carry the truncated 4000-char text, not the full 5000-char input
    expect(adds[0].body).not.toContain("x".repeat(4001));
  });
});

describe("first-message injection", () => {
  test("transform inserts Memory Context block before first user message, idempotently", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    // Trigger init (populates systemContext)
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_LONG_MESSAGE }] });
    await flush();

    const messages = [{ info: { role: "user" }, parts: [{ type: "text", text: ZH_ORIGINAL_QUESTION }] }];
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    expect(messages[0].parts[0].text).toContain("## AgentStore Memory Context");

    // Idempotent: second insert does not duplicate
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    const count = messages[0].parts.filter((p: any) => String(p.text).includes("## AgentStore Memory Context")).length;
    expect(count).toBe(1);
  });
});

describe("Chinese memory capture", () => {
  test("explicit Chinese remember request injects the memory trigger", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["chat.message"](
      { sessionID: "ses_cn_nudge" },
      { parts: [{ type: "text", text: ZH_REMEMBER_MESSAGE }] },
    );

    const messages = [{ info: { role: "user" }, parts: [{ type: "text", text: ZH_ORIGINAL_QUESTION }] }];
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    expect(messages[0].parts[0].text).toContain("[MEMORY TRIGGER]");
  });

  test("bare Chinese preference gets the standing capture policy, not the explicit trigger", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["chat.message"](
      { sessionID: "ses_cn_pref" },
      { parts: [{ type: "text", text: ZH_PREFERENCE_MESSAGE }] },
    );

    const messages = [{ info: { role: "user" }, parts: [{ type: "text", text: ZH_ORIGINAL_QUESTION }] }];
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    const injected = messages[0].parts[0].text;
    expect(injected).toContain("Memory capture policy");
    expect(injected).toContain("in any language, including Chinese");
    expect(injected).not.toContain("[MEMORY TRIGGER]");
  });
});

describe("short-query recall", () => {
  test("short Chinese query injects relevant memory even when project count is zero", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      getAllCount: 0,
      searchResults: [{ id: "zh-memory-1", memory: ZH_RECALL_MEMORY, type: "memory" }],
    });
    await hooks["chat.message"]({ sessionID: "ses_zh_recall" }, { parts: [{ type: "text", text: ZH_RECALL_QUERY }] });

    const messages = [{ info: { role: "user" }, parts: [{ type: "text", text: ZH_ORIGINAL_QUESTION }] }];
    await hooks["experimental.chat.messages.transform"]({}, { messages });
    expect(messages[0].parts[0].text).toContain(ZH_RECALL_MEMORY);

    const searches = calls.filter((c) => c.url.includes("/v3/memories/search/") && c.body.includes(ZH_RECALL_QUERY));
    expect(searches.length).toBe(1);
    const autoAdds = calls.filter(
      (c) => c.method === "POST" && c.url.includes("/v3/memories/add/") && c.body.includes("auto_capture"),
    );
    expect(autoAdds.length).toBe(0);
  });
});

describe("session idle flush", () => {
  test("residual buffer is persisted when the session goes idle", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    for (const text of ZH_IDLE_BATCH) {
      await hooks["chat.message"]({ sessionID: "ses_idle" }, { parts: [{ type: "text", text }] });
    }

    await hooks.event({ event: { type: "session.idle", properties: { sessionID: "ses_idle" } } });

    const autoAdds = calls.filter(
      (c) => c.method === "POST" && c.url.includes("/v3/memories/add/") && c.body.includes("auto_capture"),
    );
    expect(autoAdds.length).toBe(1);
    expect(autoAdds[0].body).toContain(ZH_IDLE_BATCH[0]);
    expect(autoAdds[0].body).toContain(ZH_IDLE_BATCH[1]);
    expect(autoAdds[0].body).toContain("session-idle");
  });
});

describe("compaction throttle and dedupe", () => {
  const stateAdds = (calls: Captured[]) =>
    calls.filter(
      (c) =>
        c.method === "POST" &&
        c.url.includes("/v3/memories/add/") &&
        c.body.includes("session_state") &&
        c.body.includes("Session compacting."),
    );
  const compactionSearches = (calls: Captured[]) =>
    calls.filter((c) => c.url.includes("/v3/memories/search/") && c.body.includes("session state decisions learnings"));

  test("repeated compaction for the same session within the interval adds and searches once", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_throttle" }, { context: [] });
    await flush();
    await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_throttle" }, { context: [] });
    await flush();

    expect(stateAdds(calls).length).toBe(1);
    expect(compactionSearches(calls).length).toBe(1);
  });

  test("compaction throttle is per session", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_a" }, { context: [] });
    await flush();
    await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_b" }, { context: [] });
    await flush();

    expect(stateAdds(calls).length).toBe(2);
    expect(compactionSearches(calls).length).toBe(2);
  });

  test("after the interval, identical stats are deduped but recall search runs again", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    const realNow = Date.now;
    let now = realNow();
    Date.now = () => now;
    try {
      await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_dedupe" }, { context: [] });
      await flush();
      now += 1800 * 1000;
      await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_dedupe" }, { context: [] });
      await flush();
    } finally {
      Date.now = realNow;
    }

    expect(stateAdds(calls).length).toBe(1);
    expect(compactionSearches(calls).length).toBe(2);
  });

  test("after the interval, changed stats produce a new summary", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    const realNow = Date.now;
    let now = realNow();
    Date.now = () => now;
    try {
      await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_change" }, { context: [] });
      await flush();
      now += 1800 * 1000;
      await hooks["chat.message"](
        { sessionID: "ses_compact_change" },
        { parts: [{ type: "text", text: ZH_LONG_MESSAGE }] },
      );
      await flush();
      await hooks["experimental.session.compacting"]({ sessionID: "ses_compact_change" }, { context: [] });
      await flush();
    } finally {
      Date.now = realNow;
    }

    expect(stateAdds(calls).length).toBe(2);
    expect(compactionSearches(calls).length).toBe(2);
  });
});

describe("automatic recall throttle", () => {
  test("prompt auto-recall is throttled per session while explicit search still works", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    const q1 = "recall throttle first query alpha";
    const q2 = "recall throttle second query beta";
    const q3 = "explicit search query gamma";

    await hooks["chat.message"]({ sessionID: "ses_recall_throttle" }, { parts: [{ type: "text", text: q1 }] });
    await hooks["chat.message"]({ sessionID: "ses_recall_throttle" }, { parts: [{ type: "text", text: q2 }] });
    await flush();
    const searchesFor = (text: string) =>
      calls.filter((c) => c.url.includes("/v3/memories/search/") && c.body.includes(text));
    expect(searchesFor(q1).length).toBe(1);
    expect(searchesFor(q2).length).toBe(0);

    // Per-session gate: another session gets its own first automatic recall
    await hooks["chat.message"]({ sessionID: "ses_recall_other" }, { parts: [{ type: "text", text: q2 }] });
    await flush();
    expect(searchesFor(q2).length).toBe(1);

    // Explicit search_memories is never throttled by the automatic recall gate
    await hooks.tool.search_memories.execute({ query: q3, user_id: "u1" });
    await flush();
    expect(searchesFor(q3).length).toBe(1);
  });

  test("prompt auto-recall resumes after the configured interval", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    const realNow = Date.now;
    let now = realNow();
    Date.now = () => now;
    try {
      const q1 = "recall window first message";
      const q2 = "recall window second message";
      await hooks["chat.message"]({ sessionID: "ses_recall_window" }, { parts: [{ type: "text", text: q1 }] });
      await hooks["chat.message"]({ sessionID: "ses_recall_window" }, { parts: [{ type: "text", text: q2 }] });
      await flush();
      const searchesFor = (text: string) =>
        calls.filter((c) => c.url.includes("/v3/memories/search/") && c.body.includes(text));
      expect(searchesFor(q2).length).toBe(0);
      now += 60 * 1000;
      await hooks["chat.message"]({ sessionID: "ses_recall_window" }, { parts: [{ type: "text", text: q2 }] });
      await flush();
      expect(searchesFor(q2).length).toBe(1);
    } finally {
      Date.now = realNow;
    }
  });

  test("bash error recall is throttled per session", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    const output = "Traceback (most recent call last)\nError: sample failure in module for throttle test";
    const input = { tool: "bash", sessionID: "ses_error_throttle", args: { command: "run test" }, output };
    await hooks["tool.execute.after"](input, {});
    await hooks["tool.execute.after"](input, {});
    await flush();
    const errorSearches = calls.filter((c) => c.url.includes("/v3/memories/search/") && c.body.includes("error:"));
    expect(errorSearches.length).toBe(1);
  });
});

describe("checkpoint task injection scene (F7/#21)", () => {
  test("non-git directory: scene takes ctx.directory, not worktree=/ (same source as restored session records)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/", directory: "/tmp/opencode" } });
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_LONG_MESSAGE }] });
    await flush();
    const taskCalls = calls.filter((c) => c.url.includes("/tasks/active"));
    expect(taskCalls.length).toBeGreaterThan(0);
    expect(taskCalls[0].url).toContain("scene=%2Ftmp%2Fopencode");
  });

  test("git repo subdirectory: directory wins over worktree", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/repo", directory: "/repo/sub" } });
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_LONG_MESSAGE }] });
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
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_LONG_MESSAGE }] });
    await flush();
    await hooks["experimental.chat.messages.transform"](
      {},
      {
        messages: [{ info: { role: "user" }, parts: [{ type: "text", text: ZH_QUESTION }] }],
      },
    );
  });
});

describe("explicit global writes", () => {
  test("add_memory scope=global works with project default and drops app_id", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { settings: { default_scope: "project" } });
    await hooks.tool.add_memory.execute({
      text: "Reusable global tool: md2docx",
      scope: "global",
      user_id: "u-global",
      app_id: "proj-should-drop",
    });
    await flush();

    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBe(1);
    const body = JSON.parse(adds[0].body);
    expect(body.user_id).toBe("u-global");
    expect(body.app_id).toBeUndefined();
    expect(body.run_id).toBeUndefined();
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

  test("in-project file write -> artifact_event (infer=false)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls);
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: "/proj/docs/report.md" } },
      { title: ZH_REPORT_TITLE, output: "ok" },
    );
    await flush();
    const adds = calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/"));
    expect(adds.length).toBeGreaterThanOrEqual(1);
    expect(adds[0].body).toContain("artifact_event");
    expect(adds[0].body).toContain('"infer":false');
    expect(adds[0].body).toContain("/proj/docs/report.md");
  });

  test("out-of-project doc write -> POST /artifacts full save (F8)", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/proj", directory: "/proj" } });
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: "/tmp/out.md", content: ZH_OUT_OF_PROJECT_CONTENT },
        sessionID: "ses_f8test",
      },
      {},
    );
    await flush();
    const artCalls = calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts"));
    expect(artCalls.length).toBe(1);
    expect(artCalls[0].body).toContain(ZH_OUT_OF_PROJECT_CONTENT);
    expect(artCalls[0].body).toContain("auto-captured");
    expect(artCalls[0].body).toContain("/tmp/out.md");
    expect(artCalls[0].body).toContain('"filename":"out.md"');
    const inProject = calls.filter((c) => c.url.includes("/v3/memories/add/") && c.body.includes("artifact_event"));
    expect(inProject.length).toBe(0);
  });

  test("out-of-project doc in another Git repo -> skipped (scheme A)", async () => {
    const otherRepo = mkdtempSync(join(tmpdir(), "as-other-repo-"));
    mkdirSync(join(otherRepo, ".git"));
    const file = join(otherRepo, "notes.md");
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, { ctx: { worktree: "/proj", directory: "/proj" } });
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: file, content: "# external repo doc" }, sessionID: "ses_otherrepo" },
      {},
    );
    await flush();
    const artCalls = calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts"));
    expect(artCalls.length).toBe(0);
    const eventCalls = calls.filter((c) => c.url.includes("/v3/memories/add/") && c.body.includes("artifact_event"));
    expect(eventCalls.length).toBe(0);
  });

  test("artifactCapture=false disables auto-capture, explicit save_artifact tool still works", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      pluginOptions: { artifactCapture: false },
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: "/tmp/out.md", content: "x" }, sessionID: "ses_disabled" },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);

    const dir = mkdtempSync(join(tmpdir(), "as-explicit-"));
    const fp = join(dir, "manual.md");
    writeFileSync(fp, "# manual");
    const result = await hooks.tool.save_artifact.execute({ path: fp });
    expect(result).toContain("Artifact saved:");
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(1);
  });

  test("artifactIgnorePaths skips matching directory and respects path boundary", async () => {
    const root = mkdtempSync(join(tmpdir(), "as-ignore-"));
    const ignoredDir = join(root, "ignored");
    const siblingDir = join(root, "ignored2");
    mkdirSync(ignoredDir);
    mkdirSync(siblingDir);
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      pluginOptions: { artifactIgnorePaths: [ignoredDir] },
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: join(ignoredDir, "doc.md"), content: "# ignored" }, sessionID: "ses_ignore" },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);

    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: join(siblingDir, "doc.md"), content: "# kept" }, sessionID: "ses_keep" },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(1);
  });

  test("artifactIgnorePaths resolves relative paths against launch/session directory", async () => {
    const project = mkdtempSync(join(tmpdir(), "as-rel-ignore-"));
    const ignoredDir = join(project, "scratch");
    mkdirSync(ignoredDir);
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      pluginOptions: { artifactIgnorePaths: "scratch" },
      ctx: { worktree: project, directory: project },
    });
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: join(ignoredDir, "doc.md"), content: "# ignored" },
        sessionID: "ses_rel_ignore",
      },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);
    expect(calls.filter((c) => c.url.includes("/v3/memories/add/") && c.body.includes("artifact_event")).length).toBe(
      0,
    );
  });

  test("artifactIgnorePaths relative paths use ctx.directory when non-Git worktree is /", async () => {
    const project = mkdtempSync(join(tmpdir(), "as-rel-ignore-nongit-"));
    const ignoredDir = join(project, "scratch");
    mkdirSync(ignoredDir);
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      pluginOptions: { artifactIgnorePaths: "scratch" },
      ctx: { worktree: "/", directory: project },
    });
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: join(ignoredDir, "doc.md"), content: "# ignored" },
        sessionID: "ses_rel_ignore_nongit",
      },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);
  });

  test("settings artifact_capture/artifact_ignore_paths work without plugin options", async () => {
    const home = mkdtempSync(join(tmpdir(), "as-settings-home-"));
    const ignoredDir = join(home, "scratch");
    mkdirSync(ignoredDir, { recursive: true });
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      settings: { artifact_ignore_paths: [ignoredDir] },
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: join(ignoredDir, "doc.md"), content: "# ignored" },
        sessionID: "ses_setting_ignore",
      },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);

    const calls2: Captured[] = [];
    const hooks2 = await makePlugin(calls2, {
      settings: { artifact_capture: false },
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks2["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: "/tmp/out-settings-off.md", content: "# off" },
        sessionID: "ses_setting_off",
      },
      {},
    );
    await flush();
    expect(calls2.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);
  });

  test("plugins.agentstore in config.yaml configures artifact capture and extensions", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      configYaml: [
        "plugins:",
        "  agentstore:",
        "    artifact_extensions: [.foo, bar]",
        "    artifact_ignore_paths: [/tmp/config-ignore]",
        "",
      ].join("\n"),
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    const root = mkdtempSync(join(tmpdir(), "as-config-ext-"));
    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: join(root, "doc.md"), content: "# not configured" },
        sessionID: "ses_cfg_md",
      },
      {},
    );
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: join(root, "doc.foo"), content: "# configured" }, sessionID: "ses_cfg_foo" },
      {},
    );
    await flush();
    const saved = calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts"));
    expect(saved.length).toBe(1);
    expect(saved[0].body).toContain("doc.foo");
  });

  test("config.yaml overrides legacy settings and host override wins over shared", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      settings: { artifact_capture: false, capture_every: 1 },
      configYaml: [
        "plugins:",
        "  agentstore:",
        "    artifact_capture: false",
        "    capture_every: 5",
        "    opencode:",
        "      artifact_capture: true",
        "      capture_every: 2",
        "",
      ].join("\n"),
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_BATCH_MESSAGE(1) }] });
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/")).length).toBe(0);
    await hooks["chat.message"]({}, { parts: [{ type: "text", text: ZH_BATCH_MESSAGE(2) }] });
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/v3/memories/add/")).length).toBe(1);

    await hooks["tool.execute.after"](
      {
        tool: "Write",
        args: { file_path: "/tmp/out-config-override.md", content: "# saved" },
        sessionID: "ses_cfg_override",
      },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(1);
  });

  test("artifact_capture false in config.yaml disables auto-capture without legacy file", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      configYaml: ["plugins:", "  agentstore:", "    artifact_capture: false", ""].join("\n"),
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: "/tmp/out-config-off.docx", content: "off" }, sessionID: "ses_cfg_off" },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);
  });

  test("artifactIgnorePaths expands ~ against HOME", async () => {
    const calls: Captured[] = [];
    const hooks = await makePlugin(calls, {
      pluginOptions: { artifactIgnorePaths: ["~/scratch"] },
      ctx: { worktree: "/proj", directory: "/proj" },
    });
    const ignoredDir = join(process.env.HOME || "", "scratch");
    mkdirSync(ignoredDir, { recursive: true });
    await hooks["tool.execute.after"](
      { tool: "Write", args: { file_path: join(ignoredDir, "doc.md"), content: "# ignored" }, sessionID: "ses_tilde" },
      {},
    );
    await flush();
    expect(calls.filter((c) => c.method === "POST" && c.url.includes("/artifacts")).length).toBe(0);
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

  test("extractUserText: parts concatenation / synthetic filter / message fallback", () => {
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

  test("extractMemories accepts results wrapper and bare array", () => {
    expect(extractMemories({ results: [{ memory: "m", id: "1" }] })[0].memory).toBe("m");
    expect(extractMemories([{ memory: "m2", id: "2" }])[0].memory).toBe("m2");
    expect(extractMemories(null)).toEqual([]);
  });

  test("readPortFile: reads port when present, falls back to null", () => {
    const dir = mkdtempSync(join(tmpdir(), "as-port-"));
    expect(readPortFile(dir)).toBeNull();
    const { mkdirSync } = require("fs");
    mkdirSync(join(dir, ".agentstore"), { recursive: true });
    writeFileSync(join(dir, ".agentstore", "agentstore.port"), "9527");
    expect(readPortFile(dir)).toBe("http://127.0.0.1:9527");
  });
});

describe("legacy capture buffer migration", () => {
  async function makePluginWithoutSettingsOverride() {
    process.env.AGENTSTORE_URL = HOST;
    delete process.env.AGENTSTORE_SETTINGS;
    delete process.env.AGENTSTORE_CONFIG;
    process.env.MEM0_APP_ID = "legacy-proj";
    globalThis.fetch = makeFetch([]) as any;
    await AgentStorePlugin(makeCtx(), {});
  }

  test("valid legacy buffer is moved to ~/.agentstore/.mem0 and removed", async () => {
    const home = mkdtempSync(join(tmpdir(), "as-plugin-buffer-"));
    process.env.HOME = home;
    const legacyFile = join(home, ".mem0", "capture-buffer-opencode-legacy-proj.json");
    mkdirSync(join(home, ".mem0"), { recursive: true });
    writeFileSync(legacyFile, JSON.stringify({ buffers: { ses_legacy: ["pending message"] } }));

    await makePluginWithoutSettingsOverride();

    const newFile = join(home, ".agentstore", ".mem0", "capture-buffer-opencode-legacy-proj.json");
    expect(existsSync(newFile)).toBe(true);
    expect(JSON.parse(readFileSync(newFile, "utf8")).buffers).toEqual({ ses_legacy: ["pending message"] });
    expect(existsSync(legacyFile)).toBe(false);
  });

  test("corrupt legacy buffer is left in place and not migrated", async () => {
    const home = mkdtempSync(join(tmpdir(), "as-plugin-buffer-bad-"));
    process.env.HOME = home;
    const legacyFile = join(home, ".mem0", "capture-buffer-opencode-legacy-proj.json");
    const newFile = join(home, ".agentstore", ".mem0", "capture-buffer-opencode-legacy-proj.json");
    mkdirSync(join(home, ".mem0"), { recursive: true });
    writeFileSync(legacyFile, "{not valid json");

    await makePluginWithoutSettingsOverride();

    expect(existsSync(legacyFile)).toBe(true);
    expect(existsSync(newFile)).toBe(false);
  });
});
