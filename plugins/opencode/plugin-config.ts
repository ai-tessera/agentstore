/**
 * Runtime settings for the AgentStore OpenCode/zl plugin.
 *
 * Primary source: `~/.agentstore/config.yaml` -> `plugins.agentstore`
 * (with optional per-host `opencode` / `zl` overrides).
 * JSON fallback: `~/.agentstore/.mem0/settings.json`, then the pre-unification
 * `~/.mem0/settings.json`, fills any key the YAML section omits.
 */
import { existsSync, readFileSync } from "fs";
import { homedir } from "os";
import { dirname, join } from "path";
import { parse as parseYaml } from "yaml";

export type PluginSettings = Record<string, unknown>;

const HOST_OVERRIDE_KEYS = new Set(["opencode", "zl"]);

function homeDir(env: NodeJS.ProcessEnv): string {
  return env.HOME || env.USERPROFILE || homedir();
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function expandHome(path: string, home: string): string {
  if (path === "~") return home;
  if (path.startsWith("~/") || path.startsWith("~\\")) return join(home, path.slice(2));
  return path;
}

/** `AGENTSTORE_CONFIG` overrides the AgentStore service config path. */
export function pluginConfigPath(env: NodeJS.ProcessEnv = process.env): string {
  const override = env.AGENTSTORE_CONFIG?.trim();
  return override ? expandHome(override, homeDir(env)) : join(homeDir(env), ".agentstore", "config.yaml");
}

/** Current JSON settings path; `AGENTSTORE_SETTINGS` overrides it for test injection. */
export function pluginSettingsPath(env: NodeJS.ProcessEnv = process.env): string {
  return env.AGENTSTORE_SETTINGS?.trim() || join(homeDir(env), ".agentstore", ".mem0", "settings.json");
}

/** Plugin local state directory (`~/.agentstore/.mem0` or the override's directory). */
export function pluginStateDir(env: NodeJS.ProcessEnv = process.env): string {
  return dirname(pluginSettingsPath(env));
}

/** Pre-unification mem0 local state directory (`~/.mem0`). */
export function legacyMem0Dir(env: NodeJS.ProcessEnv = process.env): string {
  return join(homeDir(env), ".mem0");
}

/** Pre-unification JSON path, read only when no `AGENTSTORE_SETTINGS` override is set. */
export function legacySettingsPath(env: NodeJS.ProcessEnv = process.env): string {
  return join(legacyMem0Dir(env), "settings.json");
}

function readLegacySettings(path: string): PluginSettings {
  try {
    if (!existsSync(path)) return {};
    const parsed = JSON.parse(readFileSync(path, "utf8"));
    return isRecord(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

function readPluginsSection(path: string): PluginSettings {
  try {
    if (!existsSync(path)) return {};
    const root = parseYaml(readFileSync(path, "utf8"));
    if (!isRecord(root) || !isRecord(root.plugins)) return {};
    const section = root.plugins.agentstore;
    return isRecord(section) ? section : {};
  } catch {
    return {};
  }
}

/**
 * Merge precedence (highest last):
 *   legacy JSON fallback < shared plugins.agentstore < host override.
 * Nested objects are host-override containers, not settings values.
 */
export function resolvePluginSettings(opts: {
  host: string;
  legacy?: PluginSettings;
  section?: PluginSettings;
}): PluginSettings {
  const merged: PluginSettings = { ...(opts.legacy ?? {}) };
  const section = opts.section ?? {};

  for (const [key, value] of Object.entries(section)) {
    if (HOST_OVERRIDE_KEYS.has(key) || (key === opts.host && isRecord(value))) continue;
    if (isRecord(value)) continue;
    merged[key] = value;
  }

  const candidate = section[opts.host];
  const hostOverride: PluginSettings = isRecord(candidate) ? candidate : {};
  for (const [key, value] of Object.entries(hostOverride)) {
    if (isRecord(value)) continue;
    merged[key] = value;
  }

  return merged;
}

export function loadPluginSettings(host: string, env: NodeJS.ProcessEnv = process.env): PluginSettings {
  const current = readLegacySettings(pluginSettingsPath(env));
  const older = env.AGENTSTORE_SETTINGS?.trim() ? {} : readLegacySettings(legacySettingsPath(env));
  return resolvePluginSettings({
    host,
    legacy: { ...older, ...current },
    section: readPluginsSection(pluginConfigPath(env)),
  });
}
