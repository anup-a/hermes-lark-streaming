"""cardkit 包测试 — markdown 优化、表格处理、卡片构建."""

from __future__ import annotations

import pytest

from hermes_lark_streaming.cardkit.builder import (
    REASONING_TEXT_ELEMENT_ID,
    TOOL_PANEL_ELEMENT_ID,
    _build_footer_elements,
    _build_header,
    _build_reasoning_panel,
    _build_tool_panel,
    _compact,
    _escape_md,
    _format_elapsed,
    _longest_backtick_run,
    build_complete_card,
    build_streaming_card_v2,
)
from hermes_lark_streaming.cardkit.markdown import (
    _downgrade_tables,
    _find_tables_outside_code_blocks,
    _split_long_text,
    _strip_invalid_image_keys,
    optimize_markdown_style,
)
from hermes_lark_streaming.streaming.segments import Segment

# --- Markdown 优化 ---


class TestOptimizeMarkdownStyle:
    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("# Title", "#### Title"),
            ("## Sub", "##### Sub"),
            ("### Deep", "##### Deep"),
        ],
    )
    def test_headings_are_downgraded(self, source: str, expected: str) -> None:
        assert expected in optimize_markdown_style(source)

    def test_h4_h5_h6_unchanged(self) -> None:
        text = "#### H4\n##### H5\n###### H6"
        result = optimize_markdown_style(text)
        assert "#### H4" in result
        assert "##### H5" in result

    def test_heading_in_code_block_preserved(self) -> None:
        text = "```\n# Should not change\n```"
        assert "# Should not change" in optimize_markdown_style(text)

    def test_blank_line_compression(self) -> None:
        result = optimize_markdown_style("a\n\n\n\n\nb")
        assert "\n\n\n" not in result

    def test_invalid_image_key_removed(self) -> None:
        text = "![alt](not_img_key)"
        assert "not_img_key" not in optimize_markdown_style(text)

    def test_valid_img_key_preserved(self) -> None:
        text = "![alt](img_v3_abc123)"
        assert "img_v3_abc123" in optimize_markdown_style(text)

    def test_no_headings_unchanged(self) -> None:
        text = "plain text\nanother line"
        assert optimize_markdown_style(text) == text

    def test_mixed_headings_and_code(self) -> None:
        text = "# Title\n```\n# Code heading\n```\n## Sub"
        result = optimize_markdown_style(text)
        assert "#### Title" in result
        assert "# Code heading" in result


class TestStripInvalidImageKeys:
    def test_no_images_unchanged(self) -> None:
        assert _strip_invalid_image_keys("no images") == "no images"

    def test_img_prefix_kept(self) -> None:
        assert "img_v3_test" in _strip_invalid_image_keys("![a](img_v3_test)")

    def test_non_img_removed(self) -> None:
        assert "http://example.com/img.png" not in _strip_invalid_image_keys("![a](http://example.com/img.png)")


# --- 表格处理 ---


