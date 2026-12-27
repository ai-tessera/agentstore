"""Token usage accounting & budget enforcement for all AgentStore-originated LLM calls.

Two capture paths funnel into one tracker:
  1. consolidation_service._call_llm — direct OpenAI client, records resp.usage per pass (scope);
  2. mem0 LLM traffic (add infer / batch tagging) — the mem0 instance's inner OpenAI client
     `create()` is wrapped once at service init (instrument_mem0_llm); scope comes from a
     contextvar so _suggest_tags is attributed separately from plain infer.

Persistence: usage/state.json in the bucket, device-authoritative union merge + CAS (same
pattern as consolidation/state.json) — a device's own day counters are written authoritatively
by that device; multi-device totals are the sum across device keys. Flushed by a background
task (60s, dirty-only) and on shutdown; in-memory counters keep the hot path S3-free.

Budget: config.yaml top-level `budget.daily_token_limit` (0 = unlimited). When today's
prompt+completion total reaches the limit, BudgetExceeded is raised at every chokepoint
*before* the LLM call; each caller degrades gracefully (consolidation aborts the round with
sessions left pending, tagging returns empty, add falls back to raw-session-only with
memories_created=0). Embedding calls are NOT counted (different pricing, no chat tokens).
"""

import asyncio
import contextvars
import json
import logging
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta

from .redaction import redact_messages
from .storage.read_cache import read_cached_with_etag

logger = logging.getLogger(__name__)

# Scope attribution for mem0-path calls: _suggest_tags sets "tags"; everything else
# flowing through the mem0 LLM (add infer, future mem0-internal calls) lands in "mem0_infer".
current_scope: contextvars.ContextVar[str] = contextvars.ContextVar("agentstore_usage_scope", default="mem0_infer")

# Session attribution for per-session LLM call rate limiting (set around add_messages).
current_session_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "agentstore_usage_session_id", default=None
)

# S3 scope override for work whose storage calls cannot be classified by key prefix alone
# (sync writes sessions/ but is not interactive memory traffic). Unset -> prefix mapping.
current_s3_scope: contextvars.ContextVar[str | None] = contextvars.ContextVar("agentstore_s3_scope", default=None)

USAGE_KEY = "usage/state.json"
_RETENTION_DAYS = 31
_FLUSH_INTERVAL = 60.0
_RATE_WINDOW_SECONDS = 60.0


class BudgetExceeded(Exception):
    """Raised at LLM chokepoints when the daily token budget is reached (pre-call)."""


class LLMRateLimitExceeded(BudgetExceeded):
    """Raised at LLM chokepoints when the per-minute call rate limit is reached."""


class S3BudgetExceeded(Exception):
    """Raised by background S3 work when the daily S3 budget is reached (soft pause).

    Manual operations deliberately catch/bypass this: the quota is a bill guard for
    automatic background work, not a hard wall on user-requested writes.
    """


def _load_device_id() -> str:
    """Device identity: shared canonical loader (see agentstore.device_id)."""
    from .device_id import load_device_id

    return load_device_id()


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _next_utc_midnight() -> str:
    """ISO timestamp for the next UTC day boundary (when soft quotas reset)."""
    now = datetime.now(UTC)
    reset = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    return reset.strftime("%Y-%m-%dT%H:%M:%SZ")


_S3_OPS = ["put", "get", "del", "list", "head", "copy"]

# Scope attributed to the usage file's own flush I/O (usage/ prefix in
# S3FileStorage._s3_scope). Excluded from the flush dirty gate so self-metering
# never triggers another flush (self-excited loop); the ops still piggyback on
# real flushes and stay visible in by_scope.
_SELF_SCOPE = "usage"

_lancedb_metrics_registered = False


