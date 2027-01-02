/**
 * Modified from @mem0/opencode-plugin (Apache License, Version 2.0)
 * Modifications Copyright 2026 AgentStore project (Apache-2.0); see NOTICE.
 */
import "./telemetry-off.ts"; // must be the first import: disable telemetry before the mem0ai module evaluates (F14)
import { resolveToolScope } from "./core/scoping.ts";
// AgentStore memory plugin for OpenCode: captures and recalls memories across sessions
// (add / search / manage) via the AgentStore platform, wired through OpenCode plugin hooks.
// Memory operations are exposed as native OpenCode tools backed by the mem0ai SDK
// (no MCP server required).
import type { Plugin } from "@opencode-ai/plugin";
import { tool } from "@opencode-ai/plugin";
import { MemoryClient } from "mem0ai";
import { userInfo } from "os";
import { basename, resolve, dirname, sep } from "path";
import { randomBytes } from "crypto";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  writeFileSync,
  renameSync,
  unlinkSync,
  readdirSync,
  realpathSync,
} from "fs";
import { homedir } from "os";
import { join } from "path";
import { createHash } from "crypto";
import {
  asScope,
  scopeSearchFilters,
  scopeWriteParams,
  resolveDefaultScope,
  SCOPE_GUIDANCE,
  type Scope,
} from "./scope";
import { parseProjectFromRemote } from "./project";
import { resolveApiKey } from "./api-key";
import { createMemoryLifecycle } from "./core/lifecycle.ts";
import { readPortFile, extractMemories, formatMemLine, extractUserText } from "./core/entry-utils.ts";
import { SEARCH_QUERY_DESCRIPTION, SEARCH_TOOL_DESCRIPTION } from "./core/prompts.ts";
import { legacyMem0Dir, loadPluginSettings, pluginStateDir, type PluginSettings } from "./plugin-config";

async function getUserId(): Promise<string> {
  if (process.env.MEM0_USER_ID) return process.env.MEM0_USER_ID;
  try {
    return userInfo().username;
  } catch {}
  return process.env.USER || process.env.USERNAME || "unknown";
}

async function getProjectId($: any): Promise<string> {
  if (process.env.MEM0_APP_ID) return process.env.MEM0_APP_ID;
  // Prefer the git remote's owner/repo — stable across clones, worktrees, and
  // sub-directories (handles https + ssh, incl. custom host aliases).
  try {
    const r = await $`git remote get-url origin`.quiet();
    const project = parseProjectFromRemote(r.stdout.toString());
    if (project) return project;
  } catch {}
  // No usable remote: use the git repo ROOT dir name, not cwd (which may be a
  // sub-directory, or your home dir if OpenCode was launched outside a repo).
  try {
    const r = await $`git rev-parse --show-toplevel`.quiet();
    const top = r.stdout.toString().trim();
    if (top) return basename(top);
  } catch {}
  return basename(process.cwd());
}

async function getBranch($: any): Promise<string> {
  try {
    const r = await $`git branch --show-current`.quiet();
    return r.stdout.toString().trim() || "main";
  } catch {}
  return "main";
}

function generateSessionId(): string {
  const ts = Math.floor(Date.now() / 1000);
  const rnd = randomBytes(3).toString("hex");
  return `ses_${ts}_${rnd}`;
}

/** Read plugin settings from `~/.agentstore/config.yaml` (`plugins.agentstore`,
 *  with host overrides) and fall back per-key to `~/.agentstore/.mem0/settings.json`,
 *  then legacy `~/.mem0/settings.json`.
 *  `AGENTSTORE_CONFIG` / `AGENTSTORE_SETTINGS` override their paths (tests). */
function loadSettings(): PluginSettings {
  return loadPluginSettings(AGENT_SOURCE);
}

function loadGlobalSearch(): boolean {
  // AgentStore fork: personal memory recalls globally at the user dimension by default
  // (cross-project/cross-device), consistent with the "single personal memory store"
  // positioning; writes still carry app_id metadata for project filtering.
  // Can be explicitly disabled via global_search:false in plugins.agentstore configuration.
  return loadSettings().global_search !== false;
}

/**
 * Auto-capture batch size (user messages buffered per mem0.add call).
 * Read fresh so a settings change takes effect on the next capture without
 * restarting OpenCode. Defaults to 10 (each mem0.add triggers multiple LLM
 * calls -- fact extraction plus per-fact update decisions -- so small batches
 * multiply token cost for little recall gain); values < 1 are ignored.
 */
function loadCaptureEvery(): number {
  const v = Number(loadSettings().capture_every);
  return Number.isInteger(v) && v >= 1 ? v : 10;
}

function loadNonNegativeSetting(key: string, fallback: number): number {
  const raw = loadSettings()[key];
  const v = Number(raw);
  return raw !== undefined && raw !== null && Number.isFinite(v) && v >= 0 ? v : fallback;
}

/**
 * Minimum interval between automatic compaction summaries and compaction-time
 * recall searches for the same session. A repeating compaction loop otherwise
 * calls mem0.add(infer=true) + mem0.search on every compaction (LLM + S3 storm).
 * 0 disables the throttle.
 */
function loadCompactionMinIntervalMs(): number {
  return loadNonNegativeSetting("compaction_min_interval_seconds", 1800) * 1000;
}

/**
 * Minimum interval between non-explicit automatic recall searches (prompt
 * recall, resume recall, bash-error lookup) for the same session. Explicit
 * search_memories tool calls are never throttled. 0 disables the throttle.
 */
function loadAutoRecallMinIntervalMs(): number {
  return loadNonNegativeSetting("auto_recall_min_interval_seconds", 60) * 1000;
}

const DEFAULT_ARTIFACT_EXTENSIONS = [
  "md",
  "markdown",
  "pdf",
  "pptx",
  "docx",
  "html",
  "htm",
  "png",
  "jpg",
  "jpeg",
  "txt",
  "svg",
];

function isPathWithin(candidate: string, root: string): boolean {
  if (candidate === root) return true;
  const prefix = root.endsWith(sep) ? root : root + sep;
  return candidate.startsWith(prefix);
}

function canonicalizePath(p: string): string {
  const abs = resolve(p);
  try {
    return realpathSync(abs);
  } catch {}
  try {
    return join(realpathSync(dirname(abs)), basename(abs));
  } catch {}
  return abs;
}