class TestFindTablesOutsideCodeBlocks:
    def test_no_tables(self) -> None:
        assert _find_tables_outside_code_blocks("no tables here") == []

    def test_single_table(self) -> None:
        text = "| A | B |\n|---|---|\n| 1 | 2 |"
        results = _find_tables_outside_code_blocks(text)
        assert len(results) == 1

    def test_table_inside_code_block_ignored(self) -> None:
        text = "```\n| A | B |\n|---|---|\n| 1 | 2 |\n```"
        assert _find_tables_outside_code_blocks(text) == []

    def test_mixed(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = f"{table}\n\n```\n{table}\n```"
        results = _find_tables_outside_code_blocks(text)
        assert len(results) == 1


class TestDowngradeTables:
    def test_within_limit_unchanged(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = f"{table}\n\n{table}\n\n{table}"
        assert _downgrade_tables(text) == text

    def test_over_limit_downgraded(self) -> None:
        table = "| A | B |\n|---|---|\n| 1 | 2 |"
        text = "\n\n".join([table] * 6)
        result = _downgrade_tables(text)
        assert result.count("```") >= 2  # 超限表格被包装为代码块


# --- 文本拆分 ---


class TestSplitLongText:
    def test_short_text_not_split(self) -> None:
        assert _split_long_text("short") == ["short"]

    def test_long_text_split_at_paragraph(self) -> None:
        chunk = "x" * 1200
        text = f"{chunk}\n\n{chunk}\n\n{chunk}"
        parts = _split_long_text(text, limit=2000)
        assert len(parts) > 1

    def test_no_paragraph_break_falls_back_to_newline(self) -> None:
        lines = ["word " * 100 for _ in range(30)]
        text = "\n".join(lines)
        parts = _split_long_text(text, limit=500)
        assert len(parts) > 1

    def test_exact_limit_not_split(self) -> None:
        text = "a" * 2400
        assert len(_split_long_text(text)) == 1


# --- 工具面板 ---

_STEP_RUNNING = {
    "name": "read",
    "title": "Read",
    "status": "running",
    "detail": "",
    "output": "",
    "error": "",
    "icon": "icon",
    "elapsed_ms": 0,
    "result_block": None,
    "error_block": None,
}
_STEP_SUCCESS = {**_STEP_RUNNING, "status": "success", "output": "ok", "elapsed_ms": 100}


class TestBuildToolPanel:
    def test_empty_steps(self) -> None:
        panel = _build_tool_panel([])
        assert panel["element_id"] == TOOL_PANEL_ELEMENT_ID
        assert "Tool use" in panel["header"]["title"]["content"]

    def test_with_steps(self) -> None:
        panel = _build_tool_panel([_STEP_SUCCESS], elapsed_ms=500)
        assert panel["element_id"] == TOOL_PANEL_ELEMENT_ID

    def test_with_elapsed(self) -> None:
        panel = _build_tool_panel([_STEP_RUNNING], elapsed_ms=3000)
        title = panel["header"]["title"]["content"]
        assert "3.0s" in title


# --- Footer ---


class TestBuildFooterElements:
    def test_empty_data_renders_default_status(self) -> None:
        # 默认字段包含 "status"，总是会渲染
        result = _build_footer_elements({})
        assert len(result) >= 2
        assert "Completed" in result[1]["content"]

    def test_status_error(self) -> None:
        result = _build_footer_elements({}, is_error=True)
        assert "red" in result[1]["content"]

    def test_status_aborted(self) -> None:
        result = _build_footer_elements({}, is_aborted=True)
        assert "Stopped" in result[1]["content"]

    def test_elapsed_displayed(self) -> None:
        result = _build_footer_elements({"duration": 12.5}, fields=[["elapsed"]])
        assert "12.5s" in result[1]["content"]

    def test_model_displayed(self) -> None:
        result = _build_footer_elements({"model": "claude-3"}, fields=[["model"]])
        assert "claude-3" in result[1]["content"]

    def test_tokens_displayed(self) -> None:
        result = _build_footer_elements(
            {"input_tokens": 1000, "output_tokens": 500},
            fields=[["tokens"]],
        )
        assert "↑" in result[1]["content"]
        assert "↓" in result[1]["content"]

    def test_default_footer_has_single_row_with_context(self) -> None:
        result = _build_footer_elements({
            "duration": 5, "prompt_tokens": 20000, "context_length": 80000,
            "input_tokens": 3000, "output_tokens": 150, "model": "test-model",
        })
        assert result[1]["content"] == "✅ Completed · 5.0s · 20.0K/80.0K (25%) · test-model"

    @pytest.mark.parametrize("show_label", [False, True])
    def test_context_labels(self, show_label: bool) -> None:
        result = _build_footer_elements(
            {"prompt_tokens": 20000, "context_length": 80000},
            fields=[["context"]], show_label=show_label,
        )
        text = result[1]["i18n_content"]
        assert "20.0K" in text["en_us"]
        assert ("Context" in text["en_us"]) == show_label
        assert ("上下文" in text["zh_cn"]) == show_label

    @pytest.mark.parametrize("data", [
        {}, {"context_length": 80000}, {"prompt_tokens": 20000},
        {"prompt_tokens": 20000, "context_length": 0},
        {"prompt_tokens": -1, "context_length": 80000},
    ])
    def test_context_without_valid_pair_is_omitted(self, data: dict) -> None:
        assert _build_footer_elements(data, fields=[["context"]]) == []

    def test_zero_prompt_and_context_limit(self) -> None:
        zero = _build_footer_elements({"prompt_tokens": 0, "context_length": 80000}, fields=[["context"]])
        assert zero[1]["content"] == "0/80.0K (0%)"
        full = _build_footer_elements({"prompt_tokens": 90000, "context_length": 80000}, fields=[["context"]])
        assert full[1]["content"] == "80.0K/80.0K (100%)"

    def test_show_label(self) -> None:
        result = _build_footer_elements(
            {"duration": 5},
            fields=[["elapsed"]],
            show_label=True,
        )
        assert "Elapsed" in result[1]["content"]

    def test_multi_row_fields(self) -> None:
        result = _build_footer_elements(
            {"duration": 5, "model": "gpt"},
            fields=[["elapsed"], ["model"]],
        )
        assert "\n" in result[1]["content"]

    def test_no_matching_fields(self) -> None:
        assert _build_footer_elements({}, fields=[["tokens"]]) == []


# --- 推理面板 ---


class TestBuildReasoningPanel:
    def test_without_elapsed(self) -> None:
        panel = _build_reasoning_panel("thinking content")
        assert "Thought" in panel["header"]["title"]["content"]
        assert not panel["expanded"]

    def test_with_elapsed(self) -> None:
        panel = _build_reasoning_panel("thoughts", elapsed_ms=5000)
        title = panel["header"]["title"]["content"]
        assert "5.0s" in title

    def test_expanded_true(self) -> None:
        panel = _build_reasoning_panel("text", expanded=True)
        assert panel["expanded"] is True

    def test_element_id_default_none(self) -> None:
        panel = _build_reasoning_panel("text")
        assert "element_id" not in panel

    def test_inner_markdown_has_element_id(self) -> None:
        panel = _build_reasoning_panel("text")
        inner = panel["elements"][0]
        assert inner["element_id"] == REASONING_TEXT_ELEMENT_ID

    def test_title_is_plain_text_grey(self) -> None:
        panel = _build_reasoning_panel("text")
        title = panel["header"]["title"]
        assert title["tag"] == "plain_text"
        assert title["text_color"] == "grey"
        assert title["text_size"] == "notation"

    def test_empty_text_shows_thinking_title(self) -> None:
        panel = _build_reasoning_panel(" ")
        assert "Thinking" in panel["header"]["title"]["content"]

    def test_with_content_shows_thought_title(self) -> None:
        panel = _build_reasoning_panel("reasoning here")
        assert "Thought" in panel["header"]["title"]["content"]
        assert "Thinking" not in panel["header"]["title"]["content"]


# --- 数字格式化 ---


class TestCompact:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (42, "42"),
            (1_500, "1.5K"),
            (2_500_000, "2.5M"),
            (1_000, "1.0K"),
            (250_000_000, "250M"),
        ],
    )
    def test_compacts_numbers(self, value: int, expected: str) -> None:
        assert _compact(value) == expected


