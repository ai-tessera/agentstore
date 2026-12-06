"""Episode clip/parse/text assembly unit tests (p6, no network)"""

from agentstore.episode import (
    clip_transcript,
    compose_memory_text,
    parse_episodes,
)


def _msg(role, parts):
    return {"info": {"role": role}, "parts": parts}


def _tool(tool, inp=None, output=None, status="completed", error=None):
    state = {"status": status, "input": inp or {}}
    if output is not None:
        state["output"] = output
    if error is not None:
        state["error"] = error
    return {"type": "tool", "tool": tool, "state": state}


class TestClipTranscript:
    def test_text_kept_reasoning_dropped(self):
        export = {
            "messages": [
                _msg("user", [{"type": "text", "text": "修一下 401"}, {"type": "reasoning", "text": "让我想想..."}]),
                _msg("assistant", [{"type": "text", "text": "好的"}]),
            ]
        }
        t = clip_transcript(export)
        assert "user: 修一下 401" in t
        assert "assistant: 好的" in t
        assert "让我想想" not in t

    def test_readonly_tool_keeps_marker_drops_output(self):
        """Drop output but keep event: read-only tools preserve event markers (retain causal chain), discard output content"""
        export = {
            "messages": [
                _msg(
                    "assistant",
                    [
                        _tool("read", {"filePath": "/x/config.yaml"}, output="很长的文件内容" * 100),
                        _tool("grep", {"pattern": "timeout"}, output="匹配结果" * 100),
                    ],
                )
            ]
        }
        t = clip_transcript(export)
        assert "[tool:read] /x/config.yaml" in t
        assert "[tool:grep] timeout" in t
        assert "很长的文件内容" not in t  # output content dropped
        assert "匹配结果" not in t

    def test_write_and_bash_keep_io_and_error(self):
        export = {
            "messages": [
                _msg(
                    "assistant",
                    [
                        _tool("edit", {"filePath": "/x/a.py"}, output="ok"),
                        _tool(
                            "bash",
                            {"command": "pytest"},
                            output="1 failed",
                            status="error",
                            error="AssertionError: 401",
                        ),
                    ],
                )
            ]
        }
        t = clip_transcript(export)
        assert "[tool:edit] /x/a.py" in t
        assert "[tool:bash] pytest" in t
        assert "AssertionError: 401" in t  # error preserved verbatim

    def test_silent_tools_skipped(self):
        export = {
            "messages": [
                _msg(
                    "assistant",
                    [
                        {"type": "step-start"},
                        _tool("step-finish"),
                        _tool("todoread"),
                        {"type": "text", "text": "done"},
                    ],
                )
            ]
        }
        t = clip_transcript(export)
        assert "step-start" not in t and "step-finish" not in t
        assert "[tool:todoread]" not in t
        assert "done" in t

    def test_long_transcript_truncated_keeps_head_tail(self):
        big = "x" * 3000
        export = {"messages": [_msg("user", [{"type": "text", "text": big}]) for _ in range(30)]}
        t = clip_transcript(export)
        # p8: hard limit 150K; within 90K no truncation (splitting handled in consolidation_service)
        assert len(t) <= 100_000


class TestParseEpisodes:
    def test_clean_array(self):
        eps, err = parse_episodes('[{"goal": "g", "outcome": "o", "lesson": "l"}]')
        assert err is None
        assert eps == [{"goal": "g", "outcome": "o", "lesson": "l"}]

    def test_fenced_json(self):
        eps, err = parse_episodes('```json\n[{"goal": "g", "outcome": "o"}]\n```')
        assert err is None and len(eps) == 1 and "lesson" not in eps[0]

    def test_empty_array(self):
        eps, err = parse_episodes("[]")
        assert err is None and eps == []

    def test_garbage_is_error(self):
        eps, err = parse_episodes("我想不起来了")
        assert eps == [] and err is not None

    def test_missing_required_field_dropped(self):
        """goal/outcome missing either one drops the event (prefer empty over false), not counted as parse error"""
        eps, err = parse_episodes('[{"goal": "g"}, {"goal": "g2", "outcome": "o2"}, {"outcome": "o3"}]')
        assert err is None
        assert len(eps) == 1 and eps[0]["goal"] == "g2"

    def test_lesson_empty_dropped(self):
        eps, err = parse_episodes('[{"goal": "g", "outcome": "o", "lesson": "  "}]')
        assert err is None and "lesson" not in eps[0]

    def test_surrounding_text_tolerated(self):
        eps, err = parse_episodes('好的，结果如下：\n[{"goal": "g", "outcome": "o"}]\n以上。')
        assert err is None and len(eps) == 1

    def test_truncated_array_salvaged(self):
        """max_tokens truncation (unclosed array): salvage complete events, only drop trailing incomplete event"""
        truncated = (
            '[{"goal": "g1", "outcome": "o1", "lesson": "l1"}, '
            '{"goal": "g2", "outcome": "o2"}, '
            '{"goal": "g3", "outcome": "写到一半被截'
        )
        eps, err = parse_episodes(truncated)
        assert err is None
        assert [e["goal"] for e in eps] == ["g1", "g2"]

    def test_truncated_mid_first_object_unsalvageable(self):
        eps, err = parse_episodes('[{"goal": "写到一半')
        assert eps == [] and err is not None


class TestComposeMemoryText:
    def test_with_lesson(self):
        text = compose_memory_text(
            {"goal": "修 401", "outcome": "成功：移走遗留配置", "lesson": "先查目录树"}, "/work/proj", "2026-10-25"
        )
        assert text.startswith("[Episode] 修 401")
        assert "Result: 成功：移走遗留配置" in text
        assert "Lesson: 先查目录树" in text
        assert "(/work/proj, 2026-10-25)" in text

    def test_without_lesson(self):
        text = compose_memory_text({"goal": "g", "outcome": "o"}, "/p", "2026-01-01")
        assert "教训" not in text


class TestClipToolPartRobustness:
    """2026-11-20 incident: a single tool part with string input killed every
    consolidation round ('str' object has no attribute 'get')."""

    def test_string_tool_input_does_not_crash(self):
        export = {
            "messages": [
                _msg("user", [{"type": "text", "text": "run it"}]),
                _msg("assistant", [_tool("bash", inp='{"command": "ls -la"}')]),
            ]
        }
        t = clip_transcript(export)
        assert "[tool:bash]" in t  # marker still produced from the string payload

    def test_non_dict_state_does_not_crash(self):
        part = {"type": "tool", "tool": "bash", "state": "weird"}
        export = {"messages": [_msg("assistant", [part])]}
        t = clip_transcript(export)
        assert "[tool:bash]" in t

    def test_none_tool_input_still_clips(self):
        export = {"messages": [_msg("assistant", [_tool("bash", inp=None, output="ok")])]}
        t = clip_transcript(export)
        assert "[tool:bash]" in t
