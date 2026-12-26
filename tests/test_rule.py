"""Rule generalization tests (p6-s3 v2, all-deterministic fakes, no network)

Covers: polarity resolution (success/failure/unfinished/mixed cluster rejection),
union-find clustering (threshold/transitive merge/min size),
rare anchor gating (common anchors blocking giant clusters / DF cap boundary / configurable ratio / no-anchor never merges),
fingerprint idempotency, generalization output parsing (valid/fenced/truncated salvage/missing required/refs defense),
storage text form, _rules_pass integration (synthetic episode set: 2 cluster generalization + mixed rejection + idempotent skip + donor merge with zero LLM).
Synthetic episode set (CI regression layer): 3 auth 401 failures + 3 config fix successes + 2 isolated topics,
neighbor relationships provided by scripted search table (deterministic, no embedding model dependency).
"""

import os

import pytest

from agentstore.consolidation_service import ConsolidationService
from agentstore.llm_client import AgentStoreConfig
from agentstore.models import MemoryItem, SearchResult
from agentstore.rule import (
    RULE_PROMPT_VERSION,
    build_clusters,
    build_generalize_prompt,
    cluster_fingerprint,
    cluster_polarity,
    compose_rule_text,
    parse_generalization,
    polarity_of,
)
from agentstore.storage.factory import get_file_storage

CONFIG = os.path.join(os.path.dirname(__file__), "test_config.yaml")


# ---------------------------------------------------------------------------
# rule.py pure functions
# ---------------------------------------------------------------------------


class TestPolarity:
    def test_success_failure_unknown(self):
        assert polarity_of("Success: cause was config override") == "positive"
        assert polarity_of("Failure: 401 Unauthorized unresolved") == "warning"
        assert polarity_of("Unfinished: awaiting user confirmation") is None
        assert polarity_of("") is None

    def test_cluster_polarity_unanimous(self):
        eps = [{"outcome": "Success: a"}, {"outcome": "Success: b"}]
        assert cluster_polarity(eps) == "positive"

    def test_cluster_polarity_mixed_gives_recovery(self):
        # v2.1 (eval verified): success+failure coexistence → recovery troubleshooting path (highest-value pattern)
        eps = [{"outcome": "Success: a"}, {"outcome": "Failure: b"}]
        assert cluster_polarity(eps) == "recovery"
        # Undecidable (unfinished) excluded from polarity voting; known polarity dominates
        eps2 = [{"outcome": "Success: a"}, {"outcome": "Unfinished: b"}, {"outcome": "Success: c"}]
        assert cluster_polarity(eps2) == "positive"
        # All undecidable → no generalization
        assert cluster_polarity([{"outcome": "Unfinished: a"}, {"outcome": "Unfinished: b"}]) is None


