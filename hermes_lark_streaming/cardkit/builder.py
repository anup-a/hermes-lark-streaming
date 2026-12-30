"""CardKit v2.0 卡片构建器 — i18n、元素构建、卡片组装."""

from __future__ import annotations

import re
from typing import Any

from ..streaming.segments import Segment, SegmentType
from ..streaming.tooluse import ToolDisplayStep
from .i18n import _LOCALES, _T, _i18n, _t
from .markdown import (
    _downgrade_tables,
    _split_long_text,
    optimize_markdown_style,
)

STREAMING_ELEMENT_ID = "streaming_content"
REASONING_TEXT_ELEMENT_ID = "reasoning_text"
TOOL_PANEL_ELEMENT_ID = "tool_panel"
_LOADING_ELEMENT_ID = "loading_icon"
_LOADING_IMG_KEY = "img_v3_02vb_496bec09-4b43-4773-ad6b-0cdd103cd2bg"


def _collapsible_panel(
    *,
    expanded: bool,
    title_el: dict,
    elements: list[dict],
    vertical_spacing: str = "4px",
    icon_position: str = "right",
) -> dict:
    icon_el = {
        "tag": "standard_icon",
        "token": "down-small-ccm_outlined",
        "size": "16px 16px",
    }
    if icon_position == "right":
        icon_el["color"] = "grey"
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": title_el,
            "vertical_align": "center",
            "icon": icon_el,
            "icon_position": icon_position,
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": vertical_spacing,
        "padding": "8px 8px 8px 8px",
        "elements": elements,
    }


def _streaming_element(
    content: str = "",
    *,
    element_id: str = STREAMING_ELEMENT_ID,
    text_size: str = "normal_v2",
) -> dict:
    return {
        "tag": "markdown",
        "content": content,
        "text_align": "left",
        "text_size": text_size,
        "margin": "0px 0px 0px 0px",
        "element_id": element_id,
    }


_HEADER_STATES: dict[str, dict[str, str]] = {
    "streaming": {"template": "blue", "i18n_key": "processing_prefix"},
    "completed": {"template": "green", "i18n_key": "status_completed"},
    "error": {"template": "red", "i18n_key": "status_error"},
    "stopped": {"template": "red", "i18n_key": "status_stopped"},
}


def _build_header(status: str, conclusion: str = "", template: str = "") -> dict[str, Any]:
    """构建卡片级 header — 流式蓝 / 完成绿 / 停止红；完成态可用正文结论替换「已完成」.

    template 非空时（verdict 模式）标题按原样使用，颜色取 template.
    """
    cfg = _HEADER_STATES.get(status, _HEADER_STATES["completed"])
    en_text, zh_text = _T[cfg["i18n_key"]]
    color = cfg["template"]
    if status == "completed" and conclusion:
        en_text = zh_text = conclusion if template else f"✅ {conclusion}"
        color = template or color
    return {
        "title": {
            "tag": "plain_text",
            "content": en_text,
            "i18n_content": _i18n(en_text, zh_text),
        },
        "template": color,
    }


_CONCLUSION_MAX = 80
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_TAG_RE = re.compile(r"<[^>]+>")
_LEAD_RE = re.compile(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+")


# verdict 模式：正文第一行以状态标记开头时，该行变成 header 标题并从正文移除，标记决定颜色
_VERDICT_MARKS: tuple[tuple[str, str], ...] = (
    ("✅", "green"), ("⏳", "blue"), ("⚠️", "orange"), ("⚠", "orange"), ("❌", "red"),
)
_VERDICT_MAX = 100
# fold_details：正文里单独一行的「Details / Evidence… / How I checked…」标题（# 或 ** 包裹）之后的内容折叠
_DETAILS_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+(?:\*\*)?|\*\*)((?:Details|Evidence|How I checked)[^*\n]{0,60}?)(?:\*\*)?:?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)


def _final_answers(segments: list[Segment]) -> list[Segment]:
    """最后一个 reasoning/tool 之后的连续 ANSWER 段."""
    final: list[Segment] = []
    for seg in segments:
        if seg.type == SegmentType.ANSWER:
            if seg.text:
                final.append(seg)
        elif seg.type in (SegmentType.REASONING, SegmentType.TOOL):
            final = []
    return final