def register_lancedb_metrics() -> bool:
    """Install the LanceDB native metrics recorder process-wide (idempotent).

    MUST run before any lancedb.connect()/open_table(): a recorder installed after
    store creation observes nothing (verified on lancedb 0.41.0). Returns True when
    the recorder is installed (by this or an earlier call); False when the runtime
    lacks the metrics API (vectors scope stays empty, accounting degrades, never breaks).
    """
    global _lancedb_metrics_registered
    if _lancedb_metrics_registered:
        return True
    try:
        from lancedb._lancedb import register_lancedb_metrics_recorder

        register_lancedb_metrics_recorder()
        _lancedb_metrics_registered = True
    except Exception as e:
        logger.debug(f"lancedb metrics recorder unavailable (vectors S3 metrics disabled): {e}")
    return _lancedb_metrics_registered


# Module-level S3 recorder shared with components that cannot receive the tracker via
# construction (the vector-store mirror is built by mem0's factory, so its boto3 delta
# downloads would otherwise bypass accounting -- V6 follow-up, 2026-12-05). Set by the
# API lifespan alongside S3Metrics creation; a None recorder makes record_s3 a no-op,
# which is the correct degraded behavior for one-shot CLI processes.
_s3_recorder: "S3Metrics | None" = None


def set_s3_recorder(metrics: "S3Metrics | None") -> None:
    global _s3_recorder
    _s3_recorder = metrics


def record_s3(op: str, bytes_count: int = 0, scope: str = "vectors") -> None:
    """Hot-path safe no-op-unless-wired recorder for out-of-band S3 traffic."""
    m = _s3_recorder
    if m is not None:
        m.record(op, bytes_count, scope=scope)


