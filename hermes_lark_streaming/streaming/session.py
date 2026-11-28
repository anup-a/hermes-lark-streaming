"""Card session state shared by controller and card orchestration."""

from __future__ import annotations

import asyncio
import time
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from .flush import CARDKIT_MS, FlushController
from .segments import Segment, SegmentState
from .tooluse import ToolUseTracker
from .unavailable_guard import UnavailableGuard

if TYPE_CHECKING:
    from .image import ImageResolver


class SessionState(StrEnum):
    IDLE = "idle"
    CREATING = "creating"
    STREAMING = "streaming"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"

    @property
    def is_terminal(self) -> bool:
        return self in {
            SessionState.COMPLETED,
            SessionState.FAILED,
            SessionState.ABORTED,
        }


class CardSession:
    """单条消息的卡片会话状态."""

    __slots__ = (
        "anchor_id",
        "answer_sent",
        "card_id",
        "card_msg_id",
        "card_opened_at",
        "chat_id",
        "created_at",
        "element_count",
        "flush",
        "footer",
        "guard",
        "image_resolver",
        "inline_blocks",
        "inline_render",
        "message_id",
        "segment_state",
        "sequence",
        "session_key",
        "snapshot_at",
        "split_disabled",
        "split_index",
        "state",
        "tool_use",
    )

    def __init__(
        self,
        message_id: str,
        chat_id: str,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.message_id = message_id
        self.anchor_id: str | None = None
        self.answer_sent = False
        self.chat_id = chat_id
        self.session_key: str | None = None
        self.state = SessionState.IDLE
        self.card_msg_id: str | None = None
        self.card_id: str | None = None
        self.card_opened_at = 0.0
        self.snapshot_at = 0.0
        self.tool_use = ToolUseTracker()
        self.flush = FlushController(throttle_ms=CARDKIT_MS, loop=loop)
        self.footer: dict[str, Any] = {}
        self.sequence = 1
        self.created_at = time.time()

        self.guard = UnavailableGuard(
            reply_to_message_id=message_id,
            get_card_message_id=lambda: self.card_msg_id,
            on_terminate=self.mark_failed,
        )

        self.image_resolver: ImageResolver | None = None
        # card.inline_cards：从正文取出的 ```lark-card 代码块，以及完成时渲染一次的结果（再次完成时复用）
        self.inline_blocks: list[str] = []
        self.inline_render: tuple[list[dict[str, Any]], dict[str, Any] | None] | None = None
        self.segment_state = SegmentState()
        self.element_count: int = 0
        self.split_disabled = False
        self.split_index: int = 0

    @property
    def has_card(self) -> bool:
        return bool(self.card_id or self.card_msg_id)

    def set_card(self, *, card_id: str, card_msg_id: str) -> None:
        self.card_id = card_id
        self.card_msg_id = card_msg_id
        self.card_opened_at = time.time()
        self.snapshot_at = 0.0

    def mark_failed(self) -> None:
        self.state = SessionState.FAILED

    def active_segments(self) -> list[Segment]:
        return self.segment_state.segments[self.split_index :]
