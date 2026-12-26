"""Syncer (V1 path): polls agent serve REST APIs, backs up sessions to object storage

Design (p3-s6 + pland #37):
- Multi-agent: sync.targets list supports opencode, zl, and future agents with same REST API
- Pull: GET {url}/session?directory=... session list; GET /session/{id}/message?directory=... full messages
- Store: sessions/{user_id}/{session_id}/export.json (isomorphic with `opencode export`, restoration zero-conversion)
        sync/cursor-{idx}.json records per-target synced sessions (per-target cursor avoids cross-agent stampede)
- Restore: match by projectID cross-platform, rewrite directory, auto-detect agent CLI for import
- Agent dimension: source_agent field in export.json records which agent served the backup (used for restore CLI routing)
"""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import httpx

from agentstore import session_export
from agentstore.llm_client import AgentStoreConfig
from agentstore.rollout import read_rollout_meta
from agentstore.usage import current_s3_scope

logger = logging.getLogger(__name__)

# Serve bootstrap pid record (only stop "what we started"; ownership marker prevents pid reuse accidental kill)
_BOOT_MARKER = "agentstore"

# Agent CLI name -> app-dir name expected in the serve's /path state/config dirs.
# zl's binary is named "zl" but its state dir is "~/.local/state/zhanlu"; serves without
# /path fall back to healthy-only probing (backward compat). Unknown agents probe
# healthy-only as well.
_AGENT_STATE_NAMES = {"opencode": "opencode", "zl": "zhanlu"}


def _boot_file(idx: int = 0) -> Path:
    """Per-target bootstrap record file"""
    if idx == 0:
        return Path.home() / ".agentstore" / "opencode-serve.json"
    return Path.home() / ".agentstore" / f"opencode-serve-{idx}.json"


def _resolve_agent_cli(agent_cli: str) -> str | None:
    """Resolve agent CLI to an absolute binary path.

    systemd units run with a minimal PATH (no ~/.opencode/bin, ~/.local/bin), so a bare
    shutil.which fails and serve bootstrap silently dies. Probe common install
    locations and return the absolute executable path so Popen works regardless of
    PATH. Returns None when no candidate exists.
    """
    import shutil

    found = shutil.which(agent_cli)
    if found:
        return found
    # Probe agent-specific install dirs first, then generic user bins
    for base in ("~/.opencode/bin", "~/.zhanlu/bin", "~/.local/bin", "~/bin"):
        candidate = Path(base).expanduser() / agent_cli
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def read_boot_record(idx: int = 0) -> dict | None:
    """Read agentstore bootstrap serve record (doctor display use); returns None if missing/corrupt"""
    try:
        data = json.loads(_boot_file(idx).read_text())
        if data.get("by") == _BOOT_MARKER and data.get("pid") and data.get("url"):
            return data
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return None


def resolve_agent_cli(source_agent: str | None = None) -> str | None:
    """Resolve agent CLI binary for import/export.

    If source_agent is known, prefer that CLI; fall back to opencode then zl;
    returns None if no agent CLI is available.
    """
    import shutil

    preferred = source_agent if source_agent else "opencode"
    if shutil.which(preferred):
        return preferred
    for fallback in ("opencode", "zl"):
        if fallback != preferred and shutil.which(fallback):
            return fallback
    return None


