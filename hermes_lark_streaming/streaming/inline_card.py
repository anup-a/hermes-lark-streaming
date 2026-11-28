"""```lark-card blocks in the answer -> real interactive Card 2.0 elements (card.inline_cards).

A block holds either a full card (`{"schema": "2.0", "body": {"elements": [...]}, "header": ...}`)
or a bare `body.elements` array. While the answer streams the block is hidden behind a
placeholder. At completion each block (max 3) is validated by the lark-card-catalog CLI and its
elements are appended to the final answer card; an invalid block becomes a grey
"Card dropped: <first error>" note and the text answer is kept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

_logger = logging.getLogger("hermes_lark_streaming")

LANG = "lark-card"
MAX_CARDS = 3
VALIDATE_TIMEOUT_S = 15.0
CATALOG_ENV = "LARK_CARD_CATALOG"
DEFAULT_CATALOG = Path.home() / "work" / "lark-card-catalog"
PLACEHOLDER = "_Preparing card…_"

_BLOCK = re.compile(r"```lark-card[ \t]*\n(.*?)```[ \t]*\n?", re.S)
_OPEN = re.compile(r"```lark-card[ \t]*(?:\n(?:(?!```).)*)?\Z", re.S)  # still streaming in


def hide_while_streaming(text: str) -> str:
    """Never show the raw JSON: finished and half-written blocks both become a placeholder."""
    if "```lark-card" not in text:
        return text
    return _OPEN.sub(PLACEHOLDER, _BLOCK.sub(PLACEHOLDER + "\n", text))


def extract(text: str) -> tuple[str, list[str]]:
    """Remove every complete block (and a dangling unfinished one); return (text, block bodies)."""
    if "```lark-card" not in text:
        return text, []
    blocks = [m.group(1) for m in _BLOCK.finditer(text)]
    return _OPEN.sub("", _BLOCK.sub("", text)).rstrip(), blocks


def parse(raw: str) -> tuple[dict[str, Any] | None, str]:
    """Block body -> full Card 2.0 dict, or (None, error)."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON ({exc.msg} at line {exc.lineno})"
    if isinstance(data, list):
        return {"schema": "2.0", "body": {"elements": data}}, ""
    if isinstance(data, dict) and isinstance(data.get("body"), dict):
        return data, ""
    return None, 'expected a Card 2.0 object with "body" or a bare elements array'


def _catalog_dir() -> Path:
    return Path(os.environ.get(CATALOG_ENV) or DEFAULT_CATALOG)


async def validate(card: dict[str, Any], *, timeout: float = VALIDATE_TIMEOUT_S) -> str:
    """Run `npx tsx src/cli.ts validate - --json`; return "" if valid, else the first error.

    No node/tsx/catalog, a timeout or unreadable output all count as invalid.
    """
    catalog = _catalog_dir()
    if not (catalog / "src" / "cli.ts").is_file():
        return f"validator not found at {catalog}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "npx", "--no-install", "tsx", "src/cli.ts", "validate", "-", "--json",
            cwd=catalog, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return f"validator unavailable ({exc.strerror or exc})"
    try:
        out, _ = await asyncio.wait_for(proc.communicate(json.dumps(card).encode("utf-8")), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return f"validator timed out after {timeout:.0f}s"
    try:
        report = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return f"validator gave no report (exit {proc.returncode})"
    if report.get("valid") and proc.returncode == 0:
        return ""
    errors = report.get("errors") or [{}]
    first = errors[0] if isinstance(errors[0], dict) else {}
    return ": ".join(str(p) for p in (first.get("path"), first.get("message")) if p) or "invalid card"


def _plain(node: Any) -> str:
    return str(node.get("content", "")) if isinstance(node, dict) else ""


def header_lines(header: dict[str, Any]) -> list[dict[str, Any]]:
    """A card's header shown inside the answer card (which keeps its own header)."""
    title, subtitle = _plain(header.get("title")), _plain(header.get("subtitle"))
    lines = [f"**{title}**"] if title else []
    if subtitle:
        lines.append(f"<font color='grey'>{subtitle}</font>")
    return [{"tag": "markdown", "content": "\n".join(lines)}] if lines else []


def note(error: str) -> dict[str, Any]:
    text = error.replace("\n", " ")[:200]
    return {"tag": "markdown", "content": f"<font color='grey'>Card dropped: {text}</font>", "text_size": "notation"}


async def _render_one(raw: str) -> dict[str, Any] | str:
    card, error = parse(raw)
    if card is None:
        return error
    error = await validate(card)
    return error or card


async def render(
    blocks: list[str], *, take_header: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Blocks -> (elements for the answer card, header for it).

    With take_header (the answer card has no header of its own) the first valid card's header
    becomes the answer card's header; every other header is shown as a bold line. Never raises:
    anything unexpected becomes a note, so the text answer always goes out.
    """
    elements: list[dict[str, Any]] = []
    card_header: dict[str, Any] | None = None
    try:
        results = await asyncio.gather(*(_render_one(raw) for raw in blocks[:MAX_CARDS]))
    except Exception as exc:
        _logger.warning("inline card render failed", exc_info=True)
        return [note(f"internal error ({type(exc).__name__})")], None
    for result in results:
        if isinstance(result, str):
            _logger.info("inline card dropped: %s", result)
            elements.append(note(result))
            continue
        elements.append({"tag": "hr"})
        header = result.get("header")
        if isinstance(header, dict) and take_header and card_header is None:
            card_header = header
        elif isinstance(header, dict):
            elements.extend(header_lines(header))
        body = result["body"].get("elements") or []
        elements.extend(body)
        _logger.info("inline card rendered: %d elements", len(body))
    if len(blocks) > MAX_CARDS:
        elements.append(note(f"only {MAX_CARDS} cards per reply, {len(blocks) - MAX_CARDS} more skipped"))
    return elements, card_header