def _verdict(segments: list[Segment]) -> tuple[str, str, Segment | None, str]:
    """返回 (标题, 颜色, 所在段, 去掉该行后的段文本)；第一行没有状态标记时返回空标题."""
    final = _final_answers(segments)
    if not final:
        return "", "", None, ""
    seg = final[0]
    lines = (seg.text or "").split("\n")
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        bare = _LEAD_RE.sub("", line).replace("**", "").replace("__", "").strip()
        for mark, color in _VERDICT_MARKS:
            if bare.startswith(mark):
                title = _TAG_RE.sub("", _MD_LINK_RE.sub(r"\1", bare[len(mark):]))
                title = title.replace("`", "").strip().rstrip(":").strip()
                if not title:
                    return "", "", None, ""
                rest = "\n".join(lines[i + 1:]).lstrip("\n")
                # 标题里的链接点不动（Anup 2026-12-16）：标题只留文字，链接挪到正文第一行
                links = [m.group(0) for m in _MD_LINK_RE.finditer(bare[len(mark):]) if not m.group(0).startswith("!")]
                if links:
                    rest = "🔗 " + " · ".join(links) + ("\n\n" + rest if rest else "")
                if len(title) > _VERDICT_MAX:
                    # 不截断丢字：在最后一个分句处切开，剩下的半句挪到正文开头；找不到分句就整行保留
                    cut = max(title.rfind(sep, 0, _VERDICT_MAX) for sep in (": ", ". ", "; ", ", "))
                    if cut > 20:
                        tail = title[cut + 1:].strip()
                        title = title[:cut].rstrip()
                        rest = f"{tail[:1].upper()}{tail[1:]}\n\n{rest}" if rest else tail[:1].upper() + tail[1:]
                return f"{mark} {title}", color, seg, rest
        return "", "", None, ""
    return "", "", None, ""


def _fold_details(content: str) -> tuple[str, str, str]:
    """拆出折叠区：返回 (前文, 折叠标题, 折叠内容)；没有标题行或折叠内容为空时标题为空."""
    m = _DETAILS_RE.search(content)
    if not m:
        return content, "", ""
    body = content[m.end():].strip("\n")
    if not body.strip():
        return content, "", ""
    return content[: m.start()].rstrip(), m.group(1).strip(), body


# max_visible_chars：正文（Evidence 折叠之前）超过上限时，把中段折进「More detail」面板。
# 只在空行后的块边界切（不切代码围栏、不切缩进续行）；结尾一节（决定 / 下一步）保持可见。
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FENCED_BLOCK_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", re.MULTILINE | re.DOTALL)
_LABEL_LINE_RE = re.compile(r"^(?:#{1,6}[ \t]+\S.*|\*\*[^*\n]{1,80}\*\*:?)[ \t]*$")
_FOLD_TAIL_SECTION_MAX = 500
_FOLD_TAIL_BLOCK_MAX = 300
_FOLD_MIN_MIDDLE = 200
_FOLD_LONG_TITLE = "More detail"


def _visible_len(text: str) -> int:
    """可见字数：代码围栏（含渲染成图片的 html 块）不计."""
    return len(_FENCED_BLOCK_RE.sub("", text).strip())


def _block_starts(text: str) -> list[int]:
    """空行之后、围栏之外、非缩进行的起始偏移."""
    cuts: list[int] = []
    offset, fence, prev_blank = 0, "", False
    for line in text.splitlines(keepends=True):
        m = _FENCE_RE.match(line)
        if not fence and offset and prev_blank and line.strip() and not line.startswith((" ", "\t")):
            cuts.append(offset)
        if m:
            if not fence:
                fence = m.group(1)[0]
            elif m.group(1)[0] == fence and not line[m.end():].strip():
                fence = ""
        prev_blank = not line.strip()
        offset += len(line)
    return cuts


def _fold_long(text: str, limit: int) -> tuple[str, str, str]:
    """返回 (可见开头, 折叠中段, 可见结尾)；不需要或无法安全折叠时中段为空."""
    if limit <= 0 or _visible_len(text) <= limit:
        return text, "", ""
    cuts = _block_starts(text)
    if not cuts:
        return text, "", ""
    head_cut = max((c for c in cuts if _visible_len(text[:c]) <= limit), default=cuts[0])
    tail_cut = len(text)
    later = [c for c in cuts if c > head_cut]
    sections = [c for c in later if _LABEL_LINE_RE.match(text[c:].split("\n", 1)[0])]
    if sections and len(text) - sections[-1] <= _FOLD_TAIL_SECTION_MAX:
        tail_cut = sections[-1]
    elif later and len(text) - later[-1] <= _FOLD_TAIL_BLOCK_MAX:
        tail_cut = later[-1]
    middle = text[head_cut:tail_cut].strip("\n")
    if _visible_len(middle) < _FOLD_MIN_MIDDLE:
        return text, "", ""
    return text[:head_cut].rstrip(), middle, text[tail_cut:].strip("\n")