class S3Metrics:
    """In-memory S3-operation counters + periodic LanceDB native metric sampling.

    Hot-path safe: record() does lock + dict increment only (no I/O). LanceDB metrics
    are sampled at flush cadence (60s) via snapshot_lancedb_metrics() and merged as
    scope="vectors". Persisted into usage/state.json under the "s3" sub-key alongside
    LLM token data (same device-authoritative merge pattern).
    """

    def __init__(self, device_id: str):
        self._device_id = device_id
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._lancedb_last: dict[tuple[str, str], float] = {}

    def _register_lancedb(self):
        # Delegates to the module-level idempotent guard; late registration (after
        # store creation) records nothing, so the real wiring is in the API lifespan.
        register_lancedb_metrics()

    def record(self, op: str, bytes_count: int = 0, scope: str = "memory"):
        if op not in _S3_OPS:
            return
        day = _today()
        c = int(bytes_count or 0)
        with self._lock:
            day_data = self._pending.setdefault(day, {})
            bo = day_data.setdefault("by_op", {})
            od = bo.setdefault(op, {"count": 0, "bytes": 0})
            od["count"] += 1
            od["bytes"] += c
            bs = day_data.setdefault("by_scope", {})
            sd = bs.setdefault(scope, {})
            so = sd.setdefault(op, {"count": 0, "bytes": 0})
            so["count"] += 1
            so["bytes"] += c

    def sample_lancedb(self):
        self._register_lancedb()
        try:
            from lancedb._lancedb import snapshot_lancedb_metrics

            points = snapshot_lancedb_metrics()
        except Exception:
            return
        cur: dict[tuple[str, str], float] = {}
        for p in points:
            # Store-kind attribute: `base` on lancedb >=0.41 (e.g. {'operation','base':'s3'}),
            # `scheme` on older builds - accept both, s3-only either way.
            scheme = p.attributes.get("scheme") or p.attributes.get("base") or ""
            if scheme != "s3":
                continue
            op = p.attributes.get("operation", "unknown")
            cur[(p.name, op)] = p.value or 0
        with self._lock:
            prev = self._lancedb_last
            for (name, op), val in cur.items():
                delta = max(0, int(val - prev.get((name, op), 0)))
                if delta <= 0:
                    continue
                day = _today()
                day_data = self._pending.setdefault(day, {})
                bo = day_data.setdefault("by_op", {})
                bs = day_data.setdefault("by_scope", {})
                vs = bs.setdefault("vectors", {})
                if name == "lance_object_store_requests_total":
                    for target in (bo, vs):
                        od2 = target.setdefault(op, {"count": 0, "bytes": 0})
                        od2["count"] += delta
                elif name == "lance_object_store_request_bytes_total":
                    for target in (bo, vs):
                        od2 = target.setdefault(op, {"count": 0, "bytes": 0})
                        od2["bytes"] += delta
            self._lancedb_last = cur

    def swap_pending(self) -> dict:
        with self._lock:
            pending, self._pending = self._pending, {}
            return pending

    def snapshot(self) -> dict:
        with self._lock:
            return {d: v for d, v in self._pending.items()}

    def re_queue(self, pending: dict):
        with self._lock:
            for day, data in pending.items():
                tgt = self._pending.setdefault(day, {})
                bo = data.get("by_op", {})
                for op, c in bo.items():
                    sc = tgt.setdefault("by_op", {}).setdefault(op, {"count": 0, "bytes": 0})
                    sc["count"] += c.get("count", 0)
                    sc["bytes"] += c.get("bytes", 0)
                bs = data.get("by_scope", {})
                for scope, ops in bs.items():
                    sd = tgt.setdefault("by_scope", {}).setdefault(scope, {})
                    for op, c in ops.items():
                        so = sd.setdefault(op, {"count": 0, "bytes": 0})
                        so["count"] += c.get("count", 0)
                        so["bytes"] += c.get("bytes", 0)

    @staticmethod
    def merge(pending: dict, remote: dict, device_id: str) -> dict:
        """Return remote + this device's pending delta without mutating either input.

        This is called by the hot quota guard; a shallow copy here used to reuse the
        remote device's nested dicts and add the same pending batch again on every
        read, inflating the budget. Copy only the touched day/device branch.
        """
        merged = {k: v for k, v in remote.items()} if remote else {}
        for day, data in pending.items():
            day_data = dict(merged.get(day, {}))
            dev_old = day_data.get(device_id, {})
            bo = {op: dict(c) for op, c in dev_old.get("by_op", {}).items()}
            bs = {scope: {op: dict(c) for op, c in ops.items()} for scope, ops in dev_old.get("by_scope", {}).items()}
            for op, c in data.get("by_op", {}).items():
                sc = bo.setdefault(op, {"count": 0, "bytes": 0})
                sc["count"] += c.get("count", 0)
                sc["bytes"] += c.get("bytes", 0)
            for scope, ops in data.get("by_scope", {}).items():
                sd = bs.setdefault(scope, {})
                for op, c in ops.items():
                    so = sd.setdefault(op, {"count": 0, "bytes": 0})
                    so["count"] += c.get("count", 0)
                    so["bytes"] += c.get("bytes", 0)
            day_data[device_id] = {"by_op": bo, "by_scope": bs}
            merged[day] = day_data
        return merged

    @staticmethod
    def summary(s3_data: dict, day: str, device_ids: set) -> dict | None:
        if not s3_data:
            return None
        day_data = s3_data.get(day, {})
        by_op: dict[str, dict] = {op: {"count": 0, "bytes": 0} for op in _S3_OPS}
        by_scope: dict = {}
        for dev in device_ids:
            dev_s3 = day_data.get(dev, {})
            for op, c in dev_s3.get("by_op", {}).items():
                if op in by_op:
                    by_op[op]["count"] += c.get("count", 0)
                    by_op[op]["bytes"] += c.get("bytes", 0)
            for scope, ops in dev_s3.get("by_scope", {}).items():
                sc = by_scope.setdefault(scope, {"count": 0, "bytes": 0, "ops": {}})
                for op, c in ops.items():
                    so = sc["ops"].setdefault(op, {"count": 0, "bytes": 0})
                    so["count"] += c.get("count", 0)
                    so["bytes"] += c.get("bytes", 0)
                sc["count"] = sum(v.get("count", 0) for v in sc["ops"].values())
                sc["bytes"] = sum(v.get("bytes", 0) for v in sc["ops"].values())
        return {
            "total_ops": sum(v["count"] for v in by_op.values()),
            "total_bytes": sum(v["bytes"] for v in by_op.values()),
            "by_op": by_op,
            "by_scope": by_scope,
        }