class TestClustering:
    # Synthetic episodes (with scene/anchor tokens): A/B/C same scene connected, sharing "401 Unauthorized",
    # D/E same scene connected, sharing "端口占用", F isolated, G cross-scene with high score not connected
    EPISODES = [
        {"id": "A", "text": "修鉴权 401 Unauthorized 失败", "scene": "proj1"},
        {"id": "B", "text": "排查 401 Unauthorized 依旧", "scene": "proj1"},
        {"id": "C", "text": "401 Unauthorized 持续", "scene": "proj1"},
        {"id": "D", "text": "lsof 找到端口占用进程", "scene": "proj2"},
        {"id": "E", "text": "kill 端口占用残留进程", "scene": "proj2"},
        {"id": "F", "text": "写周报", "scene": "proj3"},
        {"id": "G", "text": "401 Unauthorized 别的项目", "scene": "proj3"},
    ]
    NEIGHBORS = {
        "A": [("B", 0.9), ("C", 0.8), ("G", 0.95)],
        "B": [("A", 0.9), ("C", 0.76)],
        "C": [("A", 0.8), ("B", 0.76)],
        "D": [("E", 0.85)],
        "E": [("D", 0.85)],
        "F": [],
        "G": [("A", 0.95)],  # Cross-scene one-sided/high score should not form edge
    }

    # Note: fixture corpus only 7 items, "401 Unauthorized" DF=4 exceeds default rarity cap;
    # this class tests mutual-knn/scene gate/threshold, explicitly amplify anchor_df_ratio to make anchors always rare
    RATIO = {"anchor_df_ratio": 1.0}

    def test_transitive_merge_and_min_size(self):
        clusters = build_clusters(self.EPISODES, lambda eid: self.NEIGHBORS[eid], 0.75, 3, **self.RATIO)
        assert clusters == [["A", "B", "C"]]

    def test_threshold_filters_weak_edges(self):
        clusters = build_clusters(self.EPISODES, lambda eid: self.NEIGHBORS[eid], 0.95, 2, **self.RATIO)
        assert clusters == []  # 0.9/0.85 both below 0.95

    def test_min_size_two(self):
        clusters = build_clusters(self.EPISODES, lambda eid: self.NEIGHBORS[eid], 0.75, 2, **self.RATIO)
        assert clusters == [["A", "B", "C"], ["D", "E"]]

    def test_cross_scene_never_merges(self):
        # G shares anchor with A at 0.95 high score, but different scene → no edge
        clusters = build_clusters(self.EPISODES, lambda eid: self.NEIGHBORS[eid], 0.75, 2, **self.RATIO)
        assert all("G" not in c or len(c) == 1 for c in clusters)
        assert not any(set(c) >= {"G", "A"} for c in clusters)

    def test_cross_scene_with_gate_off(self):
        # scene_gate=False: cross-scene edge allowed (same anchor + high score)
        clusters = build_clusters(
            self.EPISODES, lambda eid: self.NEIGHBORS[eid], 0.75, 2, scene_gate=False, **self.RATIO
        )
        assert any(set(c) >= {"G", "A"} for c in clusters), "G and A should merge when scene_gate off"

    def test_mutual_required(self):
        # H→I one-way neighbor (I has no H in its neighbor table) → no edge
        eps = [
            {"id": "H", "text": "401 Unauthorized", "scene": "p"},
            {"id": "I", "text": "401 Unauthorized 另例", "scene": "p"},
            {"id": "J", "text": "401 Unauthorized 三例", "scene": "p"},
        ]
        nbrs = {"H": [("I", 0.9), ("J", 0.9)], "I": [("J", 0.9)], "J": [("I", 0.9)]}
        clusters = build_clusters(eps, lambda eid: nbrs[eid], 0.75, 2, anchor_df_ratio=1.0)
        assert clusters == [["I", "J"]]

    def test_no_anchor_never_merges(self):
        # Two nodes both without anchors (short text < 4 CJK chars): even 0.99 super-high score no edge —
        # hi_similarity fallback removed (keyword mode BM25 sigmoid all-saturated 1.0, fallback = pass all, giant cluster main path)
        eps = [
            {"id": "K", "text": "修好", "scene": "p"},
            {"id": "L", "text": "也修好", "scene": "p"},
            {"id": "M", "text": "又修好", "scene": "p"},
        ]
        nbrs = {"K": [("L", 0.99), ("M", 0.99)], "L": [("K", 0.99), ("M", 0.99)], "M": [("K", 0.99), ("L", 0.99)]}
        assert build_clusters(eps, lambda eid: nbrs[eid], 0.75, 3) == []

    def test_fingerprint_order_independent(self):
        assert cluster_fingerprint(["A", "B", "C"]) == cluster_fingerprint(["C", "A", "B"])
        assert cluster_fingerprint(["A", "B"]) != cluster_fingerprint(["A", "B", "C"])

    def test_anchor_extraction(self):
        from agentstore.rule import extract_anchor_tokens

        tokens = extract_anchor_tokens(
            "修复 401 Unauthorized，命令 lsof -i:9527，端口占用残留进程，配置键 FASTEMBED_CACHE_PATH"
        )
        assert any("401" in t for t in tokens)
        assert "端口占用" in tokens
        assert "FASTEMBED_CACHE_PATH" in tokens


class TestRareAnchorGating:
    """Rare anchor gating (2026-11-09 production giant cluster defect fix):

    In keyword mode, BM25 raw scores are fully saturated to 1.0 by sigmoid, making the score threshold ineffective;
    without anchor rarity filtering, common anchors like "用户要求" (user request) glue the entire corpus into giant clusters
    (production evidence: 97 auto_capture → 75 giant cluster, 249 episodes → 185 giant cluster).
    Fix: if anchor DF > max(min_size, int(N*anchor_df_ratio)), no edge is formed.
    """

    @staticmethod
    def _mk(n, common_text, rare_texts):
        """n same-scene memories: all contain common_text, first len(rare_texts) items also contain rare anchor text;
        neighbor table all fully connected with 1.0 score (simulating BM25 saturation), mutual top-k always true"""
        eps = []
        for i in range(n):
            # Space-separated: CJK and Latin are both \w with no word boundary,
            # direct concatenation would prevent identifier anchors from matching
            text = common_text + (" " + rare_texts[i] if i < len(rare_texts) else "")
            eps.append({"id": f"m{i}", "text": text, "scene": "p"})
        nbrs = {e["id"]: [(o["id"], 1.0) for o in eps if o["id"] != e["id"]] for e in eps}
        return eps, nbrs

    def test_common_anchor_glues_nothing(self):
        # Giant cluster regression: 10 items all contain common anchor (DF=10 > cap=3), only 3 share rare anchor "verifybuild"
        eps, nbrs = self._mk(
            10,
            "用户要求助手处理一些事情",
            ["用 verifybuild 触发全量构建", "verifybuild 再次验证有效", "还是 verifybuild 起作用"],
        )
        clusters = build_clusters(eps, lambda eid: nbrs[eid], 0.75, 3)
        assert clusters == [["m0", "m1", "m2"]]  # Only rare anchor trio, giant cluster gone

    def test_df_cap_boundary(self):
        # cap = max(min_size=3, int(10*0.05)) = 3: shared anchor DF=3 forms cluster; DF=4 treated as common, no edge
        rare3 = ["verifybuild 甲", "verifybuild 乙", "verifybuild 丙"]
        eps3, nbrs3 = self._mk(10, "前缀各不相同的占位文本", rare3)
        assert build_clusters(eps3, lambda eid: nbrs3[eid], 0.75, 3) == [["m0", "m1", "m2"]]
        eps4, nbrs4 = self._mk(10, "前缀各不相同的占位文本", rare3 + ["verifybuild 丁"])
        assert build_clusters(eps4, lambda eid: nbrs4[eid], 0.75, 3) == []

    def test_ratio_configurable(self):
        # Same corpus with higher ratio → previously "common" anchor usable again (tuning / small-corpus compat switch)
        eps, nbrs = self._mk(10, "用户要求助手处理一些事情", ["verifybuild 甲", "verifybuild 乙", "verifybuild 丙"])
        clusters = build_clusters(eps, lambda eid: nbrs[eid], 0.75, 3, anchor_df_ratio=1.0)
        assert clusters == [[f"m{i}" for i in range(10)]]  # Common anchor DF=10 ≤ cap=max(3,10) → fully connected