def _build_details_panel(title: str, content: str, text_size: str) -> dict:
    return _collapsible_panel(
        expanded=False,
        title_el={
            "tag": "markdown",
            "content": f"**{title}**",
            "text_size": text_size,
        },
        elements=[{"tag": "markdown", "content": chunk, "text_size": text_size}
                  for chunk in _split_long_text(content)],
        vertical_spacing="8px",
    )


def _conclusion(segments: list[Segment]) -> str:
    """最终正文（最后一段连续 ANSWER）的第一行有效文字，去掉 Markdown，用作 header 标题."""
    final: list[str] = []
    for seg in segments:
        if seg.type == SegmentType.ANSWER:
            if seg.text:
                final.append(seg.text)
        elif seg.type in (SegmentType.REASONING, SegmentType.TOOL):
            final = []
    in_fence = False
    for raw in "\n".join(final).splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line or line.startswith("|") or set(line) <= set("-*_= "):
            continue
        line = _TAG_RE.sub("", _MD_LINK_RE.sub(r"\1", line))
        line = _LEAD_RE.sub("", line).replace("**", "").replace("__", "").replace("`", "").strip()
        line = line.rstrip(":").strip()
        if not line or line == "NO_REPLY":
            continue
        if len(line) > _CONCLUSION_MAX:
            cut = line.find(". ", 20, _CONCLUSION_MAX)
            line = line[: cut + 1] if cut > 0 else line[: _CONCLUSION_MAX - 1].rstrip() + "…"
        return line
    return ""


# card.loader_img_key：用一张动图（如贪吃蛇）替代默认的三点加载图标
LOADER_IMG_KEY = ""


def _loading_element() -> dict:
    if LOADER_IMG_KEY:
        return {
            "tag": "img", "img_key": LOADER_IMG_KEY, "size": "stretch", "scale_type": "crop_center",
            "transparent": True, "alt": {"tag": "plain_text", "content": "working"},
            "element_id": _LOADING_ELEMENT_ID,
        }
    return {
        "tag": "markdown",
        "content": " ",
        "icon": {
            "tag": "custom_icon",
            "img_key": _LOADING_IMG_KEY,
            "size": "16px 16px",
        },
        "element_id": _LOADING_ELEMENT_ID,
    }


# card.tool_display: "panel"（默认，可折叠工具面板）| "current"（只一行：正在跑的那一步）
TOOL_DISPLAY = "panel"


def _tool_line_text(steps: list[ToolDisplayStep]) -> str:
    if steps and steps[-1].get("status", "running") == "running":
        now = str(steps[-1].get("title") or steps[-1].get("name") or "tool")[:60]
        return f"<font color='grey'>🛠️ {_escape_md(now)}…</font>"
    n = len(steps)
    return f"<font color='grey'>🛠️ {n} step{'s' if n != 1 else ''}</font>"


def _build_tool_line(steps: list[ToolDisplayStep], element_id: str | None = None) -> dict:
    """tool_display=current：工具调用只占一行，显示当前那一步，完成后只剩步数."""
    el: dict = {"tag": "markdown", "content": _tool_line_text(steps), "text_size": "notation"}
    if element_id:
        el["element_id"] = element_id
    return el


# tool_display=terminal：One Dark / One Light 终端块，显示最近 3 条命令 + 状态行（随卡片主题切换）
_TERM_LIGHT = {"bg": "243,244,246", "fg": "56,58,66", "dim": "160,161,167", "green": "80,161,79", "blue": "64,120,242",
               "purple": "166,38,164", "yellow": "193,132,1", "red": "228,86,73", "cyan": "1,132,188"}
_TERM_DARK = {"bg": "40,44,52", "fg": "171,178,191", "dim": "92,99,112", "green": "152,195,121", "blue": "97,175,239",
              "purple": "198,120,221", "yellow": "229,192,123", "red": "224,108,117", "cyan": "86,182,194"}
