import { afterEach, describe, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, writeFileSync } from "fs";
import { tmpdir } from "os";
import { join } from "path";
import { loadPluginSettings, pluginConfigPath, pluginStateDir, resolvePluginSettings } from "./plugin-config";

const originalConfig = process.env.AGENTSTORE_CONFIG;
const originalSettings = process.env.AGENTSTORE_SETTINGS;

afterEach(() => {
  if (originalConfig === undefined) delete process.env.AGENTSTORE_CONFIG;
  else process.env.AGENTSTORE_CONFIG = originalConfig;
  if (originalSettings === undefined) delete process.env.AGENTSTORE_SETTINGS;
  else process.env.AGENTSTORE_SETTINGS = originalSettings;
});

describe("plugin config resolution", () => {
  test("shared plugins.agentstore overrides legacy, host override overrides shared", () => {
    const resolved = resolvePluginSettings({
      host: "opencode",
      legacy: { capture_every: 3, default_scope: "session", only_legacy: true },
      section: {
        capture_every: 5,
        default_scope: "global",
        opencode: { capture_every: 7 },
        zl: { capture_every: 9 },
      },
    });
    expect(resolved).toEqual({
      capture_every: 7,
      default_scope: "global",
      only_legacy: true,
    });
  });

  test("other host overrides and nested objects are not exposed as settings", () => {
    const zl = resolvePluginSettings({
      host: "zl",
      section: {
        capture_every: 5,
        opencode: { capture_every: 7 },
        zl: { capture_every: 9, artifact_capture: false },
        unknown_nested: { value: 1 },
      },
    });
    expect(zl).toEqual({ capture_every: 9, artifact_capture: false });
  });

  test("loadPluginSettings reads YAML and falls back per key to legacy JSON", () => {
    const root = mkdtempSync(join(tmpdir(), "as-plugin-config-"));
    const configFile = join(root, "config.yaml");
    const legacyFile = join(root, "settings.json");
    mkdirSync(join(root, ".agentstore"), { recursive: true });
    writeFileSync(
      configFile,
      [
        "storage:",
        "  backend: local",
        "plugins:",
        "  agentstore:",
        "    default_scope: global",
        "    artifact_ignore_paths: ['/tmp/configured']",
        "    opencode:",
        "      artifact_capture: false",
        "",
      ].join("\n"),
    );
    writeFileSync(legacyFile, JSON.stringify({ default_scope: "session", capture_every: 4, artifact_capture: true }));
    process.env.AGENTSTORE_CONFIG = configFile;
    process.env.AGENTSTORE_SETTINGS = legacyFile;

    expect(loadPluginSettings("opencode")).toEqual({
      default_scope: "global",
      capture_every: 4,
      artifact_capture: false,
      artifact_ignore_paths: ["/tmp/configured"],
    });
    expect(loadPluginSettings("zl")).toEqual({
      default_scope: "global",
      capture_every: 4,
      artifact_capture: true,
      artifact_ignore_paths: ["/tmp/configured"],
    });
  });

  test("invalid YAML/JSON and missing plugins section fall back safely", () => {
    const root = mkdtempSync(join(tmpdir(), "as-plugin-config-bad-"));
    const configFile = join(root, "config.yaml");
    const legacyFile = join(root, "settings.json");
    writeFileSync(configFile, "plugins: [unterminated");
    writeFileSync(legacyFile, JSON.stringify({ capture_every: 6 }));
    process.env.AGENTSTORE_CONFIG = configFile;
    process.env.AGENTSTORE_SETTINGS = legacyFile;
    expect(loadPluginSettings("opencode")).toEqual({ capture_every: 6 });

    writeFileSync(configFile, "storage:\n  backend: local\n");
    expect(loadPluginSettings("opencode")).toEqual({ capture_every: 6 });
  });

  test("config path honors HOME and AGENTSTORE_CONFIG", () => {
    expect(pluginConfigPath({ HOME: "/tmp/home-a" } as any)).toBe("/tmp/home-a/.agentstore/config.yaml");
    expect(pluginConfigPath({ HOME: "/tmp/home-a", AGENTSTORE_CONFIG: "/tmp/custom.yaml" } as any)).toBe(
      "/tmp/custom.yaml",
    );
    expect(pluginConfigPath({ HOME: "/tmp/home-a", AGENTSTORE_CONFIG: "~/custom.yaml" } as any)).toBe(
      "/tmp/home-a/custom.yaml",
    );
  });

  test("JSON state defaults to ~/.agentstore/.mem0 with read-only ~/.mem0 fallback", () => {
    const root = mkdtempSync(join(tmpdir(), "as-plugin-state-"));
    const oldFile = join(root, ".mem0", "settings.json");
    const newFile = join(root, ".agentstore", ".mem0", "settings.json");
    mkdirSync(join(root, ".mem0"), { recursive: true });
    mkdirSync(join(root, ".agentstore", ".mem0"), { recursive: true });
    writeFileSync(oldFile, JSON.stringify({ capture_every: 4, default_scope: "session" }));
    writeFileSync(newFile, JSON.stringify({ capture_every: 6 }));
    const env = { HOME: root } as any;

    expect(pluginStateDir(env)).toBe(join(root, ".agentstore", ".mem0"));
    expect(loadPluginSettings("opencode", env)).toEqual({ capture_every: 6, default_scope: "session" });
  });
});