class TestParseGeneralization:
    MEMBERS = ["A", "B", "C"]

    def test_valid(self):
        rule, err = parse_generalization('[{"rule": "当 401 时先查遗留配置", "topic": "鉴权排查"}]', self.MEMBERS)
        assert err is None and rule["rule"].startswith("当 401") and rule["topic"] == "鉴权排查"

    def test_fenced(self):
        rule, err = parse_generalization('```json\n[{"rule": "r", "topic": "t"}]\n```', self.MEMBERS)
        assert err is None and rule["rule"] == "r"

    def test_truncated_salvage(self):
        # Truncated salvage: when array is unclosed, take up to the last complete object, drop trailing incomplete event
        rule, err = parse_generalization(
            '[{"rule": "当端口占用时先查 PID", "topic": "端口冲突"}, {"rule": "未完', self.MEMBERS
        )
        assert err is None and "端口" in rule["rule"]

    def test_missing_required(self):
        rule, err = parse_generalization('[{"rule": "", "topic": "t"}]', self.MEMBERS)
        assert rule is None and err

    def test_garbage(self):
        rule, err = parse_generalization("完全不是 JSON", self.MEMBERS)
        assert rule is None and err

    def test_refs_defense(self):
        rule, err = parse_generalization('[{"rule": "r", "topic": "t"}]', ["only1"])
        assert rule is None and "refs" in err

    def test_compose_text_tags(self):
        assert compose_rule_text({"rule": "r", "topic": "t"}, "warning").startswith("[Pitfall Rule]")
        assert compose_rule_text({"rule": "r", "topic": "t"}, "positive").startswith("[Rule]")

    def test_prompt_mentions_polarity_and_verbatim(self):
        p = build_generalize_prompt([{"goal": "修 401", "outcome": "Failure: unresolved", "lesson": ""}], "warning")
        assert "pitfall alert" in p and "VERBATIM" in p and "修 401" in p


# ---------------------------------------------------------------------------
# _rules_pass integration (synthetic episode set + scripted neighbor table + canned LLM)
# ---------------------------------------------------------------------------