class TestFormatElapsed:
    @pytest.mark.parametrize(
        ("milliseconds", "expected"),
        [(3_500, "3.5s"), (125_000, "2m 5s"), (60_000, "1m 0s")],
    )
    def test_formats_elapsed_time(self, milliseconds: float, expected: str) -> None:
        assert _format_elapsed(milliseconds) == expected


# --- 工具函数 ---


class TestEscapeMd:
    def test_escapes_special_chars(self) -> None:
        result = _escape_md("a`b*c{d}e[f]g<h>i")
        assert "\\" in result

    def test_plain_text_unchanged(self) -> None:
        assert _escape_md("hello world") == "hello world"


class TestLongestBacktickRun:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [("no backticks", 0), ("a `b` c", 1), ("```code```", 3)],
    )
    def test_finds_longest_run(self, text: str, expected: int) -> None:
        assert _longest_backtick_run(text) == expected


# --- 完整卡片构建 ---


class TestBuildStreamingCardV2:
    def test_structure(self) -> None:
        card = build_streaming_card_v2()
        assert card["schema"] == "2.0"
        assert card["config"]["streaming_mode"] is True
        assert [e["element_id"] for e in card["body"]["elements"]] == ["loading_icon"]

    def test_width_mode_default(self) -> None:
        card = build_streaming_card_v2()
        assert card["config"]["width_mode"] == "default"

    def test_width_mode_custom(self) -> None:
        card = build_streaming_card_v2(width_mode="compact")
        assert card["config"]["width_mode"] == "compact"