TERM_STYLE = {"color": {f"t_{k}": {"light_mode": f"rgba({_TERM_LIGHT[k]},1)", "dark_mode": f"rgba({_TERM_DARK[k]},1)"}
                        for k in _TERM_LIGHT}}


def _tf(color: str, text: str) -> str:
    return f"<font color='t_{color}'>{text}</font>"


def _term_cmd(step: ToolDisplayStep) -> str:
    cmd = " ".join(str(step.get("detail") or step.get("title") or step.get("name") or "tool").split())
    return cmd[:110] + ("…" if len(cmd) > 110 else "")


def _term_paint(cmd: str) -> str:
    parts = _escape_md(cmd).split(" ")
    out = [_tf("blue", parts[0])]
    for p in parts[1:]:
        if p.startswith("-"):
            out.append(_tf("purple", p))
        elif p[:1] in ("'", '"'):
            out.append(_tf("green", p))
        elif "/" in p or "." in p:
            out.append(_tf("yellow", p))
        else:
            out.append(_tf("fg", p))
    return " ".join(out)


def _terminal_text(steps: list[ToolDisplayStep]) -> str:
    lines = []
    for st in steps[-3:]:
        status = st.get("status", "running")
        if status == "running":
            lines.append(_tf("green", "❯ ") + _term_paint(_term_cmd(st)))
        elif status == "error":
            lines.append(_tf("red", "✗ " + _escape_md(_term_cmd(st))))
        else:
            lines.append(_tf("dim", "✓ " + _escape_md(_term_cmd(st))))
    n = len(steps)
    running = bool(steps) and steps[-1].get("status", "running") == "running"
    status = f"step {n} · {steps[-1].get('title') or steps[-1].get('name') or 'tool'}…" if running \
        else f"{n} step{'s' if n != 1 else ''}"
    return "\n".join(lines + [_tf("cyan", _escape_md(status))])


def _build_terminal(steps: list[ToolDisplayStep], element_id: str | None = None) -> dict:
    bar = _tf("red", "●") + " " + _tf("yellow", "●") + " " + _tf("green", "●") + "   " + _tf("dim", "zex")
    text: dict = {"tag": "markdown", "text_size": "notation", "content": _terminal_text(steps)}
    block: dict = {"tag": "column_set", "background_style": "t_bg", "columns": [{
        "tag": "column", "padding": "10px 14px 12px 14px", "vertical_spacing": "6px", "elements": [
            {"tag": "markdown", "text_size": "notation", "content": bar}, {"tag": "hr", "margin": "0px"}, text]}]}
    if element_id:
        block["element_id"] = element_id
        text["element_id"] = f"{element_id}_t"
    return block


def _build_tool_compact(steps: list[ToolDisplayStep], element_id: str | None = None) -> dict:
    return _build_terminal(steps, element_id) if TOOL_DISPLAY == "terminal" else _build_tool_line(steps, element_id)


def _build_tool_panel(
    steps: list[ToolDisplayStep],
    elapsed_ms: float = 0,
    *,
    expanded: bool = True,
    element_id: str | None = TOOL_PANEL_ELEMENT_ID,
) -> dict:
    en_t, zh_t = _T["tool_use"]
    en_parts, zh_parts = [en_t], [zh_t]
    if steps:
        tpl_en, tpl_zh = _T["steps"]
        en_parts.append(tpl_en.format(len(steps), "s" if len(steps) > 1 else ""))
        zh_parts.append(tpl_zh.format(len(steps), ""))
    if elapsed_ms > 0:
        en_parts.append(f"({_format_elapsed(elapsed_ms)})")
        zh_parts.append(f"({_format_elapsed(elapsed_ms)})")
    if steps and steps[-1].get("status", "running") == "running":
        # 折叠时标题行显示正在跑的那一步，过程卡不用展开也能看到进度
        now = str(steps[-1].get("title") or steps[-1].get("name") or "tool")[:40]
        en_parts.append(f"{now}…")
        zh_parts.append(f"{now}…")

    children: list[dict] = []
    for s in steps:
        children.extend(_build_tool_step_elements(s))

    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": f"🛠️ {' · '.join(en_parts)}",
            "i18n_content": _i18n(f"🛠️ {' · '.join(en_parts)}", f"🛠️ {' · '.join(zh_parts)}"),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=children,
    )
    if element_id:
        panel["element_id"] = element_id
    return panel