# Synthetic episode set: 3 auth 401 failures (cluster A, scene proj-auth, shared anchor "401 Unauthorized")
# + 3 port conflict successes (cluster B, scene proj-port, shared anchor "端口占用") + 2 isolated (scene proj-docs)
# Note: both clusters share anchor DF=3 exactly equals rarity cap max(3, int(8*0.05)) —
# do NOT add episodes containing "401 Unauthorized"/"端口占用" (DF=4 would trigger rarity filter)
SYNTHETIC_EPISODES = [
    {
        "id": "a1",
        "goal": "修 401",
        "outcome": "Failure: 401 Unauthorized unresolved",
        "scene": "proj-auth",
        "lesson": "",
        "text": "【情节】修 401\n结果：失败：401 Unauthorized 未解决",
    },
    {
        "id": "a2",
        "goal": "调通鉴权",
        "outcome": "Failure: 401 Unauthorized persists",
        "scene": "proj-auth",
        "lesson": "",
        "text": "【情节】调通鉴权\n结果：失败：401 Unauthorized 依旧",
    },
    {
        "id": "a3",
        "goal": "排查鉴权失败",
        "outcome": "Failure: 401 Unauthorized ongoing",
        "scene": "proj-auth",
        "lesson": "",
        "text": "【情节】排查鉴权失败\n结果：失败：401 Unauthorized 持续",
    },
    {
        "id": "b1",
        "goal": "修端口占用",
        "outcome": "Success: lsof -i:9527 found port-hogging process",
        "scene": "proj-port",
        "lesson": "改端口前先 lsof",
        "text": "【情节】修端口占用\n结果：成功：lsof -i:9527 找到端口占用进程",
    },
    {
        "id": "b2",
        "goal": "启动服务失败",
        "outcome": "Success: killed leftover port-hogging process",
        "scene": "proj-port",
        "lesson": "",
        "text": "【情节】启动服务失败\n结果：成功：kill 端口占用的残留进程",
    },
    {
        "id": "b3",
        "goal": "排查端口冲突",
        "outcome": "Success: ss -tlnp located port owner",
        "scene": "proj-port",
        "lesson": "",
        "text": "【情节】排查端口冲突\n结果：成功：ss -tlnp 定位端口占用者",
    },
    {
        "id": "c1",
        "goal": "写文档",
        "outcome": "Success: done",
        "scene": "proj-docs",
        "lesson": "",
        "text": "【情节】写文档",
    },
    {
        "id": "c2",
        "goal": "写文档",
        "outcome": "Failure: interrupted",
        "scene": "proj-docs",
        "lesson": "",
        "text": "【情节】写文档被打断",
    },
]
# Neighbor table: intra-cluster connected (≥0.75), cross-cluster/isolated not connected
NEIGHBOR_TABLE = {
    "a1": [("a2", 0.9), ("a3", 0.88)],
    "a2": [("a1", 0.9), ("a3", 0.85)],
    "a3": [("a1", 0.88), ("a2", 0.85)],
    "b1": [("b2", 0.87), ("b3", 0.83)],
    "b2": [("b1", 0.87), ("b3", 0.8)],
    "b3": [("b1", 0.83), ("b2", 0.8)],
    "c1": [("c2", 0.86)],
    "c2": [("c1", 0.86)],
}


class FakeService:
    def __init__(self, storage):
        self._storage = storage
        self._canonical_user_id = "default"
        self._adds = []
        self._deleted = []
        self._search_hits = []

    class _M:
        pass

    async def get_all_memories(self, user_id):
        items = [
            MemoryItem(
                id=e["id"],
                memory=e["text"],
                user_id="default",
                metadata={
                    "type": "episode",
                    "goal": e["goal"],
                    "outcome": e["outcome"],
                    "lesson": e["lesson"],
                    "scene": e["scene"],
                },
            )
            for e in SYNTHETIC_EPISODES
        ]
        return SearchResult(results=items, total=len(items))

    async def search_memory(self, query, user_id, top_k=10, filters=None, search_mode=None, bm25_k=1.5):
        if self._search_hits:
            return SearchResult(results=self._search_hits, total=len(self._search_hits))
        src = next((e for e in SYNTHETIC_EPISODES if e["text"] == query), None)
        nbrs = NEIGHBOR_TABLE.get(src["id"], []) if src else []
        return SearchResult(
            results=[MemoryItem(id=nid, memory="", user_id="default", score=score) for nid, score in nbrs],
            total=len(nbrs),
        )

    async def delete_memory(self, memory_id):
        self._deleted.append(memory_id)


class FakeMem0:
    def __init__(self, service):
        self._service = service
        self._payloads = {}

    def add(self, **kwargs):
        self._service._adds.append(kwargs)
        return {"results": [{"id": f"rule-m{len(self._service._adds)}"}]}

    def get(self, memory_id):
        """Slim state (2a): donor text/topic/refs are re-fetched from mem0 by rule_id;
        production state no longer stores them, so tests seed payloads explicitly."""
        return self._payloads.get(memory_id)


@pytest.fixture
def env(tmp_path):
    storage = get_file_storage(backend="local", storage_path=str(tmp_path))
    service = FakeService(storage)
    service._memory = FakeMem0(service)
    svc = ConsolidationService(AgentStoreConfig(CONFIG), service)
    return svc, service


GOOD_RULE_LLM = '[{"rule": "当遇到 401 Unauthorized 时先查目录树遗留配置覆盖凭证", "topic": "鉴权排查"}]'


def _hits(dicts):
    """dict → MemoryItem (used as dedup candidates in _write_rule_persistently)"""
    return [MemoryItem(user_id="default", **d) for d in dicts]


def _seed_payloads_from_state(service, state):
    """Slim state (2a): register mem0 payloads for fat fixture entries so the merge path's
    payload re-fetch succeeds. Tests keep fat fixtures (legacy-entry tolerance) while
    production entries are written slim."""
    for rec in state["rules"].values():
        service._memory._payloads[rec["rule_id"]] = {
            "id": rec["rule_id"],
            "memory": rec.get("text", ""),
            "metadata": {"topic": rec.get("topic", ""), "refs": rec.get("refs", [])},
        }