class UsageService:
    """Central token-usage tracker + budget gate. storage=None degrades to memory-only
    (unit tests, scripts); limit=0 means unlimited."""

    def __init__(
        self,
        storage=None,
        daily_limit: int = 0,
        device_id: str | None = None,
        s3_metrics: S3Metrics | None = None,
        daily_s3_ops_limit: int = 30000,
        daily_s3_bytes_limit: int = 3 * 1024**3,
        llm_calls_per_minute_limit: int = 0,
        llm_calls_per_session_per_minute_limit: int = 0,
    ):
        self._storage = storage
        self._limit = int(daily_limit or 0)
        self._device_id = device_id or _load_device_id()
        self._s3 = s3_metrics
        self._s3_ops_limit = max(0, int(daily_s3_ops_limit or 0))
        self._s3_bytes_limit = max(0, int(daily_s3_bytes_limit or 0))
        self._llm_calls_per_minute_limit = max(0, int(llm_calls_per_minute_limit or 0))
        self._llm_calls_per_session_per_minute_limit = max(0, int(llm_calls_per_session_per_minute_limit or 0))
        self._rate_lock = threading.Lock()
        self._global_call_times: deque[float] = deque()
        self._session_call_times: dict[str, deque[float]] = {}
        self._clock = time.monotonic
        self._lock = asyncio.Lock()
        self._days: dict[str, dict] = {}
        self._s3_remote: dict = {}
        self._pending: dict[str, dict] = {}
        self._flush_task: asyncio.Task | None = None
        self._started = False

    # ------------------------------------------------------------------
    # Recording & budget gate
    # ------------------------------------------------------------------

    def record(self, scope: str, prompt_tokens: int, completion_tokens: int):
        """Accumulate one LLM call's usage (hot path: in-memory only; flush is background)."""
        if not prompt_tokens and not completion_tokens:
            return
        scope = scope or "unknown"
        day = _today()
        bucket = self._pending
        day_dev = bucket.setdefault(day, {})
        sc = day_dev.setdefault(scope, {"prompt": 0, "completion": 0})
        sc["prompt"] += int(prompt_tokens or 0)
        sc["completion"] += int(completion_tokens or 0)

    def _merged_today(self) -> dict:
        """Today across all devices + this device's pending delta: {scope: {prompt, completion}}."""
        day = _today()
        merged: dict[str, dict] = {}
        # Remote view includes our own device key (last flushed state — device-authoritative,
        # only we write it) plus the unflushed pending delta on top: no double counting.
        day_entry = self._days.get(day, {}).get("devices", {})
        for dev, scopes in day_entry.items():
            for scope, c in scopes.items():
                sc = merged.setdefault(scope, {"prompt": 0, "completion": 0})
                sc["prompt"] += c.get("prompt", 0)
                sc["completion"] += c.get("completion", 0)
        for scope, c in self._pending.get(day, {}).items():
            sc = merged.setdefault(scope, {"prompt": 0, "completion": 0})
            sc["prompt"] += c.get("prompt", 0)
            sc["completion"] += c.get("completion", 0)
        return merged

    def today_total(self) -> int:
        return sum(c["prompt"] + c["completion"] for c in self._merged_today().values())

    @property
    def limit(self) -> int:
        return self._limit

    def exceeded(self) -> bool:
        return self._limit > 0 and self.today_total() >= self._limit

    def guard(self):
        """Budget gate placed before every LLM call. Raises BudgetExceeded when over limit,
        or LLMRateLimitExceeded when a per-minute call limit would be exceeded. Allowed
        calls consume a rate-limit slot even if the provider call later fails."""
        if self.exceeded():
            raise BudgetExceeded(
                f"daily token budget reached ({self.today_total()}/{self._limit}); "
                "new LLM calls are blocked until UTC midnight or budget.daily_token_limit is raised"
            )
        self._check_rate_limit()

    def _check_rate_limit(self):
        if not self._llm_calls_per_minute_limit and not self._llm_calls_per_session_per_minute_limit:
            return
        now = self._clock()
        session_id = current_session_id.get()
        with self._rate_lock:

            def _prune(q: deque[float]) -> None:
                while q and now - q[0] >= _RATE_WINDOW_SECONDS:
                    q.popleft()

            _prune(self._global_call_times)
            if self._llm_calls_per_minute_limit and len(self._global_call_times) >= self._llm_calls_per_minute_limit:
                raise LLMRateLimitExceeded(
                    f"LLM call rate limit reached ({self._llm_calls_per_minute_limit}/min, all sessions); "
                    "retry after the sliding 60s window"
                )
            session_q = None
            if session_id and self._llm_calls_per_session_per_minute_limit:
                session_q = self._session_call_times.setdefault(session_id, deque())
                _prune(session_q)
                if len(session_q) >= self._llm_calls_per_session_per_minute_limit:
                    raise LLMRateLimitExceeded(
                        f"LLM call rate limit reached for session {session_id} "
                        f"({self._llm_calls_per_session_per_minute_limit}/min); retry after the sliding 60s window"
                    )
            if self._llm_calls_per_minute_limit:
                self._global_call_times.append(now)
            if session_q is not None:
                session_q.append(now)
            if len(self._session_call_times) > 512:
                stale = [
                    sid for sid, q in self._session_call_times.items() if not q or now - q[-1] >= _RATE_WINDOW_SECONDS
                ]
                for sid in stale:
                    self._session_call_times.pop(sid, None)

    def rate_limit_status(self) -> dict:
        """Current LLM per-minute call limiter status (global window + active session window)."""
        now = self._clock()
        session_id = current_session_id.get()
        with self._rate_lock:

            def _recent(q: deque[float]) -> int:
                while q and now - q[0] >= _RATE_WINDOW_SECONDS:
                    q.popleft()
                return len(q)

            global_used = _recent(self._global_call_times)
            session_used = None
            if session_id and self._llm_calls_per_session_per_minute_limit:
                session_used = _recent(self._session_call_times.get(session_id, deque()))
            return {
                "llm_calls_per_minute": {
                    "limit": self._llm_calls_per_minute_limit,
                    "used": global_used,
                },
                "llm_calls_per_session_per_minute": {
                    "limit": self._llm_calls_per_session_per_minute_limit,
                    "used": session_used,
                },
                "window_seconds": int(_RATE_WINDOW_SECONDS),
            }

    # ------------------------------------------------------------------
    # S3 soft quota (bill guard for automatic background work only)
    # ------------------------------------------------------------------

    def _s3_today_summary(self) -> dict | None:
        """Today's S3 counters across all devices (remote + this device's pending delta)."""
        if not self._s3:
            return None
        today = _today()
        pending = self._s3.snapshot()
        merged = S3Metrics.merge(pending, self._s3_remote, self._device_id) if pending else self._s3_remote
        device_ids = set(merged.get(today, {}).keys()) | {self._device_id}
        return S3Metrics.summary(merged, today, device_ids)

    def s3_budget(self) -> dict | None:
        """Current S3 quota status, or None when S3 metrics are not wired.

        Counters are best-effort (flush cadence 60s), so this is a soft limit: a burst
        can overshoot slightly before a background loop observes it.
        """
        if not self._s3:
            return None
        s3_data = self._s3_today_summary() or {}
        ops = s3_data.get("total_ops", 0)
        nbytes = s3_data.get("total_bytes", 0)
        exceeded_dims = []
        if self._s3_ops_limit > 0 and ops >= self._s3_ops_limit:
            exceeded_dims.append("ops")
        if self._s3_bytes_limit > 0 and nbytes >= self._s3_bytes_limit:
            exceeded_dims.append("bytes")
        exceeded = bool(exceeded_dims)
        return {
            "limits": {"ops": self._s3_ops_limit, "bytes": self._s3_bytes_limit},
            "today": {"ops": ops, "bytes": nbytes},
            "exceeded": exceeded,
            "exceeded_dimensions": exceeded_dims,
            "paused": ["session_backup", "consolidation_auto"] if exceeded else [],
            "manual_override": True,
            "resets_at": _next_utc_midnight(),
        }

    def s3_exceeded(self) -> bool:
        status = self.s3_budget()
        return bool(status and status["exceeded"])

    def s3_guard(self):
        """Gate for automatic S3-heavy work; manual callers must bypass this."""
        status = self.s3_budget()
        if status and status["exceeded"]:
            dims = ", ".join(status["exceeded_dimensions"])
            raise S3BudgetExceeded(
                f"daily S3 budget reached ({dims}); automatic background work is paused until UTC midnight "
                "or budget.daily_s3_ops_limit / daily_s3_bytes_limit is raised (manual operations still allowed)"
            )

    # ------------------------------------------------------------------
    # Persistence (device-authoritative union merge + CAS, mirrors consolidation state)
    # ------------------------------------------------------------------

    async def load(self):
        if not self._storage:
            return
        try:
            async with self._storage.open(USAGE_KEY) as f:
                data = json.loads(f.read().decode("utf-8"))
            self._days = data.get("days", {})
            self._s3_remote = data.get("s3") or {}
            if self._s3:
                self._s3._lancedb_last = {}
        except (FileNotFoundError, json.JSONDecodeError):
            self._days = {}
        except Exception as e:
            logger.warning(f"usage state load failed (starting empty): {e}")
            self._days = {}

    async def flush(self):
        """Write pending counters to the bucket (CAS merge, 3 retries; device-authoritative)."""
        if self._s3:
            self._s3.sample_lancedb()
        s3_pending = self._s3.swap_pending() if self._s3 else {}
        # Self-scope ops never trigger a flush: this flush's own read_with_etag/put_if_match
        # are recorded as scope "usage" by S3FileStorage, so counting them dirty makes every
        # flush schedule the next one forever (measured +2 ops/60s at idle). Self-ops still
        # merge whenever a real flush happens. The re_queue below is load-bearing: this
        # early-return is now reachable with a non-empty s3_pending, dropping it would
        # silently lose those counters.
        has_s3 = any(scope != _SELF_SCOPE for day in s3_pending.values() for scope in day.get("by_scope", {}))
        if not has_s3 and not self._pending:
            if self._s3 and s3_pending:
                self._s3.re_queue(s3_pending)
            return
        if not self._storage:
            if self._s3:
                self._s3.re_queue(s3_pending)
            return
        async with self._lock:
            has_tokens = bool(self._pending)
            if has_tokens:
                pending, self._pending = self._pending, {}
            else:
                pending = {}
        if not pending and not has_s3:
            if self._s3:
                self._s3.re_queue(s3_pending)
            return
        try:
            await self._flush_merged(pending, s3_pending)
        except asyncio.CancelledError:
            # stop() cancels the flush loop; a flush already past the swaps would drop this
            # batch (CancelledError is BaseException and passes the generic handler below).
            # Re-queue so stop()'s final flush can still persist it.
            await self._re_queue(pending, s3_pending)
            raise
        except Exception as e:
            await self._re_queue(pending, s3_pending)
            logger.warning(f"usage flush failed (re-queued): {e}")

    async def _re_queue(self, pending: dict, s3_pending: dict):
        """Return a swapped-out batch to the in-memory counters (flush failure/cancel path)."""
        async with self._lock:
            for day, scopes in pending.items():
                tgt = self._pending.setdefault(day, {})
                for scope, c in scopes.items():
                    sc = tgt.setdefault(scope, {"prompt": 0, "completion": 0})
                    sc["prompt"] += c["prompt"]
                    sc["completion"] += c["completion"]
        if self._s3 and s3_pending:
            self._s3.re_queue(s3_pending)

    async def _flush_merged(self, pending: dict, s3_pending: dict | None = None):
        cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - _RETENTION_DAYS * 86400))
        for _ in range(3):
            try:
                content, etag = await read_cached_with_etag(self._storage, USAGE_KEY)
                remote = json.loads(content)
            except (FileNotFoundError, json.JSONDecodeError):
                remote, etag = {"days": {}}, None
            days = remote.get("days", {})
            for day, scopes in pending.items():
                dev_scopes = days.setdefault(day, {}).setdefault("devices", {}).setdefault(self._device_id, {})
                for scope, c in scopes.items():
                    sc = dev_scopes.setdefault(scope, {"prompt": 0, "completion": 0})
                    sc["prompt"] += c["prompt"]
                    sc["completion"] += c["completion"]
            days = {d: v for d, v in days.items() if d >= cutoff}
            remote_s3 = remote.get("s3") or {}
            merged_s3 = S3Metrics.merge(s3_pending, remote_s3, self._device_id) if s3_pending else remote_s3
            merged_s3 = {d: v for d, v in merged_s3.items() if d >= cutoff}
            body_data = {"days": days}
            if merged_s3:
                body_data["s3"] = merged_s3
            body = json.dumps(body_data, ensure_ascii=False, indent=2)
            if etag is None:
                if await self._storage.put_if_absent(USAGE_KEY, body):
                    self._days = days
                    self._s3_remote = body_data.get("s3") or {}
                    return
                continue
            ok, _ = await self._storage.put_if_match(USAGE_KEY, body, etag)
            if ok:
                self._days = days
                self._s3_remote = body_data.get("s3") or {}
                return
        raise RuntimeError("usage state merge write: 3 consecutive CAS collisions")

    async def start(self):
        if self._started:
            return
        await self.load()
        self._started = True
        if self._storage:
            self._flush_task = asyncio.create_task(self._flush_loop())

    async def stop(self):
        if self._flush_task:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except asyncio.CancelledError:
                pass
            self._flush_task = None
        await self.flush()
        self._started = False

    async def _flush_loop(self):
        while True:
            await asyncio.sleep(_FLUSH_INTERVAL)
            await self.flush()

    # ------------------------------------------------------------------
    # Read surface (REST / CLI)
    # ------------------------------------------------------------------

    def summary(self, days: int = 7) -> dict:
        today = _today()
        by_scope = self._merged_today()
        total_prompt = sum(c["prompt"] for c in by_scope.values())
        total_completion = sum(c["completion"] for c in by_scope.values())
        history = []
        for day in sorted(self._days.keys(), reverse=True)[:days]:
            if day == today:
                continue  # today is reported from the merged view (remote + pending) below
            devs = self._days[day].get("devices", {})
            p = sum(c.get("prompt", 0) for scopes in devs.values() for c in scopes.values())
            c_ = sum(c.get("completion", 0) for scopes in devs.values() for c in scopes.values())
            history.append({"date": day, "prompt": p, "completion": c_, "total": p + c_})
        history.insert(
            0,
            {
                "date": today,
                "prompt": total_prompt,
                "completion": total_completion,
                "total": total_prompt + total_completion,
            },
        )
        result = {
            "today": today,
            "limit": self._limit,
            "exceeded": self.exceeded(),
            "totals": {
                "prompt": total_prompt,
                "completion": total_completion,
                "total": total_prompt + total_completion,
            },
            "by_scope": {k: {**v, "total": v["prompt"] + v["completion"]} for k, v in by_scope.items()},
            "days": history,
            "llm_rate_limit": self.rate_limit_status(),
        }
        if self._s3:
            pending = self._s3.snapshot()
            merged = S3Metrics.merge(pending, self._s3_remote, self._device_id) if pending else self._s3_remote
            device_ids = set(merged.get(today, {}).keys()) | {self._device_id}
            s3_data = S3Metrics.summary(merged, today, device_ids)
            result["s3_budget"] = self.s3_budget()
            if s3_data:
                result["s3"] = s3_data
                # Daily history parallel to the token "days" array: today (merged live
                # view incl. pending) first, then up to `days` past days newest-first
                # from the merged remote state
                all_device_ids = {dev for day_data in merged.values() for dev in day_data} | {self._device_id}
                s3_days = [{"date": today, **s3_data}]
                for day in sorted(merged.keys(), reverse=True)[:days]:
                    if day == today:
                        continue
                    day_summary = S3Metrics.summary(merged, day, all_device_ids)
                    if day_summary is not None:
                        s3_days.append({"date": day, **day_summary})
                result["s3_days"] = s3_days
        return result


