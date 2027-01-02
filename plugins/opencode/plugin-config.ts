/**
 * Runtime settings for the AgentStore OpenCode/zl plugin.
 *
 * Primary source: `~/.agentstore/config.yaml` -> `plugins.agentstore`
 * (with optional per-host `opencode` / `zl` overrides).
 * Legacy fallback: `~/.mem0/settings.json` fills any key the YAML section omits.
 */
import { existsSync, readFileSync } from "fs";
import { homedir } from "os";
import { join } from "path";
import { parse as parseYaml } from "yaml";

export type PluginSettings = Record<string, unknown>;

const HOST_OVERRIDE_KEYS = new Set(["opencode", "zl"]);

function homeDir(env: NodeJS.ProcessEnv): string {
  return env.HOME || env.USERPROFILE || homedir();
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** `AGENTSTORE_CONFIG` overrides the AgentStore service config path. */
export function pluginConfigPath(env: NodeJS.ProcessEnv = process.env): string {
  return env.AGENTSTORE_CONFIG?.trim() || join(homeDir(env), ".agentstore", "config.yaml");
}

/** `AGENTSTORE_SETTINGS` keeps working for legacy JSON settings and test injection. */
export function legacySettingsPath(env: NodeJS.ProcessEnv = process.env): string {
  return env.AGENTSTORE_SETTINGS?.trim() || join(homeDir(env), ".mem0", "settings.json");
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
  return resolvePluginSettings({
    host,
    legacy: readLegacySettings(legacySettingsPath(env)),
    section: readPluginsSection(pluginConfigPath(env)),
  });
}
