"""Session transcript storage layout (#7): checkpoint snapshot + per-message deltas.

Single source of truth for how a synced session lives under sessions/{uid}/{sid}/:

    export.json   checkpoint: full {"info", "messages"} snapshot, opencode-export isomorphic
    meta.json     {"checkpoint_seq": N} written with each checkpoint
    info.json     session info overlay, refreshed on delta flushes (KB-scale)
    deltas/{seq:08d}-{msgid}.json  per-message delta objects (latest-wins per msgid)

Invariants and crash-window analysis:
- seq is a monotonic per-session counter owned by the sync cursor (single writer).
- A checkpoint write stores export.json + meta.json(checkpoint_seq=seq), then deletes all
  deltas with seq <= checkpoint_seq. Ordering put-before-delete makes every crash window
  converge: if cleanup dies, seq-filtering at assembly excludes the stale deltas; if
  meta.json dies, the old checkpoint_seq keeps the newer deltas (delta-wins against a
  checkpoint that already contains the same content -- harmless duplicate).
- Assembly rule: checkpoint messages keyed by id (checkpoint order preserved), deltas
  with seq > checkpoint_seq overlay (delta wins), new ids appended sorted by
  (created, id). Clock-free, mtime-free: ordering comes solely from the seq stamp.
- A session that reverts messages (turn undo) keeps the reverted content in the
  checkpoint until the next checkpoint; the delta for a removed message is deleted and
  its hash dropped. Eventual consistency is bounded by the checkpoint cadence.
"""

import hashlib
import json

DELTAS_DIR = "deltas"


def session_prefix(uid: str, sid: str) -> str:
    return f"sessions/{uid}/{sid}"


def checkpoint_path(uid: str, sid: str) -> str:
    return f"{session_prefix(uid, sid)}/export.json"


def meta_path(uid: str, sid: str) -> str:
    return f"{session_prefix(uid, sid)}/meta.json"


def info_path(uid: str, sid: str) -> str:
    return f"{session_prefix(uid, sid)}/info.json"


def deltas_dir(uid: str, sid: str) -> str:
    return f"{session_prefix(uid, sid)}/{DELTAS_DIR}"


def delta_path(uid: str, sid: str, seq: int, msgid: str) -> str:
    return f"{deltas_dir(uid, sid)}/{seq:08d}-{_safe_msgid(msgid)}.json"


def _safe_msgid(msgid: str) -> str:
    return msgid.replace("/", "_")


def parse_delta_key(name: str) -> tuple[int, str] | None:
    """Parse a delta file name -> (seq, msgid); None for unrelated keys."""
    base = name.rsplit("/", 1)[-1]
    if not base.endswith(".json") or "-" not in base:
        return None
    seq_part, msgid_part = base[:-5].split("-", 1)
    try:
        return int(seq_part), msgid_part
    except ValueError:
        return None


def message_hash(message: dict) -> str:
    return hashlib.sha1(json.dumps(message, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def message_id(message: dict) -> str | None:
    info = message.get("info") if isinstance(message, dict) else None
    return info.get("id") if isinstance(info, dict) else None


def message_created(message: dict) -> float:
    info = message.get("info") if isinstance(message, dict) else {}
    t = info.get("time") if isinstance(info, dict) else {}
    return (t or {}).get("created", 0) or 0


async def write_checkpoint(storage, uid: str, sid: str, export_data: dict, seq: int) -> None:
    """Full snapshot + checkpoint_seq marker + subsumed-delta cleanup."""
    await storage.store(checkpoint_path(uid, sid), json.dumps(export_data, ensure_ascii=False), overwrite=True)
    await storage.store(meta_path(uid, sid), json.dumps({"checkpoint_seq": seq}), overwrite=True)
    for name in await storage.list_files(deltas_dir(uid, sid), recursive=False):
        parsed = parse_delta_key(name)
        if parsed is not None and parsed[0] <= seq:
            await storage.remove(_join(deltas_dir(uid, sid), name))


async def write_info(storage, uid: str, sid: str, info: dict) -> None:
    await storage.store(info_path(uid, sid), json.dumps(info, ensure_ascii=False), overwrite=True)


async def write_deltas(storage, uid: str, sid: str, seq: int, changed: list[tuple[str, dict]]) -> int:
    """Overwrite one delta object per changed message (latest-wins per msgid)."""
    for msgid, message in changed:
        await storage.store(delta_path(uid, sid, seq, msgid), json.dumps(message, ensure_ascii=False), overwrite=True)
    return len(changed)


async def delete_delta(storage, uid: str, sid: str, msgid: str) -> None:
    """Remove the stored delta for a message that disappeared from the serve side."""
    for name in await storage.list_files(deltas_dir(uid, sid), recursive=False):
        parsed = parse_delta_key(name)
        if parsed is not None and parsed[1] == _safe_msgid(msgid):
            await storage.remove(_join(deltas_dir(uid, sid), name))


async def assemble(storage, uid: str, sid: str) -> dict | None:
    """Merged export view: checkpoint overlaid with post-checkpoint deltas.

    Returns the opencode-export shape {"info", "messages"} or None when nothing is
    stored for this session. Deltas older than meta.checkpoint_seq are ignored
    (subsumed by the checkpoint), which is what makes checkpoint-cleanup crash windows
    safe.
    """
    checkpoint = None
    try:
        async with storage.open(checkpoint_path(uid, sid)) as f:
            checkpoint = json.loads(f.read().decode("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        checkpoint = None

    checkpoint_seq = -1
    try:
        async with storage.open(meta_path(uid, sid)) as f:
            checkpoint_seq = int(json.loads(f.read().decode("utf-8")).get("checkpoint_seq", -1))
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        checkpoint_seq = -1  # legacy checkpoint without meta -> all deltas are newer

    delta_entries: list[tuple[int, str]] = []
    for name in await storage.list_files(deltas_dir(uid, sid), recursive=False):
        parsed = parse_delta_key(name)
        if parsed is not None and parsed[0] > checkpoint_seq:
            delta_entries.append((parsed[0], _join(deltas_dir(uid, sid), name)))
    delta_entries.sort(key=lambda e: e[0])  # apply in seq order

    overlay: dict[str, dict] = {}
    for _, path in delta_entries:
        try:
            async with storage.open(path) as f:
                message = json.loads(f.read().decode("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            continue
        mid = message_id(message)
        if mid:
            overlay[mid] = message

    if checkpoint is None and not overlay:
        return None

    base_messages = checkpoint.get("messages", []) if isinstance(checkpoint, dict) else []
    merged: list[dict] = []
    seen: set[str] = set()
    for message in base_messages:
        mid = message_id(message)
        if mid and mid in overlay:
            merged.append(overlay.pop(mid))  # delta wins, keep checkpoint position
        else:
            merged.append(message)
        if mid:
            seen.add(mid)
    new_ids = sorted(overlay, key=lambda m: (message_created(overlay[m]), m))
    for mid in new_ids:
        merged.append(overlay[mid])

    info: dict = {}
    try:
        async with storage.open(info_path(uid, sid)) as f:
            info = json.loads(f.read().decode("utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        info = {}
    if not info and isinstance(checkpoint, dict):
        info = checkpoint.get("info", {}) or {}
    return {"info": info, "messages": merged}


def _join(prefix: str, name: str) -> str:
    """list_files returns full paths on Local, prefix-relative names on S3; normalize
    both to a storage key (same convention as memory_service._delete_session_inner)."""
    return name if name.startswith(prefix) else f"{prefix}/{name}"