# ----------------------------------------------------------------------
# mem0 LLM instrumentation (record + budget gate in one wrap)
# ----------------------------------------------------------------------


def _instrument_generate_response(mem0_llm, state: dict) -> None:
    """Provider-agnostic redaction fallback: wrap mem0's generate_response so
    non-OpenAI clients still cannot leak prompts, while the OpenAI-shaped wrapper
    keeps token accounting."""
    if getattr(mem0_llm, "_agentstore_generate_wrapped", False):
        return
    orig_generate = getattr(mem0_llm, "generate_response", None)
    if not callable(orig_generate):
        return

    def wrapped_generate(*args, **kwargs):
        if state["redact_enabled"]:
            if "messages" in kwargs:
                redacted, n_masked = redact_messages(kwargs["messages"])
                if n_masked:
                    kwargs = {**kwargs, "messages": redacted}
                    logger.info(f"redaction masked {n_masked} sensitive span(s) before mem0 LLM call")
            elif args:
                redacted, n_masked = redact_messages(args[0])
                if n_masked:
                    args = (redacted, *args[1:])
                    logger.info(f"redaction masked {n_masked} sensitive span(s) before mem0 LLM call")
        return orig_generate(*args, **kwargs)

    mem0_llm.generate_response = wrapped_generate
    mem0_llm._agentstore_generate_wrapped = True