class SyncService:
    """Agent session sync service (embedded in api_server background task)

    Polls agent serve endpoints (api targets: opencode/zl) and filesystem paths
    (filesystem targets: codex rollout JSONL, uploaded verbatim per §7.5 of
    docs/en/developer/codex-support.md) and mirrors sessions to object storage.
    """

    def __init__(self, config: AgentStoreConfig, storage, canonical_user_id: str, usage_service=None):
        sync_cfg = config.sync
        self._targets: list[dict] = config.sync_targets
        self._enabled = sync_cfg.get("enabled", False) and bool(self._targets or sync_cfg.get("directory"))
        self._interval = int(sync_cfg.get("interval_seconds", 30))
        # Export snapshot coalescing (#6, 2026-12-06): poll_once previously rewrote the
        # FULL export.json on every bump of a session's time.updated -- one assistant
        # turn = one full rewrite, measured ~8x write amplification (868MB of puts for a
        # final 114MB object in a turn-heavy day). Defer the snapshot while a session is
        # actively changing; force it once the session has been quiet for
        # export_quiet_seconds, or when the last snapshot exceeds
        # export_max_staleness_seconds (bounds backup lag for never-settling sessions).
        # quiet_seconds=0 disables coalescing (legacy every-change behavior).
        self._export_quiet_ms = int(sync_cfg.get("export_quiet_seconds", 120)) * 1000
        self._export_max_staleness_s = int(sync_cfg.get("export_max_staleness_seconds", 1800))
        self._storage = storage
        self._uid = canonical_user_id
        self._usage = usage_service
        self._task: asyncio.Task | None = None
        self._fail_count = 0
        self._s3_pause_logged = False
        self._boot_procs: dict[int, subprocess.Popen] = {}

    def _should_checkpoint(self, prev: dict, updated_ms: int) -> bool:
        """Checkpoint gating for the full-export rewrite (#6 debounce, #7 checkpoint layer).

        prev is the cursor entry for this session ({} on first sync). opencode
        time.updated is a millisecond timestamp on the serve side; quiet is judged
        against local wall time (staleness cap bounds any clock skew). Sessions with no
        delta layer yet (missing hashes) always checkpoint -- the checkpoint is the
        base any delta stream overlays, so a first backup is never delayed.
        """
        now_ms = int(time.time() * 1000)
        if (now_ms - updated_ms) >= self._export_quiet_ms:
            return True
        staleness = time.time() - float(prev.get("snapshot_at", 0))
        return staleness >= self._export_max_staleness_s

    @property
    def enabled(self) -> bool:
        return self._enabled

    # ------------------------------------------------------------------
    # serve resolution (per-target)
    # ------------------------------------------------------------------

    async def _probe_serve(self, client: httpx.AsyncClient, url: str, expected_agent: str | None = None) -> bool:
        """Identity check: /global/health healthy:true, plus /path app-dir match when the
        expected agent is known (#9 cross-wiring guard: zl is an opencode fork and also
        answers healthy:true, so healthy-only probing lets one agent adopt the other's
        port). Unknown agents or serves without /path fall back to healthy-only."""
        try:
            resp = await client.get(f"{url}/global/health", timeout=3)
            if resp.status_code != 200 or resp.json().get("healthy") is not True:
                return False
        except Exception:
            return False
        app = _AGENT_STATE_NAMES.get(expected_agent or "")
        if app:
            try:
                p = await client.get(f"{url}/path", timeout=3)
                paths = p.json() if p.status_code == 200 else {}
                state = str(paths.get("state", "")) + str(paths.get("config", ""))
                if state and app not in state:
                    logger.debug(f"serve at {url} rejected: not {expected_agent} (state={state})")
                    return False
            except Exception:
                pass
        return True

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    @staticmethod
    def _port_free(port: int) -> bool:
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return True
            except OSError:
                return False

    def _bootstrap_serve(self, target: dict, idx: int) -> str | None:
        """Bootstrap a long-running agent serve, return its URL; returns None if agent CLI not in PATH"""
        agent_cli = target.get("agent", "opencode")
        binary = _resolve_agent_cli(agent_cli)
        if binary is None:
            logger.warning(f"Agent CLI '{agent_cli}' not in PATH, cannot bootstrap serve")
            return None

        rec = read_boot_record(idx)
        if rec and self._pid_alive(rec["pid"]):
            try:
                out = subprocess.run(
                    ["ps", "-p", str(rec["pid"]), "-o", "args="], capture_output=True, text=True, timeout=5
                ).stdout
                if agent_cli in out and "serve" in out:
                    return rec["url"]
                logger.warning(f"Bootstrap record idx={idx} pid={rec['pid']} reused by unrelated process")
            except Exception:
                pass
            _boot_file(idx).unlink(missing_ok=True)

        # Port selection (#9): a localhost target must bind its CONFIGURED port. A
        # dynamic scan let one agent occupy the other's configured URL (opencode took
        # 4097, zl later took 4096, and healthy-only probing accepted the cross-wiring).
        configured_port = self._target_local_port(target)
        if configured_port is not None:
            if not self._port_free(configured_port):
                logger.warning(
                    f"Target idx={idx} configured port {configured_port} is occupied; "
                    "refusing to bind a different port (cross-agent wiring guard)"
                )
                return None
            port = configured_port
        else:
            excluded = self._other_target_ports(idx)
            port = next((p for p in range(4096, 4106) if p not in excluded and self._port_free(p)), None)
            if port is None:
                return None
        log_path = _boot_file(idx).with_name(f"opencode-serve-{idx}.log")
        log_path.parent.mkdir(exist_ok=True)
        proc = subprocess.Popen(
            [binary, "serve", "--hostname", "127.0.0.1", "--port", str(port)],
            cwd=str(Path.home()),
            stdout=open(log_path, "a"),
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        url = f"http://127.0.0.1:{port}"
        _boot_file(idx).write_text(
            json.dumps({"pid": proc.pid, "port": port, "url": url, "agent": agent_cli, "by": _BOOT_MARKER})
        )
        self._boot_procs[idx] = proc
        logger.info(f"Bootstrapped {agent_cli} serve: {url} (pid={proc.pid}, log {log_path})")
        return url

    def _target_local_port(self, target: dict) -> int | None:
        """Explicit port of a localhost target url (127.0.0.1/localhost), else None."""
        from urllib.parse import urlparse

        try:
            parsed = urlparse(target.get("url") or "")
        except Exception:
            return None
        if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
            return parsed.port
        return None

    def _reap_boot_procs(self):
        """Reap boot serve children that exited (avoid defunct zombies piling up)"""
        for idx in list(self._boot_procs):
            if self._boot_procs[idx].poll() is not None:
                self._boot_procs.pop(idx, None)

    def _kill_booted_serve(self, idx: int = 0):
        """Stop self-bootstrapped serve for target idx (pid reuse protection via cmdline check)"""
        import signal
        import subprocess as sp

        rec = read_boot_record(idx)
        if not rec:
            return
        pid = rec["pid"]
        boot_agent = rec.get("agent", "opencode")
        try:
            if self._pid_alive(pid):
                out = sp.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True, timeout=5).stdout
                if boot_agent in out and "serve" in out:
                    os.kill(pid, signal.SIGTERM)
                    logger.info(f"Stopped bootstrapped serve idx={idx} (pid={pid})")
        except Exception as e:
            logger.debug(f"Error stopping bootstrapped serve idx={idx}: {e}")
        _boot_file(idx).unlink(missing_ok=True)

    def _other_target_ports(self, idx: int) -> set[int]:
        """Ports configured on OTHER sync targets.

        tier-② port scanning is agent-blind: opencode and zl serves both answer
        /global/health (zl is an opencode fork), so adopting another target's port
        makes this target back up the WRONG agent's sessions under its own label
        (2026-11-19 incident: 10 zl sessions overwritten with source_agent=opencode).
        """
        from urllib.parse import urlparse

        ports: set[int] = set()
        for i, t in enumerate(self._targets):
            if i == idx:
                continue
            try:
                port = urlparse(t.get("url") or "").port
                if port:
                    ports.add(port)
            except Exception:
                continue
        return ports

    async def _resolve_serve_url(self, client: httpx.AsyncClient, target: dict, idx: int) -> str | None:
        """3-tier resolution for a single target: ① probe configured URL → ② scan ports → ③ bootstrap"""
        base_url = target["url"]
        agent = target.get("agent")
        if await self._probe_serve(client, base_url, agent):
            return base_url
        excluded = self._other_target_ports(idx)
        for port in range(4097, 4106):
            if port in excluded:
                continue  # another agent's configured serve — never adopt (agent-blind scan guard)
            url = f"http://127.0.0.1:{port}"
            if await self._probe_serve(client, url, agent):
                logger.info(f"Found external serve for target {idx}: {url}")
                return url
        url = self._bootstrap_serve(target, idx)
        if url:
            boot_proc = self._boot_procs.get(idx)
            for _ in range(20):
                if boot_proc is not None and boot_proc.poll() is not None:
                    logger.warning(
                        f"Bootstrapped serve idx={idx} died early (pid={boot_proc.pid} exit={boot_proc.returncode})"
                    )
                    _boot_file(idx).unlink(missing_ok=True)
                    return None
                if await self._probe_serve(client, url, agent):
                    return url
                await asyncio.sleep(0.5)
        return None

    # backward compatibility wrappers (pre multi-target)
    async def _probe_opencode(self, client: httpx.AsyncClient, url: str) -> bool:
        return await self._probe_serve(client, url)

    async def _resolve_opencode_url(self, client: httpx.AsyncClient) -> str | None:
        if not self._targets:
            return None
        return await self._resolve_serve_url(client, self._targets[0], 0)

    # ------------------------------------------------------------------
    # Cursor
    # ------------------------------------------------------------------
    #
    # Format v2 (2026-12-20): per-session scalars stay in sync/cursor{,-idx}.json;
    # the per-message `hashes` fingerprint map (delta-layer diff state, ~53
    # B/message and growing monotonically with history length) moves to a
    # per-session sidecar sync/hashes/{idx}/{sid}.json. Readers that only need
    # `updated` (consolidation activity probe, pending-session scan, tasks pass)
    # no longer pay for megabytes of hashes they never use.
    # Compatibility: entries with an inline `hashes` key are v1 and are migrated
    # by _migrate_inline_hashes on the next poll (idempotent). Old-version code
    # reading a v2 slim entry sees no hashes and falls back to a full checkpoint
    # (the safe path, see _should_checkpoint) -- version skew degrades to extra
    # checkpoints, never to incorrect diffs.

    async def _load_cursor(self, idx: int) -> dict:
        try:
            path = f"sync/cursor-{idx}.json" if idx else "sync/cursor.json"
            async with self._storage.open(path) as f:
                return json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            # Compatibility: first-time multi-target reads old cursor.json for idx=0
            if idx == 0:
                return {}
            try:
                async with self._storage.open("sync/cursor.json") as f:
                    return json.loads(f.read().decode("utf-8"))
            except FileNotFoundError:
                return {}

    async def _save_cursor(self, idx: int, cursor: dict):
        path = f"sync/cursor-{idx}.json" if idx else "sync/cursor.json"
        await self._storage.store(path, json.dumps(cursor, ensure_ascii=False), overwrite=True)

    @staticmethod
    def hashes_path(idx: int, sid: str) -> str:
        """Sidecar location for one session's delta fingerprint map (format v2)."""
        return f"sync/hashes/{idx}/{sid}.json"

    async def _load_hashes(self, idx: int, sid: str) -> dict:
        """Per-session delta fingerprints; {} when no delta layer exists yet
        (first sync, pre-#7 entry, or sidecar lost). Callers treat {} as
        'force checkpoint' -- checkpoint rebuilds both the map and the sidecar."""
        try:
            async with self._storage.open(self.hashes_path(idx, sid)) as f:
                return json.loads(f.read().decode("utf-8"))
        except FileNotFoundError:
            return {}

    async def _save_hashes(self, idx: int, sid: str, hashes: dict):
        await self._storage.store(self.hashes_path(idx, sid), json.dumps(hashes, ensure_ascii=False), overwrite=True)

    async def _migrate_inline_hashes(self, idx: int, cursor: dict) -> bool:
        """Split legacy v1 inline `hashes` entries into sidecars (one-time, idempotent).

        Returns True when any entry was slimmed (caller persists the cursor).
        Empty maps are stripped without a sidecar write (absent sidecar == {}).
        Entries already v2 are untouched, so re-running after an old-version
        device reintroduces inline hashes is a safe no-op-or-remigrate.
        """
        migrated = False
        for sid, entry in cursor.items():
            hashes = entry.pop("hashes", None)
            if hashes is None:
                continue
            if hashes:
                await self._save_hashes(idx, sid, hashes)
            migrated = True
        return migrated

    # ------------------------------------------------------------------
    # Fetch (per-target, base_url parameterized)
    # ------------------------------------------------------------------

    async def _fetch_sessions(self, client: httpx.AsyncClient, base_url: str, directory: str) -> list[dict]:
        resp = await client.get(f"{base_url}/session", params={"directory": directory}, timeout=10)
        resp.raise_for_status()
        return resp.json()

    async def _fetch_messages(
        self, client: httpx.AsyncClient, base_url: str, session_id: str, directory: str
    ) -> list[dict]:
        resp = await client.get(f"{base_url}/session/{session_id}/message", params={"directory": directory}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    async def _fetch_todo(self, client: httpx.AsyncClient, base_url: str, session_id: str, directory: str) -> list:
        resp = await client.get(f"{base_url}/session/{session_id}/todo", params={"directory": directory}, timeout=10)
        resp.raise_for_status()
        return resp.json()

    async def _fetch_diff(self, client: httpx.AsyncClient, base_url: str, session_id: str, directory: str) -> list:
        resp = await client.get(f"{base_url}/session/{session_id}/diff", params={"directory": directory}, timeout=15)
        resp.raise_for_status()
        return resp.json()

    async def _discover_directories(self, client: httpx.AsyncClient, base_url: str) -> list[str]:
        """auto mode: GET /project lists all known project directories"""
        resp = await client.get(f"{base_url}/project", timeout=10)
        resp.raise_for_status()
        dirs = []
        for p in resp.json():
            d = p.get("worktree") or p.get("path") or ""
            if d and d != "/":
                dirs.append(d)
        return dirs

    async def _target_directories(self, client: httpx.AsyncClient, target: dict, resolved_url: str) -> list[str]:
        """Directories to sync this round for a target.

        Discovery must hit the RESOLVED serve url: when tier-②/③ lands on a fallback
        port, probing the (dead) configured url would needlessly skip the round.
        """
        directory = target["directory"]
        if directory == "auto":
            return await self._discover_directories(client, resolved_url)
        return [directory] if directory else []

    # ------------------------------------------------------------------
    # Main flow
    # ------------------------------------------------------------------

    def _s3_paused(self) -> bool:
        return bool(self._usage and self._usage.s3_exceeded())

    async def poll_once(self, s3_gate: bool = False) -> dict:
        """Execute one sync round; manual calls default to bypassing the S3 soft quota.

        Automatic background polling passes s3_gate=True: the round stops before each
        target/directory/session once the daily S3 budget is reached, while the current
        session completes. Cursor writes still land so the next run resumes cleanly.
        """
        token = current_s3_scope.set("sync")
        try:
            return await self._poll_once_impl(s3_gate=s3_gate)
        finally:
            current_s3_scope.reset(token)

    async def _poll_once_impl(self, s3_gate: bool = False) -> dict:
        """Execute one sync round: poll all targets, write checkpoint or deltas + cursor

        Returns {"synced": N, "skipped": M, "checkpoints": N, "deltas": K, "errors": [...]}
        """
        stats = {"synced": 0, "skipped": 0, "checkpoints": 0, "deltas": 0, "errors": []}
        self._reap_boot_procs()
        if s3_gate and self._s3_paused():
            stats["s3_budget_exceeded"] = True
            return stats

        for idx, target in enumerate(self._targets):
            if s3_gate and self._s3_paused():
                stats["s3_budget_exceeded"] = True
                return stats
            if target.get("type") == "filesystem":
                await self._poll_filesystem(idx, target, stats, s3_gate=s3_gate)
                if stats.get("s3_budget_exceeded"):
                    return stats
                continue

        s3_paused = False
        async with httpx.AsyncClient() as client:
            for idx, target in enumerate(self._targets):
                if s3_paused:
                    break
                if target.get("type") == "filesystem":
                    continue  # handled above (no HTTP involved)
                if s3_gate and self._s3_paused():
                    stats["s3_budget_exceeded"] = True
                    break
                target_url = target["url"]
                target_agent = target.get("agent", "opencode")
                url = await self._resolve_serve_url(client, target, idx)
                if not url:
                    stats["errors"].append(f"target {idx} ({target_url}): no serve available")
                    continue

                try:
                    directories = await self._target_directories(client, target, url)
                except Exception as e:
                    logger.warning(f"Target {idx} directory discovery failed: {e}")
                    stats["errors"].append(f"target {idx} discovery: {e}")
                    continue

                cursor = await self._load_cursor(idx)
                # v1 -> v2 one-time split of inline hashes into sidecars; when it
                # fires the slimmed cursor must be persisted even if every
                # session below ends up skipped (unchanged sessions do NOT
                # re-sync -- migration keeps their `updated` scalars intact).
                cursor_changed = await self._migrate_inline_hashes(idx, cursor)
                if cursor_changed:
                    logger.info(f"Cursor {idx}: migrated inline hashes to per-session sidecars (format v2)")

                for directory in directories:
                    if s3_paused:
                        break
                    if s3_gate and self._s3_paused():
                        stats["s3_budget_exceeded"] = True
                        s3_paused = True
                        break
                    project_id = self.resolve_project_id(directory)
                    try:
                        sessions = await self._fetch_sessions(client, url, directory)
                    except Exception as e:
                        logger.warning(f"Target {idx} dir {directory} session fetch failed: {e}")
                        stats["errors"].append(f"target {idx} {directory}: {e}")
                        continue

                    for s in sessions:
                        if s3_gate and self._s3_paused():
                            stats["s3_budget_exceeded"] = True
                            s3_paused = True
                            break
                        sid = s.get("id")
                        updated = (s.get("time") or {}).get("updated", 0)
                        if not sid:
                            continue
                        prev = cursor.get(sid, {})
                        if prev.get("updated", 0) >= updated:
                            stats["skipped"] += 1
                            continue
                        try:
                            messages = await self._fetch_messages(client, url, sid, directory)
                            info_data = {**s, "source_agent": target_agent}
                            seq = int(prev.get("seq", 0)) + 1
                            # Format v2: fingerprints live in the sidecar, loaded
                            # only here -- unchanged sessions (skipped above) cost
                            # zero sidecar I/O, and slim-cursor readers elsewhere
                            # never see the map at all.
                            hashes = await self._load_hashes(idx, sid)
                            if self._should_checkpoint(prev, updated) or not hashes:
                                # Checkpoint layer (#7): full snapshot; the debounce gate
                                # keeps this at quiet-window / max-staleness cadence while
                                # delta flushes below cover the active window.
                                export_data = {"info": info_data, "messages": messages}
                                await session_export.write_checkpoint(self._storage, self._uid, sid, export_data, seq)
                                hashes = {
                                    mid: session_export.message_hash(m)
                                    for m in messages
                                    if (mid := session_export.message_id(m))
                                }
                                snapshot_at = time.time()
                                stats["checkpoints"] += 1
                            else:
                                # Delta layer (#7): per-message latest-wins objects for
                                # content-changed ids only; removed ids drop their delta.
                                fetched_ids = set()
                                changed = []
                                for m in messages:
                                    mid = session_export.message_id(m)
                                    if not mid:
                                        continue
                                    fetched_ids.add(mid)
                                    if hashes.get(mid) != session_export.message_hash(m):
                                        changed.append((mid, m))
                                for mid in list(hashes):
                                    if mid not in fetched_ids:
                                        await session_export.delete_delta(self._storage, self._uid, sid, mid)
                                        hashes.pop(mid, None)
                                if changed:
                                    await session_export.write_deltas(self._storage, self._uid, sid, seq, changed)
                                    for mid, m in changed:
                                        hashes[mid] = session_export.message_hash(m)
                                await session_export.write_info(self._storage, self._uid, sid, info_data)
                                snapshot_at = float(prev.get("snapshot_at", 0))
                                stats["deltas"] += len(changed)
                            # todo/diff ride along with any write (small independent objects)
                            for name, fetch in (("todo", self._fetch_todo), ("diff", self._fetch_diff)):
                                try:
                                    data = await fetch(client, url, sid, directory)
                                    if data:
                                        await self._storage.store(
                                            f"sessions/{self._uid}/{sid}/{name}.json",
                                            json.dumps(data, ensure_ascii=False),
                                            overwrite=True,
                                        )
                                except Exception as e:
                                    logger.debug(f"Session {sid} {name} sync skipped: {e}")
                            # Sidecar BEFORE cursor entry: a crash between them
                            # leaves the cursor stale, so the next poll re-syncs
                            # and rewrites the sidecar idempotently. The reverse
                            # order could leave a fresh cursor pointing at a
                            # missing sidecar -> forced checkpoint (safe but
                            # wasteful), never a wrong diff.
                            await self._save_hashes(idx, sid, hashes)
                            cursor[sid] = {
                                "updated": updated,
                                "messages": len(messages),
                                "synced_at": time.time(),
                                "snapshot_at": snapshot_at,  # checkpoint time; staleness base
                                "seq": seq,
                                "directory": s.get("directory", ""),
                                "project_id": project_id,
                                "source_agent": target_agent,
                            }
                            cursor_changed = True
                            stats["synced"] += 1
                        except Exception as e:
                            logger.warning(f"Session {sid} sync failed: {e}")
                            stats["errors"].append(f"{sid}: {e}")

                if cursor_changed:
                    await self._save_cursor(idx, cursor)

        if stats["synced"] or stats["errors"]:
            logger.info(f"Sync poll complete: {stats}")
        return stats

    # ------------------------------------------------------------------
    # Filesystem targets (codex rollout JSONL, uploaded verbatim)
    # ------------------------------------------------------------------

    async def _poll_filesystem(self, idx: int, target: dict, stats: dict, s3_gate: bool = False):
        """Poll one filesystem target: scan rollout-*.jsonl, upload verbatim bytes on change.

        Change detection: (mtime, size) from stat vs cursor; whole-file re-upload on any
        change (rollouts are append-only and <1MB typical; offset-tail is backlog).
        """
        from pathlib import Path

        root = Path(target["path"]).expanduser()
        agent = target.get("agent", "codex")
        if not root.is_dir():
            stats["errors"].append(f"filesystem target {idx} ({root}): not a directory")
            return
        cursor = await self._load_cursor(idx)
        cursor_changed = False
        for path in sorted(root.rglob("rollout-*.jsonl")):
            if s3_gate and self._s3_paused():
                stats["s3_budget_exceeded"] = True
                break
            try:
                st = path.stat()
            except OSError:
                continue
            # Filename: rollout-<local-ts>-<uuid5-dashes>.jsonl — uuid is the last 5 dash parts
            stem_parts = path.stem.rsplit("-", 5)
            if len(stem_parts) != 6:
                continue
            sid = "-".join(stem_parts[1:])
            mtime_ms = int(st.st_mtime * 1000)
            cur = cursor.get(sid) or {}
            if cur.get("updated") == mtime_ms and cur.get("size") == st.st_size:
                stats["skipped"] += 1
                continue
            try:
                data = path.read_bytes()
                meta = read_rollout_meta(data)
                if not meta or not meta.get("session_id"):
                    logger.warning(f"Rollout {path}: no session_meta, skipping upload")
                    stats["skipped"] += 1
                    continue
                # Identity = filename uuid (unique per rollout file). Do NOT override with
                # meta.session_id: codex subagent sessions carry the PARENT thread id there,
                # which would map subagent+parent files onto one key and overwrite each other.
                await self._storage.store(f"sessions/{self._uid}/{sid}/rollout.jsonl", data, overwrite=True)
                directory = meta.get("cwd", "")
                cursor[sid] = {
                    "updated": mtime_ms,
                    "size": st.st_size,
                    "lines": meta.get("lines", 0),
                    "directory": directory,
                    "project_id": self.resolve_project_id(directory) if directory else None,
                    "source": meta.get("source", ""),
                    "source_agent": agent,
                    "synced_at": time.time(),
                }
                if meta["session_id"] != sid:
                    cursor[sid]["parent_thread_id"] = meta["session_id"]
                cursor_changed = True
                stats["synced"] += 1
            except Exception as e:
                logger.warning(f"Rollout {path} sync failed: {e}")
                stats["errors"].append(f"{sid}: {e}")
        if cursor_changed:
            await self._save_cursor(idx, cursor)

    async def run_forever(self):
        """Background poll loop (started by api_server lifespan)"""
        if not self.enabled:
            logger.info("Event syncer not enabled (sync.enabled=false or no targets/directory configured)")
            return
        urls = [t.get("url") or f"fs:{t.get('path')}" for t in self._targets]
        logger.info(f"Event syncer started: targets={urls} interval={self._interval}s")
        while True:
            try:
                stats = await self.poll_once(s3_gate=True)
                if stats.get("s3_budget_exceeded"):
                    if not self._s3_pause_logged:
                        logger.warning(
                            "Session backup paused: daily S3 budget exceeded "
                            "(manual `agentstore backup` still allowed; auto-resumes after UTC midnight)"
                        )
                        self._s3_pause_logged = True
                elif self._s3_pause_logged:
                    logger.info("Session backup resumed: daily S3 budget available again")
                    self._s3_pause_logged = False
                if (
                    not stats.get("s3_budget_exceeded")
                    and stats.get("errors")
                    and not stats.get("synced")
                    and not stats.get("skipped")
                ):
                    self._fail_count += 1
                    if self._fail_count == 1:
                        logger.warning(
                            "No agent serves reachable, entering backoff retry (capped at 10min, auto-resume on recovery)"
                        )
                else:
                    if self._fail_count:
                        logger.info("Agent serve recovered, sync back to normal pace")
                    self._fail_count = 0
            except Exception as e:
                self._fail_count += 1
                if self._fail_count <= 1:
                    logger.warning(f"Sync poll exception: {e}")
            # Backoff: 30s→60s→…→cap 600s; normal uses configured interval
            delay = (
                self._interval if self._fail_count == 0 else min(self._interval * (2 ** min(self._fail_count, 5)), 600)
            )
            await asyncio.sleep(delay)

    def start(self):
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self.run_forever())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for idx in range(len(self._targets)):
            self._kill_booted_serve(idx)

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------

    async def export_session(self, session_id: str, dest_path: str) -> str:
        """Export a session to a local file for agent import (assembled view, #7).

        The checkpoint alone can miss post-checkpoint deltas, so the exported bytes come
        from the same assembled view as restore reads.
        """
        data = await session_export.assemble(self._storage, self._uid, session_id)
        if data is None:
            raise FileNotFoundError(f"session {session_id} has no stored export")
        with open(dest_path, "wb") as out:
            out.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        logger.info(f"Session {session_id} exported to {dest_path}")
        return dest_path

    async def list_synced_sessions(self) -> list[dict]:
        """List all synced sessions across all targets"""
        merged: dict = {}
        for idx in range(len(self._targets)):
            cursor = await self._load_cursor(idx)
            for sid, meta in cursor.items():
                if sid not in merged or meta.get("updated", 0) > merged[sid].get("updated", 0):
                    merged[sid] = meta
        return [
            {"session_id": sid, **meta} for sid, meta in sorted(merged.items(), key=lambda kv: -kv[1].get("updated", 0))
        ]

    @staticmethod
    def resolve_project_id(directory: str) -> str | None:
        """Compute projectID: git remote origin → root commit hash (same algorithm as OpenCode)

        Same repo gets same ID on any device, enabling cross-platform session matching.
        Non-git directories return None (fall back to directory matching).
        """
        try:
            remote = subprocess.run(
                ["git", "remote", "get-url", "origin"], cwd=directory, capture_output=True, text=True, timeout=5
            ).stdout.strip()
            if not remote:
                return None
            root = subprocess.run(
                ["git", "rev-list", "--max-parents=0", "HEAD"], cwd=directory, capture_output=True, text=True, timeout=5
            ).stdout.strip()
            if not root:
                return None
            return hashlib.sha1(f"{remote}\n{root}".encode()).hexdigest()
        except Exception:
            return None

    async def read_session_export(self, session_id: str) -> dict | None:
        """Read the backed-up export: assembled checkpoint + post-checkpoint deltas (#7)"""
        return await session_export.assemble(self._storage, self._uid, session_id)

    async def read_session_rollout(self, session_id: str) -> bytes | None:
        """Read backed up codex rollout (verbatim bytes, filesystem sync target)"""
        try:
            async with self._storage.open(f"sessions/{self._uid}/{session_id}/rollout.jsonl") as f:
                return f.read()
        except FileNotFoundError:
            return None