# --- 分段完成态卡片 ---


def _seg(seg_type: str, text: str = "", **kwargs: int | float) -> Segment:
    """创建测试用 Segment mock."""
    seg = Segment(seg_type, f"{seg_type}_0")
    seg.text = text
    if seg_type == "reasoning":
        seg.text_el_id = f"{seg_type}_0_text"
    seg.tool_offset = int(kwargs.get("tool_offset", 0))
    seg.tool_end_offset = int(kwargs.get("tool_end_offset", 0))
    seg.elapsed_ms = float(kwargs.get("elapsed_ms", 0.0))
    seg.start_time = float(kwargs.get("start_time", 0.0))
    seg.created = True
    seg.dirty = False
    return seg


class TestBuildSegmentCompleteCard:
    def test_empty_segments_and_skipped_reasoning(self) -> None:
        """空 segments 渲染 Done；空 reasoning 被跳过."""
        card = build_complete_card(segments=[], all_tool_steps=[])
        assert card["schema"] == "2.0"
        assert any("Done" in str(e) or "完成" in str(e) for e in card["body"]["elements"])

        card2 = build_complete_card(segments=[_seg("reasoning", "")], all_tool_steps=[])
        assert any("Done" in str(e) or "完成" in str(e) for e in card2["body"]["elements"])

    def test_answer_only_no_done(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hello world")],
            all_tool_steps=[],
        )
        elements = card["body"]["elements"]
        assert any("hello world" in str(e) for e in elements)
        assert not any("Done" in str(e) for e in elements)

    def test_reasoning_before_answer(self) -> None:
        card = build_complete_card(
            segments=[_seg("reasoning", "think"), _seg("answer", "reply")],
            all_tool_steps=[],
        )
        contents = [str(e) for e in card["body"]["elements"]]
        r_idx = next(i for i, c in enumerate(contents) if "think" in c)
        a_idx = next(i for i, c in enumerate(contents) if "reply" in c)
        assert r_idx < a_idx

    def test_tool_segment_uses_steps_slice(self) -> None:
        steps = [_STEP_RUNNING, _STEP_SUCCESS, _STEP_RUNNING]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=1, tool_end_offset=3)],
            all_tool_steps=steps,
        )
        tool_elements = [e for e in card["body"]["elements"] if e.get("tag") == "collapsible_panel"]
        assert len(tool_elements) == 1
        assert len(tool_elements[0].get("elements", [])) == 2  # steps[1:3]

    def test_three_round_ordering(self) -> None:
        card = build_complete_card(
            segments=[
                _seg("reasoning", "r1"),
                _seg("answer", "a1"),
                _seg("tool", tool_offset=0, tool_end_offset=2),
                _seg("reasoning", "r2"),
                _seg("answer", "a2"),
            ],
            all_tool_steps=[_STEP_SUCCESS, _STEP_RUNNING],
        )
        contents = [str(e) for e in card["body"]["elements"]]
        r1 = next(i for i, c in enumerate(contents) if "r1" in c)
        a1 = next(i for i, c in enumerate(contents) if "a1" in c)
        r2 = next(i for i, c in enumerate(contents) if "r2" in c)
        a2 = next(i for i, c in enumerate(contents) if "a2" in c)
        assert r1 < a1 < r2 < a2

    def test_tool_end_offset_zero_uses_all_steps(self) -> None:
        steps = [_STEP_SUCCESS, _STEP_RUNNING]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=0)],
            all_tool_steps=steps,
        )
        inner = next(e for e in card["body"]["elements"] if e.get("tag") == "collapsible_panel")["elements"]
        assert len(inner) == 2

    def test_complete_card_width_mode_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
        )
        assert card["config"]["width_mode"] == "default"

    def test_complete_card_width_mode_custom(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            width_mode="fill",
        )
        assert card["config"]["width_mode"] == "fill"

    def test_tool_empty_steps_skipped(self) -> None:
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=5, tool_end_offset=5)],
            all_tool_steps=[_STEP_SUCCESS],
        )
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_show_tool_use_false_hides_tool_panel(self) -> None:
        """show_tool_use=False → TOOL segment rendered as nothing (无工具面板)."""
        steps = [_STEP_RUNNING, _STEP_SUCCESS]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=2), _seg("answer", "hello")],
            all_tool_steps=steps,
            show_tool_use=False,
        )
        # 无 collapsible_panel（工具面板）
        assert not any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])
        # 但 answer 依然在
        assert any(e.get("tag") == "markdown" and "hello" in str(e.get("content", ""))
                   for e in card["body"]["elements"])

    def test_show_tool_use_true_default_shows_panel(self) -> None:
        """show_tool_use 默认 True → 工具面板保留（向后兼容）."""
        steps = [_STEP_RUNNING, _STEP_SUCCESS]
        card = build_complete_card(
            segments=[_seg("tool", tool_offset=0, tool_end_offset=2)],
            all_tool_steps=steps,
        )
        assert any(e.get("tag") == "collapsible_panel" for e in card["body"]["elements"])

    def test_summary_truncated_from_last_answer(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "short"), _seg("answer", "x" * 200)],
            all_tool_steps=[],
        )
        summary = card["config"].get("summary", {}).get("content", "")
        assert len(summary) <= 120