function findGitRoot(filePath: string): string | null {
  let dir = dirname(canonicalizePath(filePath));
  while (true) {
    if (existsSync(join(dir, ".git"))) return dir;
    const parent = dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

function asList(raw: unknown): unknown[] {
  return Array.isArray(raw) ? raw : typeof raw === "string" ? [raw] : [];
}

function normalizeArtifactExtensions(raw: unknown): string[] | undefined {
  if (raw === undefined || raw === null) return undefined;
  const out: string[] = [];
  for (const item of asList(raw)) {
    if (typeof item !== "string") continue;
    const ext = item.trim().replace(/^\./, "").toLowerCase();
    if (ext && !out.includes(ext)) out.push(ext);
  }
  return out;
}

function normalizeArtifactIgnorePaths(raw: unknown, baseDir: string): string[] {
  const values = asList(raw);
  const out: string[] = [];
  const home = process.env.HOME || process.env.USERPROFILE || homedir();
  for (const item of values) {
    if (typeof item !== "string") continue;
    let value = item.trim();
    if (!value) continue;
    if (value === "~") value = home;
    else if (value.startsWith("~/")) value = join(home, value.slice(2));
    out.push(canonicalizePath(resolve(baseDir, value)));
  }
  return out;
}

/**
 * Host agent identity written into memory metadata.source (pland #37 agent dimension).
 * The same plugin code runs inside OpenCode and zl (Zhanlu CLI); the installer writes a
 * `.agentstore-agent` marker ("opencode" | "zl" | ...) into each deployed plugin directory
 * so stored memories record which agent actually produced them. Marker is read once at
 * load; missing/empty falls back to "opencode" (pre-marker installs stay correct).
 */
function loadAgentSource(): string {
  try {
    const here = import.meta.filename;
    for (const dir of [dirname(here), dirname(dirname(here))]) {
      const marker = resolve(dir, ".agentstore-agent");
      if (existsSync(marker)) {
        const v = readFileSync(marker, "utf-8").trim();
        if (v) return v;
      }
    }
  } catch {}
  return "opencode";
}

const AGENT_SOURCE = loadAgentSource();

/**
 * The user's persisted default memory scope (set via the `agentstore-scope` skill).
 * Read fresh so a scope change takes effect on the next memory operation without
 * restarting OpenCode. Defaults to "project".
 */
function loadDefaultScope(): Scope {
  return resolveDefaultScope(loadSettings());
}

const CODING_CATEGORIES = [
  "architecture_decisions",
  "api_design",
  "data_models",
  "algorithms",
  "dependencies",
  "environment_setup",
  "testing_strategy",
  "debugging_notes",
  "performance",
  "security",
  "deployment",
  "code_conventions",
  "error_handling",
  "refactoring_history",
  "integrations",
  "onboarding",
  "project_meta",
];

function categoriesFingerprint(): string {
  const sorted = [...CODING_CATEGORIES].sort();
  return createHash("sha256").update(sorted.join("\n")).digest("hex").slice(0, 16);
}

function apiKeyFingerprint(apiKey: string): string {
  return createHash("sha256").update(apiKey).digest("hex").slice(0, 16);
}

async function autoSetupCategories(mem0: MemoryClient, apiKey: string): Promise<void> {
  const stateDir = pluginStateDir();
  const stateFile = join(stateDir, "categories_setup.json");
  const legacyStateFile = process.env.AGENTSTORE_SETTINGS?.trim()
    ? null
    : join(legacyMem0Dir(), "categories_setup.json");
  const keyFp = apiKeyFingerprint(apiKey);
  const catFp = categoriesFingerprint();

  let state: Record<string, string> = {};
  try {
    const readFile = existsSync(stateFile) ? stateFile : legacyStateFile;
    if (readFile && existsSync(readFile)) {
      state = JSON.parse(readFileSync(readFile, "utf8"));
    }
  } catch {}

  if (state[keyFp] === catFp) return;

  try {
    const project = await mem0.getProject({ fields: ["customCategories"] });
    const existing: string[] = (project as any)?.custom_categories ?? (project as any)?.customCategories ?? [];
    const sortedExisting = [...existing].sort();
    const sortedTarget = [...CODING_CATEGORIES].sort();
    if (JSON.stringify(sortedExisting) === JSON.stringify(sortedTarget)) {
      state[keyFp] = catFp;
      mkdirSync(stateDir, { recursive: true });
      writeFileSync(stateFile, JSON.stringify(state, null, 2) + "\n");
      return;
    }

    await mem0.updateProject({ customCategories: CODING_CATEGORIES as any });

    state[keyFp] = catFp;
    mkdirSync(stateDir, { recursive: true });
    writeFileSync(stateFile, JSON.stringify(state, null, 2) + "\n");
  } catch {}
}

// Chinese memory cues use \u escapes so this source file stays ASCII-only.
// Explicit remember requests: remember / don't forget / help me remember / note it / keep it.
const NUDGE_RE =
  /\b(remember\s+(this|that)|memorize|save\s+this|note\s+(this|that)|don'?t\s+forget|always\s+remember|never\s+forget|keep\s+(this|that)\s+in\s+(mind|memory)|store\s+(this|that))\b|(?:\u8bb0\u4f4f|\u522b\u5fd8(?:\u4e86)?|\u4e0d\u8981\u5fd8\u8bb0|\u5e2e\u6211\u8bb0|\u8bb0\u4e00\u4e0b|\u7262\u8bb0|\u7559\u5b58)/i;

// Standing policy: bare preference statements ("I like ...", short Chinese
// sentences) do not match NUDGE_RE, so the model must still capture them.
const MEMORY_CAPTURE_POLICY =
  'Memory capture policy: when the user states a preference, personal fact, habit, goal, or other durable information (in any language, including Chinese), call add_memory immediately before responding. Statements like "I like ..." are durable even without words such as remember. Never say a memory was saved unless the add_memory call succeeded.';

const MEMORY_TRIGGER =
  "[MEMORY TRIGGER] User asked to remember something. Call add_memory with the user's statement, confidence=1.0, infer=false.";

const RESUME_RE =
  /where\s+(did\s+)?(we|I)\s+(leave|left)\s+off|continue\s+(from\s+)?(where|last)|what\s+were\s+we\s+(working|doing)|pick\s+up\s+where|resume\s+(from\s+|where\s+)|what.s\s+the\s+(current|latest)\s+(state|status)|catch\s+me\s+up|where\s+are\s+we/i;

const ERROR_STRONG_RE = /Traceback \(most recent call last\)|panic: |FATAL:|error\[E\d+\]/;
const ERROR_MULTI_RE = /(Error:|Exception:)/g;
const WRITE_TOOLS = new Set(["Write", "Edit", "MultiEdit", "write", "edit", "multiEdit"]);

function resolveFilters(args: any, globalSearch: boolean, userId: string, appId: string): any {
  if (args.filters) {
    const existingFilters = args.filters;
    if (typeof existingFilters === "object" && existingFilters !== null) {
      const andClauses: any[] = existingFilters.AND;
      if (Array.isArray(andClauses)) {
        const hasUid = andClauses.some((c: any) => c && typeof c === "object" && "user_id" in c);
        const hasAid = andClauses.some((c: any) => c && typeof c === "object" && "app_id" in c);
        const hasAgentId = andClauses.some((c: any) => c && typeof c === "object" && "agent_id" in c);
        const newClauses = [...andClauses];
        if (args.agent_id || hasAgentId) {
          if (!hasAgentId) newClauses.push({ agent_id: args.agent_id });
        } else {
          if (!hasUid) newClauses.push({ user_id: args.user_id ?? userId });
        }
        if (!hasAid) newClauses.push({ app_id: args.app_id ?? appId });
        return { AND: newClauses };
      } else if (andClauses === undefined) {
        const hasUid = "user_id" in existingFilters;
        const hasAid = "app_id" in existingFilters;
        const hasAgentId = "agent_id" in existingFilters;
        if (!hasAid || (!hasUid && !hasAgentId)) {
          const existing = Object.entries(existingFilters).map(([k, v]) => ({
            [k]: v,
          }));
          if (args.agent_id || hasAgentId) {
            if (!hasAgentId) existing.push({ agent_id: args.agent_id });
          } else {
            if (!hasUid) existing.push({ user_id: args.user_id ?? userId });
          }
          if (!hasAid) existing.push({ app_id: args.app_id ?? appId });
          return { AND: existing };
        }
      }
    }
    return args.filters;
  }

  if (globalSearch) {
    return { OR: [{ user_id: "*" }] };
  }

  if (args.agent_id) {
    return {
      AND: [{ agent_id: args.agent_id }, { app_id: args.app_id ?? appId }],
    };
  }

  return {
    AND: [{ user_id: args.user_id ?? userId }, { app_id: args.app_id ?? appId }],
  };
}

const AgentStorePlugin: Plugin = async (ctx, options) => {
  const { $, client } = ctx;

  // AgentStore fork: local/self-hosted backend needs no real Mem0 API key; host points to the AgentStore service
  // AgentStore fork: local/self-hosted backend needs no real Mem0 API key; host points to the AgentStore service
  // Port resolution: $AGENTSTORE_URL > ~/.agentstore/agentstore.port (last started port) > 8080
  const host = process.env.AGENTSTORE_URL?.trim() || readPortFile() || "http://127.0.0.1:8080";
  const apiKey =
    resolveApiKey(process.env, process.env.HOME || process.env.USERPROFILE || homedir()) || "agentstore-local";

  const mem0 = new MemoryClient({ apiKey, host });
  const userId = await getUserId();
  const appId = await getProjectId($);
  const branch = await getBranch($);
  const stats = { adds: 0, searches: 0, messages: 0 };
  let sessionId = generateSessionId();
  const fallbackSessionId = sessionId;
  const globalSearch = loadGlobalSearch();
  const lifecycle = createMemoryLifecycle();
  lifecycle.beginSession();

  const projectRoot = resolve((ctx as any).worktree || (ctx as any).directory || "");
  const canonicalProjectRoot = canonicalizePath(projectRoot);
  // Relative ignore paths use the launch/session directory; outside Git, ctx.worktree can be "/".
  const sessionDir = resolve((ctx as any).directory || (ctx as any).worktree || "");

  // Artifact auto-capture (p3-s4 decision 2 heuristic, tunable via plugin options or plugins.agentstore config)
  const artifactSettings = loadSettings();
  const artifactCapture = (options as any)?.artifactCapture !== false && artifactSettings.artifact_capture !== false;
  const configuredArtifactExts =
    normalizeArtifactExtensions((options as any)?.artifactExtensions) ??
    normalizeArtifactExtensions(artifactSettings.artifact_extensions);
  const artifactExts: Set<string> = new Set(configuredArtifactExts ?? DEFAULT_ARTIFACT_EXTENSIONS);
  const artifactIgnorePaths = normalizeArtifactIgnorePaths(
    [...asList((options as any)?.artifactIgnorePaths), ...asList(artifactSettings.artifact_ignore_paths)],
    sessionDir,
  );
  const _BINARY_EXTS = new Set(["pdf", "pptx", "docx", "png", "jpg", "jpeg", "gif", "webp"]);
  // Checkpoint card scene shares its source with session records (F7/#21): OpenCode
  // session info.directory records the launch cwd; outside a git directory ctx.worktree
  // resolves to "/", causing scene mismatch and injection misses.
  // sessionDir is independent of projectRoot (artifact capture still judges
  // in/out-of-project by worktree).
  const artifactSavedAt = new Map<string, number>();

  // Artifact capture logging (failures visible, no longer silent): written to the OpenCode app log for user troubleshooting
  async function logArtifact(message: string, level: "info" | "warn" | "error") {
    try {
      await client.app.log({
        body: { service: "agentstore-artifact", level, message },
      });
    } catch {}
  }

  let initialized = false;
  let memoryCount = 0;
  let msgCount = 0;

  // AgentStore fork: per-session auto-capture buffer with disk persistence.
  // Messages accumulate per session (Map<sid, entries[]>), each bucket flushes
  // independently when it reaches capture_every. The entire map is atomically
  // persisted to ~/.agentstore/.mem0/ after every change so process restarts resume cleanly.
  // Follow AGENTSTORE_SETTINGS for test injection, same as loadSettings.
  const bufferDir = pluginStateDir();
  const bufferName = `capture-buffer-${AGENT_SOURCE}-${appId.replace(/[^a-zA-Z0-9._-]/g, "-").slice(0, 64)}.json`;
  const bufferFile = join(bufferDir, bufferName);
  const legacyBufferFile = process.env.AGENTSTORE_SETTINGS?.trim() ? null : join(legacyMem0Dir(), bufferName);
  let legacyBufferLoaded = false;

  function loadCaptureBuffers(): Map<string, string[]> {
    try {
      let readFile = bufferFile;
      let fromLegacy = false;
      if (!existsSync(readFile) && legacyBufferFile && existsSync(legacyBufferFile)) {
        readFile = legacyBufferFile;
        fromLegacy = true;
      }
      if (!existsSync(readFile)) return new Map();
      const raw = JSON.parse(readFileSync(readFile, "utf8"));
      if (!raw?.buffers || typeof raw.buffers !== "object") return new Map();
      const map = new Map<string, string[]>();
      for (const [sid, entries] of Object.entries(raw.buffers)) {
        if (Array.isArray(entries)) {
          const texts = entries.filter((e): e is string => typeof e === "string");
          if (texts.length > 0) map.set(sid, texts);
        }
      }
      // Only migrate/delete the legacy file after it parsed into a valid buffer shape.
      if (fromLegacy) legacyBufferLoaded = true;
      return map;
    } catch {
      return new Map();
    }
  }

  function persistCaptureBuffers() {
    const obj: Record<string, string[]> = {};
    for (const [sid, entries] of captureBuffers) {
      if (entries.length > 0) obj[sid] = [...entries];
    }
    try {
      mkdirSync(bufferDir, { recursive: true });
      const payload = JSON.stringify({ buffers: obj, updated_at: Date.now() }, null, 2) + "\n";
      const tmp = bufferFile + ".tmp";
      writeFileSync(tmp, payload);
      try {
        renameSync(tmp, bufferFile);
      } catch {
        writeFileSync(bufferFile, payload);
      }
      if (captureBuffers.size === 0 || Object.keys(obj).length === 0) {
        try {
          unlinkSync(bufferFile);
        } catch {}
      }
      if (legacyBufferLoaded && legacyBufferFile) {
        try {
          unlinkSync(legacyBufferFile);
        } catch {}
        legacyBufferLoaded = false;
      }
    } catch {}
  }

  const captureBuffers = loadCaptureBuffers();
  if (legacyBufferLoaded) persistCaptureBuffers();

  // Per-session compaction throttle/dedupe state. Bounded by the number of sessions
  // seen by this process; entries are tiny. A repeated compaction with identical
  // stats does not re-add an identical session_state summary, and a stuck loop is
  // additionally capped to one compaction-side operation per interval.
  const compactionState = new Map<string, { lastRunAt: number; lastSummary: string }>();

  // Per-session/key timestamps for non-explicit automatic recall searches.
  const autoRecallState = new Map<string, number>();

  function allowAutomaticRecall(sid: string, key: string): boolean {
    const intervalMs = loadAutoRecallMinIntervalMs();
    if (intervalMs <= 0) return true;
    const now = Date.now();
    const mapKey = `${sid}\u0000${key}`;
    const last = autoRecallState.get(mapKey);
    if (last !== undefined && now - last < intervalMs) return false;
    autoRecallState.set(mapKey, now);
    if (autoRecallState.size > 512) {
      for (const [k, ts] of autoRecallState) {
        if (now - ts >= intervalMs) autoRecallState.delete(k);
      }
    }
    return true;
  }

  // Per-message capture length cap: mem0's infer path feeds each buffered text
  // to an LLM, so a single pasted log/dump would otherwise cost tens of
  // thousands of tokens in one capture batch.
  const CAPTURE_TEXT_MAX = 4000;

  function pushToBuffer(sid: string, text: string) {
    const buf = captureBuffers.get(sid) || [];
    buf.push(text.length > CAPTURE_TEXT_MAX ? text.slice(0, CAPTURE_TEXT_MAX) : text);
    captureBuffers.set(sid, buf);
    persistCaptureBuffers();
  }

  async function flushBuffer(sid: string, reason: string) {
    const buf = captureBuffers.get(sid);
    if (!buf || buf.length === 0) return;
    const batch = buf.splice(0, buf.length);
    captureBuffers.delete(sid);
    persistCaptureBuffers();
    try {
      await mem0.add(
        batch.map((text) => ({ role: "user", content: text })),
        {
          user_id: userId,
          app_id: appId,
          metadata: {
            type: "auto_capture",
            source: AGENT_SOURCE,
            confidence: 0.7,
            session_id: sid,
            branch,
            flush_reason: reason,
          },
          infer: true,
        } as any,
      );
      stats.adds++;
    } catch (err: any) {
      try {
        await client.app.log({
          body: {
            service: "mem0",
            level: "error",
            message: `Capture flush failed (${reason}): ${err?.message ?? String(err)}`,
          },
        });
      } catch {}
    }
  }

  const systemContext: string[] = [MEMORY_CAPTURE_POLICY];

  // Auto-configure coding categories in background (idempotent, never blocks)
  Promise.resolve()
    .then(() => autoSetupCategories(mem0, apiKey))
    .catch(() => {});

  // Register a `/agentstore-<skill>` slash command per bundled skill. OpenCode's TUI
  // slash menu is populated from `config.command` entries (skills discovered via
  // `skills.paths` are available to the agent's skill tool but do NOT appear as
  // slash commands), so this is what makes `/agentstore-scope` etc. typeable.
  function registerCommands(skillsDir: string, opencodeConfig: any) {
    for (const entry of readdirSync(skillsDir, { withFileTypes: true })) {
      if (!entry.isDirectory()) continue;
      const skillMd = resolve(skillsDir, entry.name, "SKILL.md");
      if (!existsSync(skillMd)) continue;

      let desc = `AgentStore ${entry.name} skill`;
      try {
        const content = readFileSync(skillMd, "utf8");
        const m = content.match(/^description:\s*(.+)$/m);
        if (m) desc = m[1].trim();
      } catch {}

      opencodeConfig.command ??= {};
      opencodeConfig.command[entry.name] = {
        template: `Load and execute the \`${entry.name}\` skill.

Use the agentstore memory tools (add_memory, search_memories, get_memories, get_memory, update_memory, delete_memory, delete_all_memories, delete_entities, list_entities, get_event_status) as instructed by the skill.

Identity context (resolved at plugin startup):
- user_id: ${userId}
- app_id: ${appId}
- session_id: ${sessionId} (process startup fallback replaced with real session ID on first message — rely on tool defaults, do NOT copy this into tool args)
- branch: ${branch}`,
        description: desc,
      };
    }
  }

  // Resolve read filters for the memory tools. Precedence: an explicit `scope`
  // arg wins; then explicit `filters`/`agent_id`; otherwise fall back to the
  // user's persisted default scope (read fresh so /agentstore-scope applies at once).
  // A "project" default preserves the existing behavior, including global_search.
  function readScopeFilters(args: any): any {
    if (args.scope)
      return scopeSearchFilters(resolveToolScope(asScope(args.scope), loadDefaultScope()), userId, appId, sessionId);
    if (args.filters || args.agent_id) return resolveFilters(args, globalSearch, userId, appId);
    const ds = loadDefaultScope();
    return ds === "project"
      ? resolveFilters(args, globalSearch, userId, appId)
      : scopeSearchFilters(ds, userId, appId, sessionId);
  }

  return {
    event: async ({ event }: any) => {
      if (event?.type !== "session.idle") return;
      const sid = event?.properties?.sessionID ?? event?.sessionID;
      if (typeof sid === "string" && sid) await flushBuffer(sid, "session-idle");
    },

    "chat.message": chatMessageHook,
    "experimental.chat.messages.transform": chatMessagesTransformHook,
    "tool.execute.before": toolExecuteBeforeHook,
    "tool.execute.after": toolExecuteAfterHook,
    "experimental.session.compacting": compactionHook,

    "shell.env": async (_input: { cwd: string; sessionID?: string }, output: { env: Record<string, string> }) => {
      if (output?.env) {
        output.env.MEM0_USER_ID = userId;
        output.env.MEM0_APP_ID = appId;
        output.env.MEM0_SESSION_ID = sessionId;
        output.env.MEM0_BRANCH = branch;
        output.env.MEM0_GLOBAL_SEARCH = globalSearch ? "true" : "false";
      }
    },

    config: async (opencodeConfig: any) => {
      // Point OpenCode at the plugin's OWN skills directory via `skills.paths`
      const here = import.meta.filename;
      const skillsDir = [
        resolve(dirname(dirname(here)), "opencode-skills"),
        resolve(dirname(here), "opencode-skills"),
      ].find(existsSync);
      if (!skillsDir) return;

      opencodeConfig.skills ??= {};
      opencodeConfig.skills.paths ??= [];
      if (!opencodeConfig.skills.paths.includes(skillsDir)) {
        opencodeConfig.skills.paths.push(skillsDir);
      }

      // Register the /agentstore-* slash commands (the TUI slash menu reads these from
      // config.command; skills.paths alone does not create slash commands).
      registerCommands(skillsDir, opencodeConfig);
    },

    tool: {
      add_memory: tool({
        description:
          "Add a new memory. This method is called everytime the user informs anything about themselves, their preferences, or anything that has any relevant information which can be useful in the future conversation. This can also be called when the user asks you to remember something. Set infer to false to store the memory verbatim without LLM fact extraction.",
        args: {
          text: tool.schema.string().describe("Memory text content"),
          user_id: tool.schema.string().optional().describe("User ID"),
          app_id: tool.schema.string().optional().describe("App/Project ID"),
          agent_id: tool.schema.string().optional().describe("Agent ID"),
          metadata: tool.schema
            .record(tool.schema.string(), tool.schema.any())
            .optional()
            .describe("Metadata key-value pairs"),
          infer: tool.schema
            .boolean()
            .optional()
            .describe("Set to false to store memory verbatim without LLM fact extraction"),
          scope: tool.schema
            .string()
            .optional()
            .describe(
              'Write scope: "project" (this repo, default), "session" (this run), or "global" (user-wide, all projects). Use "global" only when explicitly asked.',
            ),
        },
        async execute(args) {
          stats.adds++;
          const effScope: Scope = resolveToolScope(args.scope ? asScope(args.scope) : undefined, loadDefaultScope());
          const sp = scopeWriteParams(effScope, userId, appId, sessionId);
          const finalUserId = args.agent_id ? args.user_id : (args.user_id ?? sp.user_id);
          const finalAppId = effScope === "global" ? undefined : (args.app_id ?? sp.app_id);

          const meta = args.metadata ?? {};
          if (meta.confidence === undefined) meta.confidence = 0.7;
          if (!meta.source) meta.source = AGENT_SOURCE;
          if (!meta.type) meta.type = "task_learning";
          if (!meta.session_id || meta.session_id === fallbackSessionId) meta.session_id = sessionId;
          if (!meta.files) meta.files = ["*"];
          if (!meta.branch) meta.branch = branch;

          let infer = args.infer;
          if (meta.confidence >= 1.0 && infer === undefined) {
            infer = false;
          }

          const res = await mem0.add([{ role: "user", content: lifecycle.prepareUserText(args.text) }], {
            user_id: finalUserId,
            app_id: finalAppId,
            run_id: sp.run_id,
            agent_id: args.agent_id,
            metadata: meta,
            infer,
          } as any);
          return JSON.stringify(res);
        },
      }),

      search_memories: tool({
        description: SEARCH_TOOL_DESCRIPTION,
        args: {
          query: tool.schema.string().describe(SEARCH_QUERY_DESCRIPTION),
          user_id: tool.schema.string().optional().describe("User ID"),
          app_id: tool.schema.string().optional().describe("App/Project ID"),
          agent_id: tool.schema.string().optional().describe("Agent ID"),
          filters: tool.schema
            .record(tool.schema.string(), tool.schema.any())
            .optional()
            .describe("Key-value filters (e.g. metadata or user/app filters)"),
          limit: tool.schema.number().optional().describe("Maximum number of results to return (top_k)"),
          top_k: tool.schema
            .number()
            .optional()
            .describe("Maximum number of results to return (alternative parameter)"),
          scope: tool.schema
            .string()
            .optional()
            .describe(
              'Search scope: "project" (this repo, default), "session" (this run only), or "global" (across ALL your projects). Only use "global" when the user explicitly asks to search across projects.',
            ),
        },
        async execute(args) {
          stats.searches++;
          const topK = args.limit ?? args.top_k ?? 10;
          const filters = readScopeFilters(args);

          const res = await mem0.search(lifecycle.prepareUserText(args.query), {
            filters,
            topK,
          });
          return JSON.stringify(res);
        },
      }),

      get_memories: tool({
        description:
          "List or browse stored memories without a search query -- useful for auditing what is remembered or paging through everything in a scope. To find memories relevant to a question, use search_memories instead (it ranks by semantic relevance).",
        args: {
          user_id: tool.schema.string().optional().describe("User ID"),
          app_id: tool.schema.string().optional().describe("App/Project ID"),
          agent_id: tool.schema.string().optional().describe("Agent ID"),
          filters: tool.schema
            .record(tool.schema.string(), tool.schema.any())
            .optional()
            .describe("Metadata/identity filters"),
          page: tool.schema.number().optional().describe("Page number"),
          page_size: tool.schema.number().optional().describe("Page size"),
          scope: tool.schema
            .string()
            .optional()
            .describe(
              'Scope: "project" (default), "session", or "global" (across ALL your projects). Use "global" only when explicitly asked.',
            ),
        },
        async execute(args) {
          const filters = readScopeFilters(args);

          const res = await mem0.getAll({
            page: args.page,
            pageSize: args.page_size,
            filters,
          });
          return JSON.stringify(res);
        },
      }),

      get_memory: tool({
        description:
          "Fetch one memory by its exact ID (e.g. an ID returned by search_memories or get_memories) to read its full content and metadata.",
        args: {
          id: tool.schema.string().describe("The ID of the memory to retrieve"),
        },
        async execute(args) {
          const res = await mem0.get(args.id);
          return JSON.stringify(res);
        },
      }),

      update_memory: tool({
        description:
          "Update an existing memory in place when a stored fact has changed -- requires the memory ID. Preserves the ID and history, so prefer this over deleting and re-adding.",
        args: {
          id: tool.schema.string().describe("The ID of the memory to update"),
          text: tool.schema.string().optional().describe("New text content for the memory"),
          metadata: tool.schema
            .record(tool.schema.string(), tool.schema.any())
            .optional()
            .describe("New metadata key-value pairs"),
        },
        async execute(args) {
          const res = await mem0.update(args.id, {
            text: args.text === undefined ? undefined : lifecycle.prepareUserText(args.text),
            metadata: args.metadata,
          });
          return JSON.stringify(res);
        },
      }),

      delete_memory: tool({
        description:
          "Delete one or more memories by ID when they are wrong, obsolete, or the user asks to forget them. Irreversible -- only delete what is clearly no longer wanted.",
        args: {
          id: tool.schema.string().describe("The ID of the memory to delete"),
        },
        async execute(args) {
          const res = await mem0.delete(args.id);
          return JSON.stringify(res);
        },
      }),

      delete_all_memories: tool({
        description:
          "Delete ALL memories in the given scope. Destructive and irreversible -- only use when the user explicitly asks to wipe their memory. Never call speculatively.",
        args: {
          user_id: tool.schema.string().optional().describe("User ID whose memories to delete"),
          app_id: tool.schema.string().optional().describe("App ID whose memories to delete"),
          agent_id: tool.schema.string().optional().describe("Agent ID whose memories to delete"),
          scope: tool.schema
            .string()
            .optional()
            .describe(
              'Scope to delete: "project" (default), "session", or "global" (user-wide). Use "global" only when explicitly asked.',
            ),
        },
        async execute(args) {
          const sp = args.scope
            ? scopeWriteParams(resolveToolScope(asScope(args.scope), loadDefaultScope()), userId, appId, sessionId)
            : null;
          const res = await mem0.deleteAll({
            user_id: sp ? sp.user_id : args.agent_id ? args.user_id : (args.user_id ?? userId),
            app_id: sp ? sp.app_id : (args.app_id ?? appId),
            run_id: sp?.run_id,
            agent_id: args.agent_id,
          } as any);
          return JSON.stringify(res);
        },
      }),

      delete_entities: tool({
        description:
          "Delete entire user/agent/app/run entities and every memory attached to them. Destructive and irreversible -- only on explicit user request to remove a whole user, agent, or project.",
        args: {
          user_id: tool.schema.string().optional().describe("User ID of the entity to delete"),
          agent_id: tool.schema.string().optional().describe("Agent ID of the entity to delete"),
          app_id: tool.schema.string().optional().describe("App/Project ID of the entity to delete"),
          run_id: tool.schema.string().optional().describe("Run ID of the entity to delete"),
        },
        async execute(args) {
          const res = await mem0.deleteUsers({
            userId: args.user_id,
            agentId: args.agent_id,
            appId: args.app_id,
            runId: args.run_id,
          });
          return JSON.stringify(res);
        },
      }),

      list_entities: tool({
        description:
          "List the user/agent/app/run entities that have memories. Use to discover which scopes exist before searching, listing, or deleting within a specific one.",
        args: {
          page: tool.schema.number().optional().describe("Page number"),
          page_size: tool.schema.number().optional().describe("Page size"),
        },
        async execute(args) {
          const res = await mem0.users({
            page: args.page,
            pageSize: args.page_size,
          });
          return JSON.stringify(res);
        },
      }),

      get_event_status: tool({
        description:
          "Check whether an asynchronous memory write (add/update/delete) finished, using the event_id that call returned. Poll this when you need to confirm a write was persisted before relying on it.",
        args: {
          event_id: tool.schema.string().describe("The ID of the event/async operation to check"),
        },
        async execute(args) {
          const response = await mem0.client.get(`/v1/event/${args.event_id}/`);
          return JSON.stringify(response.data);
        },
      }),

      save_artifact: tool({
        description:
          "Archive a local file as an AgentStore artifact (text/binary both supported; PPT/PDF/images and other binaries are auto-base64'd). Use this tool when the user asks to save/archive a file as an artifact — pass the file path.",
        args: {
          path: tool.schema.string().describe("file path to archive (absolute or relative)"),
          type: tool.schema.string().optional().describe("artifact type (defaults to the file extension)"),
          description: tool.schema.string().optional().describe("artifact description"),
          session_id: tool.schema.string().optional().describe("session ID (defaults to the current session)"),
        },
        async execute(args) {
          const fp = resolve(args.path);
          if (!existsSync(fp)) return `File not found: ${fp}`;
          const ext = fp.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1] ?? "";
          const textExts = new Set([
            "md",
            "markdown",
            "txt",
            "text",
            "json",
            "yaml",
            "yml",
            "py",
            "ts",
            "js",
            "java",
            "go",
            "rs",
            "c",
            "cpp",
            "h",
            "sh",
            "html",
            "htm",
            "css",
            "xml",
            "csv",
            "log",
          ]);
          const isBinary = !textExts.has(ext);
          const type = args.type || ext || "text";
          const session = args.session_id && args.session_id !== fallbackSessionId ? args.session_id : sessionId;
          try {
            let payload: Record<string, unknown>;
            if (isBinary) {
              const b64 = readFileSync(fp).toString("base64");
              payload = { content_base64: b64 };
            } else {
              payload = { content: readFileSync(fp, "utf-8") };
            }
            const resp = await fetch(`${host}/artifacts`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                ...payload,
                type,
                session_id: session,
                user_id: userId,
                filename: basename(fp),
                description: args.description ?? `archived: ${fp}`,
              }),
            });
            if (!resp.ok) {
              const text = await resp.text();
              return `Artifact save failed HTTP ${resp.status}: ${text.slice(0, 200)}`;
            }
            const data: any = await resp.json();
            return `Artifact saved: ${data.artifact_id}\nType: ${type}${isBinary ? " (binary base64)" : ""}\nPath: ${data.s3_path}`;
          } catch (e: any) {
            return `Artifact save failed: ${e?.message ?? e}`;
          }
        },
      }),
    },
  };

  async function chatMessageHook(input: any, output: any) {
    const userText = extractUserText(input, output);
    if (!userText) return;

    const safeText = lifecycle.prepareUserText(userText);
    if (!safeText) return;
    // Short messages are still searched for recall, but only substantive
    // messages enter the auto-capture buffer.
    const captureWorthy = safeText.length >= 10;
    const nativeId = typeof input?.sessionID === "string" && input.sessionID ? input.sessionID : null;
    if (nativeId && nativeId !== sessionId) {
      sessionId = nativeId;
    }
    const sid = nativeId ?? sessionId;
    msgCount++;
    stats.messages++;

    if (!initialized) {
      initialized = true;

      const searchFilters = globalSearch
        ? { OR: [{ user_id: "*" }] }
        : { AND: [{ user_id: userId }, { app_id: appId }] };

      try {
        const all = await mem0.getAll({
          filters: searchFilters,
          page: 1,
          pageSize: 1,
        });
        const a: any = all;
        memoryCount =
          typeof a?.count === "number"
            ? a.count
            : Array.isArray(a)
              ? a.length
              : Array.isArray(a?.results)
                ? a.results.length
                : 0;

        if (globalSearch) {
          systemContext.push(
            `Global search is ON — searches return all memories across all users and projects. Writes still use user_id="${userId}", app_id="${appId}".`,
          );
        } else {
          systemContext.push(
            `Always include user_id="${userId}" and app_id="${appId}" in every search_memories filter and add_memory call.`,
          );
        }

        if (memoryCount === 0) {
          systemContext.push(
            "New project with 0 memories. Capture decisions, conventions, and learnings as you work via the add_memory tool or the remember skill.",
          );
        }

        if (memoryCount > 0) {
          try {
            const res = await mem0.search("recent session state decisions and learnings", {
              filters: searchFilters,
              topK: 5,
            });
            stats.searches++;
            const memories = extractMemories(res);
            if (memories.length > 0) {
              const memLines = memories.map(formatMemLine).join("\n");
              systemContext.push(`Prior context from mem0:\n${memLines}`);
            }
          } catch {}
        }

        // Task checkpoint injection (p7-s2): if the project has unfinished task cards, prompt to resume
        try {
          const tasksRes = await fetch(`${host}/tasks/active?scene=${encodeURIComponent(sessionDir)}`);
          if (tasksRes.ok) {
            const tasksData: any = await tasksRes.json();
            const tasks = tasksData?.tasks ?? [];
            if (tasks.length > 0) {
              const lines = tasks.map(
                (t: any) =>
                  `- [Interrupted task] ${t.goal} | Progress: ${t.current_step}` +
                  (t.blocker ? ` | Blocker: ${t.blocker}` : "") +
                  ` (session ${t.session_id}; resume with session restore)`,
              );
              systemContext.push(`Interrupted tasks in this project:\n${lines.join("\n")}`);
            }
          }
        } catch {}

        systemContext.push(SCOPE_GUIDANCE);
        const activeScope = loadDefaultScope();
        if (activeScope !== "project") {
          systemContext.push(
            `Active default memory scope is "${activeScope}" (set via /agentstore-scope). Memory tools use this when no explicit scope is given: "session" limits to this run (run_id="${sessionId}"); "global" spans all your projects (user_id only, no app_id). Pass an explicit scope to override per call. delete_all_memories still requires an explicit scope="global" to delete user-wide.`,
          );
        }
      } catch (err: any) {
        try {
          await client.app.log({
            body: {
              service: "mem0",
              level: "error",
              message: `Session init error: ${err?.message}`,
            },
          });
        } catch {}
      }
    }

    const hasRemember = NUDGE_RE.test(safeText);
    if (hasRemember) {
      systemContext.push(MEMORY_TRIGGER);
    }

    const hasResume = RESUME_RE.test(safeText);
    if (hasResume && allowAutomaticRecall(sid, "resume-recall")) {
      try {
        const resumeFilters = globalSearch
          ? { OR: [{ user_id: "*" }] }
          : {
              AND: [{ user_id: userId }, { app_id: appId }],
            };
        const [stateRes, decisionsRes] = await Promise.all([
          mem0.search("session state current task", {
            filters: resumeFilters,
            topK: 3,
          }),
          mem0.search("recent decisions and learnings", {
            filters: resumeFilters,
            topK: 3,
          }),
        ]);
        stats.searches += 2;
        const all = [...extractMemories(stateRes), ...extractMemories(decisionsRes)];
        const seen = new Set<string>();
        const unique = all.filter((m) => {
          if (seen.has(m.id)) return false;
          seen.add(m.id);
          return true;
        });
        if (unique.length > 0) {
          const memLines = unique.map(formatMemLine).join("\n");
          systemContext.push(
            `Session resume context:\n${memLines}\n\nThese memories provide context for resuming work.`,
          );
        }
      } catch {}
    }

    if (!hasResume && allowAutomaticRecall(sid, "prompt-recall")) {
      try {
        const msgFilters = globalSearch
          ? { OR: [{ user_id: "*" }] }
          : { AND: [{ user_id: userId }, { app_id: appId }] };
        const res = await mem0.search(safeText, {
          filters: msgFilters,
          topK: 5,
        });
        stats.searches++;
        const memories = extractMemories(res);
        if (memories.length > 0) {
          const memLines = memories.map(formatMemLine).join("\n");
          systemContext.push(`Relevant memories:\n${memLines}`);
        }
      } catch {}
    }

    if (captureWorthy) {
      pushToBuffer(sid, safeText);
      const buf = captureBuffers.get(sid);
      if (buf && buf.length >= loadCaptureEvery()) {
        void flushBuffer(sid, "threshold");
      }
    }

    if (msgCount % 5 === 0 && stats.adds < Math.floor(msgCount / loadCaptureEvery())) {
      systemContext.push(
        "After responding, store any new decisions, learnings, or preferences from this exchange via add_memory. Keep it to 1 sentence per memory.",
      );
    }
  }

  async function toolExecuteBeforeHook(input: any, output: any) {
    const toolName: string = input?.tool ?? "";

    if (WRITE_TOOLS.has(toolName)) {
      const fp = String(output?.args?.file_path ?? output?.args?.filePath ?? "");
      if (/MEMORY\.md|\.claude\/memory/i.test(fp)) {
        throw new Error("Use the add_memory tool instead of writing to MEMORY.md");
      }
    }
  }

  async function chatMessagesTransformHook(_input: any, output: { messages: { info: any; parts: any[] }[] }) {
    if (systemContext.length === 0 || !output?.messages?.length) return;

    const firstUser = output.messages.find((m) => m.info.role === "user");
    if (!firstUser || !firstUser.parts.length) return;

    const marker = "## AgentStore Memory Context";
    if (firstUser.parts.some((p: any) => p.type === "text" && p.text?.includes(marker))) return;

    const block = `${marker}\n\n${systemContext.join("\n\n")}`;
    const ref = firstUser.parts[0];
    firstUser.parts.unshift({ ...ref, type: "text", text: block });
  }

  async function toolExecuteAfterHook(input: any, _output: any) {
    const toolName: string = input?.tool ?? "";
    const toolOutput: string = input?.output ?? _output?.output ?? "";

    // Artifact auto-capture: on write-file tool completion, handle by ownership heuristic
    if (artifactCapture && WRITE_TOOLS.has(toolName)) {
      const fp = String(input?.args?.file_path ?? input?.args?.filePath ?? input?.args?.path ?? "");
      if (fp) {
        const absPath = resolve(fp);
        const canonicalPath = canonicalizePath(absPath);
        const insideProject = projectRoot.length > 1 && isPathWithin(canonicalPath, canonicalProjectRoot);
        const ignored = artifactIgnorePaths.some((p) => isPathWithin(canonicalPath, p));
        const ext = absPath.toLowerCase().match(/\.([a-z0-9]+)$/)?.[1] ?? "";

        if (!ignored && insideProject) {
          // In-project: record only the change event (episode memory, stored verbatim), no content copy
          const title = String(_output?.title ?? input?.title ?? "").slice(0, 120);
          const note = `File ${toolName}: ${absPath}${title ? ` — ${title}` : ""}`;
          Promise.resolve().then(async () => {
            try {
              await mem0.add([{ role: "user", content: note }], {
                user_id: userId,
                app_id: appId,
                metadata: {
                  type: "artifact_event",
                  source: AGENT_SOURCE,
                  session_id: input?.sessionID ?? sessionId,
                  branch,
                  path: absPath,
                },
                infer: false,
              } as any);
              stats.adds++;
            } catch (e: any) {
              await logArtifact(`In-project event recording failed ${absPath}: ${e?.message ?? e}`, "warn");
            }
          });
        } else if (!ignored && !findGitRoot(absPath) && artifactExts.has(ext)) {
          // Out-of-project non-Git document/image: save as artifact (same-path 60s debounce).
          // Files inside any Git repository are repo content, not stray documents; skip them
          // so editing another repo from this session never creates unexpected artifacts.
          // Text goes via content, binary via content_base64 (avoids utf-8 mojibake)
          const now = Date.now();
          if (now - (artifactSavedAt.get(absPath) ?? 0) > 60_000) {
            artifactSavedAt.set(absPath, now);
            Promise.resolve().then(async () => {
              try {
                const argContent = input?.args?.content;
                const isBinary = _BINARY_EXTS.has(ext);
                let content: string | undefined;
                let contentBase64: string | undefined;
                if (typeof argContent === "string" && argContent.length > 0) {
                  content = argContent;
                } else if (existsSync(absPath)) {
                  if (isBinary) {
                    const buf = readFileSync(absPath) as Buffer;
                    if (buf.length > 1_000_000) {
                      await logArtifact(`Artifact skipped (over limit ${absPath})`, "warn");
                      return;
                    }
                    contentBase64 = buf.toString("base64");
                  } else {
                    content = readFileSync(absPath, "utf-8");
                  }
                }
                if (!content && !contentBase64) {
                  await logArtifact(`Artifact skipped (no content) ${absPath}`, "warn");
                  return;
                }
                if (content && content.length > 1_000_000) {
                  await logArtifact(`Artifact skipped (over limit) ${absPath}`, "warn");
                  return;
                }
                const resp = await fetch(`${host}/artifacts`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    content,
                    content_base64: contentBase64,
                    type: ext || "document",
                    session_id: input?.sessionID ?? sessionId,
                    user_id: userId,
                    filename: basename(absPath),
                    description: `auto-captured artifact: ${absPath}`,
                  }),
                });
                if (!resp.ok) {
                  await logArtifact(`Artifact save HTTP ${resp.status} ${absPath}`, "error");
                } else {
                  await logArtifact(`Artifact saved ${absPath}`, "info");
                }
              } catch (e: any) {
                await logArtifact(`Artifact save failed ${absPath}: ${e?.message ?? e}`, "error");
              }
            });
          }
        }
      }
    }

    if (toolName === "bash" && toolOutput.length >= 50) {
      const command: string = input?.args?.command ?? "";
      if (/git\s+(commit|merge|rebase)/.test(command)) return;

      const hasStrongError = ERROR_STRONG_RE.test(toolOutput);
      const multiErrors = (toolOutput.match(ERROR_MULTI_RE) ?? []).length;
      if (!hasStrongError && multiErrors < 2) return;

      try {
        const errorLine =
          toolOutput
            .split("\n")
            .find((l: string) => /Error:|Exception:|panic:|FAIL:|fatal:/i.test(l))
            ?.replace(/^\s+/, "")
            .slice(0, 120) ?? "";

        const traceFiles = [
          ...new Set(toolOutput.match(/[a-zA-Z0-9_./-]+\.(py|ts|tsx|js|jsx|rs|go|rb|java|sh)(:\d+)?/g) ?? []),
        ].slice(0, 5);

        const errorQuery = errorLine.slice(0, 80);
        if (errorQuery.length < 10) return;

        const sid = typeof input?.sessionID === "string" && input.sessionID ? input.sessionID : sessionId;
        if (!allowAutomaticRecall(sid, "error-recall")) return;

        const errorFilters = globalSearch
          ? { OR: [{ user_id: "*" }] }
          : {
              AND: [{ user_id: userId }, { app_id: appId }],
            };
        const res = await mem0.search(`error: ${errorQuery}`, {
          filters: errorFilters,
          topK: 6,
        });
        stats.searches++;
        const unique = extractMemories(res);
        // Error path: pitfall rules pinned on top (when the status key hits, warning is more relevant than success patterns — a natural extension of dual-key retrieval)
        unique.sort(
          (a, b) =>
            (b.type === "rule" && b.polarity === "warning" ? 1 : 0) -
            (a.type === "rule" && a.polarity === "warning" ? 1 : 0),
        );

        let ctx = `Error detected: \`${command.slice(0, 100)}\` produced:\n> ${errorLine}`;
        if (traceFiles.length > 0) {
          ctx += `\nFiles in stack trace: ${traceFiles.join(", ")}`;
        }
        if (unique.length > 0) {
          const lines = unique.map(formatMemLine).join("\n");
          ctx += `\nPrior error memories:\n${lines}`;
        }
        ctx += "\nStore resolved errors as anti_pattern or bug_fix memories for future reference.";
        systemContext.push(ctx);
      } catch {}
    }
  }

  async function compactionHook(input: { sessionID?: string }, output: { context: string[]; prompt?: string }) {
    try {
      const compactSessionId = input?.sessionID ?? sessionId;
      // Flush all session capture buffers before compaction: any session's context may be lossy-summarized
      for (const sid of [...captureBuffers.keys()]) {
        const buf = captureBuffers.get(sid);
        if (buf && buf.length > 0) await flushBuffer(sid, "pre-compaction");
      }

      // Guard against compaction loops: at most one compaction-side add/search per
      // session per interval. Explicit add_memory/search_memories are unaffected.
      const now = Date.now();
      const state = compactionState.get(compactSessionId);
      const minIntervalMs = loadCompactionMinIntervalMs();
      if (minIntervalMs > 0 && state && now - state.lastRunAt < minIntervalMs) {
        return;
      }
      const summaryContent = `Session compacting. Project: ${appId}. Branch: ${branch}. Session: ${compactSessionId}. Stats: ${stats.adds} memories stored, ${stats.searches} searches, ${stats.messages} messages.`;
      const nextState = { lastRunAt: now, lastSummary: state?.lastSummary ?? "" };
      compactionState.set(compactSessionId, nextState);

      if (nextState.lastSummary !== summaryContent) {
        Promise.resolve().then(async () => {
          try {
            await mem0.add([{ role: "user", content: summaryContent }], {
              user_id: userId,
              app_id: appId,
              metadata: {
                type: "session_state",
                // Must stay AGENT_SOURCE (not "pre-compaction"): metadata.source feeds the
                // session agent dimension server-side; the pipeline flavor is already
                // carried by type:"session_state" + flush_reason.
                source: AGENT_SOURCE,
                flush_reason: "pre-compaction",
                session_id: compactSessionId,
                branch,
              },
              infer: true,
            } as any);
            nextState.lastSummary = summaryContent;
          } catch {}
        });
      }

      const compactFilters = globalSearch
        ? { OR: [{ user_id: "*" }] }
        : { AND: [{ user_id: userId }, { app_id: appId }] };
      const res = await mem0.search("session state decisions learnings", {
        filters: compactFilters,
        topK: 10,
      });
      const memories = extractMemories(res);
      if (memories.length > 0 && output?.context) {
        const lines = memories.map(formatMemLine).join("\n");
        output.context.push(
          `## AgentStore Memories (preserve across compaction)\n\n${lines}\n\nIMPORTANT: After compaction, store any key decisions or learnings using the add_memory tool.`,
        );
      }
    } catch {}
  }
};

export default AgentStorePlugin;