def _build_tool_step_elements(step: ToolDisplayStep) -> list[dict]:
    elements: list[dict] = [_build_tool_step_title(step)]
    detail = _build_tool_step_detail(step)
    if detail:
        elements.append(detail)
    output = _build_tool_step_output(step)
    if output:
        elements.append(output)
    return elements


def _build_tool_step_title(step: ToolDisplayStep) -> dict:
    status = step.get("status", "running")
    status_info = _tool_status_info(status)
    title = step.get("title", step.get("name", "tool"))
    content = f"**{_escape_md(title)}** · <font color='{status_info['color']}'>{status_info['label']}</font>"
    return {
        "tag": "div",
        "icon": {
            "tag": "standard_icon",
            "token": step.get("icon", "tool_02"),
            "color": "grey",
        },
        "text": {
            "tag": "lark_md",
            "content": content,
            "text_size": "notation",
        },
    }


def _build_tool_step_detail(step: ToolDisplayStep) -> dict | None:
    detail = step.get("detail", "").strip()
    if not detail:
        return None
    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "plain_text",
            "content": detail,
            "text_color": "grey",
            "text_size": "notation",
        },
    }


def _build_tool_step_output(step: ToolDisplayStep) -> dict | None:
    error_block = step.get("error_block")
    result_block = step.get("result_block")

    lines: list[str] = []
    if error_block:
        lines.append("**Error**")
        lines.append(
            error_block.get("fenced")
            or _format_code_block(error_block.get("content", ""), error_block.get("language", "text"))
        )
    elif result_block:
        lines.append("**Result**")
        lines.append(
            result_block.get("fenced")
            or _format_code_block(result_block.get("content", ""), result_block.get("language", "json"))
        )

    if not lines:
        return None

    return {
        "tag": "div",
        "margin": "0px 0px 0px 22px",
        "text": {
            "tag": "lark_md",
            "content": "\n".join(lines),
            "text_size": "notation",
        },
    }


def _tool_status_info(status: str) -> dict[str, str]:
    return {
        "running": {"label": "Running", "color": "turquoise"},
        "success": {"label": "Succeeded", "color": "green"},
        "error": {"label": "Failed", "color": "red"},
    }.get(status, {"label": status.capitalize(), "color": "grey"})


def _format_code_block(content: str, language: str) -> str:
    normalized = content.replace("\r\n", "\n").strip()
    fence = "`" * max(3, _longest_backtick_run(normalized) + 1)
    return f"{fence}{language}\n{normalized}\n{fence}"


def _longest_backtick_run(value: str) -> int:
    matches = re.findall(r"`+", value)
    return max((len(m) for m in matches), default=0)


def _escape_md(value: str) -> str:
    return re.sub(r"([`*_{}\[\]<>])", r"\\\1", value.replace("\\", "\\\\"))


def _build_reasoning_panel(
    text: str, elapsed_ms: float = 0, *, expanded: bool = False, element_id: str | None = None,
    text_element_id: str | None = REASONING_TEXT_ELEMENT_ID,
) -> dict:
    if elapsed_ms > 0:
        d = _format_elapsed(elapsed_ms)
        en_label, zh_label = _T["thought_for"][0].format(d), _T["thought_for"][1].format(d)
    elif not text.strip():
        en_label, zh_label = _T["thinking_panel"]
    else:
        en_label, zh_label = _T["thought"]
    panel = _collapsible_panel(
        expanded=expanded,
        title_el={
            "tag": "plain_text",
            "content": f"💭 {en_label}",
            "i18n_content": _i18n(f"💭 {en_label}", f"💭 {zh_label}"),
            "text_color": "grey",
            "text_size": "notation",
        },
        elements=[{
            "tag": "markdown",
            "content": text,
            "text_size": "notation",
            **({"element_id": text_element_id} if text_element_id else {}),
        }],
        vertical_spacing="8px",
    )
    if element_id:
        panel["element_id"] = element_id
    return panel