class TestBuildStaticCard:
    def test_basic_card_structure(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("Hello **world**")
        assert card["schema"] == "2.0"
        assert card["body"]["elements"][0]["tag"] == "markdown"
        assert "Hello **world**" in card["body"]["elements"][0]["content"]

    def test_summary_from_content(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("Line 1\nLine 2\n" + "x" * 200)
        summary = card["config"]["summary"]["content"]
        assert summary.startswith("Line 1 Line 2")
        assert len(summary) <= 120

    def test_empty_content(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        card = build_static_card("")
        assert card["body"]["elements"] == []

    def test_table_content_preserved(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        content = "| A | B |\n|---|---|\n| 1 | 2 |"
        card = build_static_card(content)
        assert "| A | B |" in card["body"]["elements"][0]["content"]

    def test_no_header(self) -> None:
        from hermes_lark_streaming.cardkit.builder import build_static_card

        assert "header" not in build_static_card("Hello")


# --- Header ---


class TestBuildHeader:
    @pytest.mark.parametrize(
        ("status", "template", "title"),
        [
            ("streaming", "blue", "Processing"),
            ("completed", "green", "Completed"),
            ("error", "red", "Error"),
            ("stopped", "red", "Stopped"),
            ("unknown", "green", "Completed"),
        ],
    )
    def test_status_header(self, status: str, template: str, title: str) -> None:
        header = _build_header(status)
        assert header is not None
        assert header["template"] == template
        assert title in header["title"]["content"]

    def test_title_has_i18n(self) -> None:
        header = _build_header("streaming")
        assert "i18n_content" in header["title"]
        assert "zh_cn" in header["title"]["i18n_content"]
        assert "en_us" in header["title"]["i18n_content"]

class TestStreamingCardHeader:
    def test_header_absent_by_default(self) -> None:
        card = build_streaming_card_v2()
        assert "header" not in card

    def test_header_present_when_enabled(self) -> None:
        card = build_streaming_card_v2(header_enabled=True)
        assert "header" in card
        assert card["header"]["template"] == "blue"


class TestCompleteCardHeader:
    def test_completed_has_green_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "green"

    def test_aborted_has_red_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            is_aborted=True,
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "red"

    def test_error_has_red_header(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            is_error=True,
            header_enabled=True,
        )
        assert "header" in card
        assert card["header"]["template"] == "red"
        assert "Error" in card["header"]["title"]["content"]

    def test_header_disabled(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            header_enabled=False,
        )
        assert "header" not in card


class TestCompleteCardFooter:
    def test_footer_present_by_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
        )
        tags = [e.get("tag") for e in card["body"]["elements"]]
        assert "hr" in tags

    def test_footer_disabled(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "hi")],
            all_tool_steps=[],
            footer_enabled=False,
        )
        tags = [e.get("tag") for e in card["body"]["elements"]]
        assert "hr" not in tags


class TestConclusionHeader:
    def _title(self, segments: list[Segment], **kw: object) -> str:
        card = build_complete_card(
            segments=segments, all_tool_steps=[], header_enabled=True,
            header_title="conclusion", **kw,  # type: ignore[arg-type]
        )
        return str(card["header"]["title"]["content"])

    def test_first_line_of_final_answer(self) -> None:
        segs = [
            _seg("answer", "Checking the branches now."),
            _seg("tool"),
            _seg("answer", "## **Merged** `feat/x` into [dev-pre](http://x)\n\n- details"),
        ]
        assert self._title(segs) == "✅ Merged feat/x into dev-pre"

    def test_long_line_cut_at_sentence(self) -> None:
        text = "Done: the feature branch is merged and pushed. " + "More words " * 20
        assert self._title([_seg("answer", text)]) == "✅ Done: the feature branch is merged and pushed."

    def test_long_line_without_sentence_truncated(self) -> None:
        title = self._title([_seg("answer", "word " * 40)])
        assert title.endswith("…") and len(title) <= 82

    def test_skips_code_and_tables(self) -> None:
        segs = [_seg("answer", "```bash\nls\n```\n| a | b |\n---\nReal line here")]
        assert self._title(segs) == "✅ Real line here"

    def test_falls_back_without_answer(self) -> None:
        assert "Completed" in self._title([_seg("tool")], done_placeholder=False)

    def test_error_keeps_status(self) -> None:
        assert "Error" in self._title([_seg("answer", "Something")], is_error=True)

    def test_default_keeps_completed(self) -> None:
        card = build_complete_card(segments=[_seg("answer", "Hi")], all_tool_steps=[], header_enabled=True)
        assert "Completed" in card["header"]["title"]["content"]


class TestToolDisplayCurrent:
    def test_line_shows_running_step_then_count(self) -> None:
        from hermes_lark_streaming.cardkit import builder as b
        from hermes_lark_streaming.streaming.segment_helper import build_tool_update_action
        running = [{"title": "Terminal", "status": "success"}, {"title": "Read file", "status": "running"}]
        assert "Read file…" in b._build_tool_line(running)["content"]
        assert "2 steps" in b._build_tool_line([{"title": "T", "status": "success"}] * 2)["content"]
        old, b.TOOL_DISPLAY = b.TOOL_DISPLAY, "current"
        try:
            act = build_tool_update_action(element_id="x", steps=running)
            assert act["params"]["partial_element"] == {"content": b._tool_line_text(running)}
        finally:
            b.TOOL_DISPLAY = old


class TestToolDisplayTerminal:
    def test_last_three_commands_status_and_update_target(self) -> None:
        from hermes_lark_streaming.cardkit import builder as b
        from hermes_lark_streaming.streaming import segment_helper as h
        steps = [{"title": "Terminal", "detail": f"echo {i}", "status": "success"} for i in range(4)]
        steps.append({"title": "Terminal", "detail": "go test ./internal/x/ -count=1", "status": "running"})
        text = b._terminal_text(steps)  # type: ignore[arg-type]
        assert "echo 0" not in text and "echo 1" not in text and "echo 3" in text
        assert "❯" in text and "step 5 · Terminal…" in text
        old, b.TOOL_DISPLAY = b.TOOL_DISPLAY, "terminal"
        try:
            act = h.build_tool_update_action(element_id="tools_3", steps=steps)  # type: ignore[arg-type]
            assert act["params"]["element_id"] == "tools_3_t"
            assert h.estimate_tool_elements(0, 5, steps) == 5  # type: ignore[arg-type]
            block = b._build_terminal(steps, "tools_3")  # type: ignore[arg-type]
            assert block["element_id"] == "tools_3" and block["background_style"] == "t_bg"
        finally:
            b.TOOL_DISPLAY = old


class TestCompactWork:
    def test_one_reasoning_panel_one_tool_line_notes_folded(self) -> None:
        from hermes_lark_streaming.streaming import segments as sg
        old, sg.COMPACT = sg.COMPACT, True
        try:
            st = sg.SegmentState()
            st.on_reasoning_delta("think 1")
            st.on_answer_delta("Now checking the code.")
            st.on_tool_event(1)
            st.on_reasoning_delta(" think 2")
            st.on_answer_delta("Next step.")
            st.on_tool_event(2)
            st.on_tool_event(3)
            st.on_answer_delta("Final answer")
            kinds = [s.type for s in st.segments if s.type != sg.SegmentType.ANSWER or s.text]
            assert kinds == [sg.SegmentType.REASONING, sg.SegmentType.TOOL, sg.SegmentType.ANSWER]
            r = st.segments[0].text
            assert "think 1" in r and "think 2" in r and "Now checking the code." in r and "Next step." in r
            assert st.segments[-1].text == "Final answer"
        finally:
            sg.COMPACT = old


class TestVerdictHeader:
    def _card(self, segments: list[Segment], **kw: object) -> dict:
        return build_complete_card(
            segments=segments, all_tool_steps=[], header_enabled=True, footer_enabled=False,
            header_title="verdict", **kw,  # type: ignore[arg-type]
        )

    def _body(self, card: dict) -> str:
        return "\n".join(str(e.get("content", "")) for e in card["body"]["elements"])

    def test_mark_sets_title_colour_and_leaves_body(self) -> None:
        card = self._card([
            _seg("answer", "Looking."), _seg("tool"),
            _seg("answer", "⚠️ **Root cause:** ByteMock timed out\n\n**ByteMock** returned 504 after 60 s."),
        ])
        assert card["header"]["title"]["content"] == "⚠️ Root cause: ByteMock timed out"
        assert card["header"]["template"] == "orange"
        body = self._body(card)
        assert "Root cause" not in body and "504 after 60 s" in body

    def test_long_verdict_split_not_cut(self) -> None:
        line = ("✅ Yes, if the 3% is from the week before (Thu Nov 27 and Fri Nov 28), it was the data "
                "problem: the \"GDPR permission denied\" failure left only one morning of orders")
        card = self._card([_seg("answer", line + "\n\nMore detail.")])
        title = card["header"]["title"]["content"]
        assert "…" not in title and title.endswith("it was the data problem")
        body = self._body(card)
        assert body.lstrip().startswith("The \"GDPR permission denied\" failure") and "More detail." in body

    def test_long_verdict_without_break_kept_whole(self) -> None:
        line = "✅ " + "word" * 30
        assert self._card([_seg("answer", line + "\nbody")])["header"]["title"]["content"] == line

    def test_each_mark_colour(self) -> None:
        for mark, color in (("✅", "green"), ("⏳", "blue"), ("❌", "red")):
            assert self._card([_seg("answer", f"{mark} Title\nbody")])["header"]["template"] == color

    def test_unmarked_falls_back_to_conclusion(self) -> None:
        card = self._card([_seg("answer", "Merged feat/x\nbody")])
        assert card["header"]["title"]["content"] == "✅ Merged feat/x"
        assert card["header"]["template"] == "green"
        assert "Merged feat/x" in self._body(card)

    def test_error_keeps_status(self) -> None:
        card = self._card([_seg("answer", "✅ Done\nbody")], is_error=True)
        assert card["header"]["template"] == "red"
        assert "✅ Done" in self._body(card)


class TestFoldDetails:
    def _elements(self, text: str, **kw: object) -> list[dict]:
        card = build_complete_card(
            segments=[_seg("answer", text)], all_tool_steps=[], footer_enabled=False,
            fold_details=True, **kw,  # type: ignore[arg-type]
        )
        return list(card["body"]["elements"])

    def test_bold_heading_folds_the_rest(self) -> None:
        els = self._elements("Short verdict.\n\n**Evidence and what to do**\n- logid 123\n- next step")
        assert [e["tag"] for e in els] == ["markdown", "collapsible_panel"]
        assert "logid" not in els[0]["content"]
        panel = els[1]
        assert panel["expanded"] is False
        assert "Evidence and what to do" in panel["header"]["title"]["content"]
        assert "logid 123" in panel["elements"][0]["content"]

    def test_hash_heading_and_details_word(self) -> None:
        els = self._elements("Verdict.\n## Details\nmore")
        assert els[-1]["tag"] == "collapsible_panel"

    def test_inline_mention_does_not_fold(self) -> None:
        els = self._elements("See the **Details** tab for more.\nEvidence: logid 1")
        assert [e["tag"] for e in els] == ["markdown"]

    def test_off_by_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", "V.\n**Details**\nx")], all_tool_steps=[], footer_enabled=False,
        )
        assert [e["tag"] for e in card["body"]["elements"]] == ["markdown"]


