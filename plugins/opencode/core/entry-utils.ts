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

export function extractMemories(
  res: any,
): Array<{ memory: string; id: string; type?: string; polarity?: string; created_at?: string }> {
  const arr = res?.results ?? res;
  if (!Array.isArray(arr)) return [];
  return arr.map((m: any) => ({
    memory: m.memory ?? "",
    id: m.id ?? "",
    type: m?.metadata?.type,
    polarity: m?.metadata?.polarity,
    // Top-level on MemoryItem; the hybrid-search path nests the whole payload
    // under metadata, where created_at is then only reachable (dual read).
    created_at: m.created_at ?? m?.metadata?.created_at,
  }));
}

/** Relative age tag like "(3mo ago)"; null when created_at is missing or
 * unparseable. Floor semantics with 30d/365d unit approximations -- the
 * consumer is an agent judging which of two conflicting memories is newer
 * (preference-evolution ordering), not a calendar, so exactness is unneeded. */
export function relAgeTag(createdAt: string | undefined, nowMs: number = Date.now()): string | null {
  if (!createdAt) return null;
  const t = Date.parse(createdAt);
  if (Number.isNaN(t)) return null;
  const mins = Math.max(0, Math.floor((nowMs - t) / 60000)); // clamp clock skew
  if (mins < 60) return `(${mins}min ago)`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `(${hours}h ago)`;
  const days = Math.floor(hours / 24);
  if (days < 30) return `(${days}d ago)`;
  if (days < 365) return `(${Math.floor(days / 30)}mo ago)`;
  return `(${Math.floor(days / 365)}y ago)`;
}

/** Injection line formatting: knowledge/episode/rule memories carry a source prefix so the agent can tell source nature and credibility apart; a relative-age tag follows when created_at is available (2026-12-17 todo F).
 * Deliberately single-parameter: the five call sites pass it BARE to
 * Array.map, whose (element, index, array) callback shape would silently feed
 * the index into a second parameter (the map(parseInt) trap). Time injection
 * for tests lives on relAgeTag instead; formatMemLine tests stub Date.now. */
export function formatMemLine(m: { memory: string; type?: string; polarity?: string; created_at?: string }): string {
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
  const age = relAgeTag(m.created_at);
  return `- ${tag}${age ? `${age} ` : ""}${m.memory}`;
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
