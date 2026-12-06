/**
 * Entry-point helpers (moved out of opencode-mem0.ts).
 *
 * Background: opencode's getLegacyPlugins treats **every exported function** in
 * the entry file as a plugin factory and pushes the return value into the hooks
 * array — when readPortFile gets mis-invoked it returns null, leaving null in
 * hooks ("plugin config hook failed: T.config null"). Helpers must live outside
 * the entry file; the entry keeps only the default export.
 */
import { existsSync, readFileSync } from "fs";
import { homedir } from "os";
import { join } from "path";

export function readPortFile(homeDir: string = homedir()): string | null {
  // Read ~/.agentstore/agentstore.port (last started port written by `agentstore start`)
  try {
    const portFile = join(homeDir, ".agentstore", "agentstore.port");
    if (!existsSync(portFile)) return null;
    const port = readFileSync(portFile, "utf-8").trim();
    return port ? `http://127.0.0.1:${port}` : null;
  } catch {
    return null;
  }
}

export function extractMemories(res: any): Array<{ memory: string; id: string; type?: string; polarity?: string }> {
  const arr = res?.results ?? res;
  if (!Array.isArray(arr)) return [];
  return arr.map((m: any) => ({
    memory: m.memory ?? "",
    id: m.id ?? "",
    type: m?.metadata?.type,
    polarity: m?.metadata?.polarity,
  }));
}

/** Injection line formatting: knowledge/episode/rule memories carry a source prefix so the agent can tell source nature and credibility apart */
export function formatMemLine(m: { memory: string; type?: string; polarity?: string }): string {
  const tag =
    m.type === "knowledge"
      ? "[Knowledge] "
      : m.type === "episode"
        ? "[Episode] "
        : m.type === "rule" && m.polarity === "warning"
          ? "[Pitfall Rule] "
          : m.type === "rule" && m.polarity === "recovery"
            ? "[Troubleshooting Rule] "
            : m.type === "rule"
              ? "[Rule] "
              : "";
  return `- ${tag}${m.memory}`;
}

export function extractUserText(input: any, output: any): string {
  const parts: any[] = output?.parts;
  if (Array.isArray(parts)) {
    return parts
      .filter((p: any) => p.type === "text" && !p.synthetic)
      .map((p: any) => p.text ?? "")
      .join("\n");
  }
  const msg = output?.message ?? input?.message;
  if (typeof msg?.content === "string") return msg.content;
  if (typeof msg?.text === "string") return msg.text;
  return "";
}