class TestMaxVisibleChars:
    PARA = "word " * 60  # 300 chars

    def _elements(self, text: str, limit: int = 900, **kw: object) -> list[dict]:
        card = build_complete_card(
            segments=[_seg("answer", text)], all_tool_steps=[], footer_enabled=False,
            fold_details=True, max_visible_chars=limit, **kw,  # type: ignore[arg-type]
        )
        return list(card["body"]["elements"])

    def _long(self) -> str:
        blocks = [f"**Key fact {i}.** {self.PARA}".strip() for i in range(6)]
        return "\n\n".join([*blocks, "**Decision for you**\nSay go and I will ship it."])

    def test_short_answer_untouched(self) -> None:
        els = self._elements("Short.\n\nStill short.")
        assert [e["tag"] for e in els] == ["markdown"]

    def test_middle_folds_and_decision_stays_visible(self) -> None:
        els = self._elements(self._long())
        assert [e["tag"] for e in els] == ["markdown", "collapsible_panel", "markdown"]
        assert len(els[0]["content"]) <= 900 and "Key fact 0" in els[0]["content"]
        assert els[1]["expanded"] is False and "More detail" in els[1]["header"]["title"]["content"]
        assert "Key fact 5" in els[1]["elements"][0]["content"]
        assert "Say go" in els[2]["content"]

    def test_nothing_is_lost(self) -> None:
        text = self._long()
        els = self._elements(text)
        shown = els[0]["content"] + els[1]["elements"][0]["content"] + els[2]["content"]
        for i in range(6):
            assert f"Key fact {i}" in shown
        assert shown.count("word") == text.count("word")

    def test_code_fence_is_never_split_and_not_counted(self) -> None:
        fence = "```html\n" + ("<div>x</div>\n\n" * 200) + "```"
        els = self._elements(f"Intro.\n\n{fence}\n\nOutro.")
        assert all(e["tag"] != "collapsible_panel" for e in els)

    def test_evidence_fold_still_last(self) -> None:
        els = self._elements(self._long() + "\n\n**Evidence**\n- logid 1")
        assert [e["tag"] for e in els] == ["markdown", "collapsible_panel", "markdown", "collapsible_panel"]
        assert "Evidence" in els[3]["header"]["title"]["content"]

    def test_single_block_wall_is_left_alone(self) -> None:
        els = self._elements("x" * 3000)
        assert all(e["tag"] == "markdown" for e in els)

    def test_off_by_default(self) -> None:
        card = build_complete_card(
            segments=[_seg("answer", self._long())], all_tool_steps=[], footer_enabled=False,
        )
        assert all(e["tag"] == "markdown" for e in card["body"]["elements"])


class TestLatestThought:
    def test_picks_last_complete_sentence(self) -> None:
        from hermes_lark_streaming.streaming.segments import latest_thought
        assert latest_thought("First idea.\n\nNow checking the branch. Then I merge") == "Now checking the branch."
        assert latest_thought("**Checking which branch PRE runs.**") == "Checking which branch PRE runs."
        assert latest_thought("") == ""
        assert len(latest_thought("x" * 300)) <= 90


class TestVerdictLinks:
    def test_header_link_moves_to_body(self) -> None:
        from hermes_lark_streaming.cardkit.builder import _verdict
        from hermes_lark_streaming.streaming.segments import Segment, SegmentType
        s = Segment(SegmentType.ANSWER, "answer_0")
        s.text = "✅ The MR is ready: [!3517](https://code.byted.org/x/merge_requests/3517), into pre-release.\n\nBody."
        title, _, _, rest = _verdict([s])
        assert "](" not in title and "!3517" in title
        assert rest.startswith("🔗 [!3517](https://code.byted.org/x/merge_requests/3517)") and "Body." in rest