def _build_footer_elements(
    footer_data: dict | None,
    is_error: bool = False,
    is_aborted: bool = False,
    fields: list[list[str]] | None = None,
    show_label: bool = False,
    text_size: str = "notation",
) -> list[dict]:
    if fields is None:
        fields = [["status", "elapsed", "context", "model"]]

    data = footer_data or {}
    en_lines: list[str] = []
    zh_lines: list[str] = []
    for row in fields:
        en_parts: list[str] = []
        zh_parts: list[str] = []
        for field in row:
            en, zh = _render_footer_field(field, data, is_error, is_aborted, show_label)
            if en:
                en_parts.append(en)
                if zh:
                    zh_parts.append(zh)
        if en_parts:
            en_lines.append(" · ".join(en_parts))
            zh_lines.append(" · ".join(zh_parts))

    if not en_lines:
        return []

    en_content = "\n".join(en_lines)
    zh_content = "\n".join(zh_lines)
    if is_error:
        en_content = f"<font color='red'>{en_content}</font>"
        zh_content = f"<font color='red'>{zh_content}</font>"

    return [
        {"tag": "hr"},
        {
            "tag": "markdown",
            "content": en_content,
            "i18n_content": _i18n(en_content, zh_content),
            "text_size": text_size,
        },
    ]


def _render_footer_field(
    name: str,
    data: dict,
    is_error: bool,
    is_aborted: bool,
    show_label: bool,
) -> tuple[str | None, str | None]:
    if name == "status":
        if is_error:
            return _T["status_error"]
        if is_aborted:
            return _T["status_stopped"]
        return _T["status_completed"]

    if name == "elapsed":
        duration = data.get("duration", 0)
        if isinstance(duration, (int, float)) and duration > 0:
            val = _format_elapsed(duration * 1000)
            if show_label:
                return _T["elapsed"][0].format(val), _T["elapsed"][1].format(val)
            return val, val
        return None, None

    if name == "model":
        v = data.get("model") or None
        return v, v

    if name == "context":
        used = data.get("prompt_tokens")
        if type(used) is not int or used < 0:
            return None, None
        maximum = data.get("context_length")
        if type(maximum) is not int or maximum <= 0:
            return None, None
        used = min(used, maximum)
        val = f"{_compact(used)}/{_compact(maximum)} ({round(used / maximum * 100)}%)"
        if show_label:
            return _T[name][0].format(val), _T[name][1].format(val)
        return val, val

    if name == "tokens":
        input_t = data.get("input_tokens", 0) or 0
        output_t = data.get("output_tokens", 0) or 0
        if input_t or output_t:
            v = f"↑ {_compact(input_t)} ↓ {_compact(output_t)}"
            return v, v
        return None, None

    return None, None


def _compact(n: int) -> str:
    if n >= 1_000_000:
        m = n / 1_000_000
        return f"{int(m)}M" if m >= 100 else f"{m:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _format_elapsed(ms: float) -> str:
    seconds = ms / 1000
    return f"{seconds:.1f}s" if seconds < 60 else f"{int(seconds // 60)}m {int(seconds % 60)}s"


def build_streaming_card_v2(
    *,
    header_enabled: bool = False,
    width_mode: str = "default",
) -> dict[str, Any]:
    """Initial loading card; content elements are added in segment arrival order."""
    elements = [_loading_element()]

    card = {
        "schema": "2.0",
        "config": {
            **({"style": TERM_STYLE} if TOOL_DISPLAY == "terminal" else {}),
            "width_mode": width_mode,
            "streaming_mode": True,
            "streaming_config": {
                "print_frequency_ms": {"default": 15},
                "print_step": {"default": 1},
                "print_strategy": "fast",
            },
            "locales": _LOCALES,
            "summary": {
                "content": _T["processing"][0],
                "i18n_content": _t("processing"),
            },
        },
        "body": {"elements": elements},
    }
    if header_enabled:
        card["header"] = _build_header("streaming")
    return card