def instrument_mem0_llm(mem0_llm, tracker: UsageService | None = None, *, redact_enabled: bool | None = None) -> bool:
    """Wrap the mem0 LLM so every mem0-originated chat call is budget-gated
    (pre-call), redacted (when enabled), and usage-recorded (post-call).
    Scope comes from the `current_scope` contextvar ("tags" for _suggest_tags,
    "mem0_infer" otherwise). Re-instrumenting updates the tracker/redaction state
    in place; a provider-agnostic generate_response wrapper covers non-OpenAI clients.

    Returns False for non-OpenAI-shaped providers — token accounting degrades, never breaks.
    """
    try:
        completions = mem0_llm.client.chat.completions
        orig_create = completions.create
        if getattr(completions, "_agentstore_wrapped", False):
            state = getattr(completions, "_agentstore_state", None)
            if state is not None:
                if tracker is not None:
                    state["tracker"] = tracker
                if redact_enabled is not None:
                    state["redact_enabled"] = bool(redact_enabled)
                _instrument_generate_response(mem0_llm, state)
            return True
    except AttributeError:
        state = {"tracker": tracker, "redact_enabled": bool(redact_enabled)}
        _instrument_generate_response(mem0_llm, state)
        logger.warning("mem0 LLM has no openai-shaped client; token accounting for mem0 path disabled")
        return False

    state = {"tracker": tracker, "redact_enabled": bool(redact_enabled)}
    _instrument_generate_response(mem0_llm, state)

    def wrapped(*args, **kwargs):
        active = state["tracker"]
        if active is not None:
            active.guard()
        if state["redact_enabled"]:
            messages = kwargs.get("messages")
            if messages is not None:
                redacted, n_masked = redact_messages(messages)
                if n_masked:
                    kwargs = {**kwargs, "messages": redacted}
                    logger.info(f"redaction masked {n_masked} sensitive span(s) before mem0 LLM call")
        resp = orig_create(*args, **kwargs)
        usage = getattr(resp, "usage", None)
        if active is not None and usage is not None:
            active.record(
                current_scope.get(),
                getattr(usage, "prompt_tokens", 0) or 0,
                getattr(usage, "completion_tokens", 0) or 0,
            )
        return resp

    completions.create = wrapped
    completions._agentstore_wrapped = True
    completions._agentstore_state = state
    return True
