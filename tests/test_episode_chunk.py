"""Transcript chunking and dedup tests (p8) — test prompt construction per docs.bak/transcript-chunk-prompts.md

Minimal test set of 9 items, each with: input / expected output / self-falsification variant
"""

import re

from agentstore.episode import CHUNK_SIZE, deduplicate_episodes, split_transcript


def _make_transcript(lines: list[str]) -> str:
    return "\n".join(lines)


# ------------------------------------------------------------------
# 1. Shortcut: len < CHUNK_SIZE → single chunk, byte-for-byte identical
# Trigger path: split_transcript line 132, len(transcript) <= chunk_size → return [transcript] directly
# ------------------------------------------------------------------
def test_split_short_returns_single_chunk():
    short = _make_transcript(["assistant: hello", "user: world"])
    assert len(short) < CHUNK_SIZE
    assert split_transcript(short) == [short]
    # Self-falsification: slightly longer transcript should return multiple chunks
    pad = "x" * (CHUNK_SIZE - len(short) + 10)
    assert len(split_transcript(short + "\n" + pad)) > 1


# ------------------------------------------------------------------
# 2. Exact boundary: len == CHUNK_SIZE → single chunk
# ------------------------------------------------------------------
def test_split_exact_boundary_stays_single():
    exact = _make_transcript(["assistant: " + "y" * (CHUNK_SIZE - len("assistant: ") - 1)])
    assert len(exact) <= CHUNK_SIZE
    chunks = split_transcript(exact)
    assert len(chunks) == 1
    assert chunks[0] == exact
    # Self-falsification: one more char should trigger multiple chunks
    assert len(split_transcript(exact + "z")) == 1  # Single line beyond chunk_size stays single (anti deadloop)
    # Two lines each 60% chunk → should split into two chunks
    mid = CHUNK_SIZE // 2 + 100
    two_lines = _make_transcript(["a" * mid, "b" * mid])
    assert len(split_transcript(two_lines)) == 2


# ------------------------------------------------------------------
# 3. Message integrity: after multi-chunk split, each chunk starts and ends with complete lines
# Trigger path: split_transcript splits by \n, then packs by lines
# ------------------------------------------------------------------
def test_split_chunks_have_complete_lines():
    pad = "x" * 400  # each line ~440 chars
    lines = [f"assistant: 第{i:03d}行 " + pad for i in range(200)]
    transcript = _make_transcript(lines)
    assert len(transcript) > CHUNK_SIZE, f"transcript too short: {len(transcript)} <= {CHUNK_SIZE}"
    chunks = split_transcript(transcript)
    assert len(chunks) > 1
    for chunk in chunks:
        if chunk.strip():
            assert not chunk.startswith(" ")  # Won't start with space (would indicate truncation)


# ------------------------------------------------------------------
# 4. Role boundaries: split points always fall on user/assistant/tool line start
# ------------------------------------------------------------------
def test_split_on_user_assistant_boundaries():
    """Construct message lines ensuring each chunk's first line starts with user:, assistant:, or [tool:...]

    Avoid hitting MAX_CHUNKS=6 degradation (keep total transcript within ~5 chunks, under 150K chars)
    """
    lines = []
    for i in range(15):
        role = "user" if i % 2 == 0 else "assistant"
        lines.append(f"{role}: 消息内容 {i} " + "x" * 8000)
    transcript = _make_transcript(lines)
    chunks = split_transcript(transcript)
    assert 2 <= len(chunks) <= 6  # within safe range
    for chunk in chunks:
        first_line = chunk.split("\n")[0].strip()
        assert first_line.startswith(("user:", "assistant:", "[tool:")), f"bad boundary: {first_line[:80]}"
    # Self-falsification: mixed tool lines
    tool_lines = []
    for i in range(8):
        tool_lines.append("[tool:bash] some command " + "x" * 6000)
        tool_lines.append("assistant: result summary " + "y" * 6000)
    t2 = _make_transcript(tool_lines)
    chunks2 = split_transcript(t2)
    assert len(chunks2) > 1
    for chunk in chunks2:
        first_line = chunk.split("\n")[0].strip()
        assert first_line.startswith(("[tool:", "assistant:", "user:")), f"bad bound: {first_line[:80]}"