def build_complete_card(
    *,
    segments: list[Segment],
    all_tool_steps: list[ToolDisplayStep],
    footer_data: dict | None = None,
    is_error: bool = False,
    is_aborted: bool = False,
    footer_fields: list[list[str]] | None = None,
    footer_show_label: bool = True,
    footer_enabled: bool = True,
    footer_text_size: str = "notation",
    panel_expanded: bool = False,
    header_enabled: bool = False,
    body_text_size: str = "normal_v2",
    show_tool_use: bool = True,
    width_mode: str = "default",
    done_placeholder: bool = True,
    header_title: str = "status",
    fold_details: bool = False,
    max_visible_chars: int = 0,
    extra_elements: list[dict] | None = None,
    extra_header: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """完成态流式卡片 — 按 segments 顺序渲染；done_placeholder=False 时无正文也不补「完成。」.

    extra_elements（card.inline_cards 的交互卡片元素）接在正文之后、页脚之前；
    extra_header 在卡片没有自己的 header 时使用.
    """
    elements: list[dict] = []
    has_answer = False
    verdict_title, verdict_color, verdict_seg, verdict_rest = (
        _verdict(segments) if header_enabled and header_title == "verdict" and not (is_error or is_aborted)
        else ("", "", None, "")
    )

    for seg in segments:
        if seg.type == SegmentType.REASONING:
            if seg.text:
                elements.append(_build_reasoning_panel(
                    seg.text, seg.elapsed_ms, expanded=panel_expanded,
                    element_id=None, text_element_id=None,
                ))
        elif seg.type == SegmentType.TOOL:
            if not show_tool_use:
                continue
            start = seg.tool_offset
            end = seg.tool_end_offset if seg.tool_end_offset else len(all_tool_steps)
            steps = all_tool_steps[start:end]
            if steps:
                elements.append(_build_tool_compact(steps) if TOOL_DISPLAY in ("current", "terminal") else _build_tool_panel(steps, expanded=panel_expanded, element_id=None))
        elif seg.type == SegmentType.ANSWER and seg.text:
            has_answer = True
            text = verdict_rest if seg is verdict_seg else seg.text
            fold_title, fold_body = "", ""
            if fold_details:
                text, fold_title, fold_body = _fold_details(text)
            head, long_body, tail = _fold_long(text, max_visible_chars)
            for part, folded in ((head, False), (long_body, True), (tail, False)):
                content = _downgrade_tables(optimize_markdown_style(part)) if part.strip() else ""
                if content and folded:
                    elements.append(_build_details_panel(_FOLD_LONG_TITLE, content, body_text_size))
                    continue
                for chunk in _split_long_text(content) if content else []:
                    elements.append({"tag": "markdown", "content": chunk, "text_size": body_text_size})
            if fold_title:
                body = _downgrade_tables(optimize_markdown_style(fold_body))
                elements.append(_build_details_panel(fold_title, body, body_text_size))

    if extra_elements:
        has_answer = True
        elements.extend(extra_elements[1:] if not elements and extra_elements[0].get("tag") == "hr"
                        else extra_elements)

    if not has_answer and done_placeholder:
        elements.append({"tag": "markdown", "content": _T["done"][0], "text_size": body_text_size})

    if footer_enabled:
        elements.extend(
            _build_footer_elements(
                footer_data,
                is_error,
                is_aborted,
                fields=footer_fields,
                show_label=footer_show_label,
                text_size=footer_text_size,
            )
        )

    summary_text = ""
    for seg in reversed(segments):
        if seg.type in (SegmentType.ANSWER, SegmentType.REASONING) and seg.text:
            summary_text = seg.text
            break
    summary = summary_text[:120].replace("\n", " ").replace("```", "").strip()

    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {
            **({"style": TERM_STYLE} if TOOL_DISPLAY == "terminal" else {}),
            "width_mode": width_mode,
            "wide_screen_mode": True,
            "update_multi": True,
            "locales": _LOCALES,
        },
    }
    if summary:
        card["config"]["summary"] = {"content": summary}
    card["body"] = {"elements": elements}
    if header_enabled:
        header_status = "error" if is_error else "stopped" if is_aborted else "completed"
        if verdict_title:
            card["header"] = _build_header(header_status, verdict_title, verdict_color)
        else:
            conclusion = _conclusion(segments) if header_title in ("conclusion", "verdict") else ""
            card["header"] = _build_header(header_status, conclusion)
    elif extra_header:
        card["header"] = extra_header
    return card


def build_static_card(content: str) -> dict[str, Any]:
    """普通回复、Cron 和后台通知共用的静态卡片."""
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "locales": _LOCALES},
        "body": {"elements": []},
    }
    if not content.strip():
        return card
    summary = content[:120].replace("\n", " ").replace("```", "").strip()
    if summary:
        card["config"]["summary"] = {"content": summary}
    for chunk in _split_long_text(optimize_markdown_style(content)):
        if chunk.strip():
            card["body"]["elements"].append({"tag": "markdown", "content": chunk})
    return card