class TestRulesPass:
    @pytest.mark.asyncio
    async def test_generalize_two_clusters(self, env, monkeypatch):
        svc, service = env
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        out = await svc._rules_pass({})
        # max_per_window=2: cluster A (warning) and cluster B (positive) each generate 1 rule; c1/c2 < 3 so no cluster formed
        assert out["generalized"] == 2 and out["merged"] == 0
        adds = service._adds
        assert len(adds) == 2
        polarities = sorted(a["metadata"]["polarity"] for a in adds)
        assert polarities == ["positive", "warning"]
        assert all(a["metadata"]["type"] == "rule" for a in adds)
        assert all(a["infer"] is False for a in adds)  # Direct write, no mem0 re-processing
        assert all(len(a["metadata"]["refs"]) == 3 for a in adds)

    @pytest.mark.asyncio
    async def test_fingerprint_idempotent_skip(self, env, monkeypatch):
        svc, service = env
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        state = {}
        await svc._rules_pass(state)
        out2 = await svc._rules_pass(state)
        assert out2["generalized"] == 0
        assert any("idempotent" in s["reason"] for s in out2["skipped"])
        assert len(service._adds) == 2  # Second round zero additions

    # ---- _write_rule_persistently three-tier absorption criteria ----

    async def _write(self, svc, fp="fp-x", topic="鉴权排查", member_ids=None):
        out = {"generalized": 0, "merged": 0, "skipped": []}
        state = {}
        ok = await svc._write_rule_persistently(
            "【避坑规则】新文本",
            "warning",
            {"topic": topic, "refs": sorted(member_ids or ["a1", "a2", "a3"])},
            member_ids or ["a1", "a2", "a3"],
            fp,
            out,
            state,
        )
        return ok, out, state

    @pytest.mark.asyncio
    async def test_absorb_by_fingerprint(self, env):
        """Fingerprint level: metadata.fingerprint matches (different text) → absorbed, zero additions"""
        svc, service = env
        service._search_hits = _hits(
            [
                {
                    "id": "rule-existing",
                    "memory": "措辞完全不同的旧规则",
                    "metadata": {"type": "rule", "fingerprint": "fp-x", "refs": ["a1"], "topic": "别的主题"},
                }
            ]
        )
        ok, out, state = await self._write(svc)
        assert ok and out["deduped_from_store"] == 1
        assert state["fp-x"]["rule_id"] == "rule-existing"
        assert service._adds == []

    @pytest.mark.asyncio
    async def test_absorb_by_topic_coverage(self, env):
        """Coverage level: normalized topic match (overlap=1.0) + refs intersection ≥ 2 → absorbed"""
        svc, service = env
        service._search_hits = _hits(
            [
                {
                    "id": "rule-existing",
                    "memory": "措辞不同的旧规则",
                    "metadata": {"type": "rule", "refs": ["a1", "a2", "a9"], "topic": "BlueStore EIO 处理"},
                }
            ]
        )
        ok, out, state = await self._write(svc, fp="fp-new", topic="bluestore eio处理")
        assert ok and out["deduped_from_store"] == 1
        assert service._adds == []

    @pytest.mark.asyncio
    async def test_absorb_by_score_coverage(self, env):
        """Coverage level: topic semantic drift (overlap 0.625) but refs ≥ 2 → absorbed (no vector score needed)"""
        svc, service = env
        service._search_hits = _hits(
            [
                {
                    "id": "rule-existing",
                    "memory": "措辞不同的旧规则",
                    "metadata": {"type": "rule", "refs": ["a1", "a2"], "topic": "提取脚本输入验证"},
                }
            ]
        )
        ok, out, state = await self._write(svc, fp="fp-new", topic="UA脚本输入校验")
        assert ok and out["deduped_from_store"] == 1
        assert service._adds == []

    @pytest.mark.asyncio
    async def test_no_absorb_same_cluster_diff_rule(self, env):
        """Anti false-absorb: same cluster (refs ≥ 2) high score but unrelated topic → no absorption (e5 overheat scenario)

        Production evidence: same-cluster different-rule score can reach 0.9734 (output sharding vs knowledge graph generation),
        higher than some duplicate pairs (0.9713), so topic overlap is the necessary separating dimension.
        """
        svc, service = env
        service._search_hits = _hits(
            [
                {
                    "id": "rule-other-topic",
                    "memory": "同簇但完全不同主题的规则",
                    "score": 0.99,
                    "metadata": {"type": "rule", "refs": ["a1", "a2", "a3"], "topic": "知识图谱生成规则"},
                }
            ]
        )
        ok, out, state = await self._write(svc, fp="fp-new", topic="输出分片")
        assert ok and out.get("deduped_from_store", 0) == 0
        assert len(service._adds) == 1  # Not falsely absorbed, normal insert

    @pytest.mark.asyncio
    async def test_no_absorb_cross_cluster(self, env):
        """Anti false-absorb: refs intersection < 2 and text different → normal insert, metadata includes fingerprint"""
        svc, service = env
        service._search_hits = _hits(
            [
                {
                    "id": "rule-other",
                    "memory": "别簇的规则",
                    "score": 0.99,
                    "metadata": {"type": "rule", "refs": ["z1", "z2"], "topic": "鉴权排查"},
                },
            ]
        )
        ok, out, state = await self._write(svc)
        assert ok and out.get("deduped_from_store", 0) == 0
        assert len(service._adds) == 1
        assert service._adds[0]["metadata"]["fingerprint"] == "fp-x"
        assert state["fp-x"]["rule_id"] == "rule-m1"

    # ---- _write_rule_persistently exception fallback paths ----

    @pytest.mark.asyncio
    async def test_search_exception_falls_back_to_add(self, env, monkeypatch):
        """Dedup search exception → swallow error and fallback, rule inserted normally"""
        svc, service = env

        async def _raise(*args, **kwargs):
            raise RuntimeError("模拟网络抖动")

        monkeypatch.setattr(service, "search_memory", _raise)
        ok, out, state = await self._write(svc)
        assert ok
        assert out.get("deduped_from_store", 0) == 0
        assert len(service._adds) == 1
        assert service._adds[0]["metadata"]["fingerprint"] == "fp-x"

    @pytest.mark.asyncio
    async def test_add_exception_then_search_matches(self, env, monkeypatch):
        """add exception → second search match → absorbed, backfill rules_state"""
        svc, service = env
        search_calls = {"n": 0}

        async def _mock_search(*args, **kwargs):
            search_calls["n"] += 1
            if search_calls["n"] == 1:
                return SearchResult(results=[], total=0)
            hit = MemoryItem(
                id="rule-existing",
                memory="措辞不同的旧规则",
                user_id="default",
                metadata={"type": "rule", "refs": ["a1", "a2", "a9"], "topic": "鉴权排查"},
            )
            return SearchResult(results=[hit], total=1)

        monkeypatch.setattr(service, "search_memory", _mock_search)
        monkeypatch.setattr(
            service._memory, "add", lambda **kwargs: (_ for _ in ()).throw(ValueError("content already exists"))
        )

        ok, out, state = await self._write(svc, fp="fp-new")
        assert ok and out["deduped_from_store"] == 1
        assert state["fp-new"]["rule_id"] == "rule-existing"
        assert service._adds == []

    @pytest.mark.asyncio
    async def test_add_exception_then_search_empty(self, env, monkeypatch):
        """add exception → second search empty → skipped"""
        svc, service = env

        async def _empty_search(*args, **kwargs):
            return SearchResult(results=[], total=0)

        monkeypatch.setattr(service, "search_memory", _empty_search)
        monkeypatch.setattr(
            service._memory, "add", lambda **kwargs: (_ for _ in ()).throw(ValueError("content already exists"))
        )

        ok, out, state = await self._write(svc, fp="fp-new")
        assert not ok
        assert len(out.get("skipped", [])) == 1
        assert "rule add error + search no results" in out["skipped"][0]["reason"]
        assert out["skipped"][0]["fingerprint"] == "fp-new"

    @pytest.mark.asyncio
    async def test_add_exception_then_search_also_raises(self, env, monkeypatch):
        """add exception → second search also exception → dual-error skipped (_search_candidates outer layer already swallowed first exception)"""
        svc, service = env

        async def _raise_search(*args, **kwargs):
            raise RuntimeError("search崩了")

        monkeypatch.setattr(service, "search_memory", _raise_search)
        monkeypatch.setattr(service._memory, "add", lambda **kwargs: (_ for _ in ()).throw(ValueError("add崩了")))

        ok, out, state = await self._write(svc, fp="fp-new")
        assert not ok
        assert len(out.get("skipped", [])) == 1
        assert "rule write failed (add+search dual error)" in out["skipped"][0]["reason"]

    @pytest.mark.asyncio
    async def test_donor_merge_zero_llm(self, env, monkeypatch):
        svc, service = env
        # Pre-seed existing rule: cluster A's old fingerprint (subset a1/a2 of members a1/a2/a3 + historical member a0)
        state = {
            "rules": {
                "oldfp": {
                    "rule_id": "rule-old",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                }
            }
        }
        calls = {"n": 0}
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: calls.__setitem__("n", calls["n"] + 1) or GOOD_RULE_LLM)
        _seed_payloads_from_state(service, state)
        out = await svc._rules_pass(state)
        # Cluster A intersects existing rule members {a1,a2} ≥ 2 → donor merge (zero LLM); cluster B normal generalization (1 LLM call)
        assert out["merged"] == 1 and out["generalized"] == 1
        assert calls["n"] == 1
        assert "rule-old" in service._deleted  # Donor write deletes old rule
        merge_add = next(a for a in service._adds if a["messages"][0]["content"] == "【避坑规则】旧规则文本")
        assert sorted(merge_add["metadata"]["refs"]) == ["a0", "a1", "a2", "a3"]

    @pytest.mark.asyncio
    async def test_mixed_cluster_becomes_recovery(self, env, monkeypatch):
        # v2.1: mixed polarity cluster (c1 success + c2 failure + b1 success) → recovery troubleshooting rule, not rejection
        svc, service = env
        import agentstore.consolidation_service as cs

        monkeypatch.setattr(cs, "build_clusters", lambda *a, **k: [["c1", "c2", "b1"]])
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        out = await svc._rules_pass({})
        assert out["generalized"] == 1
        assert service._adds[0]["metadata"]["polarity"] == "recovery"

    @pytest.mark.asyncio
    async def test_disabled_and_insufficient(self, env):
        svc, service = env
        svc._rules_cfg = {**svc._rules_cfg, "enabled": False}
        out = await svc._rules_pass({})
        assert out["ran"] is False and "disabled" in out["reason"]
        svc._rules_cfg = {**svc._rules_cfg, "enabled": True, "min_cluster": 99}
        out2 = await svc._rules_pass({})
        assert out2["ran"] is False and "insufficient episodes" in out2["reason"]

    @pytest.mark.asyncio
    async def test_status_includes_rules(self, env, monkeypatch, tmp_path):
        svc, service = env
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        state = {}
        out = await svc._rules_pass(state)
        assert out["generalized"] == 2
        rules = state["rules"]
        assert len(rules) == 2
        pols = sorted(r["polarity"] for r in rules.values())
        assert pols == ["positive", "warning"]

    @pytest.mark.asyncio
    async def test_donor_superseded_not_deleted(self, env, monkeypatch):
        """F6 #15: donor supersede uses superseded status marker instead of del key (union merge only propagates key-values)"""
        svc, service = env
        state = {
            "rules": {
                "oldfp": {
                    "rule_id": "rule-old",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                }
            }
        }
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        _seed_payloads_from_state(service, state)
        out = await svc._rules_pass(state)
        assert out["merged"] == 1
        old = state["rules"]["oldfp"]
        assert old["status"] == "superseded"  # Marked instead of deleted
        new_fp = old["superseded_by"]
        assert new_fp in state["rules"] and state["rules"][new_fp].get("status") != "superseded"
        assert "oldfp" in svc._touched_rules and new_fp in svc._touched_rules

    @pytest.mark.asyncio
    async def test_donor_delete_failure_fail_closed(self, env, monkeypatch):
        """F6 #16: donor delete failure → no add new copy (prevent pile-up), keep donor for next round retry"""
        svc, service = env
        state = {
            "rules": {
                "oldfp": {
                    "rule_id": "rule-old",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                }
            }
        }

        async def boom(_id):
            raise RuntimeError("S3 超时")

        _seed_payloads_from_state(service, state)
        monkeypatch.setattr(service, "delete_memory", boom)
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        out = await svc._rules_pass(state)
        assert out["merged"] == 0
        donor_adds = [a for a in service._adds if a["messages"][0]["content"] == "【避坑规则】旧规则文本"]
        assert donor_adds == []  # Delete failed → zero new copy
        assert "status" not in state["rules"]["oldfp"]  # Donor kept in-place
        assert any("donor delete failed" in s["reason"] for s in out["skipped"])

    @pytest.mark.asyncio
    async def test_multi_donor_all_superseded(self, env, monkeypatch):
        """F6 #15: multiple donors overlap (historical supersede leaves multiple fingerprints) all retired, refs fully merged"""
        svc, service = env
        state = {
            "rules": {
                "fp1": {
                    "rule_id": "rule-1",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                },
                "fp2": {
                    "rule_id": "rule-2",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a2", "a3", "a9"],
                    "member_ids": ["a2", "a3", "a9"],
                    "created_at": 2,
                    "prompt_version": RULE_PROMPT_VERSION,
                },
            }
        }
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        _seed_payloads_from_state(service, state)
        out = await svc._rules_pass(state)
        assert out["merged"] == 1
        assert state["rules"]["fp1"]["status"] == "superseded"
        assert state["rules"]["fp2"]["status"] == "superseded"
        assert {"rule-1", "rule-2"} <= set(service._deleted)  # Both old copies deleted
        merge_add = next(a for a in service._adds if a["messages"][0]["content"] == "【避坑规则】旧规则文本")
        assert sorted(merge_add["metadata"]["refs"]) == ["a0", "a1", "a2", "a3", "a9"]

    @pytest.mark.asyncio
    async def test_donor_payload_refetch_failure_fail_closed(self, env, monkeypatch):
        """2a fail-closed guard: donor payload re-fetch miss -> merge deferred WITHOUT any
        destructive step (no donor delete, no add), donor kept intact for next-round retry."""
        svc, service = env
        state = {
            "rules": {
                "oldfp": {
                    "rule_id": "rule-old",
                    "text": "old rule text",
                    "polarity": "warning",
                    "topic": "auth troubleshooting",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                }
            }
        }
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        # Deliberately NOT seeding payloads - mem0 get returns None
        out = await svc._rules_pass(state)
        assert out["merged"] == 0
        assert any("payload re-fetch failed" in s["reason"] for s in out["skipped"])
        assert "rule-old" not in service._deleted  # nothing destructive happened
        assert [a for a in service._adds if a["messages"][0]["content"] == "old rule text"] == []
        assert "status" not in state["rules"]["oldfp"]  # donor kept for retry

    @pytest.mark.asyncio
    async def test_state_entries_are_slim(self, env, monkeypatch):
        """2c slim-shape pin: newly written rule entries carry only
        {rule_id, member_hashes, prompt_version, polarity, created_at} -- no duplicated
        text/topic/refs/member_ids (per-entry ~3KB state bloat removal)."""
        svc, service = env
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        state = {}
        out = await svc._rules_pass(state)
        assert out["generalized"] == 2
        for entry in state["rules"].values():
            assert set(entry.keys()) == {"rule_id", "member_hashes", "prompt_version", "polarity", "created_at"}
            assert entry["member_hashes"] == sorted(entry["member_hashes"])

    @pytest.mark.asyncio
    async def test_superseded_never_donor_again(self, env, monkeypatch):
        """Self-falsification: superseded entry never serves as donor again (rule_id already retired, must not revive old text path)"""
        svc, service = env
        state = {
            "rules": {
                "deadfp": {
                    "rule_id": "rule-dead",
                    "text": "【避坑规则】旧规则文本",
                    "polarity": "warning",
                    "topic": "鉴权排查",
                    "refs": ["a0", "a1", "a2"],
                    "member_ids": ["a0", "a1", "a2"],
                    "created_at": 1,
                    "prompt_version": RULE_PROMPT_VERSION,
                    "status": "superseded",
                }
            }
        }
        monkeypatch.setattr(svc, "_call_llm", lambda prompt: GOOD_RULE_LLM)
        out = await svc._rules_pass(state)
        # Cluster A must not match deadfp (already retired) → go through LLM generalization instead of donor merge
        assert out["merged"] == 0 and out["generalized"] == 2
        assert "rule-dead" not in service._deleted

    @pytest.mark.asyncio
    async def test_gc_prunes_zombies(self, env):
        """F6 gc: superseded and rule_id-404 zombies are pruned; live entries kept; dry-run does not persist"""
        import json as _json

        svc, service = env
        live = {
            "fp-live": {
                "rule_id": "rule-live",
                "text": "t",
                "polarity": "positive",
                "topic": "x",
                "refs": [],
                "member_ids": [],
                "created_at": 1,
                "prompt_version": RULE_PROMPT_VERSION,
            }
        }
        state = {
            "sessions": {},
            "rules": {
                **live,
                "fp-dead": {"rule_id": "rule-404", "text": "t", "polarity": "positive", "topic": "x"},
                "fp-sup": {"rule_id": "rule-live", "text": "t", "status": "superseded"},
            },
            "tasks": {
                "ses-done": {"task_id": "gone", "status": "done"},  # done card already deleted, normal, do not clean
                "ses-orphan": {"task_id": "gone", "status": "in_progress"},  # orphan → clean
            },
        }
        await svc._storage.store("consolidation/state.json", _json.dumps(state, ensure_ascii=False), overwrite=True)
        # FakeMem0 backfill get: only rule-live alive
        service._memory.get = lambda mid: {"id": mid} if mid == "rule-live" else None

        plan = await svc.gc(dry_run=True)
        assert plan["dry_run"] is True and "written" not in plan
        assert set(plan["rules_pruned"]) == {"fp-dead", "fp-sup"}
        assert set(plan["tasks_pruned"]) == {"ses-orphan"}
        # dry-run does not persist
        async with svc._storage.open("consolidation/state.json") as f:
            reloaded = _json.loads(f.read().decode("utf-8"))
        assert len(reloaded["rules"]) == 3

        done = await svc.gc(dry_run=False)
        assert done["written"] is True
        async with svc._storage.open("consolidation/state.json") as f:
            reloaded = _json.loads(f.read().decode("utf-8"))
        assert set(reloaded["rules"]) == {"fp-live"}
        assert set(reloaded["tasks"]) == {"ses-done"}
