"""流式卡片的异步 API 编排 — 创建、刷新、拆卡、完成."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from ..cardkit.builder import build_complete_card, build_streaming_card_v2
from ..cardkit.i18n import _T
from ..cardkit.markdown import (
    _downgrade_tables,
    optimize_markdown_style,
)
from ..feishu import (
    CARDKIT_CONTENT_FAILED,
    CARDKIT_ELEMENT_LIMIT,
    CARDKIT_RATE_LIMITED,
    CARDKIT_SEQUENCE_CONFLICT,
    CARDKIT_STREAMING_CLOSED,
    FeishuAPIError,
)
from . import inline_card
from .diagnostics import compact_ids, extract_missing_element_id, segment_state_for_log, summarize_actions
from .flush import CARDKIT_MS
from .image import ImageResolver
from .segment_helper import (
    ELEMENT_THRESHOLD,
    FOOTER_RESERVE,
    build_add_segment_action,
    build_reasoning_finalized_action,
    build_reasoning_headline_action,
    build_tool_update_action,
    estimate_segment_elements,
    estimate_tool_elements,
    find_tool_split_offset,
    tool_segment_end,
)
from . import segments as _segments
from .segments import Segment, SegmentState, SegmentType, latest_thought
from .session import SessionState
from .text import split_reasoning_text

if TYPE_CHECKING:
    from ..config import Config
    from ..feishu import FeishuClient
    from .open_cards import OpenCards
    from .session import CardSession
    from .tooluse import ToolDisplayStep

_logger = logging.getLogger("hermes_lark_streaming")

SNAPSHOT_INTERVAL_SEC = 5.0
ORPHAN_MIN_AGE_SEC = 60.0


def _note_segment(key: str) -> Segment:
    """完成态卡片末尾的一行说明（按 Hermes 语言选择中英文）."""
    en, zh = _T[key]
    try:
        from agent.i18n import get_language  # type: ignore[import-not-found]

        text = zh if get_language().startswith("zh") else en
    except Exception:
        text = en
    seg = Segment(SegmentType.ANSWER, f"note_{key}")
    seg.text = text
    seg.created = True
    return seg


def _with_text(seg: Segment, text: str) -> Segment:
    out = copy.copy(seg)
    out.text = text
    return out


async def _resolve_answer_images(
    segments: list[Segment],
    resolver: ImageResolver,
    *,
    log_prefix: str,
) -> None:
    """解析 answer segment 中的 markdown 图片，并原地更新文本."""
    for seg in segments:
        if seg.type != SegmentType.ANSWER or not seg.text:
            continue
        try:
            seg.text = await resolver.resolve_await(seg.text)
        except Exception:
            _logger.debug("%s image resolve failed: el=%s", log_prefix, seg.el_id, exc_info=True)


class StreamingController:
    """流式卡片专用方法 — 由 StreamCardController 继承."""

    _client: FeishuClient | None
    _cfg: Config
    _cleanup_session: Callable[[CardSession], None]
    _open_cards: OpenCards | None = None

    def _card_from_segments(
        self, session: CardSession, segments: list[Segment], *, interrupted: bool = False,
    ) -> dict[str, Any]:
        return build_complete_card(
            segments=segments,
            all_tool_steps=session.tool_use.build_display_steps(),
            footer_data=session.footer,
            is_aborted=interrupted,
            footer_fields=self._cfg.footer_fields,
            footer_show_label=self._cfg.footer_show_label,
            footer_enabled=self._cfg.footer_enabled,
            footer_text_size=self._cfg.footer_text_size,
            panel_expanded=self._cfg.panel_expanded,
            header_enabled=self._cfg.header_enabled,
            body_text_size=self._cfg.body_text_size,
            show_tool_use=self._cfg.show_tool_use,
            width_mode=self._cfg.width_mode,
            header_title=self._cfg.header_title,
            fold_details=self._cfg.fold_details,
            max_visible_chars=self._cfg.max_visible_chars,
        )

    def _register_card(self, session: CardSession) -> None:
        if self._open_cards is not None and session.card_id:
            self._open_cards.add(session.card_id, session.chat_id, session.message_id)

    def _forget_card(self, card_id: str | None) -> None:
        if self._open_cards is not None and card_id:
            self._open_cards.remove(card_id)

    def _maybe_snapshot(self, session: CardSession) -> None:
        """定期保存「已中断」形态的整卡快照，供重启后的网关收尾."""
        if self._open_cards is None or not session.card_id or session.state.is_terminal:
            return
        now = time.time()
        if now - session.snapshot_at < SNAPSHOT_INTERVAL_SEC:
            return
        session.snapshot_at = now
        segments = session.active_segments()
        if self._cfg.inline_cards:  # 快照用副本隐藏 ```lark-card，不改动正在流式的正文
            segments = [_with_text(seg, inline_card.extract(seg.text)[0]) if seg.type == SegmentType.ANSWER
                        else seg for seg in segments]
        try:
            card = self._card_from_segments(
                session, [*segments, _note_segment("interrupted_note")], interrupted=True,
            )
        except Exception:
            _logger.debug("open card snapshot build failed", exc_info=True)
            return
        self._open_cards.save_snapshot(session.card_id, card)

    async def _sweep_orphans(self, live: set[str]) -> None:
        """把旧网关遗留的「处理中」卡片整卡更新为已中断，保留快照里已显示的内容."""
        if self._open_cards is None or self._client is None:
            return
        for card_id, entry in self._open_cards.orphans(live, min_age=ORPHAN_MIN_AGE_SEC):
            card = entry.get("snapshot")
            if not isinstance(card, dict):
                card = build_complete_card(
                    segments=[_note_segment("interrupted_note")],
                    all_tool_steps=[],
                    is_aborted=True,
                    footer_enabled=False,
                    header_enabled=self._cfg.header_enabled,
                    width_mode=self._cfg.width_mode,
                )
            # 旧进程的序号已丢失；用当前秒数一定大于一轮里用过的序号
            sequence = int(time.time())
            try:
                with contextlib.suppress(FeishuAPIError):  # 飞书通常已在 10 分钟后关闭流式
                    await self._client.cardkit_close_streaming(card_id, sequence=sequence)
                await self._client.cardkit_update(card_id, card, sequence=sequence + 1)
            except Exception as exc:
                _logger.warning("closing orphaned card failed: card=%s error=%s", card_id[:12], type(exc).__name__)
                self._open_cards.attempted(card_id)
            else:
                self._open_cards.remove(card_id)
                _logger.info("orphaned card marked interrupted: card=%s", card_id[:12])

    async def _cardkit_call(
        self, session: CardSession, operation: Callable[..., Awaitable[None]], *args: Any,
    ) -> None:
        """同一操作重用幂等 ID；仅序号冲突时递增重试，保持会话后续序号同步."""
        request_id = uuid.uuid4().hex
        for attempt in range(3):
            session.sequence += 1
            try:
                await operation(*args, sequence=session.sequence, request_id=request_id)
                return
            except FeishuAPIError as exc:
                if exc.code != CARDKIT_SEQUENCE_CONFLICT or attempt == 2:
                    raise
                _logger.warning("CardKit sequence conflict: seq=%d; retrying", session.sequence)

    def _schedule_flush(self, session: CardSession) -> None:
        if session.state == SessionState.IDLE or session.state.is_terminal:
            return
        if session.guard.should_skip("_schedule_flush"):
            return
        session.flush.schedule_update(lambda: self._do_flush(session))

    def _on_thinking_segment(self, session: CardSession, text: str) -> bool:
        segment_state = session.segment_state
        split = split_reasoning_text(text)
        reasoning = split.get("reasoning_text")
        answer = split.get("answer_text")

        show_reasoning = bool(reasoning) and self._cfg.show_reasoning
        if reasoning and show_reasoning:
            segment_state.on_reasoning_delta(reasoning)
        if answer:
            segment_state.on_answer_delta(answer)
        if not show_reasoning and not answer:
            return False
        self._schedule_flush(session)
        return True

    async def _do_create_card(self, session: CardSession) -> None:
        """创建只有 loading 的流式占位卡片."""
        if session.state != SessionState.IDLE:
            return
        session.state = SessionState.CREATING

        try:
            assert self._client is not None

            card = build_streaming_card_v2(
                header_enabled=self._cfg.header_enabled,
                width_mode=self._cfg.width_mode,
            )
            card_id = await self._client.cardkit_create(card)
            try:
                card_msg_id = await self._send_card_reference(session, card_id)
            except FeishuAPIError as error:
                if error.code != CARDKIT_CONTENT_FAILED:
                    raise
                card_id = await self._client.cardkit_create(card)
                try:
                    card_msg_id = await self._send_card_reference(session, card_id)
                except FeishuAPIError:
                    card_msg_id = await self._client.send_card_to_chat(
                        chat_id=session.chat_id, card={"type": "card", "data": {"card_id": card_id}},
                    )
            session.set_card(card_id=card_id, card_msg_id=card_msg_id)
            self._register_card(session)
            session.element_count = 1  # loading element
            session.flush.set_throttle(CARDKIT_MS)

            if session.image_resolver is None:
                def image_resolved() -> None:
                    for seg in session.active_segments():
                        if seg.type == SegmentType.ANSWER:
                            seg.dirty = True
                    self._schedule_flush(session)

                session.image_resolver = ImageResolver(client=self._client, on_image_resolved=image_resolved)

            session.flush.set_card_message_ready(True)
            if session.state == SessionState.CREATING:
                session.state = SessionState.STREAMING
            if session.segment_state.has_dirty:
                self._schedule_flush(session)
            _logger.info(
                "CardKit card created: msg=%s card_id=%s",
                session.message_id[:12],
                (session.card_id or "")[:12],
            )
        except FeishuAPIError:
            _logger.info("CardKit create failed, yielding to gateway", exc_info=True)
            session.mark_failed()
        except Exception:
            _logger.exception("_do_create_card failed")
            session.mark_failed()

    async def _do_flush(self, session: CardSession) -> None:
        """幂等 flush：按 segment 顺序处理结构性变更，超阈值时拆卡."""
        if session.state.is_terminal or not session.card_id:
            return
        segment_state = session.segment_state

        assert self._client is not None
        segments = segment_state.segments
        if not await self._maybe_rollover(session, segments):
            return
        try:
            await self._flush_segments(session, segment_state, segments)
        finally:
            self._maybe_snapshot(session)

    async def _maybe_rollover(self, session: CardSession, segments: list[Segment]) -> bool:
        """飞书约 10 分钟关闭流式；到期前把仍在增长的最后一段移到新卡，旧卡封存并注明下接。返回 False 表示中断 flush."""
        limit = self._cfg.rollover_seconds
        if not limit or session.split_disabled or time.time() - session.card_opened_at < limit:
            return True
        split_idx = len(segments) - 1
        if split_idx <= session.split_index or not any(s.created for s in segments[session.split_index:split_idx]):
            return True
        _logger.info("CardKit rollover: msg=%s card=%s age=%.0fs", session.message_id[:12],
                     (session.card_id or "")[:12], time.time() - session.card_opened_at)
        return await self._do_split_card(session, split_idx, [], set(), {}, [], continued=True)

    async def _flush_segments(self, session: CardSession, segment_state: SegmentState, segments: list[Segment]) -> None:
        assert self._client is not None
        assert session.card_id is not None
        all_steps = session.tool_use.build_display_steps()
        show_tool_use = self._cfg.show_tool_use

        # ── 步骤 1: batch_update — 按 segment 顺序处理结构性变更 ──
        actions: list[dict[str, Any]] = []
        new_el_ids: set[str] = set()
        new_el_estimates: dict[str, int] = {}
        updated_tool_segs: list[Segment] = []
        new_el_total = 0  # 同一 flush 内新 segment 估计 + dirty segment 增量的累计

        for i, seg in enumerate(segments):
            if i < session.split_index:
                continue

            # show_tool_use=False: 流式态跳过所有 TOOL segment 处理
            # （新建与 dirty 更新两条路径），只保留 reasoning/answer
            if seg.type == SegmentType.TOOL and not show_tool_use:
                if not seg.created:
                    seg.created = True  # 防止 next flush 再次进入 not created 分支
                seg.dirty = False
                continue

            if not seg.created:
                estimated = estimate_segment_elements(seg, all_steps)
                if (
                    seg.type == SegmentType.TOOL
                    and session.element_count + new_el_total + estimated + FOOTER_RESERVE > ELEMENT_THRESHOLD
                    and not session.split_disabled
                ):
                    split_offset = find_tool_split_offset(
                        base_count=session.element_count + new_el_total,
                        seg=seg,
                        all_steps=all_steps,
                    )
                    if split_offset is not None:
                        segment_state.split_tool_segment(i, split_offset)
                        estimated = estimate_segment_elements(seg, all_steps)
                if (
                    session.element_count + new_el_total + estimated + FOOTER_RESERVE > ELEMENT_THRESHOLD
                    and session.element_count + new_el_total > 1
                    and not session.split_disabled
                ):
                    split_ok = await self._do_split_card(
                        session, i, actions, new_el_ids, new_el_estimates, updated_tool_segs,
                    )
                    if not split_ok:
                        return
                    actions = []
                    new_el_ids = set()
                    new_el_estimates = {}
                    updated_tool_segs = []
                    new_el_total = 0

                if seg.type == SegmentType.TOOL:
                    updated_tool_segs.append(seg)
                new_el_ids.add(seg.el_id)
                new_el_estimates[seg.el_id] = estimated
                new_el_total += estimated
                actions.append(build_add_segment_action(seg, all_steps, text_size=self._cfg.body_text_size))
                if (
                    seg.type == SegmentType.TOOL
                    and i + 1 < len(segments)
                    and segments[i + 1].type == SegmentType.TOOL
                    and segments[i + 1].tool_offset == seg.tool_end_offset
                    and not session.split_disabled
                ):
                    split_ok = await self._do_split_card(
                        session, i + 1, actions, new_el_ids, new_el_estimates, updated_tool_segs,
                    )
                    if not split_ok:
                        return
                    actions = []
                    new_el_ids = set()
                    new_el_estimates = {}
                    updated_tool_segs = []
                    new_el_total = 0
            elif seg.type == SegmentType.REASONING and seg.elapsed_ms > 0 and not seg.reasoning_finalized:
                _logger.info(
                    "CardKit reasoning finalized: msg=%s el=%s elapsed=%.0fms seq=%d",
                    session.message_id[:12],
                    seg.el_id,
                    seg.elapsed_ms,
                    session.sequence + 1,
                )
                actions.append(build_reasoning_finalized_action(seg))
            elif seg.type == SegmentType.TOOL and seg.dirty:
                if seg.tool_end_offset > 0:
                    start, end = seg.tool_offset, seg.tool_end_offset
                else:
                    start, end = seg.tool_offset, len(all_steps)
                rollover = await self._maybe_rollover_tool_segment(
                    session=session,
                    segment_state=segment_state,
                    index=i,
                    seg=seg,
                    all_steps=all_steps,
                    actions=actions,
                    new_el_ids=new_el_ids,
                    new_el_estimates=new_el_estimates,
                    updated_tool_segs=updated_tool_segs,
                    pending_delta=new_el_total,
                )
                if rollover == "failed":
                    return
                if rollover == "split":
                    actions = []
                    new_el_ids = set()
                    new_el_estimates = {}
                    updated_tool_segs = []
                    new_el_total = 0
                    continue
                estimate = estimate_tool_elements(start, end, all_steps)
                actions.append(
                    build_tool_update_action(element_id=seg.el_id, steps=all_steps[start:end])
                )
                updated_tool_segs.append(seg)
                new_el_estimates[seg.el_id] = estimate
                new_el_total += estimate - seg.element_estimate

        if actions and not await self._do_batch_update(
            session, segments, actions, new_el_ids, new_el_estimates, updated_tool_segs,
        ):
            return

        # ── 步骤 2: stream_element 刷脏文本 ──
        for seg in segments[session.split_index:]:
            if not seg.created or not seg.dirty:
                continue
            try:
                if seg.type == SegmentType.REASONING:
                    content = optimize_markdown_style(seg.text) or " "
                    # 请求期间仍可能收到增量或图片回调，不能在返回后清掉它们的 dirty。
                    seg.dirty = False
                    _logger.info(
                        "CardKit stream element: msg=%s seq=%d type=reasoning len=%d",
                        session.message_id[:12],
                        session.sequence + 1,
                        len(content),
                    )
                    await self._cardkit_call(
                        session, self._client.cardkit_stream_element, session.card_id,
                        seg.text_el_id,
                        content,
                    )
                    if _segments.COMPACT and not seg.elapsed_ms:
                        headline = latest_thought(seg.text)
                        if headline and headline != seg.headline:
                            seg.headline = headline
                            await self._cardkit_call(
                                session, self._client.cardkit_batch_update, session.card_id,
                                [build_reasoning_headline_action(seg, headline)],
                            )
                elif seg.type == SegmentType.ANSWER:
                    content = seg.text
                    if self._cfg.inline_cards:
                        content = inline_card.hide_while_streaming(content)
                    if session.image_resolver:
                        content = session.image_resolver.resolve_images(content)
                    content = _downgrade_tables(optimize_markdown_style(content)) or " "
                    seg.dirty = False
                    _logger.info(
                        "CardKit stream element: msg=%s seq=%d type=answer len=%d",
                        session.message_id[:12],
                        session.sequence + 1,
                        len(content),
                    )
                    await self._cardkit_call(
                        session, self._client.cardkit_stream_element, session.card_id,
                        seg.el_id,
                        content,
                    )
            except Exception as e:
                seg.dirty = True
                if session.guard.terminate("stream_element", e):
                    return
                _logger.debug("CardKit stream element failed: %s el=%s", e, seg.el_id, exc_info=True)

    def _split_final_answer(self, segments: list[Segment]) -> tuple[list[Segment], list[Segment]] | None:
        """split_content：最后一次工具调用之后的全部正文进正文卡；夹在正文中间的推理留在过程卡，
        不把一段回复切成两半。前面没有可见的推理/工具时返回 None（单卡）."""
        last_tool = max((i for i, seg in enumerate(segments) if seg.type == SegmentType.TOOL), default=-1)
        start = next(
            (i for i in range(last_tool + 1, len(segments))
             if segments[i].type == SegmentType.ANSWER and segments[i].text.strip()),
            None,
        )
        if start is None:
            return None
        answer = [seg for seg in segments[start:] if seg.type == SegmentType.ANSWER]
        work = segments[:start] + [seg for seg in segments[start:] if seg.type != SegmentType.ANSWER]
        has_work = any(
            seg.type == SegmentType.REASONING or (seg.type == SegmentType.TOOL and self._cfg.show_tool_use)
            for seg in segments[:start]
        )
        return (work, answer) if has_work else None

    async def _do_batch_update(
        self,
        session: CardSession,
        segments: list[Segment],
        actions: list[dict[str, Any]],
        new_el_ids: set[str],
        new_el_estimates: dict[str, int],
        updated_tool_segs: list[Segment],
    ) -> bool:
        """执行 batch_update 并处理快照/标记。返回 False 表示失败."""
        assert self._client is not None
        assert session.card_id is not None
        _logger.info(
            "CardKit batch update: msg=%s card=%s seq=%d actions=%d split=%d elements=%d",
            session.message_id[:12],
            session.card_id[:12],
            session.sequence + 1,
            len(actions),
            session.split_index,
            session.element_count,
        )
        pre_flush_reasoning_elapsed = {
            seg.el_id: seg.elapsed_ms for seg in segments if seg.type == SegmentType.REASONING
        }
        pre_flush_tool_offsets = {
            seg.el_id: seg.tool_end_offset for seg in updated_tool_segs
        }
        pre_flush_tool_steps = session.tool_use.build_display_steps()
        pre_flush_tool_slices = {
            seg.el_id: pre_flush_tool_steps[seg.tool_offset:tool_segment_end(seg, pre_flush_tool_steps)]
            for seg in updated_tool_segs
        }
        try:
            await self._cardkit_call(
                session, self._client.cardkit_batch_update, session.card_id,
                actions,
            )
            for seg in segments:
                if seg.el_id in new_el_ids:
                    seg.created = True
                    estimate = new_el_estimates.get(seg.el_id, 0)
                    seg.element_estimate = estimate
                    session.element_count += estimate
            for seg in segments:
                if seg.type == SegmentType.REASONING and pre_flush_reasoning_elapsed.get(seg.el_id, 0) > 0:
                    seg.reasoning_finalized = True
            current_tool_steps = session.tool_use.build_display_steps()
            for seg in updated_tool_segs:
                offset_ok = pre_flush_tool_offsets.get(seg.el_id, -1) == seg.tool_end_offset
                current_tool_slice = current_tool_steps[
                    seg.tool_offset:tool_segment_end(seg, current_tool_steps)
                ]
                tool_slice_ok = pre_flush_tool_slices.get(seg.el_id) == current_tool_slice
                if seg.el_id in new_el_estimates:
                    estimate = new_el_estimates[seg.el_id]
                    session.element_count += estimate - seg.element_estimate
                    seg.element_estimate = estimate
                if seg.created and offset_ok and tool_slice_ok:
                    seg.dirty = False
        except FeishuAPIError as e:
            missing_el_id = extract_missing_element_id(e)
            action_summary = summarize_actions(actions)
            _logger.warning(
                "CardKit batch update failed: %s card=%s seq=%d split=%d elements=%d "
                "missing=%s missing_state=%s new=[%s] tool_updates=[%s] %s",
                e,
                session.card_id[:12],
                session.sequence,
                session.split_index,
                session.element_count,
                missing_el_id or "-",
                segment_state_for_log(segments, missing_el_id),
                compact_ids(new_el_ids),
                compact_ids([seg.el_id for seg in updated_tool_segs]),
                action_summary,
                exc_info=True,
            )
            # 缺失元素（300313）时回滚 stale segment：本地 created=True 但卡片上不存在，
            # 下一轮 flush 会用 add_elements 重建该元素，避免反复 partial_update 死循环。
            if missing_el_id:
                for seg in segments[session.split_index:]:
                    if seg.el_id == missing_el_id and seg.created:
                        seg.created = False
                        seg.dirty = True
                        # 同步扣减元素计数：该 segment 当初 add 成功时已累加进 element_count，
                        # 回滚为未创建后下一轮会重新 add 并再次累加，这里先扣除避免重复计数。
                        session.element_count -= seg.element_estimate
                        if session.element_count < 0:
                            session.element_count = 0
                        _logger.info(
                            "CardKit recovered stale segment %s -> will re-add on next flush",
                            seg.el_id,
                        )
                        break
            if not session.guard.terminate("batch_update", e):
                self._handle_flush_error(e)
            return False
        return True

    async def _maybe_rollover_tool_segment(
        self,
        *,
        session: CardSession,
        segment_state: SegmentState,
        index: int,
        seg: Segment,
        all_steps: list[ToolDisplayStep],
        actions: list[dict[str, Any]],
        new_el_ids: set[str],
        new_el_estimates: dict[str, int],
        updated_tool_segs: list[Segment],
        pending_delta: int = 0,
    ) -> str | None:
        """按 tool step 边界拆分过大的 dirty tool segment."""
        start = seg.tool_offset
        end = tool_segment_end(seg, all_steps)
        estimate = estimate_tool_elements(start, end, all_steps)
        delta = estimate - seg.element_estimate
        if (
            delta <= 0
            or session.element_count + pending_delta + delta + FOOTER_RESERVE <= ELEMENT_THRESHOLD
            or session.split_disabled
        ):
            return None

        split_offset = find_tool_split_offset(
            base_count=session.element_count + pending_delta - seg.element_estimate,
            seg=seg,
            all_steps=all_steps,
        )
        if split_offset is None:
            return None

        old_estimate = estimate_tool_elements(seg.tool_offset, split_offset, all_steps)
        actions.append(
            build_tool_update_action(
                element_id=seg.el_id,
                steps=all_steps[seg.tool_offset:split_offset],
            )
        )
        updated_tool_segs.append(seg)
        new_el_estimates[seg.el_id] = old_estimate
        segment_state.split_tool_segment(index, split_offset)
        split_ok = await self._do_split_card(
            session, index + 1, actions, new_el_ids, new_el_estimates, updated_tool_segs,
        )
        if not split_ok:
            return "failed"
        return "split"

    async def _seal_current_card(
        self,
        session: CardSession,
        seal_segments: list[Segment],
        *,
        continued: bool = False,
    ) -> None:
        """关闭当前卡的流式模式并封存内容，拆卡后继续使用新卡."""
        assert self._client is not None
        old_card_id = session.card_id
        if not old_card_id:
            return
        self._take_inline_blocks(session, seal_segments)  # 封存的旧卡不显示 JSON，卡片在完成时渲染
        if session.image_resolver:
            await _resolve_answer_images(
                seal_segments,
                session.image_resolver,
                log_prefix="CardKit seal",
            )
        all_steps = session.tool_use.build_display_steps()
        if continued:
            seal_segments = [*seal_segments, _note_segment("continued_note")]
        seal_card = build_complete_card(
            segments=seal_segments,
            all_tool_steps=all_steps,
            footer_fields=[],
            footer_show_label=False,
            footer_enabled=False,
            panel_expanded=self._cfg.panel_expanded,
            header_enabled=False,
            body_text_size=self._cfg.body_text_size,
            show_tool_use=self._cfg.show_tool_use,
            width_mode=self._cfg.width_mode,
            done_placeholder=False,
        )
        try:
            await self._cardkit_call(session, self._client.cardkit_close_streaming, old_card_id)
            await self._cardkit_call(session, self._client.cardkit_update, old_card_id, seal_card)
        except Exception:
            _logger.warning(
                "CardKit seal failed for old card %s, continuing",
                old_card_id[:12],
                exc_info=True,
            )

    def _take_inline_blocks(self, session: CardSession, segments: list[Segment]) -> None:
        """card.inline_cards：把正文里的 ```lark-card 代码块移到 session，正文只留文字."""
        if not self._cfg.inline_cards:
            return
        for seg in segments:
            if seg.type == SegmentType.ANSWER and seg.text:
                seg.text, blocks = inline_card.extract(seg.text)
                session.inline_blocks.extend(blocks)

    async def _render_inline_cards(
        self, session: CardSession,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """校验并渲染一次；工具结果晚到导致再次完成时复用同一结果."""
        if session.inline_render is None:
            session.inline_render = (
                await inline_card.render(session.inline_blocks, take_header=not self._cfg.header_enabled)
                if session.inline_blocks else ([], None)
            )
        return session.inline_render

    async def _send_card_reference(self, session: CardSession, card_id: str) -> str:
        assert self._client is not None
        if session.anchor_id:
            return await self._client.reply_card_by_id(session.anchor_id, card_id)
        return await self._client.send_card_to_chat(
            chat_id=session.chat_id, card={"type": "card", "data": {"card_id": card_id}},
        )

    async def _send_answer_card(self, session: CardSession, card: dict[str, Any]) -> bool:
        """split_content：把最终正文作为一张完成态卡片发到过程卡下方."""
        assert self._client is not None
        try:
            card_id = await self._client.cardkit_create(card)
            await self._send_card_reference(session, card_id)
        except Exception:
            _logger.warning("CardKit answer card failed for msg=%s; keeping one card",
                            session.message_id[:12], exc_info=True)
            return False
        _logger.info("CardKit answer card: msg=%s card=%s", session.message_id[:12], card_id[:12])
        return True

    async def _create_streaming_card(self, session: CardSession) -> tuple[str, str] | None:
        """创建空白流式卡并挂到 anchor，返回 (card_id, msg_id)。失败返回 None。

        不修改 session.card_id —— 调用方负责 set_card。
        """
        assert self._client is not None
        try:
            card = build_streaming_card_v2(
                header_enabled=self._cfg.header_enabled,
                width_mode=self._cfg.width_mode,
            )
            new_card_id = await self._client.cardkit_create(card)
            new_msg_id = await self._send_card_reference(session, new_card_id)
        except Exception:
            _logger.warning(
                "CardKit create streaming card failed for msg=%s",
                session.message_id[:12],
                exc_info=True,
            )
            return None
        return new_card_id, new_msg_id

    async def _do_split_card(
        self,
        session: CardSession,
        split_idx: int,
        actions: list[dict[str, Any]],
        new_el_ids: set[str],
        new_el_estimates: dict[str, int],
        updated_tool_segs: list[Segment],
        *,
        continued: bool = False,
    ) -> bool:
        """拆卡：先 flush pending actions，封旧卡，创建新卡。返回 False 表示失败需中断 flush."""
        assert self._client is not None
        old_card_id = session.card_id
        assert old_card_id is not None
        segment_state = session.segment_state
        segments = segment_state.segments
        seal_start_idx = session.split_index

        if actions and not await self._do_batch_update(
            session, segments, actions, new_el_ids, new_el_estimates, updated_tool_segs,
        ):
            return False

        seal_segments = [s for s in segments[seal_start_idx:split_idx] if s.created]

        # create → seal → set_card（顺序与原实现一致）
        new_card = await self._create_streaming_card(session)
        if new_card is None:
            session.split_disabled = True  # 降级：继续写当前卡
            return True

        await self._seal_current_card(session, seal_segments, continued=continued)
        self._forget_card(old_card_id)

        new_card_id, new_msg_id = new_card
        session.set_card(card_id=new_card_id, card_msg_id=new_msg_id)
        self._register_card(session)
        session.element_count = 1  # loading element
        session.sequence = 1  # 新卡从 1 重新计数
        session.split_disabled = False
        session.split_index = split_idx
        for seg in segments[split_idx:]:
            seg.created = False
        _logger.info(
            "CardKit split: msg=%s old_card=%s sealed=%d split_idx=%d new_card=%s",
            session.message_id[:12],
            old_card_id[:12],
            len(seal_segments),
            split_idx,
            new_card_id[:12],
        )
        return True

    def _handle_flush_error(self, e: FeishuAPIError) -> None:
        if e.code == CARDKIT_RATE_LIMITED:
            return
        if e.code == CARDKIT_STREAMING_CLOSED:
            return
        if e.code == CARDKIT_CONTENT_FAILED:
            sub_code = e.extract_sub_code()
            if sub_code == CARDKIT_ELEMENT_LIMIT:
                _logger.warning("CardKit card element limit exceeded")

    async def _do_complete_card(self, session: CardSession) -> bool:
        """完成流式卡片：close streaming + 全量重建卡片（保持 segments 顺序）."""
        try:
            return await self._do_complete_card_inner(session)
        finally:
            self._cleanup_session(session)

    async def _do_complete_card_inner(self, session: CardSession) -> bool:
        if session.guard.should_skip("_do_complete_card"):
            return False

        await session.flush.wait_for_flush()
        session.flush.mark_completed()

        segment_state = session.segment_state
        is_error = session.state == SessionState.FAILED
        is_aborted = session.state == SessionState.ABORTED
        all_tool_steps = session.tool_use.build_display_steps()

        segment_state.finalize_segments(len(all_tool_steps))

        active_segments = session.active_segments()
        self._take_inline_blocks(session, active_segments)
        inline_elements, inline_header = await self._render_inline_cards(session)

        if session.image_resolver:
            await _resolve_answer_images(
                active_segments,
                session.image_resolver,
                log_prefix="CardKit",
            )

        def complete_card(segments: list[Segment], *, footer: bool = True, done: bool = True) -> dict[str, Any]:
            # 交互卡片元素只进正文卡（done=False 的是 split_content 的过程卡）
            return build_complete_card(
                segments=segments,
                all_tool_steps=all_tool_steps,
                footer_data=session.footer,
                is_error=is_error,
                is_aborted=is_aborted,
                footer_fields=self._cfg.footer_fields,
                footer_show_label=self._cfg.footer_show_label,
                footer_enabled=self._cfg.footer_enabled and footer,
                footer_text_size=self._cfg.footer_text_size,
                panel_expanded=self._cfg.panel_expanded,
                header_enabled=self._cfg.header_enabled,
                body_text_size=self._cfg.body_text_size,
                show_tool_use=self._cfg.show_tool_use,
                width_mode=self._cfg.width_mode,
                done_placeholder=done,
                header_title=self._cfg.header_title,
                fold_details=self._cfg.fold_details,
                max_visible_chars=self._cfg.max_visible_chars,
                extra_elements=inline_elements if done else None,
                extra_header=inline_header if done else None,
            )

        card = complete_card(active_segments)
        # split_content：过程卡收尾时去掉末尾正文，正文另起一张带页脚的卡（出错/中断时保持单卡）
        answer_card: dict[str, Any] | None = None
        split_at = (
            self._split_final_answer(active_segments)
            if self._cfg.split_content and not (is_error or is_aborted) else None
        )
        if split_at is not None:
            work_segments, answer_segments = split_at
            card = complete_card(work_segments, footer=False, done=False)
            if not session.answer_sent:  # 工具结果晚到时会再次完成：正文卡只发一次
                answer_card = complete_card(answer_segments)

        streaming_closed = session.state == SessionState.COMPLETED
        for attempt in range(3):
            try:
                assert self._client is not None
                if session.card_id:
                    if not streaming_closed:
                        await self._cardkit_call(session, self._client.cardkit_close_streaming, session.card_id)
                        streaming_closed = True
                    if answer_card is not None:
                        if await self._send_answer_card(session, answer_card):
                            session.answer_sent = True
                        else:
                            card = complete_card(active_segments)  # 正文卡发不出去：保持单卡，内容不丢
                        answer_card = None  # 重试时不重复发送
                    await self._cardkit_call(
                        session, self._client.cardkit_update, session.card_id,
                        card,
                    )
                session.state = SessionState.COMPLETED
                self._forget_card(session.card_id)
                return True
            except FeishuAPIError as e:
                _logger.warning(
                    "CardKit complete attempt %d failed: code=%s msg=%s card_id=%s seq=%d",
                    attempt,
                    e.code,
                    e,
                    session.card_id,
                    session.sequence,
                    exc_info=True,
                )
                if e.code == CARDKIT_SEQUENCE_CONFLICT or session.guard.terminate("_do_complete_card", e):
                    return False
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
                continue
            except Exception as e:
                _logger.warning(
                    "CardKit complete attempt %d failed: %s: %s card_id=%s seq=%d",
                    attempt,
                    type(e).__name__,
                    e,
                    session.card_id,
                    session.sequence,
                    exc_info=True,
                )
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
                continue

        _logger.error(
            "CardKit complete failed after 3 attempts: card_id=%s seq=%d",
            session.card_id,
            session.sequence,
        )
        session.mark_failed()
        return False