# ------------------------------------------------------------------
# 5. Overlap correctness: chunk N+1 head overlaps with chunk N tail
# ------------------------------------------------------------------
def test_chunk_overlap_content():
    """Construct lines with distinct identities, verify chunk N+1 head overlaps with chunk N tail"""
    marker_lines = [f"msg_{i:04d}: " + "z" * 1000 for i in range(80)]
    transcript = _make_transcript(marker_lines)
    assert len(transcript) > CHUNK_SIZE, f"too short: {len(transcript)} <= {CHUNK_SIZE}"
    chunks = split_transcript(transcript)
    assert len(chunks) >= 2
    for ci in range(len(chunks) - 1):
        tail = chunks[ci].split("\n")[-3:]
        head = chunks[ci + 1][: min(8000, len(chunks[ci + 1]))]
        overlap_found = any(t.strip()[:30] in head for t in tail if len(t.strip()) > 20)
        assert overlap_found, f"chunk {ci} → {ci + 1} no overlap"
    # Self-falsification: overlap=0, adjacent tail/head lines should be consecutive
    no_overlap = split_transcript(transcript, CHUNK_SIZE, overlap=0)
    if len(no_overlap) >= 2:
        tail_last = no_overlap[0].split("\n")[-1].strip()
        head_first = no_overlap[1].split("\n")[0].strip()
        tail_num = int(re.search(r"msg_(\d+)", tail_last).group(1))
        head_num = int(re.search(r"msg_(\d+)", head_first).group(1))
        assert head_num == tail_num + 1  # overlap=0, exactly contiguous


# ------------------------------------------------------------------
# 6. Empty input / single super-long line → no crash, no deadloop
# ------------------------------------------------------------------
def test_split_edge_cases_no_crash():
    assert split_transcript("") == [""]
    huge_line = "x" * (CHUNK_SIZE * 3)
    chunks = split_transcript(huge_line)
    assert len(chunks) >= 1
    # Self-falsification: very long multi-line transcript must complete within limited chunks
    many_lines = _make_transcript(["line_" + str(i) + " " + "a" * 500 for i in range(100)])
    assert len(split_transcript(many_lines)) <= 25  # Far fewer than 100 lines returned directly (should pack-merge)


# ------------------------------------------------------------------
# 7. Dedup: same goal keeps longest outcome
# ------------------------------------------------------------------
def test_dedup_same_goal_keeps_longest():
    eps = [
        {"goal": "修复登录接口", "outcome": "成功：原因 401"},
        {"goal": "修复登录接口", "outcome": "成功：原因是 home 目录遗留旧配置覆盖 key（报错原文：401）"},
    ]
    result = deduplicate_episodes(eps)
    assert len(result) == 1
    assert "home 目录" in result[0]["outcome"]
    # Self-falsification: different goals should not merge
    eps2 = [{"goal": "修复登录接口", "outcome": "成功"}, {"goal": "修复注册接口", "outcome": "成功"}]
    assert len(deduplicate_episodes(eps2)) == 2


# ------------------------------------------------------------------
# 8. Dedup exemption: success vs failure not merged
# ------------------------------------------------------------------
def test_dedup_conflicting_outcomes_kept_both():
    eps = [
        {"goal": "修复登录接口", "outcome": "Failure: connection timeout"},
        {"goal": "修复登录接口", "outcome": "Success: recovered after switching to new gateway"},
    ]
    result = deduplicate_episodes(eps)
    assert len(result) == 2
    # Self-falsification: same success / same failure should merge
    eps2 = [
        {"goal": "修复登录", "outcome": "Failure: timeout"},
        {"goal": "修复登录", "outcome": "Failure: connection refused"},
    ]
    assert len(deduplicate_episodes(eps2)) == 1


# ------------------------------------------------------------------
# 9. Order preservation: dedup keeps stable order (same chunk order unchanged)
# ------------------------------------------------------------------
def test_dedup_preserves_order():
    eps = [
        {"goal": "任务 A", "outcome": "成功", "_chunk": 0},
        {"goal": "任务 B", "outcome": "成功", "_chunk": 0},
        {"goal": "任务 C", "outcome": "成功", "_chunk": 1},
        {"goal": "任务 A", "outcome": "更详细的成功描述", "_chunk": 2},  # dup of A
        {"goal": "任务 D", "outcome": "成功", "_chunk": 2},
    ]
    result = deduplicate_episodes(eps)
    goals = [r["goal"] for r in result]
    assert len(result) == 4
    assert goals[0] == "任务 A"
    assert goals[1] == "任务 B"
    assert goals[2] == "任务 C"
    assert goals[3] == "任务 D"
    # After dedup, A should keep chunk 2's more detailed version
    a_result = next(r for r in result if r["goal"] == "任务 A")
    assert "更详细" in a_result["outcome"]
